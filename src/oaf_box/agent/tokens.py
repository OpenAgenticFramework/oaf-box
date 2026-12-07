# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""What a box is handed at start: the run token, the claim's fencing, and where the API and the
broker are (M10 *Boxes*, phase 2 Gaps G4; ADR 0019 rule 2).

* the **run token** is read from the tmpfs file ``/run/oaf/run_token`` (``0400``, owned by the box
  user) and never from the environment, which leaks to child processes and to ``docker inspect``;
* the claim's **fencing** generation from ``/run/oaf/fencing``, written beside it;
* ``OAF_API_URL``, the broker container's API relay, the box's only way to the public API;
* ``OAF_BROKER_URL`` and ``OAF_BROKER_TOKEN``, the broker and the provider-key setting the box sends
  to it (ADR 0019 rule 2: the broker token is the box's "API key"; the broker strips it and injects
  the real one);
* ``OAF_RUN_ID``, the run this box works for, and ``OAF_PROVIDER_BASE_URL``, the run's provider
  route under the broker when it has one (both set by ``oaf-runner``'s Docker backend).

Both tokens are ``SecretStr`` from the moment they are read, so neither reaches a ``repr``, a log or
an error message. A missing or unreadable token or fencing file is ``TokenUnavailable``, which the
entry point turns into exit 78 and ``oaf-box: run token unavailable``.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import SecretStr

__all__ = [
    "RUN_DIR",
    "TOKEN_UNAVAILABLE",
    "BoxTokens",
    "TokenUnavailable",
]

#: The tmpfs ``oaf-runner`` writes the run's files to after the box starts.
RUN_DIR = Path("/run/oaf")

#: The one line a box prints when it cannot read its token or fencing (P2-1b).
TOKEN_UNAVAILABLE = "oaf-box: run token unavailable"

# The files are a few bytes; anything larger is not what the runner wrote.
_MAX_FILE_BYTES = 4096


class TokenUnavailable(Exception):
    """The box cannot start: a file or a setting it needs is missing or unreadable.

    ``str()`` is a line fit for stderr and holds no secret: it names a file or a setting, never a
    value."""


def _read_small(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_FILE_BYTES + 1)
    except OSError:
        raise TokenUnavailable(TOKEN_UNAVAILABLE) from None
    if len(raw) > _MAX_FILE_BYTES:
        raise TokenUnavailable(TOKEN_UNAVAILABLE)
    try:
        return raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise TokenUnavailable(TOKEN_UNAVAILABLE) from None


def _http_url(env: Mapping[str, str], name: str, *, required: bool) -> str | None:
    value = env.get(name, "").strip()
    if not value:
        if required:
            raise TokenUnavailable(f"oaf-box: {name} is not set")
        return None
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
        raise TokenUnavailable(f"oaf-box: {name} is not an http or https URL")
    return value.rstrip("/")


@dataclass(frozen=True, repr=False)
class BoxTokens:
    """The box's run identity and the two addresses it may reach."""

    run_id: str
    fencing: int
    run_token: SecretStr
    api_url: str
    broker_url: str | None
    broker_token: SecretStr | None
    provider_base_url: str | None

    def __repr__(self) -> str:
        return f"BoxTokens(run_id={self.run_id!r}, fencing={self.fencing!r})"

    @classmethod
    def load(cls, run_dir: Path = RUN_DIR, env: Mapping[str, str] | None = None) -> "BoxTokens":
        """Read the run's files and settings. ``TokenUnavailable`` when any is missing or bad."""
        env = os.environ if env is None else env
        token = _read_small(run_dir / "run_token")
        if not token or any(c.isspace() for c in token):
            raise TokenUnavailable(TOKEN_UNAVAILABLE)
        fencing_text = _read_small(run_dir / "fencing")
        if not fencing_text.isascii() or not fencing_text.isdigit() or int(fencing_text) < 1:
            raise TokenUnavailable(TOKEN_UNAVAILABLE)
        run_id = env.get("OAF_RUN_ID", "").strip()
        if not run_id or not run_id.isascii() or "/" in run_id or len(run_id) > 200:
            raise TokenUnavailable("oaf-box: OAF_RUN_ID is not set")
        api_url = _http_url(env, "OAF_API_URL", required=True)
        assert api_url is not None
        broker_token = env.get("OAF_BROKER_TOKEN", "").strip()
        return cls(
            run_id=run_id,
            fencing=int(fencing_text),
            run_token=SecretStr(token),
            api_url=api_url,
            broker_url=_http_url(env, "OAF_BROKER_URL", required=False),
            broker_token=SecretStr(broker_token) if broker_token else None,
            provider_base_url=_http_url(env, "OAF_PROVIDER_BASE_URL", required=False),
        )
