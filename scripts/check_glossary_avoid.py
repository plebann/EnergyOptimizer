#!/usr/bin/env python3
"""Warn when added documentation text uses a word that GLOSSARY.md says to avoid.

The glossary is the project's vocabulary. Each entry ends with an ``_Avoid_:`` line that
names words not to use for that concept. This check reads those lines and warns about
the words in the prose a change adds, so a reviewer does not have to find them by eye.

What it checks:

* Only the lines a change adds (``git diff`` against the merge base, working tree
  included, new untracked files in full), in the project's own prose: README.md,
  CHANGELOG.md, docs/**/*.md (not docs/agents/), specs/**/*.md and
  custom_components/*/translations/*.json. GLOSSARY.md itself is never checked.
* Whole words or phrases, ignoring case; a space may also be written as a hyphen, and a
  plural "s" is allowed. Text inside backticks and fenced code blocks is ignored.
* Terms the glossary lists with a qualifier ("price window (alone)") and terms it also
  defines as an entry of its own ("Consume Window") are skipped: they need judgement,
  not a pattern. A term with a single-letter word ("window A") is matched with case.
* A hit that lies inside one of the glossary's own terms is not reported ("export window"
  in "Export window pair"); a longer avoided phrase that contains a defined term is
  ("Midday Sell Window" contains "Sell Window").
* A line that contains ``glossary-ok`` is skipped.

It exits 0 when it warns, so it can start as a warning; ``--strict`` exits 1 instead.
In GitHub Actions each finding is printed as a ``::warning`` annotation.

Examples:
    python scripts/check_glossary_avoid.py                  # added lines vs origin/main
    python scripts/check_glossary_avoid.py --base origin/main --strict
    python scripts/check_glossary_avoid.py --all            # every checked file in full
    python scripts/check_glossary_avoid.py --diff-file my.diff   # no git needed
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

INCLUDE = (
    "README.md",
    "CHANGELOG.md",
    "docs/*.md",
    "specs/*.md",
    "custom_components/*/translations/*.json",
)
EXCLUDE = ("docs/agents/*",)
MARKER = "glossary-ok"

_ENTRY = re.compile(r"^\*\*(?P<term>[^*]+)\*\*:\s*$")
_AVOID = re.compile(r"^_Avoid_:\s*(?P<terms>.+?)\s*$")
_HUNK = re.compile(r"^@@ -\d+(?:,(?P<old>\d+))? \+(?P<start>\d+)(?:,(?P<new>\d+))? @@")
_FENCE = re.compile(r"^\s*(?:```|~~~)")
_CODE_SPAN = re.compile(r"`[^`\n]*`")


class GitError(Exception):
    """git could not produce the diff."""


@dataclass(frozen=True)
class Avoided:
    """A word the glossary says not to use, and the glossary terms to use instead."""

    text: str
    preferred: tuple[str, ...]
    pattern: re.Pattern[str]


@dataclass(frozen=True)
class Finding:
    """One use of an avoided word."""

    path: str
    line: int
    matched: str
    avoided: Avoided

    def message(self) -> str:
        use = " or ".join(f'"{term}"' for term in self.avoided.preferred)
        return f'"{self.matched}" is listed under _Avoid_ in GLOSSARY.md; use {use}'


def split_terms(raw: str) -> list[str]:
    """Split an ``_Avoid_`` line on the commas that are not inside parentheses."""
    terms: list[str] = []
    current: list[str] = []
    depth = 0
    for char in raw:
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            terms.append("".join(current))
            current = []
        else:
            current.append(char)
    terms.append("".join(current))
    return [term.strip() for term in terms if term.strip()]


def _phrase(term: str) -> str:
    words = [re.escape(word) for word in re.split(r"[\s-]+", term.strip()) if word]
    return r"[\s-]+".join(words)


def _term_pattern(term: str) -> re.Pattern[str]:
    words = re.split(r"[\s-]+", term.strip())
    single_letter = any(len(word) == 1 and word.isalpha() for word in words)
    flags = 0 if single_letter else re.IGNORECASE
    return re.compile(rf"(?<![\w-]){_phrase(term)}s?(?![\w-])", flags)


def parse_glossary(text: str) -> tuple[list[Avoided], re.Pattern[str] | None]:
    """Return the avoided words and a pattern for the glossary's own terms."""
    defined: list[str] = []
    listed: dict[str, tuple[str, list[str]]] = {}
    current = ""
    for line in text.splitlines():
        if entry := _ENTRY.match(line):
            current = entry["term"].strip()
            defined.append(current)
        elif avoid := _AVOID.match(line):
            for term in split_terms(avoid["terms"]):
                if "(" in term:
                    continue
                listed.setdefault(term.casefold(), (term, []))[1].append(current)
    defined_keys = {term.casefold() for term in defined}
    avoided = [
        Avoided(term, tuple(dict.fromkeys(preferred)), _term_pattern(term))
        for key, (term, preferred) in listed.items()
        if key not in defined_keys
    ]
    if not defined:
        return avoided, None
    ordered = sorted(defined, key=len, reverse=True)
    own = "|".join(_phrase(term) for term in ordered)
    return avoided, re.compile(rf"(?<![\w-])(?:{own})(?![\w-])", re.IGNORECASE)


def added_line_numbers(diff: str) -> dict[str, set[int]]:
    """Map each file in a unified diff to the new-file line numbers it adds."""
    added: dict[str, set[int]] = {}
    path: str | None = None
    new_line = old_left = new_left = 0
    for raw in diff.splitlines():
        if old_left > 0 or new_left > 0:
            if raw.startswith("+"):
                if path is not None:
                    added.setdefault(path, set()).add(new_line)
                new_line += 1
                new_left -= 1
            elif raw.startswith("-"):
                old_left -= 1
            elif raw.startswith(" "):
                new_line += 1
                old_left -= 1
                new_left -= 1
            continue
        if raw.startswith("+++ "):
            target = raw[4:].split("\t", 1)[0].strip()
            path = None if target == "/dev/null" else target.removeprefix("b/")
        elif hunk := _HUNK.match(raw):
            new_line = int(hunk["start"])
            old_left = int(hunk["old"]) if hunk["old"] is not None else 1
            new_left = int(hunk["new"]) if hunk["new"] is not None else 1
    return added


def is_scanned(path: str) -> bool:
    """Whether a repo-relative path is project prose that this check covers."""
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in INCLUDE) and not any(
        fnmatch.fnmatchcase(path, pattern) for pattern in EXCLUDE
    )


def scan_text(
    path: str,
    text: str,
    lines: set[int] | None,
    avoided: Sequence[Avoided],
    own_terms: re.Pattern[str] | None = None,
) -> list[Finding]:
    """Find avoided words in ``text``; ``lines`` limits the check to those numbers."""
    findings: list[Finding] = []
    in_fence = False
    for number, line in enumerate(text.splitlines(), start=1):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence or MARKER in line or (lines is not None and number not in lines):
            continue
        prose = _CODE_SPAN.sub(lambda span: " " * len(span.group()), line)
        own_spans = (
            [term.span() for term in own_terms.finditer(prose)] if own_terms else []
        )
        for item in avoided:
            for match in item.pattern.finditer(prose):
                start, end = match.span()
                if not any(
                    begin <= start and end <= finish for begin, finish in own_spans
                ):
                    findings.append(Finding(path, number, match.group(), item))
                    break
    return sorted(
        findings, key=lambda finding: (finding.line, finding.matched.casefold())
    )


def all_scanned_files(root: Path) -> list[str]:
    """Every checked file under ``root``, skipping dot directories."""
    found: list[str] = []
    for directory, subdirectories, files in root.walk():
        subdirectories[:] = [
            name for name in subdirectories if not name.startswith(".")
        ]
        for name in files:
            relative = (directory / name).relative_to(root).as_posix()
            if is_scanned(relative):
                found.append(relative)
    return sorted(found)


def _git_command(root: Path) -> tuple[str, ...]:
    """git for ``root``, or Windows git.exe when WSL's git cannot open the worktree.

    A worktree that Windows git created has a .git file with a Windows path, which the
    git inside WSL cannot follow; git.exe, started through WSL interop, can.
    """
    probe = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--git-dir"],
        capture_output=True,
        check=False,
    )
    if probe.returncode == 0:
        return ("git", "-C", str(root))
    git_exe, wslpath = shutil.which("git.exe"), shutil.which("wslpath")
    if git_exe and wslpath:
        windows = subprocess.run(
            [wslpath, "-w", str(root)], capture_output=True, text=True, check=False
        ).stdout.strip()
        if windows:
            return (git_exe, "-C", windows)
    raise GitError(f"git cannot open {root}")


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        [*_git_command(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout


def git_diff(root: Path, base: str) -> str:
    """The change since the merge base with ``base``, as a zero-context diff."""
    merge_base = _git(root, "merge-base", base, "HEAD").strip()
    return _git(root, "diff", "-U0", "--no-color", "--no-ext-diff", merge_base)


def untracked_files(root: Path) -> list[str]:
    return _git(root, "ls-files", "--others", "--exclude-standard").splitlines()


def _escape(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def report(findings: Sequence[Finding]) -> None:
    annotate = os.environ.get("GITHUB_ACTIONS") == "true"
    for finding in findings:
        if annotate:
            location = f"file={_escape(finding.path)},line={finding.line}"
            print(f"::warning {location},title=Glossary::{_escape(finding.message())}")
        else:
            print(f"{finding.path}:{finding.line}: {finding.message()}")


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Warn about GLOSSARY.md _Avoid_ words in added documentation text."
    )
    parser.add_argument("--base", default="origin/main", help="compare with this ref")
    parser.add_argument(
        "--diff-file", type=Path, help="read this unified diff, skip git"
    )
    parser.add_argument("--glossary", type=Path, help="default: GLOSSARY.md in --root")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="default: cwd")
    parser.add_argument("--all", action="store_true", help="check whole files")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any finding")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    args = _arguments(argv)
    root = args.root.resolve()
    glossary_path = args.glossary or root / "GLOSSARY.md"
    try:
        glossary = glossary_path.read_text(encoding="utf-8")
    except OSError as error:
        print(f"glossary: cannot read {glossary_path}: {error}", file=sys.stderr)
        return 2
    avoided, own_terms = parse_glossary(glossary)

    targets: dict[str, set[int] | None]
    if args.all:
        targets = dict.fromkeys(all_scanned_files(root))
    else:
        try:
            diff = (
                args.diff_file.read_text(encoding="utf-8")
                if args.diff_file
                else git_diff(root, args.base)
            )
            untracked = [] if args.diff_file else untracked_files(root)
        except (OSError, GitError) as error:
            print(
                f"glossary: cannot read the change ({error}); pass --diff-file",
                file=sys.stderr,
            )
            return 2
        targets = {
            path: lines
            for path, lines in added_line_numbers(diff).items()
            if is_scanned(path)
        }
        targets.update(dict.fromkeys(path for path in untracked if is_scanned(path)))

    findings: list[Finding] = []
    for path, lines in sorted(targets.items()):
        try:
            text = (root / path).read_text(encoding="utf-8")
        except OSError:
            continue
        findings.extend(scan_text(path, text, lines, avoided, own_terms))
    report(findings)
    print(
        f"glossary: {len(findings)} warning(s) in {len(targets)} checked file(s), "
        f"{len(avoided)} avoided term(s)"
    )
    return 1 if findings and args.strict else 0


if __name__ == "__main__":
    sys.exit(main())
