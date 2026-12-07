# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The model list: ``providers.list_models`` (M15 *Amendments (2026-11-28,
OpenAgenticFramework#653)*; M04 ``listModels``).

**Standard library only** (packed into the ``oaf/assistant`` wheel).

M04 does the filtering and the comparison; this passes the arguments through, always in the price
order, and renders each row. A rate M04 does not know is ``null`` here too, **never** ``0``: a ``0``
is a known free rate, and a model shown as free would be the cheapest of any list.

Model names come from the provider's own listing and provider names from the workspace, so the
executor marks the result untrusted.
"""

from decimal import Decimal, InvalidOperation
from typing import Any

from ._api import Ctx, Failure, as_dict, pick

__all__ = ["list_models"]

DEFAULT_LIMIT = 20
#: One page of ``listProviders``, the API's largest.
PROVIDERS_PAGE = 200
_MILLION = Decimal(1_000_000)


async def list_models(ctx: Ctx, args: dict[str, Any]) -> dict[str, Any]:
    """One page of the catalogue and, when no ``provider_id`` was sent, the providers a name is
    resolved against. A refusal of either call is the tool's error, never an empty answer."""
    query: dict[str, Any] = {
        "order": "price",
        "limit": DEFAULT_LIMIT,
        **pick(args, "provider_id", "model_name", "capability", "limit", "cursor"),
    }
    if "query" in args:
        query["q"] = args["query"]
    compared = "cheaper_than" in args
    if compared:
        query["cheaper_than_provider_id"] = args["cheaper_than"]["provider_id"]
        query["cheaper_than_model_name"] = args["cheaper_than"]["model_name"]
    page = _page((await ctx.call("providers.list_models", query=query)).body)
    found: dict[str, Any] = {
        "models": [_model(row) for row in page["items"]],
        "next_cursor": page.get("next_cursor"),
    }
    if compared:
        reference = page.get("reference")
        found["reference"] = None if reference is None else _model(reference)
        found["empty_because"] = page.get("empty_because")
    if "provider_id" not in args:
        listed = _page(
            (
                await ctx.call("providers.list_models.providers", query={"limit": PROVIDERS_PAGE})
            ).body
        )
        found["providers"] = [
            {"provider_id": as_dict(p).get("id"), "name": as_dict(p).get("name")}
            for p in listed["items"]
        ]
        found["providers_more"] = listed.get("next_cursor") is not None
    return found


def _page(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        raise Failure("tool.output_invalid", "the API answered no page")
    return body


def _model(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise Failure("tool.output_invalid", "the API answered no model")
    can = as_dict(row.get("capabilities"))
    rate_in = _per_million(row.get("price_per_input_token"))
    rate_out = _per_million(row.get("price_per_output_token"))
    return {
        "provider_id": row.get("provider_id"),
        "provider_name": row.get("provider_name"),
        "provider_status": row.get("provider_status"),
        "model_name": row.get("model_name"),
        "tools": can.get("tools"),
        "images": can.get("images"),
        "reasoning_modes": can.get("reasoning_modes"),
        "structured_output_native": can.get("structured_output_native"),
        "embeddings": can.get("embeddings"),
        "context_window": row.get("context_window"),
        "price_per_million_input": rate_in,
        "price_per_million_output": rate_out,
        "price_known": rate_in is not None and rate_out is not None,
    }


def _per_million(rate: Any) -> int | float | None:
    """The per-token rate M04 answers (a decimal string) per million tokens. ``None`` stays
    ``None`` and a known ``0`` stays ``0``; anything that is not a rate is the API's fault and is
    never guessed."""
    if rate is None:
        return None
    if isinstance(rate, bool) or not isinstance(rate, str | int | float):
        raise Failure("tool.output_invalid", "the API answered no rate")
    try:
        value = Decimal(str(rate))
    except InvalidOperation:
        raise Failure("tool.output_invalid", "the API answered no rate") from None
    if value.is_finite() and value == 0:
        return 0
    # Checked before the arithmetic: outside these a product or a float loses the value, and a rate
    # too small to write would be shown as free.
    if not value.is_finite() or value < 0 or not -100 <= value.adjusted() <= 9:
        raise Failure("tool.output_invalid", "the API answered no rate")
    value *= _MILLION
    return int(value) if value == value.to_integral_value() else float(value)
