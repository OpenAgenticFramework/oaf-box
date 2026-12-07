# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A refusal's ``details`` say **which field** the platform refused, and the box must keep them.

oaf-box#46: this client kept only ``code``. M09's ledger answers `request.validation` with
`details={"field": "step_id"}` or `{"field": "tool"}` — the field was named all along — and the box
discarded it, so a refused `beginOperation` reached `oaf_engines`' harness as a bare code. The run's
only record was *"the box could not go on: <a code this release does not name> (http=400)"*, and an
assistant run that could not publish an agent gave nobody a reason to act on. It cost a day of
elimination across four repositories.

What these do NOT cover: what the harness chooses to print from `details` — that is
`oaf_engines.harness.main._as_line`, which admits a key or value by provenance and is the only
sanitiser in the path. Nothing here sanitises `details`, and these tests do not claim it does.
"""

from __future__ import annotations

import httpx
import pytest
from oaf_kernel.errors import ApiError
from pydantic import SecretStr

from oaf_box.agent.client import BoxClient
from oaf_box.agent.tokens import BoxTokens

RUN = "run_01a1fead6d3c7c21a4628b1b520218c4"


def box(handler) -> BoxClient:
    tokens = BoxTokens(
        run_id=RUN,
        fencing=1,
        run_token=SecretStr("planted"),
        api_url="http://api.invalid",
        broker_url=None,
        broker_token=None,
        provider_base_url=None,
    )
    return BoxClient(tokens, httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def refusal(details: object, code: str = "request.validation", status: int = 400):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status, json={"error": {"code": code, "message": "no", "details": details}}
        )

    return handler


async def test_the_refused_field_reaches_the_caller() -> None:
    """The exact case that cost the day: M09 named `tool` and nobody saw it."""
    client = box(refusal({"field": "tool"}))
    with pytest.raises(ApiError) as caught:
        await client.get_run()
    assert caught.value.details == {"field": "tool"}, caught.value.details
    assert caught.value.code == "request.validation"
    assert caught.value.status == 400


async def test_the_status_is_the_answers_own() -> None:
    client = box(refusal({"field": "step_id"}, status=409))
    with pytest.raises(ApiError) as caught:
        await client.get_run()
    assert caught.value.status == 409, "the status was replaced by a default"
    assert caught.value.details == {"field": "step_id"}


@pytest.mark.parametrize(
    "sent,kept",
    [
        ({"field": "tool"}, {"field": "tool"}),
        ({}, {}),
        (None, {}),
        ([{"field": "tool"}], {}),
        ("field: tool", {}),
        (7, {}),
    ],
    ids=["mapping", "empty-mapping", "null", "list", "string", "number"],
)
async def test_only_a_mapping_is_kept_and_it_is_kept_as_it_arrived(
    sent: object, kept: object
) -> None:
    """Rejection and acceptance in one test, so reverting the change fails it.

    The first version parametrised only the rejected shapes, and **every case passed with the
    change reverted**, because the old code left `details` as `None` for every input — a test that
    cannot tell the fix from its absence. The `mapping` row is what bites.

    Everything rejected arrives as `{}` rather than `None`, because `ApiError` itself normalises
    absence to `{}` — measured, not assumed. So a caller **cannot** distinguish "no details" from
    "empty details", and the claim that an empty mapping is preserved as distinct from absence is
    not observable. What matters is only whether a named field got through.
    """
    client = box(refusal(sent))
    with pytest.raises(ApiError) as caught:
        await client.get_run()
    assert caught.value.details == kept, caught.value.details


async def test_an_envelope_with_no_details_member_is_a_no_op() -> None:
    """The actual no-op requirement, which the first version never tested.

    A refusal that carries no `details` at all must behave exactly as before the change.
    """

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": "request.validation"}})

    client = box(handler)
    with pytest.raises(ApiError) as caught:
        await client.get_run()
    assert caught.value.code == "request.validation"
    assert caught.value.details in (None, {}), caught.value.details


async def test_a_refusal_with_no_envelope_is_still_not_a_crash() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, content=b"<html>a proxy said no</html>")

    client = box(handler)
    with pytest.raises(Exception) as caught:
        await client.get_run()
    assert "a proxy said no" not in str(caught.value), "the body was repeated into the error"
