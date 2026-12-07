# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""How a child process the box starts reaches the broker: ``BrokerAccess`` (oaf-engines#133).

The agent's shell runs as the box's one user, so the environment of every process the box starts is
readable to it through ``/proc/<pid>/environ`` while that process runs. Every place that starts a
child which reaches the broker (a package tool with routes in ``BoxToolRunner``; a networked git
command in ``PullRequestOpener``) therefore asks a ``BrokerAccess`` for a ``Lease`` around that one
call, and gives the child the lease's token and route URLs, never anything else:

* ``oaf_box.broker_proxy.BrokerProxy``: a per-call token, accepted only by a loopback proxy
  in the process holding the broker token, for that call's routes, until the call ends. This is
  what an engine box uses, where the agent's shell shares the box (oaf-engines#133).
* ``DirectAccess``: the broker token and the routes' own URLs, as before. For a box where no
  agent shell runs beside the children, and which may listen on nothing: the workflow executor
  (its code container has its own PID namespace, ADR 0004; SPEC security rule 5). Choosing it is
  a decision that has to be written down at the call site. A runner given a broker token without
  an access refuses to start, so it is never what a caller gets by leaving the argument out.
"""

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import SecretStr

__all__ = ["BrokerAccess", "DirectAccess", "Lease"]


@dataclass(frozen=True)
class Lease:
    """One call's way to the broker: ``token`` is what the child presents as its broker token, and
    ``urls`` maps each of the call's route names to the base URL the child is given for it."""

    token: SecretStr = field(repr=False)
    urls: Mapping[str, str]


class BrokerAccess(Protocol):
    def lease(
        self, broker_token: SecretStr, routes: Mapping[str, str]
    ) -> AbstractContextManager[Lease]:
        """A lease on ``routes`` (route name to the route's real base URL), for the ``with``
        block: one call of one child."""
        ...


class DirectAccess:
    """The broker token itself and the routes' own URLs (module docstring: never for a box where
    the agent's shell runs)."""

    @contextmanager
    def lease(self, broker_token: SecretStr, routes: Mapping[str, str]) -> Iterator[Lease]:
        yield Lease(broker_token, dict(routes))
