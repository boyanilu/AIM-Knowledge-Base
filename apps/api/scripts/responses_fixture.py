"""Versioned, offline Responses examples shared by the capture exporter and pytest."""

import re
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

from sag_api.core.responses import ResponsesProviderId
from sag_api.core.responses_stream import TERMINAL_EVENTS, safe_identifier

SAMPLE_RESULT = '{"value":"blue"}'
TOOL = {
    "type": "function",
    "function": {
        "name": "lookup_sample",
        "description": "Look up a sample by code.",
        "parameters": {
            "type": "object",
            "properties": {"code": {"type": "string", "enum": ["AIM-001"]}},
            "required": ["code"],
            "additionalProperties": False,
        },
    },
}
PROMPTS = {
    "text": "Reply with just AIM_OK.",
    "tool": "Call lookup_sample once for code AIM-001. Then reply with just the value from the tool result.",
}


def _public(value: str) -> str:
    if safe_identifier(value) != value:
        raise ValueError("Expected a short public identifier")
    return value


_LABEL = r"^[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,63}$"
Label = Annotated[str, Field(pattern=_LABEL), AfterValidator(_public)]
Version = Annotated[str, Field(pattern=r"^[0-9][0-9a-z.+-]{0,30}$"), AfterValidator(_public)]
NonBlank = Annotated[str, Field(pattern=r"\S")]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Transformation(_Record):
    operation: Literal["redact", "trim", "replace", "synthesize"]
    path: NonBlank


class CaptureRequest(_Record):
    """The two fixed probes. Express the expected wire contract independently of AIM's codec."""

    tool_choice: Literal["auto", "forced"] | None = None
    reasoning_effort: Label | None = None
    reasoning_summary: Label | None = None
    max_output_tokens: int = Field(gt=0, strict=True)

    @property
    def scenario(self) -> str:
        return "tool" if self.tool_choice else "text"

    @property
    def reasoning(self) -> dict:
        options = {"effort": self.reasoning_effort, "summary": self.reasoning_summary}
        return {k: v for k, v in options.items() if v}

    def params(self, *, first: bool) -> dict:
        params = {"max_tokens": self.max_output_tokens}
        if self.reasoning:
            params["extra_body"] = {"reasoning": self.reasoning}
        if self.tool_choice:
            params["tools"] = [TOOL]
            if first and self.tool_choice == "forced":
                params["tool_choice"] = {"type": "function", "function": {"name": TOOL["function"]["name"]}}
        return params

    def expected_body(self, model: str, inputs: list[dict], *, first: bool) -> dict:
        body = {
            "model": model,
            "input": inputs,
            "stream": True,
            "store": False,
            "max_output_tokens": self.max_output_tokens,
            "include": ["reasoning.encrypted_content"],
        }
        if self.reasoning:
            body["reasoning"] = self.reasoning
        if self.tool_choice:
            body["tools"] = [{"type": "function", **TOOL["function"], "strict": False}]
            if first and self.tool_choice == "forced":
                body["tool_choice"] = {"type": "function", "name": TOOL["function"]["name"]}
        return body

    @classmethod
    def from_first_request(cls, scenario: str, body: dict) -> Self:
        choice = None
        if scenario == "tool":
            choice = "forced" if "tool_choice" in body else "auto"
        reasoning = body.get("reasoning", {})
        return cls(
            tool_choice=choice,
            max_output_tokens=body["max_output_tokens"],
            reasoning_effort=reasoning.get("effort"),
            reasoning_summary=reasoning.get("summary"),
        )


class Provenance(_Record):
    source: Literal["captured", "documented", "synthetic", "mixed"]
    reference: NonBlank
    transformations: list[Transformation]
    captured_at: AwareDatetime | None = None
    sdk_versions: dict[Label, Version] = Field(default_factory=dict)
    request: CaptureRequest | None = None

    @model_validator(mode="after")
    def check_origin(self) -> Self:
        if self.source in {"captured", "mixed"}:
            if not re.fullmatch(_LABEL, self.reference) or safe_identifier(self.reference) != self.reference:
                raise ValueError("Use the capture directory name without a path or URL")
            if not self.captured_at or not {"httpx", "litellm"} <= self.sdk_versions.keys():
                raise ValueError("A capture needs its timestamp and httpx and litellm versions")
            mixed = any(change.operation in {"synthesize", "replace"} for change in self.transformations)
            if mixed != (self.source == "mixed"):
                raise ValueError("Captures with replaced or synthesized content must be marked mixed")
        elif self.captured_at or self.sdk_versions or self.request:
            raise ValueError("Only captured or mixed fixtures have capture metadata")
        if self.source == "documented":
            url = urlsplit(self.reference)
            if url.scheme != "https" or not url.hostname or url.username is not None or url.query:
                raise ValueError("Documented fixtures require the original HTTPS documentation URL")
        return self


class ExpectedCall(_Record):
    call_id: NonBlank
    name: NonBlank
    arguments: str
    output: str


class ExpectedResult(_Record):
    text: str
    calls: list[ExpectedCall] = Field(default_factory=list)
    finish_reason: Literal["stop", "tool_calls"]
    usage: dict[str, JsonValue]


class ExpectedError(_Record):
    error_status: Literal[422, 502]


class Turn(_Record):
    # Event internals stay open so the production decoder sees new wire shapes unchanged.
    events: list[dict[str, JsonValue]] = Field(min_length=1)
    expected: ExpectedResult | ExpectedError


class StreamFixture(_Record):
    version: Literal[1]
    scenario: Label
    endpoint_profile: Label
    provider: ResponsesProviderId = "openai"
    model: Annotated[str, AfterValidator(_public)]
    provenance: Provenance
    turns: list[Turn] = Field(min_length=1)

    @model_validator(mode="after")
    def check_turns(self) -> Self:
        request = self.provenance.request
        if self.provenance.source == "captured" and not request:
            raise ValueError("Captures need reproducible request options")
        if request and request.scenario != self.scenario:
            raise ValueError("The capture options do not match the scenario")
        for index, turn in enumerate(self.turns):
            if any(event.get("type") in TERMINAL_EVENTS for event in turn.events[:-1]):
                raise ValueError("Events after a terminal event would never be replayed")
            needs_reply = isinstance(turn.expected, ExpectedResult) and bool(turn.expected.calls)
            if needs_reply != (index < len(self.turns) - 1):
                raise ValueError("Each tool turn needs a following turn to verify the returned inputs")
        return self
