# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Route names: the environment encoding collides, so a route is decided by its full name."""

from oaf_box.library import route_env_name
from oaf_box.library.routes import tool_route_env
from tests.builtin.broker import Answer
from tests.builtin.conftest import MakeBox

ONE = "free.a-b.example.com"
TWO = "free.a.b-example.com"


def test_the_encoding_collides_so_the_library_hands_out_neither() -> None:
    assert route_env_name(ONE) == route_env_name(TWO)
    routes = {ONE: "http://broker/c/" + ONE, TWO: "http://broker/c/" + TWO, "x.y": "http://b/c/x.y"}
    env = tool_route_env([ONE, TWO, "x.y"], routes)
    # Neither colliding route, rather than whichever happened to be written last.
    assert env == {route_env_name("x.y"): "http://b/c/x.y"}


async def test_a_host_whose_name_only_collides_with_an_allowed_one_has_no_route(
    make_box: MakeBox,
) -> None:
    """Only ``a-b.example.com`` is allowed. Its route's variable is also the name
    ``a.b-example.com`` encodes to; the tool reads the route's full name and refuses."""
    box = await make_box({"web.fetch": [ONE]}, [ONE])
    box.broker.route(ONE, [Answer("GET", "/", body="allowed host", headers={})])
    allowed = await box.call("web.fetch", {"url": "https://a-b.example.com/"})
    assert allowed.output is not None and allowed.output["text"] == "allowed host"
    other = await box.call("web.fetch", {"url": "https://a.b-example.com/"})
    assert other.error is not None and other.error.code == "tool.host_not_allowed"
    assert len(box.broker.seen) == 1
