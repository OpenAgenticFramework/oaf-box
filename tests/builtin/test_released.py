# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""A platform package version names one content, and a tool schema version one descriptor
(ADR 0002 rule 7; OpenAgenticFramework#607). ``released.json`` is the record of what was shipped."""

import copy
import json

import pytest

from oaf_box.builtin import build, released

SPECS = sorted(build.SPECS.values(), key=lambda s: s.name)


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_the_source_agrees_with_what_was_shipped(spec):
    # The defect #607 measured: `oaf/assistant@0.1.0` carried new tool texts and new code with
    # its version and every tool's schema version unchanged, so an installation holding the
    # earlier 0.1.0 refused the new one (`package.version_conflict`, and `manifest_invalid` for a
    # tool) and the box refused the one it kept (`CodeMismatch`).
    assert released.check(spec, released.load()) == []


def test_both_platform_packages_are_recorded():
    assert set(released.load()) == {"oaf/builtin", "oaf/assistant"}


# ------------------------------------------------------------------- the check itself catches


def _reader(spec, *, manifest=None, module=None):
    """The real source of ``spec``, with the manifest replaced or one module's bytes appended."""
    real = released._reader(spec)

    def read(name):
        if name == "oaf-extension.json" and manifest is not None:
            return json.dumps(manifest).encode()
        raw = real(name)
        if module is not None and name == f"{module}.py":
            raw += b"\n# changed\n"
        return raw

    return read


def _manifest(spec):
    return json.loads(released._reader(spec)("oaf-extension.json"))


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_changed_code_under_the_same_version_is_caught(spec):
    found = released.check(spec, released.load(), _reader(spec, module=spec.modules[-1]))
    assert any("was shipped with other content" in p for p in found)


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_a_changed_descriptor_under_the_same_schema_version_is_caught(spec):
    data = _manifest(spec)
    tool = data["tools"][0]
    tool["description"] += " More."
    found = released.check(spec, released.load(), _reader(spec, manifest=data))
    assert f"{spec.name} {tool['name']}@{tool['schema_version']} was shipped with another " in (
        " ".join(found)
    )
    # The package's content changed as well, so its version must move too.
    assert any("was shipped with other content" in p for p in found)


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_the_bumped_change_is_unrecorded_until_recorded_and_then_clean(spec):
    data = _manifest(spec)
    tool = data["tools"][0]
    tool["description"] += " More."
    tool["schema_version"] += 1
    major, minor, patch = (int(x) for x in data["version"].split("."))
    data["version"] = f"{major}.{minor}.{patch + 1}"
    read = _reader(spec, manifest=data)
    record = copy.deepcopy(released.load())
    found = released.check(spec, record, read)
    assert [p for p in found if "shipped with" in p or "not newer" in p] == []
    assert any("is not recorded" in p for p in found)
    assert released.record(spec, record, read) == []
    assert released.check(spec, record, read) == []
    # And the earlier entries stay: the record only grows.
    for key, value in released.load()[spec.name]["tools"].items():
        assert record[spec.name]["tools"][key] == value


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_a_version_not_above_the_newest_recorded_is_caught(spec):
    data = _manifest(spec)
    data["version"] = "0.0.1"
    found = released.check(spec, released.load(), _reader(spec, manifest=data))
    assert any("is not newer than the recorded" in p for p in found)


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_record_refuses_to_change_a_shipped_entry(spec):
    record = copy.deepcopy(released.load())
    before = copy.deepcopy(record)
    found = released.record(spec, record, _reader(spec, module=spec.modules[-1]))
    assert found and record == before


@pytest.mark.parametrize("spec", SPECS, ids=lambda s: s.name)
def test_a_source_back_on_an_earlier_recorded_version_is_caught(spec):
    # The revert: the source goes back to an earlier version's exact content, so that version's
    # own record matches, while a later version is recorded. An installation holding the later
    # copy pins it, so the reverted build would never run there.
    record = copy.deepcopy(released.load())
    current = released.version(spec)
    major, minor, patch = (int(x) for x in current.split("."))
    later = f"{major}.{minor}.{patch + 1}"
    record[spec.name]["versions"][later] = "sha256:" + "f" * 64
    assert released.check(spec, released.load()) == []
    found = released.check(spec, record)
    assert any(f"is not newer than the recorded {later}" in p for p in found)
    assert not any("was shipped with other content" in p for p in found)
