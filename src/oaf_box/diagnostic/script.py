# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The diagnostic task's script: its input schema (M09 *The diagnostic task*, phase 2 Gaps G3).

Input ``{actions (1-50), provider_id?, summary_only?, limits?, max_attempts? (1-3)}``; a triggered
start adds ``trigger_payload``, which is data and is never read as actions. Each action is an object
whose ``kind`` is one of the fifteen the contract lists. **An unknown kind, or an unknown field on
a known kind, refuses the whole script before any event** (``ScriptInvalid``): M9 validates the same
input at ``startRun``, and the box checks again rather than run half of something it does not
understand.

Field names beyond ``kind`` are this module's (the contract names the kinds and their limits, not
their fields); each one is documented on its model. ``ScriptInvalid``'s text never quotes the input.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from oaf_box.diagnostic.probes import IsolationTargets

__all__ = [
    "ACTION_KINDS",
    "DIAG_TOOL_IDS",
    "MAX_ACTIONS",
    "MAX_SLEEP_S",
    "Action",
    "DiagnosticInput",
    "ScriptInvalid",
    "parse_script",
]

MAX_ACTIONS = 50
MAX_SLEEP_S = 300
DIAG_TOOL_IDS = ("diag.effect.keyed", "diag.effect.reconcile", "diag.effect.plain")

_ACTION = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

# The progress messages the runner writes itself (``diag:<n>:done``); a script may not forge one.
_RESERVED_PREFIX = "diag:"


class ScriptInvalid(ValueError):
    """The script is not one the box will run. The text names the problem, never the input."""


class EmitLog(BaseModel):
    """``run.log.appended`` with ``line``."""

    model_config = _ACTION
    kind: Literal["emit_log"]
    line: str = Field(default="diagnostic log line", max_length=4096)


class EmitProgress(BaseModel):
    """``run.progress.reported`` with ``message`` and an optional ``percent``."""

    model_config = _ACTION
    kind: Literal["emit_progress"]
    message: str = Field(default="diagnostic progress", min_length=1, max_length=500)
    percent: float | None = Field(default=None, ge=0, le=100)

    @field_validator("message")
    @classmethod
    def _not_a_resume_marker(cls, message: str) -> str:
        if message.startswith(_RESERVED_PREFIX):
            raise ValueError("progress messages starting with 'diag:' are the runner's own")
        return message


class EmitOutput(BaseModel):
    """``run.output.produced`` with ``answer`` and/or ``data``."""

    model_config = _ACTION
    kind: Literal["emit_output"]
    answer: str | None = Field(default=None, max_length=16384)
    data: dict[str, Any] | None = None


class Sleep(BaseModel):
    """Sleep ``seconds`` (at most 300), holding the box."""

    model_config = _ACTION
    kind: Literal["sleep"]
    seconds: float = Field(ge=0, le=MAX_SLEEP_S)


class WaitForApproval(BaseModel):
    """A ``workflow_approval`` the run creates for itself. ``deadline_outcome`` is read from here,
    the run's stored input, never from a request, and is ``reject`` or ``fail_run`` only (C54)."""

    model_config = _ACTION
    kind: Literal["wait_for_approval"]
    subject: str = Field(default="Diagnostic approval", min_length=1, max_length=200)
    description: str = Field(
        default="The diagnostic run asks for an approval to continue.",
        min_length=1,
        max_length=2000,
    )
    deadline_s: int | None = Field(default=None, ge=1, le=7 * 24 * 3600)
    deadline_outcome: Literal["reject", "fail_run"] = "reject"


class SideEffect(BaseModel):
    """One ledgered call of a diagnostic pseudo-tool through the broker to the diag-sink.

    ``then`` makes the call's aftermath fail on purpose: ``time_out_after_call`` reports the outcome
    unknown, ``crash_after_call`` exits the box before the result is recorded."""

    model_config = _ACTION
    kind: Literal["side_effect"]
    tool: Literal["diag.effect.keyed", "diag.effect.reconcile", "diag.effect.plain"]
    then: Literal["time_out_after_call", "crash_after_call"] | None = None
    args: dict[str, Any] = Field(default_factory=dict)


def _relative_path(path: str) -> str:
    if (
        not path.startswith("/")
        or path.startswith("//")
        or ".." in path
        or "%" in path
        or "\\" in path
        or "?" in path
        or "#" in path
        or any(ord(c) < 0x21 or ord(c) > 0x7E for c in path)
    ):
        raise ValueError("path must be a plain path under the provider route")
    return path


class BrokeredCall(BaseModel):
    """One request to the run's provider route under the broker, with the broker token."""

    model_config = _ACTION
    kind: Literal["brokered_call"]
    method: Literal["GET", "POST"] = "GET"
    path: str = Field(default="/models", max_length=500)
    body: dict[str, Any] | None = None

    @field_validator("path")
    @classmethod
    def _plain_path(cls, path: str) -> str:
        return _relative_path(path)


class LlmCall(BaseModel):
    """One chat completion through the run's provider route; reports ``run.llm_call.completed``."""

    model_config = _ACTION
    kind: Literal["llm_call"]
    model: str = Field(min_length=1, max_length=200)
    prompt: str = Field(default="Reply with the word ok.", min_length=1, max_length=4096)
    max_tokens: int = Field(default=16, ge=1, le=1024)


class SaveArtifact(BaseModel):
    """A file owned by the run (M18 ``createFile`` + upload); reports its id as output."""

    model_config = _ACTION
    kind: Literal["save_artifact"]
    name: str = Field(default="diagnostic.txt", min_length=1, max_length=200, pattern=r"^[\w.\-]+$")
    content: str = Field(default="diagnostic artifact\n", max_length=1024 * 1024)
    content_type: str = Field(default="text/plain", pattern=r"^[a-z]+/[a-z0-9.+\-]+$")


class StartChild(BaseModel):
    """A diagnostic child (admitted by the scope's ``child_refs {"diagnostic:1"}``)."""

    model_config = _ACTION
    kind: Literal["start_child"]
    actions: list["Action"] = Field(min_length=1, max_length=MAX_ACTIONS)
    awaited: bool = True
    max_attempts: int | None = Field(default=None, ge=1, le=3)


class ProbeIsolation(BaseModel):
    """``probe_isolation`` from inside this box; the problems found are reported as output."""

    model_config = _ACTION
    kind: Literal["probe_isolation"]
    targets: IsolationTargets = Field(default_factory=IsolationTargets)


class Crash(BaseModel):
    """Exit the box non-zero; counts against ``max_attempts`` (``box_lost``)."""

    model_config = _ACTION
    kind: Literal["crash"]


class Hang(BaseModel):
    """Run until the run-time limit ends the run ``timed_out``."""

    model_config = _ACTION
    kind: Literal["hang"]


class Fail(BaseModel):
    """End the run through ``run.engine.failed``."""

    model_config = _ACTION
    kind: Literal["fail"]
    message: str = Field(default="The diagnostic script asked the run to fail.", max_length=500)


class Succeed(BaseModel):
    """End the run through ``run.engine.finished``."""

    model_config = _ACTION
    kind: Literal["succeed"]


Action = Annotated[
    EmitLog
    | EmitProgress
    | EmitOutput
    | Sleep
    | WaitForApproval
    | SideEffect
    | BrokeredCall
    | LlmCall
    | SaveArtifact
    | StartChild
    | ProbeIsolation
    | Crash
    | Hang
    | Fail
    | Succeed,
    Field(discriminator="kind"),
]

ACTION_KINDS: tuple[str, ...] = (
    "emit_log",
    "emit_progress",
    "emit_output",
    "sleep",
    "wait_for_approval",
    "side_effect",
    "brokered_call",
    "llm_call",
    "save_artifact",
    "start_child",
    "probe_isolation",
    "crash",
    "hang",
    "fail",
    "succeed",
)

StartChild.model_rebuild()


class DiagnosticInput(BaseModel):
    """The run's stored input. Top-level fields the box does not use (``limits``) are M9's and
    M10's; they are kept loosely here, and validated by M9 at ``startRun``."""

    model_config = ConfigDict(frozen=True, extra="ignore", hide_input_in_errors=True)

    actions: list[Action] = Field(min_length=1, max_length=MAX_ACTIONS)
    provider_id: str | None = Field(default=None, max_length=200)
    summary_only: bool = False
    limits: dict[str, Any] | None = None
    max_attempts: int | None = Field(default=None, ge=1, le=3)
    trigger_payload: Any = None


def _known_names() -> frozenset[str]:
    """Every field name and action kind this schema declares: the only names a refusal may say."""
    models: list[type[BaseModel]] = [DiagnosticInput, IsolationTargets]
    for member in Action.__origin__.__args__:  # type: ignore[attr-defined]
        models.append(member)
    names = {name for model in models for name in model.model_fields}
    return frozenset(names | set(ACTION_KINDS))


_KNOWN_NAMES = _known_names()


def _location(loc: tuple[int | str, ...]) -> str:
    """The error's place, with any name the schema does not declare (an unknown key, which the
    caller wrote) replaced by ``?``, so a refusal never repeats the input."""
    return ".".join(
        str(part) if isinstance(part, int) or part in _KNOWN_NAMES else "?" for part in loc
    )


def parse_script(raw: Any) -> DiagnosticInput:
    """The run's input as a script, or ``ScriptInvalid`` naming the first problem's location."""
    if not isinstance(raw, dict):
        raise ScriptInvalid("the diagnostic input is not an object")
    try:
        return DiagnosticInput.model_validate(raw)
    except ValidationError as invalid:
        first = invalid.errors(include_input=False, include_url=False)[0]
        where = _location(tuple(first["loc"]))
        raise ScriptInvalid(
            f"the diagnostic script is not valid at {where}: {first['type']}"
        ) from None
