# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``masking.install()``: the kernel ``MaskingFilter`` on every log handler (ADR 0016 point 9).

Call ``install(broker_token, run_token)`` before anything else runs in the box (repo rule 2). It
puts **one** filter on every handler that exists (the root logger's and every named logger's),
adds a stderr handler to the root logger when it has none, and remembers both tokens. A value read
later, such as a minted token from ``mintRunCredential``, goes through ``remember``; a handler
added later goes through ``attach``. Calling ``install`` again remembers more values and attaches
to new handlers; it never makes a second filter.

The filter keeps only keyed hashes of what it remembers, never the value (``oaf_kernel.logmask``).
"""

import logging
import sys
import threading

from oaf_kernel.logmask import MaskingFilter
from pydantic import SecretStr

__all__ = ["BOX_TTL_S", "MINTED_TTL_S", "attach", "install", "masking_filter", "remember"]

#: The box's own tokens are masked for longer than any run can last (24 h long-lived, Gaps 4).
BOX_TTL_S = 48 * 3600
#: A minted token lives at most an hour; it stays masked for two.
MINTED_TTL_S = 2 * 3600

_lock = threading.Lock()
_filter: MaskingFilter | None = None


def masking_filter() -> MaskingFilter:
    """The box's one filter, made on first use."""
    global _filter
    with _lock:
        if _filter is None:
            _filter = MaskingFilter()
        return _filter


def attach(handler: logging.Handler) -> None:
    """Put the box's filter on ``handler`` (once)."""
    found = masking_filter()
    if found not in handler.filters:
        handler.addFilter(found)


def _all_handlers() -> list[logging.Handler]:
    loggers: list[logging.Logger] = [logging.getLogger()]
    named = logging.Logger.manager.loggerDict.values()
    loggers += [item for item in named if isinstance(item, logging.Logger)]
    return [handler for logger in loggers for handler in logger.handlers]


def _value(secret: SecretStr | str) -> str:
    return secret.get_secret_value() if isinstance(secret, SecretStr) else secret


def remember(secret: SecretStr | str, ttl_s: int = MINTED_TTL_S) -> None:
    """Mask ``secret`` (and its base64 and hex forms) in every log line for ``ttl_s`` seconds.
    ``ValueError`` for a value under four characters, which cannot be masked safely."""
    masking_filter().remember(_value(secret), ttl_s=ttl_s)


def install(*secrets: SecretStr | str | None) -> MaskingFilter:
    """Attach the filter to every handler and remember each of ``secrets`` for the box's life."""
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.StreamHandler(sys.stderr))
    for handler in _all_handlers():
        attach(handler)
    for secret in secrets:
        if secret is not None:
            remember(secret, ttl_s=BOX_TTL_S)
    return masking_filter()
