# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The tests' broker proxies: the engine box's ``broker_access``, one ``BrokerProxy`` per broker.

A ``BrokerProxy`` forwards only to the broker it was built for, and the tests stand up many fake
brokers, each on its own port. So ``proxy()`` is a ``BrokerAccess`` that leases from the proxy of
the broker a call's routes are on, built on first use. In a box there is one broker and one proxy,
built by the engine harness from the run's spec.
"""

import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from urllib.parse import urlsplit

from pydantic import SecretStr

from oaf_box.broker_access import Lease
from oaf_box.broker_proxy import BrokerProxy


class Proxies:
    def __init__(self) -> None:
        self._by_origin: dict[str, BrokerProxy] = {}
        self._lock = threading.Lock()

    def for_url(self, url: str) -> BrokerProxy:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            if origin not in self._by_origin:
                self._by_origin[origin] = BrokerProxy(origin)
            return self._by_origin[origin]

    @contextmanager
    def lease(self, broker_token: SecretStr, routes: Mapping[str, str]) -> Iterator[Lease]:
        (first, *_) = routes.values()
        with self.for_url(first).lease(broker_token, routes) as lease:
            yield lease

    def live_leases(self) -> int:
        with self._lock:
            return sum(p.live_leases() for p in self._by_origin.values())


_proxies = Proxies()


def proxy() -> Proxies:
    return _proxies
