"""Cut the next release: date the `[Unreleased]` changelog section, commit,
annotated tag, push.

`CHANGELOG.md` is written by hand as the changes land; this only promotes
its `[Unreleased]` section to a versioned one. git-cliff computes the
version from the commit subjects and, in `--dry-run`, lists the commits
since the last tag beside the section so an unwritten change stands out.
The tag is the version — nothing in the tree carries the number — so
creating the tag is what makes a release.

Exit codes: 0 released (with --dry-run: would release) · 1 nothing to
release · 2 could not release, or released only in part — the message
names what was done.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BRANCH = "main"
CHANGELOG = "CHANGELOG.md"
VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
UNRELEASED = "## [Unreleased]\n"


class ReleaseError(Exception):
    """The release could not be made or finished; the message says what
    it left behind."""


def promote_unreleased(
    text: str, version: str, date: dt.date
) -> tuple[str, str]:
    """Date the `[Unreleased]` section as `version`, open a fresh empty one.

    :return: the new changelog text and the promoted section (heading
        excluded), for the tag message.
    :raises ReleaseError: when the section is missing or holds no entry.
    """
    start = text.find(UNRELEASED)
    if start < 0:
        raise ReleaseError(f"{CHANGELOG} has no `{UNRELEASED.strip()}`")
    body_start = start + len(UNRELEASED)
    end = text.find("\n## [", body_start)
    end = len(text) if end < 0 else end + 1
    section = text[body_start:end].strip("\n")
    if not re.search(r"^- ", section, re.MULTILINE):
        raise ReleaseError(f"`{UNRELEASED.strip()}` has no entries")
    heading = f"## [{version}] - {date.isoformat()}\n"
    new = text[:start] + UNRELEASED + "\n" + heading + text[body_start:]
    return new, section


def _run(*args: str, timeout: int = 60) -> str:
    try:
        out = subprocess.run(
            args, cwd=REPO, capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReleaseError(f"`{' '.join(args)}` could not run — {exc}") from exc
    if out.returncode != 0:
        raise ReleaseError(f"`{' '.join(args)}` failed: {out.stderr.strip()}")
    return out.stdout.strip()


def _git(*args: str, timeout: int = 60) -> str:
    return _run("git", "-C", str(REPO), *args, timeout=timeout)


def _cliff(*args: str) -> str:
    exe = shutil.which("git-cliff")
    if exe is None:
        raise ReleaseError("git-cliff is not on PATH")
    return _run(exe, "--config", str(REPO / "cliff.toml"), *args)


@contextlib.contextmanager
def _message_file(text: str) -> Iterator[str]:
    """A scratch file for `-F`, never `-m`: a message through `-m` gets
    shell-expanded."""
    fd, path = tempfile.mkstemp(suffix=".txt", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        yield path
    finally:
        os.unlink(path)


def current_tag() -> str | None:
    out = subprocess.run(
        [
            "git",
            "-C",
            str(REPO),
            "describe",
            "--tags",
            "--abbrev=0",
            "--match",
            "[0-9]*",
        ],
        capture_output=True,
        text=True,
    )
    return out.stdout.strip() or None


def _next_version(version: str | None) -> str:
    branch = _git("symbolic-ref", "--short", "-q", "HEAD")
    if branch != BRANCH:
        raise ReleaseError(
            f"releases are cut from `{BRANCH}`, HEAD is on `{branch}`"
        )
    new = version or _cliff("--bumped-version").splitlines()[-1].strip()
    if not VERSION_RE.fullmatch(new):
        raise ReleaseError(f"{new!r} is not an X.Y.Z version")
    if _git("tag", "--list", new):
        raise ReleaseError(f"tag {new} already exists — nothing changed")
    return new


def release(*, dry_run: bool, push: bool, version: str | None) -> int:
    tag = current_tag()
    new = _next_version(version)
    # A dry run previews the working copy on purpose: write entries, look,
    # then land them. The real cut commits only what is already landed.
    dirty = _git("status", "--porcelain", "--", CHANGELOG)
    if dirty and not dry_run:
        raise ReleaseError(
            f"{CHANGELOG} has uncommitted changes (`{dirty}`) — land or"
            " discard them first"
        )

    path = REPO / CHANGELOG
    before = path.read_text(encoding="utf-8")
    try:
        after, section = promote_unreleased(before, new, dt.date.today())
    except ReleaseError as exc:
        print(f"release: nothing to release — {exc}")
        return 1

    if dry_run:
        commits = _cliff("--unreleased", "--strip", "all")
        print(
            f"release: would cut {new} from {tag or 'the first commit'}"
            f"\n\n{section}\n\n--- commits since {tag}, per git-cliff;"
            f" a user-facing one missing above needs an entry ---\n\n"
            f"{commits}"
        )
        return 0

    path.write_text(after, encoding="utf-8")
    subject = f"docs: changelog for {new}"
    try:
        with _message_file(f"{subject}\n") as msg:
            _git("commit", "-F", msg, "--", CHANGELOG)
        sha = _git("rev-parse", "HEAD")
    except ReleaseError as exc:
        path.write_text(before, encoding="utf-8")
        raise ReleaseError(
            f"{exc} — {CHANGELOG} restored, nothing changed"
        ) from exc

    try:
        with _message_file(f"annotation-hub {new}\n\n{section}\n") as msg:
            _git("tag", "-a", "--cleanup=whitespace", "-F", msg, new, sha)
    except ReleaseError as exc:
        raise ReleaseError(
            f"committed {sha[:7]} `{subject}` but could NOT tag it — {exc}."
            " Tag by hand"
            f" (`git tag -a {new} {sha[:7]}`) or revert that commit"
        ) from exc

    done = [
        f"release: {new}",
        f"   committed {sha[:7]}  {subject}",
        f"   tagged    {new}",
    ]
    retry = f"git push --atomic origin {BRANCH} {new}"
    if not push:
        print(
            "\n".join(
                [*done, f"   NOT pushed (--no-push) — publish with: {retry}"]
            )
        )
        return 0
    try:
        _git("push", "--atomic", "origin", BRANCH, new, timeout=180)
    except ReleaseError as exc:
        print(
            "\n".join([*done, f"   push FAILED — {exc}", f"   retry: {retry}"])
        )
        return 2
    print("\n".join([*done, f"   pushed    {BRANCH} + {new}"]))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="release", description="Cut the next annotation-hub release."
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="print the section and the commits it should cover; change"
        " nothing",
    )
    p.add_argument(
        "--no-push",
        action="store_true",
        help="commit and tag only; print the push command",
    )
    p.add_argument(
        "--version",
        metavar="X.Y.Z",
        help="override the version git-cliff computes",
    )
    args = p.parse_args(argv)
    try:
        return release(
            dry_run=args.dry_run, push=not args.no_push, version=args.version
        )
    except ReleaseError as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
