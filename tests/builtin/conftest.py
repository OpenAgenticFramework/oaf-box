# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The built-in package's lab: a generated root, the package built and signed with it, mounted and
prepared in a ``BoxToolRunner`` the way a box start does, and a fake broker with recorded answers.

The root is generated per test session: no key is stored anywhere, and the release root is never
used here.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from oaf_kernel.contracts.m05_tools import PackageMount, ToolCall, ToolResult, TrustRoot
from oaf_kernel.packages.verify import root_fingerprint
from pydantic import SecretStr

from oaf_box.agent.client import FileTooLarge
from oaf_box.agent.errors import Refused
from oaf_box.builtin import build
from oaf_box.library import BoxPlatform, BoxToolRunner
from oaf_box.library.runner import _PackageTool
from tests.builtin import mail, upstream
from tests.builtin.broker import FakeBroker, serving
from tests.builtin.mail_broker import MailRoutes
from tests.leases import proxy

#: Each package tool's declared schema version.
TOOL_VERSIONS: dict[str, int] = {
    t["name"]: t["schema_version"] for t in build.manifest(arch=BoxPlatform.current().arch)["tools"]
}
#: A planted broker token: never a credential.
BROKER_TOKEN = "oaf-broker-planted-builtin-0123456789"
#: The email connection the box's email tools are bound to; its routes are the broker's.
MAIL_CONNECTION = upstream.MAIL_CONNECTION
EMAIL_TOOLS = ("email.read", "email.send", "email.find_sent")
#: The workspace file ``examples/files.save_artifact`` stores.
ARTIFACT_PATH = "report.md"
ARTIFACT_BODY = b"# Weekly report\n\nNumbers.\n"


class LabRunner(BoxToolRunner):
    """The box's runner, with the test mail CA trusted by the tools' processes (a real box
    trusts its image's store). Everything else is the real runner."""

    ca_file: Path | None = None

    @contextmanager
    def _environment(self, tool: _PackageTool) -> Iterator[dict[str, str]]:
        with super()._environment(tool) as env:
            if self.ca_file is not None:
                env["SSL_CERT_FILE"] = str(self.ca_file)
            yield env


@dataclass
class FakeArtifacts:
    """The box agent's ``save_file``: keeps what it was given."""

    saved: list[tuple[str, str, bytes]] = field(default_factory=list)
    refusal: Exception | None = None

    async def save_file(self, name: str, content_type: str, data: bytes) -> str:
        if self.refusal is not None:
            raise self.refusal
        self.saved.append((name, content_type, data))
        return f"fil_{len(self.saved):032x}"


#: The run file ``examples/files.read_text`` names: ``FakeFiles`` serves a typed PDF under it.
EXAMPLE_FILE_ID = "fil_018f0c9e2b7a7c3d9e4f5a6b7c8d9e0f"
SAMPLE_PDF = Path(__file__).parents[1] / "ingestion" / "samples" / "policy.pdf"


@dataclass
class FakeFiles:
    """The box agent's ``read_file``: the run's files, by id."""

    held: dict[str, bytes] = field(
        default_factory=lambda: {EXAMPLE_FILE_ID: SAMPLE_PDF.read_bytes()}
    )
    calls: int = 0
    refusal: Exception | None = None

    async def read_file(self, file_id: str, max_bytes: int) -> bytes:
        self.calls += 1
        if self.refusal is not None:
            raise self.refusal
        if file_id not in self.held:
            raise Refused("file.not_found", status=404)
        data = self.held[file_id]
        if len(data) > max_bytes:
            raise FileTooLarge(file_id)
        return data


@dataclass
class FakeMemory:
    """The box agent's ``read_memory`` and ``save_memory``: what is kept, by key."""

    kept: dict[str, str] = field(default_factory=dict)
    calls: int = 0
    refusal: Exception | None = None

    async def read_memory(self, key: str) -> dict[str, Any]:
        self._called()
        found = key in self.kept
        return {
            "key": key,
            "found": found,
            "text": self.kept.get(key, ""),
            "saved_at": "2026-12-12T09:00:00Z" if found else None,
        }

    async def save_memory(self, key: str, text: str) -> dict[str, Any]:
        self._called()
        self.kept[key] = text
        return {"key": key, "saved_at": "2026-12-12T09:00:00Z"}

    def _called(self) -> None:
        self.calls += 1
        if self.refusal is not None:
            raise self.refusal


@dataclass
class Mail:
    """The real IMAP and SMTP servers, and the broker's side of the mail routes, which alone holds
    the password (``tests.builtin.mail_broker``)."""

    server: mail.MailServer
    ca: Path
    routes: MailRoutes


@pytest.fixture(scope="session")
def mail_ca(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    return mail.make_ca(tmp_path_factory.mktemp("mail-ca"))


@pytest.fixture
def mailbox(mail_ca: tuple[Path, Path, Path], tmp_path: Path) -> Iterator[Mail]:
    ca, cert, key = mail_ca
    with mail.serving(cert, key) as server:
        server.mailboxes["INBOX"] = [upstream.inbox_message(n) for n in (1, 2, 3)]
        server.mailboxes["Sent"] = [upstream.sent_message(upstream.KEY)]
        yield Mail(server, ca, MailRoutes(server, ca))


def fingerprint(root: Ed25519PrivateKey) -> str:
    return root_fingerprint(root.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))


@pytest.fixture(scope="session")
def root() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture(scope="session")
def mounted(
    root: Ed25519PrivateKey, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, PackageMount]:
    """The package built for this box's architecture, signed by ``root``, laid out as a mount."""
    packages = tmp_path_factory.mktemp("packages")
    identity, _ = build.write_mount(packages, root, arch=BoxPlatform.current().arch)
    data = build.manifest(arch=BoxPlatform.current().arch)
    mount = PackageMount(
        package=build.PACKAGE_NAME,
        package_version=data["version"],
        identity_digest=identity,
        archive_object=f"obj_builtin_archive_{identity[7:23]}",
        signature_objects=(f"obj_builtin_signature_{identity[7:23]}",),
    )
    return packages, mount


@dataclass
class Box:
    runner: BoxToolRunner
    broker: FakeBroker
    mail: Mail
    artifacts: FakeArtifacts
    memory: FakeMemory
    files: FakeFiles

    async def call(self, tool_id: str, given: dict[str, Any], key: str | None = None) -> ToolResult:
        """A call of the schema version the package declares for ``tool_id`` (``http.request``
        is version 2)."""
        version = TOOL_VERSIONS.get(tool_id, 1)
        return await self.runner.execute(
            ToolCall(tool_id=tool_id, schema_version=version, input=given, idempotency_key=key)
        )


@pytest.fixture
def broker() -> Iterator[FakeBroker]:
    fake = FakeBroker(BROKER_TOKEN)
    for route, answers in upstream.all_answers().items():
        fake.route(route, answers)
    with serving(fake) as running:
        yield running


@pytest.fixture
def trust(root: Ed25519PrivateKey) -> TrustRoot:
    return build.platform_trust(fingerprint(root))


MakeBox = Callable[[Mapping[str, list[str]], Iterable[str]], Awaitable[Box]]


@pytest.fixture
def make_box(
    mounted: tuple[Path, PackageMount],
    trust: TrustRoot,
    broker: FakeBroker,
    mailbox: Mail,
    tmp_path: Path,
) -> MakeBox:
    """A prepared box binding ``tool_routes``; the run has the recorded routes and ``extra``.
    Its email tools reach ``MAIL_CONNECTION``'s two mail routes; ``files.save_artifact``
    stores through a ``FakeArtifacts`` from a workspace holding ``ARTIFACT_PATH``."""

    async def make(tool_routes: Mapping[str, list[str]], extra: Iterable[str] = ()) -> Box:
        packages, mount = mounted
        names = [*upstream.all_answers(), *extra]
        workspace = tmp_path / "workspace"
        workspace.mkdir(exist_ok=True)
        (workspace / ARTIFACT_PATH).write_bytes(ARTIFACT_BODY)
        artifacts, memory, files = FakeArtifacts(), FakeMemory(), FakeFiles()
        runner = LabRunner(
            routes={name: broker.base(name) for name in names},
            tool_routes=tool_routes,
            broker_token=SecretStr(BROKER_TOKEN),
            broker_access=proxy(),
            packages_dir=packages,
            venv_root=tmp_path / f"venvs-{len(list(tmp_path.glob('venvs-*')))}",
            artifacts=artifacts,
            workspace=workspace,
            memory=memory,
            files=files,
        )
        for route, template in (
            (upstream.MAIL_READ, "mail_read"),
            (upstream.MAIL_SEND, "mail_send"),
        ):
            broker.mail[route] = (template, mailbox.routes)
        await runner.prepare_box([mount], trust)
        return Box(runner, broker, mailbox, artifacts, memory, files)

    return make


@pytest.fixture
async def box(make_box: MakeBox) -> AsyncIterator[Box]:
    yield await make_box(upstream.TOOL_ROUTES, ())
