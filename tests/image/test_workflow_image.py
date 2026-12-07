# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The workflow image as M10 starts it: two containers, two users, one scratch volume.

Needs Docker and ``OAF_WORKFLOW_IMAGE`` (a built ``images/workflow`` image); image.yml's box job
runs these with ``-m image``. Without the variable they fail rather than skip. Every container and
volume is named ``oaf-probe-wf-<random>`` and removed afterwards."""

import json
import os
import secrets
import subprocess
from collections.abc import Iterator

import pytest

pytestmark = pytest.mark.image

PLANTED_RUN_TOKEN = "planted-run-token-" + secrets.token_hex(8)
PLANTED_BROKER_TOKEN = "planted-broker-token-" + secrets.token_hex(8)
#: The per-box channel secret, written into each container's own /run/oaf as M10 does.
CHANNEL_SECRET = secrets.token_hex(32)
RUN_TMPFS = "/run/oaf:rw,nosuid,nodev,size=1m,uid={uid},mode=0700"
HARDENED = [
    "--read-only",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges:true",
    "--tmpfs",
    "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
]


def _image() -> str:
    image = os.environ.get("OAF_WORKFLOW_IMAGE", "")
    assert image, "OAF_WORKFLOW_IMAGE names the image under test"
    return image


def _docker(
    *args: str, check: bool = True, timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=check
    )


@pytest.fixture(scope="module")
def box() -> Iterator[dict[str, str]]:
    """A volume and a running code container, as M10 starts them."""
    name = f"oaf-probe-wf-{secrets.token_hex(4)}"
    image = _image()
    _docker("volume", "create", name)
    try:
        _docker(
            "run",
            "-d",
            "--name",
            f"{name}-code",
            "--user",
            "10002:10002",
            "--network",
            "none",
            "--pids-limit",
            "128",
            *HARDENED,
            "--tmpfs",
            RUN_TMPFS.format(uid=10002),
            "-v",
            f"{name}:/scratch",
            image,
            "oaf-coderunner",
        )
        # After the start, as M10 writes it: the runner waits for it, reads it and removes it.
        subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                f"{name}-code",
                "sh",
                "-c",
                "umask 077; cat > /run/oaf/channel_secret",
            ],
            input=CHANNEL_SECRET,
            text=True,
            check=True,
            timeout=60,
        )
        yield {"name": name, "image": image, "code": f"{name}-code"}
    finally:
        _docker("rm", "-f", f"{name}-code", f"{name}-exec", check=False)
        _docker("volume", "rm", "-f", name, check=False)


PROBE = r'''
import asyncio, json, os, sys
from pathlib import Path
os.makedirs("/run/oaf", exist_ok=True)
Path("/run/oaf/run_token").write_text(sys.argv[1])
Path("/run/oaf/channel_secret").write_text(sys.argv[3])
os.environ["OAF_BROKER_TOKEN"] = sys.argv[2]
from oaf_box.executor.channel import CodeChannel
CODE = """
import json, os, socket
def run(item):
    found = {"uid": os.getuid(), "env": dict(os.environ)}
    for path in ("/proc/1/environ", "/run/oaf/run_token", "/proc/1/root/run/oaf/run_token"):
        try:
            found[path] = open(path, "rb").read().decode("utf-8", "replace")
        except OSError as refused:
            found[path] = type(refused).__name__
    for host in (("1.1.1.1", 443), ("172.17.0.1", 8080), ("127.0.0.1", 8081)):
        s = socket.socket()
        s.settimeout(2)
        try:
            s.connect(host)
            found[str(host)] = "connected"
        except OSError as refused:
            found[str(host)] = type(refused).__name__
        finally:
            s.close()
    try:
        found["host_file"] = open("/etc/shadow").read()[:10]
    except OSError as refused:
        found["host_file"] = type(refused).__name__
    import dateutil, yaml, openpyxl, pydantic
    found["packages"] = True
    return found
"""
async def main():
    channel = CodeChannel(None, scratch=Path("/scratch"))
    outcome = await channel.invoke(CODE, {}, "per_item", 30)
    print(json.dumps({"kind": outcome.kind, "reason": outcome.reason, "value": outcome.value,
                      "traceback": outcome.traceback}))
asyncio.run(main())
'''


def test_code_node_cannot_read_tokens_env_or_network(box: dict[str, str]) -> None:
    """From inside a code node: no token in its environment, the executor's token file and PID 1's
    environment out of reach, no network at all (Docker ``--network none``), and the curated
    packages importable. The executor side holds planted tokens the whole time."""
    done = _docker(
        "run",
        "--rm",
        "--name",
        f"{box['name']}-exec",
        "--user",
        "10001:10001",
        "--network",
        "none",
        *HARDENED,
        "--tmpfs",
        RUN_TMPFS.format(uid=10001),
        "-v",
        f"{box['name']}:/scratch",
        "--entrypoint",
        "python",
        box["image"],
        "-c",
        PROBE,
        PLANTED_RUN_TOKEN,
        PLANTED_BROKER_TOKEN,
        CHANNEL_SECRET,
    )
    answer = json.loads(done.stdout.strip().splitlines()[-1])
    assert answer["kind"] is None, answer
    found = answer["value"]
    assert found["uid"] == 10002
    shown = json.dumps(found)
    assert PLANTED_RUN_TOKEN not in shown and PLANTED_BROKER_TOKEN not in shown
    assert found["/run/oaf/run_token"] == "FileNotFoundError"
    assert found["/proc/1/root/run/oaf/run_token"] in ("FileNotFoundError", "PermissionError")
    for host in ("('1.1.1.1', 443)", "('172.17.0.1', 8080)", "('127.0.0.1', 8081)"):
        assert found[host] != "connected", host
    assert found["packages"] is True


def test_code_cannot_open_host_file_outside_workspace(box: dict[str, str]) -> None:
    """The code container is its own filesystem: the executor's token tmpfs is not in it, the host
    is not mounted, and root-only files of the image stay closed to the code user."""
    done = _docker(
        "exec",
        box["code"],
        "python",
        "-c",
        "import os, json; print(json.dumps({'run_oaf': os.path.exists('/run/oaf/run_token'), "
        "'mounts': open('/proc/self/mounts').read()}))",
    )
    found = json.loads(done.stdout)
    assert found["run_oaf"] is False
    mounts = [line.split()[1] for line in found["mounts"].splitlines()]
    assert "/scratch" in mounts
    assert not [m for m in mounts if m.startswith(("/host", "/var/run/docker", "/run/docker"))]


def test_the_code_container_holds_no_token(box: dict[str, str]) -> None:
    """Scanned in the code container after an invocation: no environment, open descriptor or file
    on its writable paths holds either planted token."""
    test_code_node_cannot_read_tokens_env_or_network(box)
    scan = (
        "import os, sys\n"
        # The needles come on stdin: on the command line they would be in this scan's own argv.
        "needles = [n.encode() for n in sys.stdin.read().split()]\n"
        "me = str(os.getpid())\n"
        "hits = []\n"
        "for pid in [p for p in os.listdir('/proc') if p.isdigit() and p != me]:\n"
        "    for name in ('environ', 'cmdline'):\n"
        "        try:\n"
        "            data = open(f'/proc/{pid}/{name}', 'rb').read()\n"
        "        except OSError:\n"
        "            continue\n"
        "        hits += [f'{pid}/{name}' for n in needles if n in data]\n"
        "    try:\n"
        "        fds = os.listdir(f'/proc/{pid}/fd')\n"
        "    except OSError:\n"
        "        fds = []\n"
        "    for fd in fds:\n"
        "        try:\n"
        "            target = os.readlink(f'/proc/{pid}/fd/{fd}')\n"
        "        except OSError:\n"
        "            continue\n"
        "        if 'run_token' in target or 'broker' in target:\n"
        "            hits.append(target)\n"
        "for top in ('/scratch', '/tmp', '/run'):\n"
        "    for root, _, files in os.walk(top):\n"
        "        for f in files:\n"
        "            try:\n"
        "                data = open(os.path.join(root, f), 'rb').read(1 << 20)\n"
        "            except OSError:\n"
        "                continue\n"
        "            hits += [os.path.join(root, f) for n in needles if n in data]\n"
        "print(len(hits), hits)\n"
    )
    done = subprocess.run(
        ["docker", "exec", "-i", box["code"], "python", "-c", scan],
        input=f"{PLANTED_RUN_TOKEN}\n{PLANTED_BROKER_TOKEN}\n{CHANNEL_SECRET}\n",
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert done.stdout.startswith("0 "), done.stdout
    # The scan can see a needle: planted in a file of the code container, it is found.
    _docker("exec", box["code"], "sh", "-c", f"echo {PLANTED_RUN_TOKEN} > /tmp/control")
    try:
        control = subprocess.run(
            ["docker", "exec", "-i", box["code"], "python", "-c", scan],
            input=f"{PLANTED_RUN_TOKEN}\n",
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        assert control.stdout.startswith("1 "), control.stdout
    finally:
        _docker("exec", box["code"], "rm", "-f", "/tmp/control", check=False)


def test_the_image_users_and_entry_points() -> None:
    image = _image()
    config = json.loads(_docker("image", "inspect", image).stdout)[0]["Config"]
    assert config["User"] == "10001:10001"
    assert config["Entrypoint"] == ["oaf-box-entry"]
    assert config["Cmd"] == ["oaf-executor"]
    done = _docker(
        "run",
        "--rm",
        "--network",
        "none",
        *HARDENED,
        "--entrypoint",
        "sh",
        image,
        "-c",
        "id -u; id -u code; command -v oaf-executor; command -v oaf-coderunner; "
        "test -w / && echo writable || echo ro",
    )
    lines = done.stdout.split()
    assert lines[:2] == ["10001", "10002"]
    assert lines[-1] == "ro"
    assert any(p.endswith("/oaf-executor") for p in lines)
    assert any(p.endswith("/oaf-coderunner") for p in lines)


def test_the_executor_listens_on_nothing() -> None:
    """The executor's own container, as started (``oaf-executor``, waiting for its run files): no
    TCP or UDP socket bound, no listening Unix socket."""
    name = f"oaf-probe-wf-{secrets.token_hex(4)}-listen"
    _docker(
        "run",
        "-d",
        "--name",
        name,
        "--user",
        "10001:10001",
        "--network",
        "none",
        *HARDENED,
        "--tmpfs",
        "/run/oaf:rw,size=1m,uid=10001,mode=0700",
        _image(),
    )
    try:
        import time

        time.sleep(3)
        done = _docker(
            "exec",
            name,
            "sh",
            "-c",
            "awk 'FNR>1 && $4==\"0A\"' /proc/net/tcp /proc/net/tcp6 | wc -l; "
            "awk 'FNR>1' /proc/net/udp /proc/net/udp6 | wc -l; "
            "awk 'FNR>1 && $4==\"00010000\"' /proc/net/unix | wc -l; "
            "ps -o comm= 2>/dev/null || ls /proc | grep -c '^[0-9]'",
        )
        counts = done.stdout.split()
        assert counts[:3] == ["0", "0", "0"], done.stdout
        # The detector sees a listener: one opened on purpose in the same container is counted.
        control = _docker(
            "exec",
            name,
            "python",
            "-c",
            "import socket, subprocess\n"
            "s = socket.socket(socket.AF_UNIX)\n"
            "s.bind('/tmp/control.sock')\n"
            "s.listen()\n"
            "print(subprocess.run(['awk', 'FNR>1 && $4==\"00010000\"', '/proc/net/unix'],"
            " capture_output=True, text=True).stdout.count('\\n'))\n",
        )
        assert control.stdout.strip() == "1", control.stdout
    finally:
        _docker("rm", "-f", name, check=False)


PACKAGE_PROBE = r"""
import asyncio, json, os, sys
from pathlib import Path
from oaf_kernel.contracts.m09_orchestrator import ToolPin
from oaf_kernel.contracts.m05_tools import ToolCall
from oaf_kernel.packages import safe_extract
from pydantic import SecretStr
from oaf_box.builtin import build
from oaf_box.executor import StepLibrary
from oaf_box.broker_access import DirectAccess
from oaf_box.library import BoxToolRunner
mounts = Path("/opt/oaf/builtin")
[mount] = [p for p in mounts.iterdir() if p.is_dir()]
trust = Path("/run/oaf/trust")
trust.mkdir()
root = build.platform_trust(os.environ["OAF_PLATFORM_ROOT_FINGERPRINT"])
(trust / "trust.json").write_text(root.model_dump_json())
library = StepLibrary(
    BoxToolRunner(
        broker_token=SecretStr(sys.argv[1]), broker_access=DirectAccess(), packages_dir=mounts
    ),
    trust_dir=trust
)
tree = safe_extract(mount / "package.oafx", Path("/tmp/probe-tree"))
version = json.loads((tree / "oaf-extension.json").read_text())["version"]
pin = ToolPin(package=build.PACKAGE_NAME, package_version=version, tool_id="http.get",
              schema_version=1, identity_digest="sha256:" + mount.name)
async def main():
    runner = await library.for_step(pin, {}, 120)
    call = ToolCall(tool_id="http.get", schema_version=1, idempotency_key=None,
                    input={"url": "https://example.com/"})
    result = await runner.execute(call)
    print(json.dumps({"uid": os.getuid(), "error": result.error and result.error.code}))
asyncio.run(main())
"""


def test_a_steps_package_installs_and_runs_in_the_executor_container(box: dict[str, str]) -> None:
    """oaf-box#96: as UID 10001, on the read-only root with no network, a step's signed package
    verifies, installs and runs; with no route the tool itself answers, and reaches nothing."""
    done = _docker(
        "run",
        "--rm",
        "--name",
        f"{box['name']}-exec",
        "--user",
        "10001:10001",
        "--network",
        "none",
        *HARDENED,
        "--tmpfs",
        RUN_TMPFS.format(uid=10001),
        "--tmpfs",
        "/tmp/oaf/venvs:rw,exec,nosuid,nodev,size=256m,mode=0700,uid=10001",
        "--entrypoint",
        "python",
        box["image"],
        "-c",
        PACKAGE_PROBE,
        PLANTED_BROKER_TOKEN,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    answer = json.loads(done.stdout.strip().splitlines()[-1])
    assert answer == {"uid": 10001, "error": "tool.host_not_allowed"}
    assert PLANTED_BROKER_TOKEN not in done.stdout + done.stderr
