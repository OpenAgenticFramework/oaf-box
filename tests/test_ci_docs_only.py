# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""#698: the documentation-only decision that lets a documentation pull request skip the expensive
jobs.

Two halves. The rules in ``scripts/ci_docs_only.py``, including every way of not knowing, which must
all answer ``false``; and the gate in the workflows, read as text the way
``tests/test_ci_draft_gate.py`` reads them, because the shape this guards is a job that stops
reading the answer -- or reads it without ``!cancelled()``, so a failed ``changes`` job skips an
image build and the check passes on nothing.

The two gates are different shapes on purpose, and each has a test here:

* ``image.yml``'s two image jobs are gated at JOB level on a separate ``changes`` job. Neither is a
  required check, so a skip of either is a real saving.
* ``test.yml``'s ``test`` job is gated at STEP level and decides for itself. It IS a required check,
  a skipped required check counts as passing, and ``tests/test_ci_draft_gate.py`` refuses it any
  job-level ``if:`` (#70) -- which also rules out ``needs: changes``, since a job whose dependency
  failed or skipped needs a job-level ``if:`` to stay alive. So it always runs and always reports.

The workflows are parsed as indented text, not as YAML: nothing here may need a YAML parser, and
reading them as text keeps comments and layout out of the question. The step reader assumes a step
begins with ``- `` at six spaces, which is how every step in the gated jobs is written.
"""

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPT = ROOT / "scripts" / "ci_docs_only.py"


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_docs_only", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cdo = _load(SCRIPT)

GATE = "(github.event_name != 'pull_request' || needs.changes.outputs.docs_only != 'true')"
#: The pull-request-only clause. Both gate shapes carry it as their first disjunct, so the only
#: thing that can ever skip is a pull request. Without it on the STEP gates, a documentation-only
#: push to `main` skipped the required job's work -- the protected branch running less than a pull
#: request to it, which inverts the point of protecting it.
PR_ONLY = "github.event_name != 'pull_request' ||"
STEP_GATE = "${{ " + PR_ONLY + " steps.decide.outputs.docs_only != 'true' }}"
#: The two halves of taking the classifier from the trusted base revision.
FROM_BASE = 'git show "$BASE:scripts/ci_docs_only.py" > "$cls"'
RUN_BASE = 'python3 -I "$cls"'
#: The UNGATED inventory step of the required job, and the whole step as written. Its subject is a
#: path nobody has classified, which is exactly the change the gate calls documentation-only, so
#: gating it would switch the guard off at the only moment it matters.
INVENTORY = "python3 -I scripts/ci_docs_only.py --inventory"
INVENTORY_STEP = (
    "      - name: Every markdown path in the tree is classified deliberately\n"
    "        run: " + INVENTORY + "\n"
)

#: Running the pull request's own copy instead. Either spelling is the fault.
OWN_COPY = ("python3 -I scripts/", 'scripts/ci_docs_only.py "$BASE"')

#: Jobs gated at JOB level, on a ``changes`` job in the same workflow. NAMED rather than derived
#: from ``runs-on``: every job in this repository runs on ``ubuntu-latest``, so the runner label
#: cannot tell an expensive job from a cheap one. ``ALL_JOBS`` below is what stops a new job being
#: added beside these and quietly running on a documentation change.
JOB_GATED = {"image.yml": {"diagnostic", "box"}}
#: Jobs gated at STEP level because they are required checks and must never skip.
STEP_GATED = {"test.yml": "test"}
#: Every job of every workflow named above. A new job in one of these files fails this test, which
#: is the prompt to decide whether it is expensive enough to gate.
ALL_JOBS = {"image.yml": {"changes", "diagnostic", "box"}, "test.yml": {"test"}}
#: Not gated on purpose: `validate` is a file check and a markdown lint, and `licences` is a
#: dependency install. Both are cheap, and `Validate Repository Files` is a required check.
UNGATED = {"ci.yml": {"validate"}, "licences.yml": {"licences"}}


def read_workflows() -> dict[str, str]:
    return {p.name: p.read_text() for p in sorted(WORKFLOWS.glob("*.y*ml"))}


def jobs(text: str) -> dict[str, str]:
    """Each job's block, keyed by job id, read from under the top-level ``jobs:``."""
    found = re.search(r"^jobs:\n", text, re.M)
    if not found:
        return {}
    parts = re.split(r"(?m)^(?=  [A-Za-z0-9_-]+:\s*$)", text[found.end() :])
    named = re.compile(r"  ([A-Za-z0-9_-]+):")
    return {m.group(1): p for p in parts if (m := named.match(p))}


def uncommented(text: str) -> str:
    """``text`` with comment-only lines dropped, so a search is over code and never over prose.

    A wiring reader that searches a block including its comments can match its own subject. A
    sibling repository's check asked whether `ci.yml` contained `docs_only`, which is a substring
    of `ci_docs_only.py`, so it matched both the command it was hunting for and the comment above
    it -- and it was caught by running it, not by reading it. Every search below goes through here.
    """
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def job_if(block: str) -> str:
    """A job's own ``if:``, as written. Empty when it has none."""
    return " ".join(line.strip() for line in block.splitlines() if line.startswith("    if:"))


def job_needs(block: str) -> list[str]:
    for line in block.splitlines():
        if line.startswith("    needs:"):
            value = line.split(":", 1)[1]
            return value.replace("[", " ").replace("]", " ").replace(",", " ").split()
    return []


def steps(block: str) -> list[str]:
    """The job's steps, each as its own chunk of text."""
    found = re.search(r"^    steps:\n", block, re.M)
    if not found:
        return []
    kept = []
    for line in block[found.end() :].splitlines():
        if line.strip() and not line.startswith("      "):
            break
        kept.append(line)
    parts = re.split(r"(?m)^(?=      - )", "\n".join(kept))
    return [p for p in parts if p.lstrip().startswith("- ")]


def step_title(step: str) -> str:
    return step.strip().splitlines()[0].removeprefix("- ").strip()


def classifier_problems(where: str, body: str) -> list[str]:
    """Is the classifier taken from the base revision, and not from the checkout?"""
    text = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
    out = []
    if FROM_BASE not in text or RUN_BASE not in text:
        out.append(f"{where}: does not run the classifier from the base revision")
    if any(own in text for own in OWN_COPY):
        out.append(f"{where}: runs the pull request's own copy of the classifier")
    return out


def problems(texts: dict[str, str]) -> list[str]:
    """What is wrong with how the workflows read the decision; empty when nothing is."""
    out: list[str] = []

    for name, gated in JOB_GATED.items():
        blocks = jobs(texts.get(name, ""))
        if "changes" not in blocks:
            out.append(f"{name}: no `changes` job")
        else:
            out += classifier_problems(f"{name}:changes", blocks["changes"])
            decl = "docs_only: ${{ steps.decide.outputs.docs_only }}"
            if decl not in uncommented(blocks["changes"]):
                out.append(f"{name}:changes does not output docs_only")
        for job in sorted(gated):
            if job not in blocks:
                out.append(f"{name}: no job `{job}` to gate")
                continue
            block = blocks[job]
            if "changes" not in job_needs(block):
                out.append(f"{name}:{job} does not need `changes`")
            cond = job_if(block)
            if not cond.startswith("if: ${{ !cancelled() && "):
                out.append(
                    f"{name}:{job}: `if:` does not start with !cancelled(), so a failed"
                    " `changes` skips it"
                )
            if GATE not in cond:
                out.append(f"{name}:{job}: `if:` does not carry the documentation-only gate")

    for name, job in STEP_GATED.items():
        block = jobs(texts.get(name, "")).get(job)
        if block is None:
            out.append(f"{name}: no job `{job}`")
            continue
        if job_if(block):
            # A required check: any job-level condition is a way for it to skip, and a skipped
            # required check counts as passing.
            out.append(f"{name}:{job}: required, must have no job-level if")
        if job_needs(block):
            out.append(f"{name}:{job}: required, must not depend on a job that can fail or skip")
        all_steps = steps(block)
        code = [uncommented(step) for step in all_steps]
        found = [i for i, step in enumerate(code) if "id: decide" in step]
        seen = [i for i, step in enumerate(code) if INVENTORY in step]
        if not seen:
            out.append(
                f"{name}:{job}: no step runs the markdown inventory, so a path nobody has"
                " classified reads as light and nothing says so"
            )
        else:
            if re.search(r"^\s+if:", code[seen[0]], re.M):
                out.append(
                    f"{name}:{job}: the markdown inventory step is gated, so the change that adds"
                    " an unclassified path switches the guard off"
                )
            if found and seen[0] > found[0]:
                out.append(
                    f"{name}:{job}: the markdown inventory step runs after the decide step, where"
                    " every step must be gated"
                )
        if not found:
            out.append(f"{name}:{job}: no step decides whether the change is documentation-only")
            continue
        at = found[0]
        out += classifier_problems(f"{name}:{job} decide step", steps(block)[at])
        for i, step in enumerate(all_steps[at + 1 :], start=at + 1):
            if STEP_GATE in code[i]:
                continue
            title = step_title(step)
            if "steps.decide.outputs.docs_only" in code[i] and PR_ONLY not in code[i]:
                # Gated, but on the decision alone: a documentation-only PUSH to main skips it.
                out.append(
                    f"{name}:{job}: step {title!r} is gated without the pull-request-only"
                    " clause, so a push to main can skip it"
                )
            else:
                out.append(f"{name}:{job}: step {title!r} runs on a documentation-only change")

    for name, text in texts.items():
        for job, block in jobs(text).items():
            gated = job == "changes" or job in JOB_GATED.get(name, set())
            if not gated and "needs.changes" in uncommented(block):
                out.append(f"{name}:{job}: a job that is not gated reads the decision")

    for name, expected in ALL_JOBS.items():
        got = set(jobs(texts.get(name, "")))
        if got != expected:
            out.append(f"{name}: jobs are {sorted(got)}, expected {sorted(expected)}")

    for name, expected in UNGATED.items():
        got = set(jobs(texts.get(name, "")))
        if got != expected:
            out.append(f"{name}: ungated jobs are {sorted(got)}, expected {sorted(expected)}")

    return out


# --------------------------------------------------------------------------------------------- #
# The rules
# --------------------------------------------------------------------------------------------- #


def test_plain_documentation_is_light() -> None:
    for path in (
        "README.md",
        "CONTRIBUTING.md",
        "docs/index.md",
        "docs/SPEC.md",
        "docs/how-it-works.md",
        "docs/diagram.svg",
        "docs/img/flow.png",
        "docs/notes/a/b.md",
    ):
        assert cdo.classify(path)[0], path


def test_the_per_file_exception_list_is_empty_and_that_is_the_finding() -> None:
    """No markdown under docs/ is read by a check here (see the script's docstring for how that was
    derived). Asserted so the empty list is a recorded finding rather than something nobody filled
    in -- and so that adding such a path means changing this line too."""
    assert cdo.HEAVY_DOCS == ()


def test_markdown_where_it_may_be_a_fixture_a_template_or_part_of_an_image_is_heavy() -> None:
    for path in (
        "examples/files.read/NOTES.md",
        "images/box/README.md",
        "images/workflow/NOTES.md",
        "scripts/README.md",
        # A shipped runtime asset, the shape oaf-api has in src/oaf_api/m15_assistant/prompts/.
        "src/oaf_box/assistant_tools/prompts/en.md",
        "tests/fixtures/a.md",
    ):
        assert not cdo.classify(path)[0], path


def test_everything_else_is_heavy_wherever_it_sits() -> None:
    for path in (
        ".github/workflows/test.yml",
        "pyproject.toml",
        "uv.lock",
        "images/box/Dockerfile",
        "src/oaf_box/agent.py",
        "scripts/check_licences.py",
        # by extension: only .md anywhere, and .svg/.png under docs/, are light
        "docs/_config.yml",
        "docs/a.txt",
        "docs/a.json",
        "docs/a.py",
        "docs/Makefile",
        "docs/a.SVG",
        "docs/a.PNG",
        "docs/a.jpg",
        "README.MD",
        "docs.md.bak",
        "docsx/a.md.txt",
        "logo.svg",
        "assets/a.png",
    ):
        assert not cdo.classify(path)[0], path


def test_the_three_prose_templates_under_github_are_light() -> None:
    """`.github/` stays heavy; these three are carved out of it by exact path.

    Enumerated for THIS repository with `git ls-files .github`, not copied: the count is three
    here and four in oaf-kernel, so a shared list would have left one of its templates heavy.
    """
    assert cdo.LIGHT_DOCS == (
        ".github/pull_request_template.md",
        ".github/ISSUE_TEMPLATE/bug_report.md",
        ".github/ISSUE_TEMPLATE/feature_request.md",
    )
    for path in cdo.LIGHT_DOCS:
        assert cdo.classify(path)[0], path
    assert cdo.decide(list(cdo.LIGHT_DOCS))[0]


def test_every_allowlisted_template_actually_exists() -> None:
    """An entry for a path that is not there is the rot this whole guard is about.

    The duplicate template every repository deleted recently was `.github/PULL_REQUEST_TEMPLATE.md`
    -- the UPPER-CASE path -- so this allowlist would not have made those pull requests free, and
    it carries no entry for it. This test is what stops one being added once it is gone.
    """
    tracked = set(tracked_markdown())
    assert set(cdo.LIGHT_DOCS) <= tracked, sorted(set(cdo.LIGHT_DOCS) - tracked)


def test_the_allowlist_is_equality_and_not_a_prefix() -> None:
    """The discriminating spellings, because a `startswith` mutation of the allowlist survived in a
    sibling repository: none of its six near-miss fixtures could tell equality from prefix.

    `.mdx` is the sharpest: under a prefix match it is served as an allowlisted template before the
    extension rule ever runs, so it would read light while being neither markdown nor a template.
    """
    for path in (
        ".github/pull_request_template.mdx",
        ".github/pull_request_template.md.bak",
        ".github/ISSUE_TEMPLATE/bug_report.md.old",
        ".github/ISSUE_TEMPLATE/bug_report.mdx",
        ".github/pull_request_template.md.orig",
        # The upper-case twin is NOT allowlisted: it no longer exists in this repository.
        ".github/PULL_REQUEST_TEMPLATE.md",
        ".github/ISSUE_TEMPLATE/BUG_REPORT.md",
    ):
        assert not cdo.classify(path)[0], path
    # And the same discrimination where the inventory reads it.
    assert cdo.stray_markdown([".github/pull_request_template.md"]) == []


def test_a_heavy_entry_beats_the_allowlist() -> None:
    """HEAVY_DOCS is tested first, so if a check ever starts reading a template one line makes it
    heavy again and the allowlist does not have to change."""
    template = ".github/pull_request_template.md"
    assert cdo.classify(template)[0]
    was = cdo.HEAVY_DOCS
    try:
        cdo.HEAVY_DOCS = (*was, template)
        light, why = cdo.classify(template)
        assert not light
        assert "read by a check" in why, why
    finally:
        cdo.HEAVY_DOCS = was
    assert cdo.classify(template)[0], "the override leaked out of the test"


def test_a_prefix_is_a_directory_not_a_string_prefix() -> None:
    # `images-notes.md` is not under images/; `tests-plan.md` is not under tests/.
    assert cdo.classify("images-notes.md")[0]
    assert cdo.classify("tests-plan.md")[0]
    assert cdo.classify("scripts-wanted.md")[0]


#: The light-area rules live in the script, not here, because an UNGATED CI step runs them too
#: (`python3 -I scripts/ci_docs_only.py --inventory`). Two copies could disagree, and the copy CI
#: reads would be the one nobody tested.
LIGHT_MD_AREAS = cdo.LIGHT_MD_AREAS
in_a_light_area = cdo.in_a_light_area


def tracked_markdown() -> list[str]:
    done = subprocess.run(
        ["git", "ls-files", "-z", "*.md"], cwd=ROOT, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    found = [p for p in done.stdout.split("\0") if p]
    # A positive control: an instrument that found nothing would pass the sweep on nothing.
    assert len(found) > 5, found
    return found


def test_no_tracked_markdown_outside_the_light_areas_reads_as_light() -> None:
    assert cdo.stray_markdown(tracked_markdown()) == []


def test_the_sweep_can_fail() -> None:
    """The same filter over two planted paths, so a passing sweep means the filter looked.

    `src/.../prompts/en.md` is closed by the deny list and must NOT be reported.
    `prompts/system.md` is the fault this guard exists for: a markdown file in a top-level
    directory nobody has classified, which `*.md`-is-light-by-extension lets through.
    """
    planted = [*tracked_markdown(), "src/oaf_box/prompts/en.md", "prompts/system.md"]
    assert cdo.stray_markdown(planted) == ["prompts/system.md"]


def test_a_markdown_file_in_a_new_top_level_directory_reads_as_light() -> None:
    """The hole the inventory guard closes, stated plainly rather than left implied.

    This is NOT a defect in the rules: rule 1 of #698 is that markdown is light by extension, and
    an allowlist of light directories would make every new documentation directory heavy. The
    classifier stays light by default; the guard is what makes the new path visible.
    """
    assert cdo.classify("prompts/system.md")[0]
    assert cdo.stray_markdown(["prompts/system.md"]) == ["prompts/system.md"]


def test_one_heavy_path_makes_the_whole_change_heavy() -> None:
    docs = ["README.md", "docs/index.md"]
    assert cdo.decide(docs)[0]
    assert not cdo.decide([*docs, "pyproject.toml"])[0]
    assert not cdo.decide([*docs, "images/box/Dockerfile"])[0]
    assert not cdo.decide([*docs, "tests/fixtures/a.md"])[0]


def test_no_paths_is_not_documentation_only() -> None:
    assert not cdo.decide([])[0]


# --------------------------------------------------------------------------------------------- #
# The script, end to end against a throwaway repository
# --------------------------------------------------------------------------------------------- #


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@example.com",
            GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@example.com",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
        )
        env.pop("GITHUB_OUTPUT", None)
        self.env = env
        self.git("init", "-q", "-b", "main")
        self.commit({"pyproject.toml": "x\n", "docs/a.md": "a\n"})
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=self.path, env=self.env, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, files: dict[str, str]) -> str:
        for name, text in files.items():
            (self.path / name).parent.mkdir(parents=True, exist_ok=True)
            (self.path / name).write_text(text)
            self.git("add", name)
        self.git("commit", "-q", "-m", "c")
        return self.git("rev-parse", "HEAD")

    def run(self, *args: str, output: Path | None = None) -> str:
        env = dict(self.env)
        if output is not None:
            env["GITHUB_OUTPUT"] = str(output)
        done = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            cwd=self.path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.splitlines()[-1]

    def cli(self, *args: str) -> "subprocess.CompletedProcess[str]":
        """The script run in this repository, with its exit code kept rather than asserted."""
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            cwd=self.path,
            env=self.env,
            capture_output=True,
            text=True,
        )


def test_a_documentation_only_range_is_true_and_reaches_github_output(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    head = repo.commit({"docs/a.md": "b\n", "README.md": "c\n"})
    out = tmp_path / "out"
    assert repo.run(repo.base, head, output=out) == "docs_only=true"
    assert out.read_text() == "docs_only=true\n"


def test_a_range_touching_an_image_is_false(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    head = repo.commit({"docs/a.md": "b\n", "images/box/Dockerfile": "FROM scratch\n"})
    assert repo.run(repo.base, head) == "docs_only=false"


def test_a_rename_out_of_a_heavy_path_is_false(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    repo.git("mv", "pyproject.toml", "docs/pyproject.md")
    repo.git("commit", "-q", "-m", "mv")
    assert repo.run(repo.base, repo.git("rev-parse", "HEAD")) == "docs_only=false"


def test_the_base_is_the_merge_base_not_the_base_tip(tmp_path: Path) -> None:
    """main moves on with a heavy change after the branch is cut; the branch itself is docs only."""
    repo = Repo(tmp_path)
    repo.git("checkout", "-q", "-b", "topic")
    head = repo.commit({"docs/c.md": "c\n"})
    repo.git("checkout", "-q", "main")
    tip = repo.commit({"pyproject.toml": "moved\n"})
    # The precondition this test exists for, asserted rather than assumed: main really moved, and
    # with a HEAVY change, so a reader using the base TIP instead of the merge base would answer
    # false. Without these two lines the test would pass just as well on a main that never moved,
    # which is a fixture that quietly fails to create the state its name claims.
    assert tip != head
    assert repo.run(repo.base, tip) == "docs_only=false"
    assert repo.run(tip, head) == "docs_only=true"


def test_every_way_of_not_knowing_is_false(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    head = repo.commit({"docs/a.md": "b\n"})
    out = tmp_path / "out"
    cases: list[tuple[str, ...]] = [
        (),  # no arguments (a dispatch passes two empty ones)
        ("", ""),  # dispatch
        ("0" * 40, head),  # a new branch's push
        ("f" * 40, head),  # a base git does not have
        (repo.base, "not-a-sha"),  # a malformed head
        (head, head),  # an empty range
    ]
    for args in cases:
        assert repo.run(*args, output=out) == "docs_only=false", args
    assert out.read_text() == "docs_only=false\n" * len(cases)


def test_the_inventory_fails_on_a_new_top_level_markdown_directory(tmp_path: Path) -> None:
    """The fault the ungated step exists for, proven end to end on a throwaway tree.

    The classifier calls `prompts/system.md` LIGHT -- correctly, by rule 1 -- so on the pull
    request that adds it the gate would skip the suite and every gated guard with it. The
    inventory runs ungated, fails, and names the path.
    """
    repo = Repo(tmp_path)
    assert cdo.classify("prompts/system.md")[0], "the premise: the classifier calls it light"
    repo.commit({"prompts/system.md": "a runtime asset, not documentation\n"})
    done = repo.cli("--inventory")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "unclassified  prompts/system.md" in done.stdout
    assert "HEAVY_MD_DIRS" in done.stderr


def test_the_inventory_passes_on_a_tree_whose_markdown_is_all_classified(tmp_path: Path) -> None:
    repo = Repo(tmp_path)
    done = repo.cli("--inventory")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "0 unclassified" in done.stdout


def test_the_inventory_refuses_to_pass_when_it_could_not_look(tmp_path: Path) -> None:
    """An empty file list is this instrument failing, not a clean tree, so it is exit 2."""
    outside = tmp_path / "not-a-repository"
    outside.mkdir()
    done = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--inventory"],
        cwd=outside,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2, done.stdout + done.stderr


# --------------------------------------------------------------------------------------------- #
# The gate in the workflows
# --------------------------------------------------------------------------------------------- #


def test_the_workflows_have_no_problem() -> None:
    texts = read_workflows()
    assert texts, "no workflows read: the test would pass on nothing"
    assert problems(texts) == []


def test_no_uncertainty_path_can_cause_a_skip() -> None:
    """The three clauses that keep a crashed, empty or absent decision from skipping anything, and
    that leave a push to main ungated -- asserted on BOTH gate shapes, because they are two code
    paths and the step-level one shipped without the third clause."""
    texts = read_workflows()
    assert PR_ONLY in STEP_GATE
    for workflow, gated in JOB_GATED.items():
        for job in sorted(gated):
            gate = job_if(jobs(texts[workflow])[job])
            assert gate.startswith("if: ${{ !cancelled() && "), gate
            assert "needs.changes.outputs.docs_only != 'true'" in gate, gate
            assert PR_ONLY in gate, gate
    for workflow, job in STEP_GATED.items():
        block = jobs(texts[workflow])[job]
        every = [uncommented(s) for s in steps(block)]
        gated = [s for s in every if "steps.decide.outputs.docs_only" in s]
        assert len(gated) >= 8, len(gated)
        for gate in gated:
            assert STEP_GATE in gate, gate
        # And the required job reads its own step's output, so there is no job to crash or skip.
        assert not job_needs(block) and not job_if(block)


def planted(file: str, old: str, new: str) -> list[str]:
    """``problems`` over the whole set with one fault planted in one workflow."""
    texts = read_workflows()
    assert old in texts[file], f"could not plant: {old!r} not in {file}"
    texts[file] = texts[file].replace(old, new, 1)
    return problems(texts)


def test_it_reports_a_job_that_is_not_gated_reading_the_decision() -> None:
    """A light job must not read the answer: it always runs, and `needs.changes` would make it
    wait for -- and skip with -- the decision job."""
    got = planted(
        "ci.yml",
        "  validate:\n    name: Validate Repository Files\n",
        "  validate:\n    name: Validate Repository Files\n"
        "    if: ${{ needs.changes.outputs.docs_only != 'true' }}\n",
    )
    assert got == ["ci.yml:validate: a job that is not gated reads the decision"]


def test_it_reports_a_gated_job_that_dropped_the_gate() -> None:
    got = planted("image.yml", " && " + GATE, "")
    assert got == ["image.yml:diagnostic: `if:` does not carry the documentation-only gate"]


def test_it_reports_a_gated_job_that_dropped_cancelled() -> None:
    got = planted("image.yml", "if: ${{ !cancelled() && ", "if: ${{ ")
    assert got == [
        "image.yml:diagnostic: `if:` does not start with !cancelled(), so a failed `changes`"
        " skips it"
    ]


def test_it_reports_a_gated_job_that_dropped_the_dependency() -> None:
    got = planted("image.yml", "  diagnostic:\n    needs: changes\n", "  diagnostic:\n")
    assert got == ["image.yml:diagnostic does not need `changes`"]


def test_it_reports_the_classifier_run_from_the_pull_requests_own_copy() -> None:
    for file, where in (
        ("image.yml", "image.yml:changes"),
        ("test.yml", "test.yml:test decide step"),
    ):
        got = planted(
            file,
            'python3 -I "$cls" "$BASE" "$HEAD"',
            'python3 -I scripts/ci_docs_only.py "$BASE" "$HEAD"',
        )
        assert got == [
            f"{where}: does not run the classifier from the base revision",
            f"{where}: runs the pull request's own copy of the classifier",
        ]


def test_it_reports_a_step_gate_without_the_pull_request_only_clause() -> None:
    """The step-level path is its own code path and needs its own row.

    Without the clause a documentation-only PUSH to `main` skips the required job's work: `BASE` on
    a push is `github.event.before`, so the classifier answers a real range. Measured before the
    fix -- a push of one `docs/index.md` line answered `docs_only=true` and every step gate
    evaluated false.
    """
    got = planted("test.yml", STEP_GATE, "${{ steps.decide.outputs.docs_only != 'true' }}")
    assert len(got) == 1, got
    assert got[0].endswith(
        "is gated without the pull-request-only clause, so a push to main can skip it"
    ), got


def test_a_comment_is_not_mistaken_for_wiring() -> None:
    """Prose naming `needs.changes` in a light job is not that job reading the decision."""
    texts = read_workflows()
    header = "  validate:\n    name: Validate Repository Files\n"
    texts["ci.yml"] = texts["ci.yml"].replace(
        header,
        header + "    # This job deliberately does not read needs.changes.outputs.docs_only.\n",
        1,
    )
    block = jobs(texts["ci.yml"])["validate"]
    assert "needs.changes" in block, "the planted prose is not in the block"
    assert "needs.changes" not in uncommented(block), "uncommented() is not what makes it pass"
    assert problems(texts) == []


def test_it_reports_a_missing_decision_job() -> None:
    got = planted("image.yml", "\n  changes:\n", "\n  decide-later:\n")
    assert "image.yml: no `changes` job" in got


def test_it_reports_a_step_of_the_required_job_that_dropped_its_gate() -> None:
    got = planted(
        "test.yml",
        "- if: " + STEP_GATE + "\n        run: uv run pytest -q -rs",
        "- run: uv run pytest -q -rs",
    )
    assert got == [
        "test.yml:test: step 'run: uv run pytest -q -rs' runs on a documentation-only change"
    ]


#: The required job's header, where a planted fault adds a key it may not have.
REQUIRED_HEADER = "  test:\n    name: test\n"


def test_it_reports_a_job_level_condition_on_the_required_job() -> None:
    """A skipped required check counts as passing, so `test` may carry no job-level `if:` at all --
    not even `!cancelled()`. tests/test_ci_draft_gate.py makes the same demand for #70."""
    got = planted("test.yml", REQUIRED_HEADER, REQUIRED_HEADER + "    if: ${{ !cancelled() }}\n")
    assert got == ["test.yml:test: required, must have no job-level if"]


def test_it_reports_the_required_job_made_to_depend_on_another() -> None:
    got = planted("test.yml", REQUIRED_HEADER, REQUIRED_HEADER + "    needs: changes\n")
    assert got == ["test.yml:test: required, must not depend on a job that can fail or skip"]


def test_it_reports_the_decision_step_removed_from_the_required_job() -> None:
    got = planted("test.yml", "        id: decide\n", "")
    assert "test.yml:test: no step decides whether the change is documentation-only" in got


def test_it_reports_the_markdown_inventory_step_removed() -> None:
    got = planted("test.yml", INVENTORY_STEP, "")
    assert got == [
        "test.yml:test: no step runs the markdown inventory, so a path nobody has classified"
        " reads as light and nothing says so"
    ]


def test_it_reports_the_markdown_inventory_step_gated() -> None:
    """The fault this whole guard is about: gating the one step whose subject is the change the
    gate calls documentation-only."""
    gated = INVENTORY_STEP.replace(
        "        run: ",
        "        if: ${{ steps.decide.outputs.docs_only != 'true' }}\n        run: ",
    )
    got = planted("test.yml", INVENTORY_STEP, gated)
    assert got == [
        "test.yml:test: the markdown inventory step is gated, so the change that adds an"
        " unclassified path switches the guard off"
    ]


def test_it_reports_a_new_job_added_beside_the_gated_ones() -> None:
    got = planted(
        "image.yml",
        "\n  box:\n",
        "\n  extra:\n    runs-on: ubuntu-latest\n    steps:\n      - run: true\n\n  box:\n",
    )
    assert got == [
        "image.yml: jobs are ['box', 'changes', 'diagnostic', 'extra'],"
        " expected ['box', 'changes', 'diagnostic']"
    ]
