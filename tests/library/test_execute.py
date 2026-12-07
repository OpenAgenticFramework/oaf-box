# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``execute``: validate, run the tool in its venv with only its routes, validate, never raise."""

import asyncio
import base64
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from oaf_kernel.contracts.m05_tools import ToolCall, ToolResult
from oaf_kernel.redaction import REDACTED
from pydantic import SecretStr

from oaf_box.library import BoxToolRunner, route_env_name, routes_from_spec
from oaf_box.library.routes import BROKER_TOKEN_ENV
from oaf_box.tools import BuiltinToolRunner
from tests.leases import proxy
from tests.library.conftest import BROKER_TOKEN, Lab


def _call(tool_id: str, given: dict[str, Any] | None = None, key: str | None = None) -> ToolCall:
    return ToolCall(tool_id=tool_id, schema_version=1, input=given or {}, idempotency_key=key)


def _error(result: ToolResult) -> str:
    assert result.error is not None and result.output is None, result
    return result.error.code


async def test_input_and_output_are_validated_against_the_pinned_schema(lab: Lab) -> None:
    runner = await lab.prepared()
    bad_input = await runner.execute(_call("acme.echo", {"text": 7}))
    assert _error(bad_input) == "tool.input_invalid"
    assert bad_input.error is not None
    # The rule and the schema's own name of the field; never a value.
    assert bad_input.error.message == (
        "the input fails the schema rule 'type': at text: must be string"
    )
    bad_output = await runner.execute(_call("acme.bad_output"))
    assert _error(bad_output) == "tool.output_invalid"
    assert bad_output.error is not None and "text" not in bad_output.error.message
    assert "5" not in bad_output.error.message


async def test_a_failure_the_tool_means_is_returned_with_its_code(lab: Lab) -> None:
    runner = await lab.prepared()
    result = await runner.execute(_call("acme.fail", {"code": "github.forbidden", "message": "no"}))
    assert result.error is not None and (result.error.code, result.error.message) == (
        "github.forbidden",
        "no",
    )


async def test_a_package_tools_own_unknown_outcome_carries_the_field_unless_it_is_a_read(
    lab: Lab,
) -> None:
    """The code and the field are one fact (OpenAgenticFramework#629), so a package naming the code
    is never a plain failure -- and a read tool, which has no effect to be unsure of, never says
    it."""
    runner = await lab.prepared()
    given = {"code": "tool.outcome_unknown", "message": "lost"}
    key = ("acme.fail", 1)
    tool = runner._tools[key]
    assert tool.descriptor.effect == "read"
    read = await runner.execute(_call("acme.fail", given))
    assert (_error(read), read.outcome_unknown) == ("platform.internal", False)
    writes = tool.descriptor.model_copy(update={"effect": "write_act"})
    runner._tools[key] = replace(tool, descriptor=writes)
    write = await runner.execute(_call("acme.fail", given))
    assert (_error(write), write.outcome_unknown) == ("tool.outcome_unknown", True)


async def test_an_uncatalogued_code_and_a_raise_are_platform_internal_without_their_text(
    lab: Lab,
) -> None:
    runner = await lab.prepared()
    invented = await runner.execute(_call("acme.fail", {"code": "acme.invented", "message": "m"}))
    assert _error(invented) == "platform.internal"
    raised = await runner.execute(_call("acme.boom", {"text": "planted-marker"}))
    assert _error(raised) == "platform.internal"
    assert "planted" not in raised.model_dump_json() and "/secret" not in raised.model_dump_json()


async def test_the_broker_token_is_scrubbed_from_a_tool_message(lab: Lab) -> None:
    runner = await lab.prepared()
    result = await runner.execute(
        _call("acme.fail", {"code": "github.forbidden", "message": f"echo {BROKER_TOKEN}"})
    )
    assert result.error is not None and BROKER_TOKEN not in result.model_dump_json()


async def test_every_secret_handed_to_a_tool_is_scrubbed_from_its_output(lab: Lab) -> None:
    """The broker token, a minted credential given at construction and one remembered later are
    scrubbed from outputs (plain, base64, in a key) and errors, not only from error messages."""
    minted, later = "minted-planted-0123456789", "minted-later-planted-9876543210"
    runner = await lab.prepared(secrets=[SecretStr(minted)])
    runner.remember_secret(SecretStr(later))
    for secret in (BROKER_TOKEN, minted, later):
        for text in (secret, f"x {base64.b64encode(secret.encode()).decode()} y"):
            echoed = await runner.execute(_call("acme.echo", {"text": text}))
            assert echoed.output is not None and REDACTED in echoed.output["text"]
            assert secret not in echoed.model_dump_json()
            assert base64.b64encode(secret.encode()).decode() not in echoed.model_dump_json()
        failed = await runner.execute(
            _call("acme.fail", {"code": "github.forbidden", "message": f"echo {secret}"})
        )
        assert failed.error is not None and secret not in failed.model_dump_json()
    assert runner._scrub({BROKER_TOKEN: [minted]}) == {REDACTED: [REDACTED]}


async def test_a_tool_gets_only_routes_its_descriptor_declares(lab: Lab) -> None:
    """A binding in ``tool_routes`` reaches a tool only when its descriptor declares a way out: a
    tool with no connection kind or hosts gets nothing, and a ``github_token`` tool gets only that
    kind's templates. A tool handed a route is untrusted."""
    routes = {
        "conn_mine.github_api": "http://broker:8080/c/conn_mine.github_api",
        "conn_mine.other": "http://broker:8080/c/conn_mine.other",
    }
    bound = ["conn_mine.github_api", "conn_mine.other"]
    runner = await lab.prepared(
        routes=routes,
        tool_routes={"acme.echo": bound, "acme.env_conn": bound, "acme.env": bound},
    )
    echo = await runner.execute(_call("acme.echo", {"text": "a"}))
    assert echo.untrusted is False  # acme.echo declares nothing: the binding is ignored
    conn = await runner.execute(_call("acme.env_conn"))
    assert conn.output is not None and conn.untrusted is True
    assert set(conn.output["routes"]) == {"OAF_ROUTE_CONN_MINE_GITHUB_API", BROKER_TOKEN_ENV}
    hosts = await runner.execute(_call("acme.env"))  # hosts: credential-free routes, as bound
    assert hosts.output is not None
    assert set(hosts.output["routes"]) == {
        "OAF_ROUTE_CONN_MINE_GITHUB_API",
        "OAF_ROUTE_CONN_MINE_OTHER",
        BROKER_TOKEN_ENV,
    }


async def test_an_undeclared_tool_given_a_route_gets_nothing(lab: Lab) -> None:
    routes = {"conn_mine.github_api": "http://broker:8080/c/conn_mine.github_api"}
    runner = await lab.prepared(
        routes=routes, tool_routes={"acme.chatty": ["conn_mine.github_api"]}
    )
    from oaf_box.library.runner import _declared

    chatty = next(d for d in runner.descriptors if d.tool_id == "acme.chatty")
    assert _declared(chatty, {"acme.chatty": ("conn_mine.github_api",)}) == ()


async def test_results_are_untrusted_when_the_tool_has_a_connection_or_hosts(lab: Lab) -> None:
    runner = await lab.prepared()
    assert (await runner.execute(_call("acme.echo", {"text": "a"}))).untrusted is False
    assert (await runner.execute(_call("acme.env"))).untrusted is True  # hosts
    assert (await runner.execute(_call("acme.boom"))).untrusted is True  # connection kind, error


async def test_the_idempotency_key_reaches_only_a_tool_that_accepts_one(
    lab: Lab, tmp_path: Path
) -> None:
    runner = await lab.prepared()
    keyed, plain = tmp_path / "keyed", tmp_path / "plain"
    ok = await runner.execute(_call("acme.keyed", {"record": str(keyed)}, "idem-0001"))
    assert ok.error is None and keyed.read_text() == "idem-0001"
    assert (
        await runner.execute(_call("acme.echo", {"record": str(plain)}, "idem-0002"))
    ).error is None
    assert plain.read_text() == ""
    await runner.execute(_call("acme.keyed", {"record": str(keyed)}))  # no key on the call
    assert keyed.read_text() == ""


async def test_tool_reaches_only_its_route_base_urls(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool's environment holds its own ``OAF_ROUTE_*`` settings and the broker token, and
    nothing of the box's: not another tool's route, not a setting of the parent process."""
    monkeypatch.setenv("OAF_RUN_TOKEN_PLANTED", "run-token-planted-value")
    monkeypatch.setenv(
        "OAF_ROUTE_CONN_OTHER_GITHUB_API", "http://broker:8080/c/conn_other.github_api"
    )
    routes = {
        "conn_mine.github_api": "http://broker:8080/c/conn_mine.github_api",
        "conn_other.github_api": "http://broker:8080/c/conn_other.github_api",
    }
    runner = await lab.prepared(
        routes=routes, tool_routes={"acme.env": ["conn_mine.github_api", "conn_absent.x"]}
    )
    seen = await runner.execute(_call("acme.env"))
    assert seen.output is not None
    given = dict(seen.output["routes"])
    # A lease of the box's proxy, not the broker token (oaf-engines#133): the route's URL on the
    # proxy, in the broker's /c/<route> shape, and a token of the call's own.
    lease_token = given.pop(BROKER_TOKEN_ENV)
    on_proxy = proxy().for_url(routes["conn_mine.github_api"]).base_url
    assert given == {"OAF_ROUTE_CONN_MINE_GITHUB_API": f"{on_proxy}/c/conn_mine.github_api"}
    assert lease_token not in (BROKER_TOKEN, REDACTED) and len(lease_token) >= 40
    assert proxy().live_leases() == 0  # and it ended with the call
    assert not any(n.startswith("OAF_RUN") for n in seen.output["names"])
    assert set(seen.output["names"]) - {"LC_CTYPE"} <= {
        "HOME",
        "LANG",
        "PATH",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONUTF8",
        "TMPDIR",
        "OAF_ROUTE_CONN_MINE_GITHUB_API",
        BROKER_TOKEN_ENV,
    }
    # A tool with no route gets no broker token either.
    unbound = await lab.prepared(routes=routes)
    none = await unbound.execute(_call("acme.env"))
    assert none.output is not None and none.output["routes"] == {}


def test_route_names_become_one_setting_each() -> None:
    assert route_env_name("conn_1a2b.github_api") == "OAF_ROUTE_CONN_1A2B_GITHUB_API"
    assert route_env_name("prov-x.y") == "OAF_ROUTE_PROV_X_Y"
    with pytest.raises(ValueError):
        route_env_name("")


def test_routes_from_spec() -> None:
    from oaf_kernel.contracts.m07_engines import BoxRoute

    spec = [
        BoxRoute(
            route="c.github_api", base_url="http://broker:1/c/c.github_api/", connection_id="c"
        )
    ]
    assert routes_from_spec(spec) == {"c.github_api": "http://broker:1/c/c.github_api"}


async def test_a_tool_cannot_corrupt_its_answer_by_printing(lab: Lab) -> None:
    runner = await lab.prepared()
    assert (await runner.execute(_call("acme.chatty"))).output == {"text": "clean"}


async def test_an_oversized_answer_is_refused(lab: Lab) -> None:
    runner = await lab.prepared()
    assert _error(await runner.execute(_call("acme.huge"))) == "platform.internal"


async def test_a_call_past_its_deadline_raises_timeout_and_kills_the_tool(lab: Lab) -> None:
    """The one thing ``execute`` raises: the outcome is unknown, which only the caller (through
    M9's ledger) may resolve. The child is gone when it returns."""
    runner = await lab.prepared(timeout_s=0.5)
    before = _children()
    with pytest.raises(TimeoutError):
        await runner.execute(_call("acme.sleepy", {"seconds": 30}))
    assert _children() <= before


def _alive(pid: int) -> bool:
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return False
    return "\nState:\tZ" not in status


async def _gone(pid: int) -> bool:
    for _ in range(50):
        if not _alive(pid):
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_timeout_kills_the_tools_whole_process_group(lab: Lab, tmp_path: Path) -> None:
    runner = await lab.prepared(timeout_s=1.5)
    record = tmp_path / "grandchild"
    with pytest.raises(TimeoutError):
        await runner.execute(_call("acme.spawner", {"record": str(record)}))
    grandchild = int(record.read_text())
    assert await _gone(grandchild)


async def test_nothing_a_tool_started_outlives_its_call(lab: Lab, tmp_path: Path) -> None:
    runner = await lab.prepared()
    record = tmp_path / "grandchild"
    left = await runner.execute(_call("acme.leaver", {"record": str(record)}))
    assert left.output == {"text": "left one behind"}
    assert await _gone(int(record.read_text()))


def _children() -> set[int]:
    me = os.getpid()
    found: set[int] = set()
    for status in Path("/proc").glob("[0-9]*/status"):
        try:
            text = status.read_text()
        except OSError:
            continue
        if f"\nPPid:\t{me}\n" in text:
            found.add(int(status.parent.name))
    return found


async def test_unknown_tools_and_versions(lab: Lab) -> None:
    runner = await lab.prepared()
    assert _error(await runner.execute(_call("acme.nothing"))) == "tool.not_found"
    other = ToolCall(tool_id="acme.echo", schema_version=2, input={})
    assert _error(await runner.execute(other)) == "tool.version_not_found"
    # Without a built-in runner, a built-in tool is not offered.
    assert _error(await runner.execute(_call("files.read", {"path": "x"}))) == "tool.not_found"


async def test_builtins_run_through_the_builtin_runner(lab: Lab, tmp_path: Path) -> None:
    checkout = tmp_path / "repo"
    checkout.mkdir()
    (checkout / "README.md").write_text("# hi\n")
    runner = await lab.prepared(builtins=BuiltinToolRunner(checkout=checkout))
    read = await runner.execute(_call("files.read", {"path": "README.md"}))
    assert read.output is not None and read.untrusted is True
    ids = {d.tool_id for d in runner.descriptors}
    assert {"files.read", "acme.echo"} <= ids


def test_a_runner_with_the_broker_token_and_no_access_refuses_to_start(lab: Lab) -> None:
    """No caller gets the broker token into a child by leaving ``broker_access`` out
    (oaf-engines#133): both runners refuse at construction; a runner with no token needs none."""
    token = SecretStr(BROKER_TOKEN)
    with pytest.raises(ValueError, match="broker_access"):
        BoxToolRunner(broker_token=token, packages_dir=lab.packages_dir)
    with pytest.raises(ValueError, match="broker_access"):
        BuiltinToolRunner(broker_token=token)
    assert BoxToolRunner(packages_dir=lab.packages_dir).descriptors == ()
    assert BuiltinToolRunner().opener is None
