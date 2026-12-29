# Responses stream fixtures

Run the corpus offline from `apps/api` after installing the dev dependencies.

```sh
uv run --no-sync python -m pytest tests/responses/test_stream_fixtures.py
```

Both HTTP transports use the production decoder in strict mode. Replay checks the
request options, streamed text fragments, usage, finish reason, calls and the next
turn's ordered input. A new event type fails the test. Check the provider's
contract and a real sample before adding a handler or a narrowly scoped entry
with a reason in `sag_api/generation/responses/events.py`.

## Capture a controlled exchange

Only run this manually with an endpoint and billing account you intend to use.
Supply `AIM_CAPTURE_ENDPOINT` (the full URL ending in `/responses`),
`AIM_CAPTURE_MODEL` and `AIM_CAPTURE_API_KEY` to the process through your local
environment. Keep keys out of arguments, fixture files and shell history.
Choose a short public label for `--endpoint-profile`. The script never reads
a connection from the app's database. It uses fixed prompts with no project
documents or conversation history.

```sh
uv run --no-sync python -m scripts.capture_responses --scenario text --endpoint-profile gateway-a
uv run --no-sync python -m scripts.capture_responses --scenario tool --endpoint-profile gateway-a --tool-choice auto --reasoning-effort low
uv run --no-sync python -m scripts.prepare_responses_fixture CAPTURE_ID
```

- `text` makes one request for `AIM_OK`. `tool` makes up to two requests, with
  a local `lookup_sample` result and the expected final answer `blue`. The
  first request forces the tool by default. Use `auto` for endpoints that
  choose their own tools. Only set effort and summary options the model supports.
- The default is Bearer authentication. The Azure header override accepts
  `--provider azure --api-version VERSION`. Only a public `api-version` query
  parameter is allowed. Plain HTTP and `--keyless` require a loopback endpoint.
  Each turn has a 120-second budget, a 16 MiB stream limit and no retries.
- A successful exchange gets its own Git-ignored directory under
  `output/api-captures/` at the repository root. Its name is `CAPTURE_ID`.
  The manifest, HTTP request bodies and decoded SSE bytes are **private**.
  They can contain model reasoning, opaque data and service identifiers.
  Headers are excluded. Keep raw files local and remove them when no longer needed.

## Review the candidate

The exporter verifies both requests, including the original response items
and matching function result. It keeps ordered JSON events, anonymizes linked
IDs, redacts reasoning and projects fields onto a reviewed set. It leaves
`fixture.json` in the private capture directory and refuses to overwrite it.
An unexpected answer, tool argument, request shape or unsupported billing field
needs review. Do not copy raw SSE into this directory to work around a failure.

Inspect every string, especially the profile, model, event labels and metadata.
Copy only the reviewed candidate here as `captured-<profile>-<scenario>.json`.
Then run the offline tests. These fixtures preserve protocol semantics. Tests
in `test_protocol.py` separately exercise byte fragmentation and SSE framing.

| Provenance | Evidence required |
| --- | --- |
| `captured` | Private capture ID, UTC timestamp, SDK versions, request settings and a record of trimming or redactions. Preserve the order and terminal output. |
| `documented` | A direct HTTPS link to the provider's documented example. |
| `synthetic` | A description of the constructed edge case. |
| `mixed` | Capture metadata plus the paths of replaced or synthesized content, including any constructed terminal event. |

The checked-in samples cover DashScope text and tool calls, DeepSeek tool calls,
a [documented refusal](https://developers.openai.com/api/reference/resources/responses/streaming-events)
and a synthetic parallel tool exchange. A successful replay validates the saved
example. Verify new deployments and options against their own endpoints.
