"""Capture one controlled, billable Responses exchange for offline fixture preparation.

From apps/api, set AIM_CAPTURE_ENDPOINT, AIM_CAPTURE_MODEL and AIM_CAPTURE_API_KEY, then run

    uv run --no-sync python -m scripts.capture_responses --endpoint-profile my-gateway --scenario tool

The private directory in output/api-captures contains unredacted model output. Keep it out of Git.
Neither saved AIM settings nor vendor SDK credentials are used to choose the connection.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import get_args
from urllib.parse import parse_qsl, urlsplit

import httpx

from sag_api.core.responses import Config, ResponsesProviderId, endpoint_url
from sag_api.core.responses_stream import MAX_STREAM_BYTES, safe_identifier
from scripts.responses_fixture import PROMPTS, SAMPLE_RESULT, TOOL, CaptureRequest

CAPTURES = Path(__file__).resolve().parents[3] / "output" / "api-captures"
ROUND_TIMEOUT = 120


class CaptureError(Exception):
    """Only fixed, public messages may be printed by the CLI."""


class _Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse normally echoes arbitrary arguments, including a mistakenly pasted credential.
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid capture arguments. Use --help for supported options.\n")


class CaptureTransport(httpx.AsyncBaseTransport):
    """Keep the decoded HTTP entity bytes including anything after response.completed."""

    def __init__(self, client: httpx.AsyncClient, sensitive: tuple[bytes, ...]):
        self.client = client
        self._sensitive = sensitive
        self.request_body = b""
        self.stream = bytearray()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.request_body = request.content
        if any(value in self.request_body for value in self._sensitive):
            raise CaptureError("Capture request would contain sensitive connection data.")
        response = await self.client.send(request, stream=True)
        try:
            content_type = response.headers.get("content-type", "")
            if response.status_code != 200:
                raise CaptureError(f"Responses endpoint returned HTTP {response.status_code}.")
            async for block in response.aiter_bytes():
                if len(self.stream) + len(block) > MAX_STREAM_BYTES:
                    raise CaptureError("Responses stream exceeded the capture limit.")
                self.stream.extend(block)
        finally:
            await response.aclose()
        # Reflected credentials must not reach the decoder, its logger or a second tool turn.
        if any(value in self.stream for value in self._sensitive):
            raise CaptureError("Responses stream contains sensitive connection data.")
        return httpx.Response(200, headers={"content-type": content_type}, content=bytes(self.stream))


def _connection(args: argparse.Namespace) -> tuple[Config, str, str]:
    model = os.environ.get("AIM_CAPTURE_MODEL", "").strip()
    endpoint = os.environ.get("AIM_CAPTURE_ENDPOINT", "").strip()
    key = os.environ.get("AIM_CAPTURE_API_KEY", "").strip()
    if not model or not endpoint or (not key and not args.keyless):
        raise CaptureError("Set AIM_CAPTURE_ENDPOINT, AIM_CAPTURE_MODEL and AIM_CAPTURE_API_KEY.")
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,63}", args.endpoint_profile)
        or safe_identifier(args.endpoint_profile) != args.endpoint_profile
    ):
        raise CaptureError("Use a short, non-sensitive label for the endpoint profile.")
    if safe_identifier(model) != model or (key and (key in model or key in args.endpoint_profile)):
        raise CaptureError("Invalid capture model identifier.")
    try:
        url = endpoint_url(endpoint, args.provider, args.api_version)
    except ValueError:
        raise CaptureError("Invalid capture endpoint or API version.") from None
    if any(
        k != "api-version" or safe_identifier(v) != v for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True)
    ):
        raise CaptureError("Capture endpoints accept only a public api-version query parameter.")
    if args.keyless:
        if urlsplit(url).hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise CaptureError("Keyless captures are limited to loopback endpoints.")
        key = ""
    return Config(args.provider, url), model, key


def _tool_result(messages: list[dict], text: str, calls: list[dict]) -> None:
    if len(calls) != 1 or calls[0]["function"]["name"] != TOOL["function"]["name"]:
        raise CaptureError("Expected one lookup_sample call.")
    try:
        arguments = json.loads(calls[0]["function"]["arguments"])
    except ValueError:
        arguments = None
    if arguments != {"code": "AIM-001"}:
        raise CaptureError("Unexpected lookup_sample arguments.")
    messages.extend(
        [
            {"role": "assistant", "content": text, "tool_calls": calls},
            {"role": "tool", "tool_call_id": calls[0]["id"], "content": SAMPLE_RESULT},
        ]
    )


async def capture(args: argparse.Namespace, *, transport: httpx.AsyncBaseTransport | None = None) -> Path:
    config, model, key = _connection(args)
    try:
        probe = CaptureRequest(
            tool_choice=args.tool_choice if args.scenario == "tool" else None,
            max_output_tokens=args.max_output_tokens,
            reasoning_effort=args.reasoning_effort,
            reasoning_summary=args.reasoning_summary,
        )
    except ValueError:
        raise CaptureError("Use public reasoning options and a positive token limit.") from None

    # Import only after the developer explicitly requests a run. No SDK discovery requests.
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    from sag_api.generation.responses.codec import replay
    from sag_api.generation.responses.provider import ResponsesProvider

    started = datetime.now(UTC)
    rounds = []
    files = {}
    messages = [{"role": "user", "content": PROMPTS[args.scenario]}]
    turn_count = 2 if args.scenario == "tool" else 1

    sensitive = tuple(value.encode() for value in (key, config.endpoint.partition("?")[0]) if value)
    token = replay.set({})
    try:
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            for number in range(1, turn_count + 1):
                wire = CaptureTransport(client, sensitive)
                provider = ResponsesProvider(config, async_transport=wire, omit_auth=args.keyless)
                async with asyncio.timeout(ROUND_TIMEOUT):
                    stream = provider.astreaming(
                        model=model,
                        api_key=key or "keyless",
                        messages=messages,
                        optional_params=probe.params(first=number == 1),
                        timeout=ROUND_TIMEOUT,
                    )
                    chunks = [chunk async for chunk in stream]
                text = "".join(chunk["text"] for chunk in chunks)
                calls = [dict(chunk["tool_use"]) for chunk in chunks if chunk["tool_use"]]
                if number < turn_count:
                    # The LiteLLM chunk index is not part of a retained assistant message.
                    for call in calls:
                        call.pop("index", None)
                    _tool_result(messages, text, calls)
                elif calls or not text.strip():
                    raise CaptureError("Expected a final text answer.")
                request_name = f"round{number}.request.json"
                stream_name = f"round{number}.stream.sse"
                files[request_name] = wire.request_body
                files[stream_name] = wire.stream
                rounds.append(
                    {
                        "request": request_name,
                        "stream": stream_name,
                        "finish_reason": chunks[-1]["finish_reason"],
                        "usage": chunks[-1]["usage"],
                    }
                )
    finally:
        replay.reset(token)

    manifest = {
        "version": 1,
        "protocol": "responses",
        "source": "captured",
        "captured_at": started.isoformat(timespec="seconds"),
        "endpoint_profile": args.endpoint_profile,
        "provider": config.provider,
        "model": model,
        "scenario": args.scenario,
        "sdk_versions": {package: version(package) for package in ("httpx", "litellm", "openai")},
        "rounds": rounds,
    }
    files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
    if any(value in files["manifest.json"] for value in sensitive):
        raise CaptureError("Capture metadata contains sensitive connection data.")
    CAPTURES.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=started.strftime("%Y%m%dT%H%M%SZ-"), dir=CAPTURES))
    for name, data in files.items():
        with open(directory / name, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as target:
            target.write(data)
    return directory


def main(argv: list[str] | None = None, *, transport: httpx.AsyncBaseTransport | None = None) -> int:
    parser = _Arguments(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenario", choices=PROMPTS, required=True)
    parser.add_argument("--endpoint-profile", required=True, help="Public label only, e.g. official or gateway-a")
    parser.add_argument("--provider", choices=get_args(ResponsesProviderId), default="openai")
    parser.add_argument("--api-version", default="")
    parser.add_argument("--keyless", action="store_true", help="Omit authentication on loopback only")
    parser.add_argument("--tool-choice", choices=("auto", "forced"), default="forced")
    parser.add_argument("--reasoning-effort")
    parser.add_argument("--reasoning-summary")
    parser.add_argument("--max-output-tokens", type=int, default=2048)
    args = parser.parse_args(argv)
    try:
        destination = asyncio.run(capture(args, transport=transport))
    except CaptureError as error:
        print(error, file=sys.stderr)
        return 1
    except TimeoutError:
        print("Responses capture exceeded the per-turn timeout.", file=sys.stderr)
        return 1
    except Exception:  # Never echo an upstream exception, request URL, body or local settings.
        print("Responses capture failed. Check connection, timeout, permissions and stream format.", file=sys.stderr)
        return 1
    print(f"Private Responses capture saved in {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
