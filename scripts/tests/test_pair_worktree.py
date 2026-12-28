"""Exercise two real Git repositories with a local fetch and no network."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.pair_worktree import BASE, ENGINE, PairError, git, pair

TOPIC = "fix/paired-edits"


class WorktreePairTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="AIM pair ")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.base = root / BASE
        self.engine = root / ENGINE
        self.task = root / "任务 01" / BASE
        self.target = self.task.parent / ENGINE
        for repo in (self.base, self.engine):
            repo.mkdir()
            git(repo, "init", "-q", "-b", "dev")
            git(repo, "config", "core.hooksPath", os.devnull)
            git(repo, "config", "protocol.allow", "never")
            git(repo, "config", "protocol.file.allow", "always")
            git(
                repo,
                "remote",
                "add",
                "origin",
                f"https://github.com/boyanilu/{repo.name}.git",
            )
            (repo / "tracked").write_text(repo.name)
            git(repo, "add", "tracked")
            git(
                repo,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "fixture",
                "--no-gpg-sign",
            )
            git(repo, "switch", "-c", "fix/unrelated")
            (repo / "tracked").write_text("work in progress")
        git(self.base, "worktree", "add", "-q", "-b", TOPIC, str(self.task), "dev")

    def local_fetch(self, root, *args):
        if args[0] == "fetch":
            args = tuple(
                str(self.engine) if arg in {"origin", "upstream"} else arg
                for arg in args
            )
        return git(root, *args)

    def test_create_from_dev_and_reuse_without_switching_or_resetting(self):
        with patch("scripts.pair_worktree.git", self.local_fetch):
            self.assertEqual(pair(self.task), self.target)
        self.assertEqual(git(self.target, "branch", "--show-current"), TOPIC)
        self.assertEqual(
            git(self.target, "rev-parse", "HEAD"), git(self.engine, "rev-parse", "dev")
        )
        (self.target / "tracked").write_text("engine edits")
        self.assertEqual(pair(self.task), self.target)
        self.assertEqual(pair(self.task, check=True), self.target)
        self.assertEqual((self.target / "tracked").read_text(), "engine edits")
        for repo in (self.base, self.engine):
            self.assertEqual(git(repo, "branch", "--show-current"), "fix/unrelated")
            self.assertEqual((repo / "tracked").read_text(), "work in progress")

    def test_check_never_creates_and_primary_is_never_a_target(self):
        with self.assertRaisesRegex(PairError, "Missing paired"):
            pair(self.task, check=True)
        self.assertFalse(self.target.exists())
        with self.assertRaisesRegex(PairError, "linked Knowledge Base"):
            pair(self.base)
        other = self.base.parent / "another-base-tree"
        git(self.base, "worktree", "add", "-q", "-b", "topic", str(other), "dev")
        with self.assertRaisesRegex(PairError, "primary checkout"):
            pair(other)

    def test_branch_already_in_use_and_mismatched_sibling(self):
        git(self.engine, "branch", "-m", TOPIC)
        with self.assertRaisesRegex(PairError, "already registered"):
            pair(self.task)
        self.assertFalse(self.target.exists())
        git(
            self.engine, "worktree", "add", "-q", "-b", "other", str(self.target), "dev"
        )
        with self.assertRaisesRegex(PairError, "paired engine worktree on branch"):
            pair(self.task)
        self.assertEqual(git(self.target, "branch", "--show-current"), "other")

    def test_wrong_origin_and_unrelated_directory(self):
        self.target.mkdir()
        (self.target / "notes").write_text("keep")
        with self.assertRaisesRegex(PairError, "Expected a linked worktree"):
            pair(self.task)
        self.assertEqual((self.target / "notes").read_text(), "keep")
        git(self.engine, "remote", "set-url", "origin", "https://example.org/other.git")
        with self.assertRaisesRegex(PairError, "Unexpected origin"):
            pair(self.task)

    def test_fork_uses_upstream_and_checks_the_selected_clone(self):
        fork = self.engine.parent / "separate clone"
        git(self.engine, "clone", "-q", "--no-hardlinks", str(self.engine), str(fork))
        git(fork, "config", "core.hooksPath", os.devnull)
        git(fork, "config", "protocol.allow", "never")
        git(fork, "config", "protocol.file.allow", "always")
        for repo, project in ((self.base, BASE), (fork, ENGINE)):
            git(
                repo,
                "remote",
                "set-url",
                "origin",
                f"https://github.com/fork/{project}",
            )
            git(
                repo,
                "remote",
                "add",
                "upstream",
                f"git@github.com:boyanilu/{project}.git",
            )
        with patch("scripts.pair_worktree.git", self.local_fetch):
            self.assertEqual(pair(self.task, fork), self.target)
        self.assertEqual(
            git(fork, "rev-parse", "upstream/dev"),
            git(self.target, "rev-parse", "HEAD"),
        )
        self.assertEqual(pair(self.task, fork, check=True), self.target)
        with self.assertRaisesRegex(PairError, "Expected a linked worktree"):
            pair(self.task, check=True)

    def test_git_overrides_cannot_redirect_the_pair_to_a_primary_checkout(self):
        script = Path(__file__).resolve().parents[1] / "pair_worktree.py"
        result = subprocess.run(
            [sys.executable, str(script), "--check"],
            cwd=self.task,
            env={**os.environ, "GIT_WORK_TREE": str(self.engine)},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("overrides", result.stderr)
        self.assertFalse(self.target.exists())

    def test_detached_or_protected_branch(self):
        git(self.task, "switch", "--detach")
        for name in ("", "dev", "main"):
            if name == "dev":
                git(self.task, "switch", name)
            elif name == "main":
                git(self.task, "switch", "-c", name)
            with self.assertRaisesRegex(PairError, "feature branch"):
                pair(self.task)
        self.assertFalse(self.target.exists())
