"""Tests for scripts/check_glossary_avoid.py."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "check_glossary_avoid", _ROOT / "scripts" / "check_glossary_avoid.py"
)
assert _SPEC is not None
assert _SPEC.loader is not None
check = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = check
_SPEC.loader.exec_module(check)


@pytest.fixture(autouse=True)
def _plain_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub Actions sets GITHUB_ACTIONS, which switches the output to annotations."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


GLOSSARY = """\
# Glossary

## Selling

**Daily Export Budget**:
The energy a sell may still export today.
_Avoid_: Daily export limit, Export cap

**Sell Window**:
A Market Window chosen for exporting.
_Avoid_: Export window, peak window, price window (alone)

**Consume Window**:
A Market Window chosen for consuming.
_Avoid_: Midday Sell Window, Sell Window

**Program**:
One of the inverter programs.
_Avoid_: Time slot, window A, Charge current (alone, ambiguous with the maximum current)

**Safety SOC Floor**:
The lowest SOC a program may target.
_Avoid_: Program SOC safety level

**Export window pair**:
Two export windows compared.
_Avoid_: Window tuple
"""


def _avoided() -> tuple[list, object]:
    return check.parse_glossary(GLOSSARY)


def _hits(text: str, *, lines: set[int] | None = None) -> list[str]:
    avoided, own = _avoided()
    return [
        f.matched for f in check.scan_text("docs/page.md", text, lines, avoided, own)
    ]


def test_split_terms_keeps_commas_inside_parentheses() -> None:
    raw = "Charge current (alone, ambiguous with Grid Charge Current), charge limit"
    assert check.split_terms(raw) == [
        "Charge current (alone, ambiguous with Grid Charge Current)",
        "charge limit",
    ]


def test_parse_glossary_skips_qualified_and_defined_terms() -> None:
    avoided, _own = _avoided()
    texts = {item.text for item in avoided}
    assert texts == {
        "Daily export limit",
        "Export cap",
        "Export window",
        "peak window",
        "Midday Sell Window",
        "Time slot",
        "window A",
        "Program SOC safety level",
        "Window tuple",
    }


def test_parse_glossary_names_the_entry_that_lists_each_term() -> None:
    avoided, _own = _avoided()
    by_text = {item.text: item.preferred for item in avoided}
    assert by_text["Export cap"] == ("Daily Export Budget",)
    assert by_text["Midday Sell Window"] == ("Consume Window",)
    assert by_text["Program SOC safety level"] == ("Safety SOC Floor",)


def test_parse_glossary_merges_entries_that_avoid_the_same_term() -> None:
    glossary = (
        "**One**:\nx\n_Avoid_: Time slot\n\n**Two**:\ny\n_Avoid_: time slot, other\n"
    )
    avoided, _own = check.parse_glossary(glossary)
    time_slot = next(item for item in avoided if item.text == "Time slot")
    assert time_slot.preferred == ("One", "Two")


@pytest.mark.parametrize(
    ("text", "matched"),
    [
        ("The daily export cap applies.", ["export cap"]),
        ("Leave empty to apply no Daily Export Cap", ["Export Cap"]),
        ("a Daily-export-limit of 5", ["Daily-export-limit"]),
        ("the export caps", ["export caps"]),
        ("two peak windows", ["peak windows"]),
        ("daily_export_cap_applied is set", []),
        ("a pre-export window", []),
        ("exportwindow", []),
        ("Daily Export Budget is applied", []),
    ],
)
def test_matches_whole_phrases_ignoring_case_hyphens_and_plurals(
    text: str, matched: list[str]
) -> None:
    assert _hits(text) == matched


def test_a_term_with_a_single_letter_word_is_matched_with_case() -> None:
    assert _hits("window A") == ["window A"]
    assert _hits("a window a user opens") == []


def test_ignores_code_spans_fenced_blocks_and_the_marker() -> None:
    text = "\n".join(
        [
            "Use `export cap` as the key",
            "```text",
            "export cap in a block",
            "```",
            "export cap here is skipped <!-- glossary-ok -->",
            "export cap here is reported",
        ]
    )
    assert _hits(text) == ["export cap"]
    avoided, own = _avoided()
    findings = check.scan_text("docs/page.md", text, None, avoided, own)
    assert [f.line for f in findings] == [6]


def test_ignores_an_avoided_word_inside_a_glossary_term() -> None:
    assert _hits("The Export window pair is compared") == []
    assert _hits("The export window is compared") == ["export window"]


def test_reports_an_avoided_phrase_that_contains_a_glossary_term() -> None:
    # "Sell Window" and "Program" are glossary terms; the longer phrases that contain
    # them are listed under _Avoid_ and must still be found.
    assert _hits("The Midday Sell Window starts at noon.") == ["Midday Sell Window"]
    assert _hits("Raise the Program SOC safety level first.") == [
        "Program SOC safety level"
    ]
    assert _hits("The Sell Window starts at noon.") == []
    assert _hits("Set the Program first.") == []


def test_reports_a_term_once_when_a_glossary_term_comes_first() -> None:
    text = "The Export window pair and an export window"
    assert _hits(text) == ["export window"]


def test_reports_each_term_once_per_line() -> None:
    assert _hits("export cap and again an export cap") == ["export cap"]


def test_scan_text_checks_only_the_requested_lines() -> None:
    text = "export cap\nfine\nexport cap"
    assert _hits(text, lines={3}) == ["export cap"]
    avoided, own = _avoided()
    findings = check.scan_text("docs/page.md", text, {3}, avoided, own)
    assert [f.line for f in findings] == [3]


def test_a_fence_that_starts_before_the_added_lines_still_hides_them() -> None:
    text = "```\nexport cap\n```\nexport cap"
    avoided, own = _avoided()
    findings = check.scan_text("docs/page.md", text, {2, 4}, avoided, own)
    assert [f.line for f in findings] == [4]


DIFF = """\
diff --git a/docs/page.md b/docs/page.md
index 1111111..2222222 100644
--- a/docs/page.md
+++ b/docs/page.md
@@ -3,0 +4,2 @@ context
+added one
+++ looks like a header but is content
@@ -10 +12 @@
--- looks like a header but is removed content
+replaced
@@ -20,2 +21,0 @@
-gone
-gone too
diff --git a/old.md b/old.md
deleted file mode 100644
--- a/old.md
+++ /dev/null
@@ -1 +0,0 @@
-bye
diff --git a/new.md b/new.md
new file mode 100644
--- /dev/null
+++ b/new.md
@@ -0,0 +1 @@
+hello
\\ No newline at end of file
"""


def test_added_line_numbers_follow_the_hunk_headers() -> None:
    assert check.added_line_numbers(DIFF) == {
        "docs/page.md": {4, 5, 12},
        "new.md": {1},
    }


def test_added_line_numbers_count_context_lines() -> None:
    diff = "+++ b/a.md\n@@ -1,3 +1,4 @@\n keep\n+new\n keep\n keep\n"
    assert check.added_line_numbers(diff) == {"a.md": {2}}


@pytest.mark.parametrize(
    ("path", "scanned"),
    [
        ("README.md", True),
        ("CHANGELOG.md", True),
        ("docs/Morning_Sell_Action.md", True),
        ("docs/adr/0006-x.md", True),
        ("specs/007-x/spec.md", True),
        ("custom_components/energy_optimizer/translations/en.json", True),
        ("docs/agents/pr-checks.md", False),
        ("GLOSSARY.md", False),
        ("AGENTS.md", False),
        ("CLAUDE.md", False),
        (".github/copilot-instructions.md", False),
        ("tests/test_x.py", False),
        ("custom_components/energy_optimizer/const.py", False),
    ],
)
def test_is_scanned(path: str, scanned: bool) -> None:
    assert check.is_scanned(path) is scanned


def _project(tmp_path: Path, page: str = "fine\nthe daily export cap\n") -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "GLOSSARY.md").write_text(GLOSSARY, encoding="utf-8")
    (tmp_path / "docs" / "page.md").write_text(page, encoding="utf-8")
    return tmp_path


def _diff_adding(path: str, *numbers: int) -> str:
    body = "".join(f"@@ -0,0 +{number} @@\n+x\n" for number in numbers)
    return f"--- a/{path}\n+++ b/{path}\n{body}"


def test_main_warns_but_exits_zero_by_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _project(tmp_path)
    diff = tmp_path / "change.diff"
    diff.write_text(_diff_adding("docs/page.md", 2), encoding="utf-8")

    code = check.main(["--root", str(root), "--diff-file", str(diff)])

    out = capsys.readouterr().out
    assert code == 0
    assert 'docs/page.md:2: "export cap" is listed under _Avoid_' in out
    assert 'use "Daily Export Budget"' in out
    assert "glossary: 1 warning(s)" in out


def test_main_strict_exits_one_on_a_finding(tmp_path: Path) -> None:
    root = _project(tmp_path)
    diff = tmp_path / "change.diff"
    diff.write_text(_diff_adding("docs/page.md", 2), encoding="utf-8")

    assert check.main(["--root", str(root), "--diff-file", str(diff), "--strict"]) == 1


def test_main_is_quiet_when_the_added_lines_are_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _project(tmp_path)
    diff = tmp_path / "change.diff"
    diff.write_text(_diff_adding("docs/page.md", 1), encoding="utf-8")

    code = check.main(["--root", str(root), "--diff-file", str(diff), "--strict"])

    assert code == 0
    assert "glossary: 0 warning(s)" in capsys.readouterr().out


def test_main_skips_files_it_does_not_cover(tmp_path: Path) -> None:
    root = _project(tmp_path)
    (root / "AGENTS.md").write_text("the export cap\n", encoding="utf-8")
    diff = tmp_path / "change.diff"
    diff.write_text(_diff_adding("AGENTS.md", 1), encoding="utf-8")

    assert check.main(["--root", str(root), "--diff-file", str(diff), "--strict"]) == 0


def test_main_emits_github_annotations(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    root = _project(tmp_path)
    diff = tmp_path / "change.diff"
    diff.write_text(_diff_adding("docs/page.md", 2), encoding="utf-8")

    check.main(["--root", str(root), "--diff-file", str(diff)])

    first = capsys.readouterr().out.splitlines()[0]
    assert first.startswith("::warning file=docs/page.md,line=2,title=Glossary::")


def test_main_exits_two_when_the_glossary_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = check.main(
        ["--root", str(tmp_path), "--diff-file", str(tmp_path / "x.diff")]
    )

    assert code == 2
    assert "cannot read" in capsys.readouterr().err


def test_main_exits_two_when_the_diff_file_is_missing(tmp_path: Path) -> None:
    root = _project(tmp_path)

    assert (
        check.main(["--root", str(root), "--diff-file", str(tmp_path / "x.diff")]) == 2
    )


def test_all_mode_reads_whole_files_and_skips_dot_directories(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _project(tmp_path)
    (root / ".venv" / "docs").mkdir(parents=True)
    (root / ".venv" / "docs" / "hidden.md").write_text("export cap\n", encoding="utf-8")

    code = check.main(["--root", str(root), "--all", "--strict"])

    out = capsys.readouterr().out
    assert code == 1
    assert "docs/page.md:2:" in out
    assert ".venv" not in out


def test_the_real_glossary_parses_into_avoided_terms() -> None:
    glossary = (_ROOT / "GLOSSARY.md").read_text(encoding="utf-8")
    avoided, own = check.parse_glossary(glossary)
    by_text = {item.text.casefold(): item.preferred for item in avoided}

    assert len(avoided) > 20
    assert own is not None
    assert by_text["daily export limit"] == ("Daily Export Budget",)


def test_review_finding_would_have_been_caught() -> None:
    # The glossary once listed "Export cap" while a changelog line, and two UI
    # strings, still said "daily export cap"; the identifier keeps its "cap".
    avoided, own = _avoided()
    text = "\n".join(
        [
            "Leave empty to apply no daily export cap.",
            '"daily_export_cap_applied": false',
        ]
    )
    findings = check.scan_text(
        "custom_components/x/translations/en.json", text, None, avoided, own
    )
    assert [(f.line, f.matched) for f in findings] == [(1, "export cap")]


class _Done:
    """The parts of subprocess.CompletedProcess that the script reads."""

    def __init__(self, returncode: int, stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout


def test_git_command_uses_git_when_it_can_open_the_repo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(check.subprocess, "run", lambda *_a, **_k: _Done(0))

    assert check._git_command(tmp_path) == ("git", "-C", str(tmp_path))


def test_git_command_falls_back_to_git_exe_for_a_windows_made_worktree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def run(command: list[str], **_kwargs: object) -> _Done:
        if command[0] == "git":
            return _Done(128)
        assert command[:2] == ["/usr/bin/wslpath", "-w"]
        return _Done(0, "C:\\repo\n")

    monkeypatch.setattr(check.subprocess, "run", run)
    monkeypatch.setattr(
        check.shutil,
        "which",
        {"git.exe": "/mnt/c/git.exe", "wslpath": "/usr/bin/wslpath"}.get,
    )

    assert check._git_command(tmp_path) == ("/mnt/c/git.exe", "-C", "C:\\repo")


def test_git_command_gives_up_without_a_usable_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(check.subprocess, "run", lambda *_a, **_k: _Done(128))
    monkeypatch.setattr(check.shutil, "which", lambda _name: None)

    with pytest.raises(check.GitError):
        check._git_command(tmp_path)


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_default_mode_reads_the_change_and_new_files_from_git(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            [
                "git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t.test",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
        )

    root = _project(tmp_path, page="old export cap line\nclean\n")
    git("init", "-b", "main")
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "-m", "base")
    git("switch", "-c", "topic")
    (root / "docs" / "page.md").write_text(
        "old export cap line\nclean\nnew export cap line\n", encoding="utf-8"
    )
    (root / "docs" / "fresh.md").write_text("another export window\n", encoding="utf-8")

    code = check.main(["--root", str(root), "--base", "main", "--strict"])

    out = capsys.readouterr().out
    assert code == 1
    assert "docs/page.md:3:" in out
    assert "docs/page.md:1:" not in out
    assert "docs/fresh.md:1:" in out
