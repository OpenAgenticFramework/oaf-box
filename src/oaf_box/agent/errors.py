# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""How a box call can end other than with an answer, and the exit status each one means.

Exit statuses are the sysexits values ``oaf-engines``' harness already uses, so M10 reads one table
for every box image:

=====  ==================================================================================
0      the box did its work, or was told to stop (SIGTERM) and flushed its events
70     the box could not run or could not report (``EX_SOFTWARE``)
75     ``run_operation.stale_fencing``: another claim owns the run (``EX_TEMPFAIL``)
77     ``auth.unauthenticated``: the run token is no longer accepted (``EX_NOPERM``)
78     the run token, the fencing or a setting is missing (``EX_CONFIG``)
=====  ==================================================================================

No message here carries a secret or a response body: each is built from a code or a type name.
"""

from oaf_kernel.errors import ApiError

__all__ = [
    "EXIT_CONFIG",
    "EXIT_NOPERM",
    "EXIT_OK",
    "EXIT_SOFTWARE",
    "EXIT_TEMPFAIL",
    "TOKEN_EXPIRED",
    "BoxStop",
    "DeliberateCrash",
    "NoBrokerRoute",
    "Refused",
    "StaleFencing",
    "TokenExpired",
    "Unreachable",
]

EXIT_OK = 0
EXIT_SOFTWARE = 70
EXIT_TEMPFAIL = 75
EXIT_NOPERM = 77
EXIT_CONFIG = 78

TOKEN_EXPIRED = "oaf-box: run token expired"


class BoxStop(Exception):
    """The box must stop now and send nothing more. ``exit_code`` and ``message`` say how."""

    exit_code: int = EXIT_SOFTWARE
    message: str = "oaf-box: stopped"

    def __str__(self) -> str:
        return self.message


class StaleFencing(BoxStop):
    """``run_operation.stale_fencing``: a later claim owns the run (repo rule 10)."""

    exit_code = EXIT_TEMPFAIL
    message = "oaf-box: this claim is stale; another box owns the run"


class TokenExpired(BoxStop):
    """``auth.unauthenticated``: the run token was revoked or expired."""

    exit_code = EXIT_NOPERM
    message = TOKEN_EXPIRED


class DeliberateCrash(BoxStop):
    """The diagnostic script asked the box to crash (``crash``, ``crash_after_call``)."""

    exit_code = EXIT_SOFTWARE
    message = "oaf-box: diagnostic crash"


class Refused(ApiError):
    """The API answered a refusal that is not one of the two stop codes. ``where`` is the call
    that met it (``<METHOD> <path>``), when known."""

    where: str | None = None


class Unreachable(Exception):
    """No answer the box can act on: a transport failure, a 5xx, a 429, or a body that is not the
    platform's. Retryable; ``status`` is the HTTP status, or 0 when nothing came back."""

    def __init__(
        self, status: int, reason: str, *, maybe_delivered: bool = True, code: str | None = None
    ) -> None:
        super().__init__(f"unreachable ({status}): {reason}")
        self.status = status
        self.reason = reason
        #: The code of the platform's own error envelope when the answer carried one (a 5xx or a
        #: 429 the platform wrote), else ``None``. Set means the platform **answered** the call:
        #: a caller that retries still retries, and one that must say what failed can say it.
        self.code = code
        #: False only when the request certainly never reached the API (no connection was made);
        #: otherwise the API may have acted on it and the answer was lost.
        self.maybe_delivered = maybe_delivered
        #: The call that met it, as ``<METHOD> <path>`` (never the query, which can hold a link's
        #: secret), when the answer recorded its request; else ``None``.
        self.where: str | None = None


class NoBrokerRoute(Exception):
    """The box was asked to call the broker and was given no provider route or broker token."""
