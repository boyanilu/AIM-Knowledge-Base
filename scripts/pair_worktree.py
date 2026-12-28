"""Create or verify the engine worktree paired with a linked AIM checkout."""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

BASE = "AIM-Knowledge-Base"
ENGINE = "AIM-Knowledge-Engine"


class PairError(RuntimeError):
    """The requested worktrees do not form a safe pair."""


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode:
        raise PairError(result.stderr.strip() or f"git {args[0]} failed in {root}")
    return result.stdout.rstrip("\n")


def repository(root: Path, project: str) -> tuple[str, list[Path]]:
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise PairError(f"Expected a repository root at {root}")
    slug = f"boyanilu/{project.lower()}"
    official = {
        f"https://github.com/{slug}",
        f"git@github.com:{slug}",
        f"ssh://git@github.com/{slug}",
    }
    remotes = git(root, "remote").splitlines()
    for remote in ("origin", "upstream"):
        if remote in remotes:
            url = git(root, "remote", "get-url", remote).lower().rstrip("/")
            if url.removesuffix(".git") in official:
                break
    else:
        raise PairError(f"Unexpected origin or upstream for {project} in {root}")

    # Git lists the primary checkout first. NUL separators preserve spaces and Unicode.
    entries = git(root, "worktree", "list", "--porcelain", "-z")
    return remote, [
        Path(s.removeprefix("worktree "))
        for s in entries.split("\0")
        if s.startswith("worktree ")
    ]


def pair(base: Path, engine_repo: Path | None = None, *, check: bool = False) -> Path:
    # A caller's Git environment must not redirect commands away from their -C paths.
    if any(
        key in os.environ
        for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
    ):
        raise PairError(
            "Clear Git directory and index overrides before pairing worktrees."
        )
    base = base.resolve()
    _, bases = repository(base, BASE)
    if base not in bases[1:] or not (base / ".git").is_file():
        raise PairError(
            "Run this in a linked Knowledge Base worktree, never the primary checkout."
        )
    branch = git(base, "branch", "--show-current")
    if not branch or branch.lower() in {"main", "dev"}:
        raise PairError(
            "Select a feature branch in the linked Knowledge Base worktree first."
        )

    repo = (engine_repo or bases[0].parent / ENGINE).resolve()
    remote, engines = repository(repo, ENGINE)
    target = base.parent / ENGINE
    if target.resolve() != target or any(
        target.is_relative_to(main) for main in (bases[0], engines[0])
    ):
        raise PairError(
            f"Refusing a redirected path or a target inside a primary checkout: {target}"
        )

    if not os.path.lexists(target):
        if check:
            raise PairError(f"Missing paired engine worktree: {target}")
        if target in engines or git(repo, "branch", "--list", branch):
            raise PairError(
                f"Engine path or branch already registered. Inspect git worktree list in {repo}."
            )
        git(
            repo,
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            remote,
            f"refs/heads/dev:refs/remotes/{remote}/dev",
        )
        git(
            repo,
            "worktree",
            "add",
            "--no-track",
            "-b",
            branch,
            str(target),
            f"refs/remotes/{remote}/dev",
        )
        _, engines = repository(repo, ENGINE)

    if target not in engines[1:] or not (target / ".git").is_file():
        raise PairError(f"Expected a linked worktree of {repo} at {target}")
    _, peers = repository(target, ENGINE)
    if peers[0] != engines[0] or git(target, "branch", "--show-current") != branch:
        raise PairError(
            f"Expected the paired engine worktree on branch {branch} at {target}"
        )
    if git(base, "branch", "--show-current") != branch:
        raise PairError(
            "Knowledge Base branch changed while pairing. Recheck both worktrees."
        )
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="verify only, without fetching or creating"
    )
    parser.add_argument(
        "--engine-repo", type=Path, help="engine clone to use as the Git source"
    )
    args = parser.parse_args()
    base = Path.cwd().resolve()
    try:
        target = pair(base, args.engine_repo, check=args.check)
        print(f"Branch: {git(base, 'branch', '--show-current')}")
        print(f"Knowledge Base: {base}")
        print(f"Engine: {target}")
    except (PairError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
