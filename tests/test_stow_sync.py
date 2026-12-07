#!/usr/bin/env python3
"""Unit tests for the Stow Sync backend.

All tests use real ``git`` against throwaway repositories created under a
temporary directory, never the owner's real dotfiles repos. The git
environment is isolated from the host's global config, identity and hooks.
"""

from __future__ import annotations

import copy
import errno
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import stow_sync as ss  # noqa: E402


# --------------------------------------------------------------------------
# git test environment and helpers (pattern from gladimdim.config-sync tests)
# --------------------------------------------------------------------------


def git_test_env() -> dict[str, str]:
    """Isolate test git from the host's global config, identity and hooks."""
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
        env=git_test_env(),
    )


def init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        check=True,
        capture_output=True,
        env=git_test_env(),
    )
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    # Fixed permissions, so a test never depends on the host umask: the verdict
    # rule for owner-only files must be exercised on purpose, never by accident.
    os.chmod(path, 0o644)


def write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.chmod(path, 0o644)


def porcelain_bytes(repo: Path) -> bytes:
    """Real bytes of ``git status --porcelain=v2 --branch -z`` for a repo."""
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "status",
            "--porcelain=v2",
            "--branch",
            "-z",
            "--untracked-files=all",
        ],
        capture_output=True,
        check=True,
        env=git_test_env(),
    )
    return result.stdout


FIXTURES = Path(__file__).resolve().parent / "fixtures"


def stow_apply(repo: Path, target: Path, package: str) -> subprocess.CompletedProcess[str]:
    """Run a real ``stow`` for ``package`` from ``repo`` into ``target``.

    ``HOME`` is the caller's (patched) environment so stow never reads a real
    ``~/.stowrc``.
    """
    return subprocess.run(
        ["stow", "-v", "-d", str(repo), "-t", str(target), package],
        capture_output=True,
        text=True,
        check=True,
        env=os.environ.copy(),
    )


def make_bare_and_clone(root: Path) -> tuple[Path, Path]:
    """Create a bare remote and a clone tracking it; return (bare, work)."""
    bare = root / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(bare)],
        check=True,
        capture_output=True,
        env=git_test_env(),
    )
    work = root / "work"
    subprocess.run(
        ["git", "clone", str(bare), str(work)],
        check=True,
        capture_output=True,
        env=git_test_env(),
    )
    git(work, "config", "user.name", "Test")
    git(work, "config", "user.email", "test@example.com")
    return bare, work


class TempHome:
    """Temporary HOME/TMPDIR with a temp root for throwaway repos."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="stow-sync-test-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def close(self) -> None:
        self._tmp.cleanup()

    def __enter__(self) -> "TempHome":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# --------------------------------------------------------------------------
# T1 Config
# --------------------------------------------------------------------------


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_missing_file_creates_defaults(self) -> None:
        path = self.env.home / ".config" / "stow-sync" / "config.json"
        self.assertFalse(path.exists())
        config = ss.load_config()
        self.assertTrue(path.exists())
        self.assertEqual(config["version"], 1)
        self.assertEqual(config["fetch_minutes"], 15)
        self.assertEqual(config["refresh_minutes"], 5)
        self.assertEqual(config["notify_after_hours"], 0)
        self.assertEqual(len(config["repos"]), 2)
        self.assertEqual(config["repos"][1]["packages"], ["walls"])
        self.assertEqual(config["repos"][0]["packages"], "auto")
        self.assertIn(str(self.env.home / ".config" / "*"), config["watch"])
        self.assertTrue(any("BraveSoftware" in p for p in config["ignore"]))

    def test_created_file_keeps_tilde_defaults_on_disk(self) -> None:
        path = self.env.home / ".config" / "stow-sync" / "config.json"
        ss.load_config()
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["repos"][0]["path"], "~/.dotfiles")
        self.assertEqual(raw["repos"][0]["target"], "~")

    def test_existing_file_is_not_overwritten(self) -> None:
        path = self.env.home / "custom" / "config.json"
        path.parent.mkdir(parents=True)
        custom = {
            "version": 1,
            "repos": [{"path": "~/mine", "target": "~", "packages": ["p"]}],
            "watch": [],
            "ignore": [],
            "fetch_minutes": 99,
            "refresh_minutes": 1,
            "notify_after_hours": 3,
        }
        path.write_text(json.dumps(custom), encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        config = ss.load_config(str(path))
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual(config["fetch_minutes"], 99)

    def test_config_path_flag_expands_and_overrides_home(self) -> None:
        path = self.env.root / "elsewhere.json"
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "repos": [{"path": "~/x", "target": "~/t", "packages": "auto"}],
                    "watch": ["~/w"],
                    "ignore": ["~/i"],
                    "fetch_minutes": 15,
                    "refresh_minutes": 5,
                    "notify_after_hours": 0,
                }
            ),
            encoding="utf-8",
        )
        config = ss.load_config(str(path))
        self.assertEqual(config["repos"][0]["path"], str(self.env.home / "x"))
        self.assertEqual(config["repos"][0]["target"], str(self.env.home / "t"))
        self.assertEqual(config["watch"], [str(self.env.home / "w")])
        self.assertEqual(config["ignore"], [str(self.env.home / "i")])

    def test_expand_path_and_to_tilde(self) -> None:
        self.assertEqual(ss.expand_path("~/a/b"), str(self.env.home / "a" / "b"))
        self.assertEqual(ss.to_tilde(str(self.env.home / ".dotfiles")), "~/.dotfiles")
        self.assertEqual(ss.to_tilde(str(self.env.home)), "~")
        self.assertEqual(ss.to_tilde("/etc/hosts"), "/etc/hosts")


# --------------------------------------------------------------------------
# T2 Package auto-detection
# --------------------------------------------------------------------------


class DetectPackagesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self.repo = self.env.root / "repo"

    def test_returns_dirs_skips_dotdirs_and_files(self) -> None:
        for name in ("fish", "nvim", ".git", "notes"):
            (self.repo / name).mkdir(parents=True)
        write(self.repo / "README.md", "x\n")
        write(self.repo / "fish" / ".config", "x\n")
        self.assertEqual(ss.detect_packages(str(self.repo)), ["fish", "notes", "nvim"])

    def test_skips_package_that_ignores_everything(self) -> None:
        (self.repo / "fish").mkdir(parents=True)
        (self.repo / "odd").mkdir(parents=True)
        write(self.repo / "odd" / ".stow-local-ignore", ".*\n")
        self.assertEqual(ss.detect_packages(str(self.repo)), ["fish"])

    def test_keeps_package_with_partial_ignore_and_ignore_comments(self) -> None:
        (self.repo / "fish").mkdir(parents=True)
        write(self.repo / "fish" / ".stow-local-ignore", "# comment\n\nREADME.*\n")
        (self.repo / "zen").mkdir(parents=True)
        write(self.repo / "zen" / ".stow-local-ignore", "# only a comment\n")
        self.assertEqual(ss.detect_packages(str(self.repo)), ["fish", "zen"])

    def test_missing_repo_returns_empty(self) -> None:
        self.assertEqual(ss.detect_packages(str(self.repo / "nope")), [])


# --------------------------------------------------------------------------
# T3 Bounded runner
# --------------------------------------------------------------------------


class RunBoundedTests(unittest.TestCase):
    def test_success_captures_output(self) -> None:
        result = ss.run_bounded([sys.executable, "-c", "print('hello')"], timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"hello", result.stdout)

    def test_stdin_is_forwarded(self) -> None:
        result = ss.run_bounded(
            [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"],
            timeout=10,
            stdin="payload",
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"payload")

    def test_timeout_raises_timeout_expired(self) -> None:
        with self.assertRaises(subprocess.TimeoutExpired):
            ss.run_bounded(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                timeout=0.3,
            )

    def test_output_overflow_stops_group_and_flags(self) -> None:
        command = [
            sys.executable,
            "-c",
            "import sys, time; sys.stdout.write('x' * 500000); sys.stdout.flush(); time.sleep(30)",
        ]
        started = __import__("time").monotonic()
        result = ss.run_bounded(command, timeout=20, max_output=1000)
        elapsed = __import__("time").monotonic() - started
        self.assertLess(elapsed, 10, "overflow must stop the child, not wait for the timeout")
        self.assertNotEqual(result.returncode, 0)
        self.assertLessEqual(len(result.stdout), 1000)
        self.assertIn(b"truncated", result.stderr)


# --------------------------------------------------------------------------
# T4 git runner
# --------------------------------------------------------------------------


class GitRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)

    def test_git_env_is_safe_and_noninteractive(self) -> None:
        env = ss.git_env()
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_ASKPASS"], "true")
        self.assertEqual(env["GIT_SSH_COMMAND"], "ssh -oBatchMode=yes")
        self.assertEqual(env["LC_ALL"], "C")

    def test_build_git_argv_with_repo(self) -> None:
        argv = ss.build_git_argv("/tmp/repo", ["status"])
        self.assertEqual(
            argv,
            [
                "git",
                "-C",
                "/tmp/repo",
                "-c",
                "core.hooksPath=",
                "-c",
                "color.ui=false",
                "status",
            ],
        )

    def test_build_git_argv_without_repo(self) -> None:
        argv = ss.build_git_argv(None, ["version"])
        self.assertEqual(
            argv,
            ["git", "-c", "core.hooksPath=", "-c", "color.ui=false", "version"],
        )

    def test_run_git_runs_real_git_in_a_repo(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "init")
        result = ss.run_git(repo, ["rev-parse", "--is-inside-work-tree"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), b"true")


# --------------------------------------------------------------------------
# T5 porcelain v2 -z parser
# --------------------------------------------------------------------------


class PorcelainParserTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)

    def test_branch_upstream_ahead(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        write(work / "b.txt", "b\n")
        commit_all(work, "c2")
        parsed = ss.parse_porcelain_v2(porcelain_bytes(work))
        self.assertEqual(parsed["branch"], "main")
        self.assertFalse(parsed["detached"])
        self.assertEqual(parsed["upstream"], "origin/main")
        self.assertEqual(parsed["ahead"], 1)
        self.assertEqual(parsed["behind"], 0)

    def test_behind(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        other = self.env.root / "other"
        subprocess.run(
            ["git", "clone", str(bare), str(other)], check=True, capture_output=True, env=git_test_env()
        )
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        write(other / "b.txt", "b\n")
        commit_all(other, "c2")
        git(other, "push", "-q", "origin", "main")
        git(work, "fetch", "-q", "origin")
        parsed = ss.parse_porcelain_v2(porcelain_bytes(work))
        self.assertEqual(parsed["ahead"], 0)
        self.assertEqual(parsed["behind"], 1)

    def test_changes_untracked_and_paths_with_spaces(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "normal.txt", "a\n")
        write(repo / "with space.txt", "b\n")
        commit_all(repo, "c1")
        git(repo, "mv", "normal.txt", "renamed.txt")
        write(repo / "with space.txt", "changed\n")
        write(repo / "untracked.txt", "u\n")
        write(repo / "sub" / "inside.txt", "x\n")
        parsed = ss.parse_porcelain_v2(porcelain_bytes(repo))

        changes = {entry["path"]: entry for entry in parsed["changes"]}
        self.assertIn("renamed.txt", changes)
        self.assertIn("with space.txt", changes)
        self.assertEqual(changes["renamed.txt"]["x"], "R")
        self.assertEqual(changes["renamed.txt"]["kind"], "renamed")
        self.assertEqual(changes["with space.txt"]["y"], "M")
        self.assertEqual(changes["with space.txt"]["kind"], "modified")
        self.assertEqual(changes["renamed.txt"]["package"], "renamed.txt")

        untracked = {entry["path"] for entry in parsed["untracked"]}
        self.assertEqual(untracked, {"untracked.txt", "sub/inside.txt"})
        self.assertNotIn("normal.txt", changes, "original rename path must be consumed, not emitted")

    def test_package_is_first_path_segment(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "fish" / ".config" / "fish" / "config.fish", "x\n")
        commit_all(repo, "c1")
        write(repo / "fish" / ".config" / "fish" / "config.fish", "y\n")
        parsed = ss.parse_porcelain_v2(porcelain_bytes(repo))
        self.assertEqual(parsed["changes"][0]["package"], "fish")

    def test_unmerged_entry(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "conflict.txt", "base\n")
        commit_all(repo, "base")
        git(repo, "checkout", "-q", "-b", "feature")
        write(repo / "conflict.txt", "feature\n")
        commit_all(repo, "feature")
        git(repo, "checkout", "-q", "main")
        write(repo / "conflict.txt", "main\n")
        commit_all(repo, "main")
        git(repo, "merge", "feature", check=False)
        parsed = ss.parse_porcelain_v2(porcelain_bytes(repo))
        self.assertEqual(len(parsed["changes"]), 1)
        entry = parsed["changes"][0]
        self.assertEqual(entry["path"], "conflict.txt")
        self.assertEqual(entry["kind"], "unmerged")
        self.assertEqual((entry["x"], entry["y"]), ("U", "U"))

    def test_detached_head(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        git(repo, "checkout", "-q", "--detach", "HEAD")
        parsed = ss.parse_porcelain_v2(porcelain_bytes(repo))
        self.assertTrue(parsed["detached"])
        self.assertEqual(parsed["branch"], "(detached)")
        self.assertEqual(parsed["upstream"], "")

    def test_no_upstream(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        parsed = ss.parse_porcelain_v2(porcelain_bytes(repo))
        self.assertEqual(parsed["branch"], "main")
        self.assertEqual(parsed["upstream"], "")
        self.assertEqual(parsed["ahead"], 0)
        self.assertEqual(parsed["behind"], 0)


# --------------------------------------------------------------------------
# T7 state precedence
# --------------------------------------------------------------------------


def state_args(**overrides):
    base = {
        "exists": True,
        "operation": None,
        "detached": False,
        "upstream": "origin/main",
        "ahead": 0,
        "behind": 0,
        "changes": [],
        "untracked": [],
    }
    base.update(overrides)
    return base


class ComputeStateTests(unittest.TestCase):
    def test_missing_wins_over_everything(self) -> None:
        args = state_args(exists=False, operation="merge", detached=True, changes=[{"path": "x"}])
        self.assertEqual(ss.compute_state(**args), "missing")

    def test_operation_wins_over_detached_and_dirty(self) -> None:
        args = state_args(operation="rebase", detached=True, changes=[{"path": "x"}])
        self.assertEqual(ss.compute_state(**args), "operation")

    def test_detached(self) -> None:
        self.assertEqual(ss.compute_state(**state_args(detached=True, upstream="")), "detached")

    def test_no_upstream(self) -> None:
        self.assertEqual(ss.compute_state(**state_args(upstream="")), "no-upstream")

    def test_diverged(self) -> None:
        self.assertEqual(ss.compute_state(**state_args(ahead=2, behind=1)), "diverged")

    def test_diverged_wins_over_dirty(self) -> None:
        args = state_args(ahead=2, behind=1, changes=[{"path": "x"}])
        self.assertEqual(ss.compute_state(**args), "diverged")

    def test_dirty_from_changes(self) -> None:
        self.assertEqual(ss.compute_state(**state_args(changes=[{"path": "x"}])), "dirty")

    def test_dirty_from_untracked(self) -> None:
        self.assertEqual(ss.compute_state(**state_args(untracked=[{"path": "x"}])), "dirty")

    def test_ahead(self) -> None:
        self.assertEqual(ss.compute_state(**state_args(ahead=1)), "ahead")

    def test_behind(self) -> None:
        self.assertEqual(ss.compute_state(**state_args(behind=1)), "behind")

    def test_clean(self) -> None:
        self.assertEqual(ss.compute_state(**state_args()), "clean")


class DetectOperationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self.repo = self.env.root / "repo"

    def _base_conflict_repo(self) -> None:
        init_repo(self.repo)
        write(self.repo / "conflict.txt", "base\n")
        commit_all(self.repo, "base")
        git(self.repo, "checkout", "-q", "-b", "feature")
        write(self.repo / "conflict.txt", "feature\n")
        commit_all(self.repo, "feature")
        git(self.repo, "checkout", "-q", "main")
        write(self.repo / "conflict.txt", "main\n")
        commit_all(self.repo, "main")

    def test_clean_repo_has_no_operation(self) -> None:
        init_repo(self.repo)
        write(self.repo / "a.txt", "a\n")
        commit_all(self.repo, "c1")
        self.assertIsNone(ss.detect_operation(str(self.repo)))

    def test_detects_merge(self) -> None:
        self._base_conflict_repo()
        git(self.repo, "merge", "feature", check=False)
        self.assertEqual(ss.detect_operation(str(self.repo)), "merge")

    def test_detects_rebase(self) -> None:
        init_repo(self.repo)
        write(self.repo / "conflict.txt", "base\n")
        commit_all(self.repo, "base")
        git(self.repo, "checkout", "-q", "-b", "feature")
        write(self.repo / "conflict.txt", "feature\n")
        commit_all(self.repo, "feature")
        git(self.repo, "checkout", "-q", "main")
        write(self.repo / "conflict.txt", "main\n")
        commit_all(self.repo, "main")
        git(self.repo, "rebase", "feature", check=False)
        self.assertEqual(ss.detect_operation(str(self.repo)), "rebase")

    def test_detects_cherry_pick(self) -> None:
        self._base_conflict_repo()
        git(self.repo, "cherry-pick", "feature", check=False)
        self.assertEqual(ss.detect_operation(str(self.repo)), "cherry-pick")


# --------------------------------------------------------------------------
# T9/T10 Stow health (real stow 2.4.1 in a temp HOME)
# --------------------------------------------------------------------------


class StowHealthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.repo = self.home / ".dotfiles"

    def _write_package(self) -> None:
        write(self.repo / "mypkg" / ".config" / "app" / "conf", "hello\n")
        write(self.repo / "mypkg" / ".config" / "app" / "keep", "keep\n")

    def _anti_fold(self) -> None:
        # A real sibling dir forces stow to link files individually instead of
        # folding the whole tree into one directory symlink.
        write(self.home / ".config" / "app" / "sibling", "s\n")

    def test_stow_dry_run_reports_to_stderr_with_empty_stdout(self) -> None:
        self._write_package()
        self._anti_fold()
        result = ss.stow_dry_run(str(self.repo), str(self.home), "mypkg")
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"LINK: .config/app/conf", result.stderr)

    def test_pending_link_shape_and_tilde_paths(self) -> None:
        self._write_package()
        self._anti_fold()
        health = ss.package_health(str(self.repo), str(self.home), "mypkg")
        self.assertEqual(health["name"], "mypkg")
        self.assertEqual(health["health"], "pending")
        self.assertEqual(health["conflicts"], [])
        self.assertEqual(health["dangling"], [])
        self.assertEqual(
            health["pending_links"],
            [
                {"target": "~/.config/app/conf", "source": "~/.dotfiles/mypkg/.config/app/conf"},
                {"target": "~/.config/app/keep", "source": "~/.dotfiles/mypkg/.config/app/keep"},
            ],
        )

    def test_fully_stowed_package_is_ok(self) -> None:
        self._write_package()
        self._anti_fold()
        stow_apply(self.repo, self.home, "mypkg")
        health = ss.package_health(str(self.repo), str(self.home), "mypkg")
        self.assertEqual(health["health"], "ok")
        self.assertEqual(health["pending_links"], [])
        self.assertEqual(health["conflicts"], [])
        self.assertEqual(health["dangling"], [])

    def test_real_file_in_the_way_is_a_conflict(self) -> None:
        self._write_package()
        os.remove(self.repo / "mypkg" / ".config" / "app" / "keep")
        self._anti_fold()
        write(self.home / ".config" / "app" / "conf", "real\n")
        health = ss.package_health(str(self.repo), str(self.home), "mypkg")
        self.assertEqual(health["health"], "conflicts")
        self.assertEqual(health["pending_links"], [])
        self.assertEqual(len(health["conflicts"]), 1)
        conflict = health["conflicts"][0]
        self.assertEqual(conflict["target"], "~/.config/app/conf")
        self.assertEqual(conflict["source"], "~/.dotfiles/mypkg/.config/app/conf")
        self.assertTrue(
            conflict["message"].startswith(
                "cannot stow .dotfiles/mypkg/.config/app/conf over existing target "
                ".config/app/conf since neither a link nor a directory and --adopt not specified"
            ),
            conflict["message"],
        )

    def test_dangling_link_is_detected_from_the_filesystem(self) -> None:
        self._write_package()
        self._anti_fold()
        stow_apply(self.repo, self.home, "mypkg")
        os.remove(self.repo / "mypkg" / ".config" / "app" / "conf")
        # stow's own dry run does not report the dangling link at all
        dry = ss.stow_dry_run(str(self.repo), str(self.home), "mypkg")
        self.assertNotIn(b"LINK:", dry.stderr)
        health = ss.package_health(str(self.repo), str(self.home), "mypkg")
        self.assertEqual(health["health"], "dangling")
        self.assertEqual(health["pending_links"], [])
        self.assertEqual(health["conflicts"], [])
        self.assertEqual(
            health["dangling"],
            [{"target": "~/.config/app/conf", "source": "~/.dotfiles/mypkg/.config/app/conf"}],
        )

    def test_health_precedence_conflicts_beat_pending(self) -> None:
        self._write_package()
        os.remove(self.repo / "mypkg" / ".config" / "app" / "keep")
        self._anti_fold()
        write(self.home / ".config" / "app" / "conf", "real\n")  # conflict
        write(self.repo / "mypkg" / ".config" / "app" / "new", "new\n")  # pending
        health = ss.package_health(str(self.repo), str(self.home), "mypkg")
        self.assertEqual(len(health["conflicts"]), 1)
        self.assertEqual(len(health["pending_links"]), 1)
        self.assertEqual(health["health"], "conflicts")

    def test_health_precedence_dangling_beats_pending(self) -> None:
        self._write_package()
        self._anti_fold()
        stow_apply(self.repo, self.home, "mypkg")
        os.remove(self.repo / "mypkg" / ".config" / "app" / "keep")  # dangling
        write(self.repo / "mypkg" / ".config" / "app" / "added", "added\n")  # pending
        health = ss.package_health(str(self.repo), str(self.home), "mypkg")
        self.assertEqual(len(health["dangling"]), 1)
        self.assertEqual(len(health["pending_links"]), 1)
        self.assertEqual(health["health"], "dangling")


class ConflictFixtureTests(unittest.TestCase):
    def test_pinned_fixture_parses_real_stow_wording(self) -> None:
        fixture = (FIXTURES / "stow_conflict_stderr.txt").read_text(encoding="utf-8")
        self.assertIn("would cause conflicts:", fixture)
        self.assertIn("neither a link nor a directory and --adopt not specified", fixture)
        self.assertIn("All operations aborted.", fixture)
        target_dir = "/tmp/target"
        conflicts = ss.parse_conflicts(fixture, target_dir)
        self.assertEqual(len(conflicts), 1)
        conflict = conflicts[0]
        self.assertEqual(ss.to_tilde(conflict["target"]), ss.to_tilde(os.path.join(target_dir, ".config/app/conf")))
        self.assertEqual(
            ss.to_tilde(conflict["source"]),
            ss.to_tilde(os.path.normpath(os.path.join(target_dir, "../crepo/mypkg/.config/app/conf"))),
        )
        self.assertEqual(
            conflict["message"],
            "cannot stow ../crepo/mypkg/.config/app/conf over existing target "
            ".config/app/conf since neither a link nor a directory and --adopt not specified",
        )

    def test_pinned_not_owned_fixture_parses_real_stow_wording(self) -> None:
        fixture = (FIXTURES / "stow_conflict_not_owned_stderr.txt").read_text(encoding="utf-8")
        self.assertIn("existing target is not owned by stow", fixture)
        target_dir = "/tmp/target"
        entries = ss.parse_conflict_entries(fixture, target_dir)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["form"], "not-owned")
        self.assertEqual(entries[0]["target_abs"], os.path.join(target_dir, ".config/app/conf"))
        self.assertEqual(entries[0]["source_abs"], "")
        self.assertEqual(
            entries[0]["message"], "existing target is not owned by stow: .config/app/conf"
        )


# --------------------------------------------------------------------------
# T11 Candidates (README section 5.3)
# --------------------------------------------------------------------------


class CandidateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.repo = self.home / ".dotfiles"

    def _candidates(self, watch, ignore=None, repos=None):
        config = {
            "repos": repos or [],
            "watch": watch,
            "ignore": ignore or [],
        }
        return ss.compute_candidates(config)

    def test_plain_watch_dir_children_are_watched(self) -> None:
        write(self.home / ".local" / "bin" / "tool", "#!/bin/sh\n")
        write(self.home / ".local" / "bin" / "other", "x\n")
        candidates = self._candidates(["~/.local/bin"])
        by_path = {c["path"]: c for c in candidates}
        self.assertEqual(set(by_path), {"~/.local/bin/tool", "~/.local/bin/other"})
        for candidate in by_path.values():
            self.assertEqual(candidate["group"], "watched")
            self.assertEqual(candidate["type"], "file")

    def test_glob_matches_are_group_other(self) -> None:
        write(self.home / ".config" / "foo.conf", "x\n")
        write(self.home / ".config" / "kitty" / "kitty.conf", "k\n")
        candidates = self._candidates(["~/.config/*"])
        by_path = {c["path"]: c for c in candidates}
        self.assertEqual(set(by_path), {"~/.config/foo.conf", "~/.config/kitty"})
        self.assertEqual(by_path["~/.config/foo.conf"]["group"], "other")
        self.assertEqual(by_path["~/.config/foo.conf"]["type"], "file")
        self.assertEqual(by_path["~/.config/kitty"]["group"], "other")
        self.assertEqual(by_path["~/.config/kitty"]["type"], "dir")

    def test_ignore_glob_skips_matching_children(self) -> None:
        write(self.home / ".config" / "systemd" / "user" / "app.service", "x\n")
        write(self.home / ".config" / "systemd" / "user" / "foo.wants" / "x", "x\n")
        candidates = self._candidates(
            ["~/.config/systemd/user"],
            ignore=["~/.config/systemd/user/*.wants"],
        )
        self.assertEqual([c["path"] for c in candidates], ["~/.config/systemd/user/app.service"])

    def test_git_checkout_directory_is_not_a_candidate(self) -> None:
        # Finding 95: an app checkout with its own .git is not a new config.
        write(self.home / ".config" / "app" / ".git" / "HEAD", "ref: refs/heads/main\n")
        write(self.home / ".config" / "app" / "main.js", "x\n")
        write(self.home / ".config" / "real.conf", "x\n")
        candidates = self._candidates(["~/.config/*"])
        self.assertEqual([c["path"] for c in candidates], ["~/.config/real.conf"])

    def test_suggest_package_only_on_a_real_name_match(self) -> None:
        # Finding 94: an unrelated stowed sibling must not produce a guess.
        write(self.repo / "ai-tools" / ".local" / "bin" / "ai-tools-check", "#!/bin/sh\n")
        write(self.home / ".local" / "bin" / "other-tool", "#!/bin/sh\n")
        stow_apply(self.repo, self.home, "ai-tools")
        repos = [{"path": str(self.repo), "target": str(self.home), "packages": ["ai-tools"]}]
        by_path = {c["path"]: c for c in self._candidates(["~/.local/bin"], repos=repos)}
        self.assertEqual(by_path["~/.local/bin/other-tool"]["suggested_package"], "")
        write(self.home / ".local" / "bin" / "ai-tools-extra", "#!/bin/sh\n")
        by2 = {c["path"]: c for c in self._candidates(["~/.local/bin"], repos=repos)}
        self.assertEqual(by2["~/.local/bin/ai-tools-extra"]["suggested_package"], "ai-tools")

    def test_directory_candidate_still_suggests_its_basename(self) -> None:
        write(self.home / ".config" / "stow-sync" / "config.json", "{}\n")
        by_path = {c["path"]: c for c in self._candidates(["~/.config/*"])}
        self.assertEqual(by_path["~/.config/stow-sync"]["suggested_package"], "stow-sync")

    def test_credential_paths_are_flagged_and_not_badged(self) -> None:
        # Finding 94: credential dirs are never suggested for adoption and stay
        # out of the badge.
        write(self.home / ".config" / "gh" / "hosts.yml", "x\n")
        write(self.home / ".config" / "Bitwarden" / "data.json", "x\n")
        write(self.home / ".config" / "newtool.conf", "x\n")
        candidates = self._candidates(["~/.config/*"])
        by_path = {c["path"]: c for c in candidates}
        self.assertTrue(by_path["~/.config/gh"]["credential"])
        self.assertEqual(by_path["~/.config/gh"]["suggested_package"], "")
        self.assertTrue(by_path["~/.config/Bitwarden"]["credential"])
        self.assertFalse(by_path["~/.config/newtool.conf"]["credential"])
        self.assertEqual(ss.compute_badge(candidates), 1)

    def test_symlink_into_repo_is_not_a_candidate(self) -> None:
        write(self.repo / "ai-tools" / ".config" / "systemd" / "user" / "ai-tools-check.timer", "t\n")
        # real file first so stow links the .timer individually (no tree folding)
        write(self.home / ".config" / "systemd" / "user" / "other.service", "x\n")
        stow_apply(self.repo, self.home, "ai-tools")
        candidates = self._candidates(
            ["~/.config/systemd/user"],
            repos=[{"path": str(self.repo), "target": str(self.home), "packages": ["ai-tools"]}],
        )
        self.assertEqual([c["path"] for c in candidates], ["~/.config/systemd/user/other.service"])

    def test_candidate_inside_stowed_directory_is_skipped(self) -> None:
        write(self.repo / "mycfg" / ".config" / "myapp" / "settings", "s\n")
        # Home has no .config yet, so stow folds the whole tree into one symlink.
        stow_apply(self.repo, self.home, "mycfg")
        self.assertTrue(os.path.islink(self.home / ".config"))
        candidates = self._candidates(
            ["~/.config/*"],
            repos=[{"path": str(self.repo), "target": str(self.home), "packages": ["mycfg"]}],
        )
        self.assertEqual(candidates, [])

    def test_badge_counts_unknown_candidates(self) -> None:
        candidates = [
            {"group": "watched", "known": False},
            {"group": "other", "known": True},
            {"group": "other", "known": False},
        ]
        self.assertEqual(ss.compute_badge(candidates), 2)

    def test_sibling_package_suggestion_requires_a_name_match(self) -> None:
        # Finding 94: an unrelated stowed sibling no longer produces a guess.
        write(self.repo / "ai-tools" / ".config" / "systemd" / "user" / "ai-tools-check.timer", "t\n")
        write(self.home / ".config" / "systemd" / "user" / "ai-tools-extra.timer", "x\n")
        write(self.home / ".config" / "systemd" / "user" / "easyeffects.service", "x\n")
        stow_apply(self.repo, self.home, "ai-tools")
        repos = [{"path": str(self.repo), "target": str(self.home), "packages": ["ai-tools"]}]
        by_path = {c["path"]: c for c in self._candidates(["~/.config/systemd/user"], repos=repos)}
        self.assertEqual(by_path["~/.config/systemd/user/ai-tools-extra.timer"]["suggested_package"], "ai-tools")
        self.assertEqual(by_path["~/.config/systemd/user/easyeffects.service"]["suggested_package"], "")

    def test_file_without_a_real_match_has_no_suggestion(self) -> None:
        # Finding 94: otherwise the UI shows "new package", never the parent's
        # basename.
        write(self.home / ".config" / "systemd" / "user" / "easyeffects.service", "x\n")
        candidates = self._candidates(["~/.config/systemd/user"])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["suggested_package"], "")

    def test_suggestion_fallback_for_directory_is_basename(self) -> None:
        write(self.home / ".config" / "kitty" / "kitty.conf", "k\n")
        candidates = self._candidates(["~/.config/*"])
        self.assertEqual([c["path"] for c in candidates], ["~/.config/kitty"])
        self.assertEqual(candidates[0]["suggested_package"], "kitty")

    def test_directory_candidate_suggests_own_name_over_stowed_sibling(self) -> None:
        # A stowed app (cava) already owns a sibling in ~/.config; a new
        # directory candidate must suggest its own name, not that app.
        write(self.repo / "cava" / ".config" / "cava" / "conf", "c\n")
        write(self.home / ".config" / "keep.conf", "k\n")  # keep ~/.config a real dir
        stow_apply(self.repo, self.home, "cava")
        write(self.home / ".config" / "stow-sync" / "config.json", "{}\n")
        candidates = self._candidates(
            ["~/.config/*"],
            repos=[{"path": str(self.repo), "target": str(self.home), "packages": ["cava"]}],
        )
        by_path = {c["path"]: c for c in candidates}
        self.assertIn("~/.config/stow-sync", by_path)
        self.assertEqual(by_path["~/.config/stow-sync"]["type"], "dir")
        self.assertEqual(by_path["~/.config/stow-sync"]["suggested_package"], "stow-sync")

    def test_candidate_fields_are_exact(self) -> None:
        content = "hello\n"
        write(self.home / ".local" / "bin" / "tool", content)
        candidates = self._candidates(["~/.local/bin"])
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(
            set(candidate),
            {"path", "type", "size", "mtime", "group", "suggested_package", "credential", "known"},
        )
        self.assertFalse(candidate["known"])
        self.assertEqual(candidate["size"], len(content.encode("utf-8")))
        self.assertEqual(datetime.fromisoformat(candidate["mtime"]).tzinfo is not None, True)

    def test_oversized_candidate_is_skipped(self) -> None:
        big = self.home / ".local" / "bin" / "big.bin"
        big.parent.mkdir(parents=True, exist_ok=True)
        with open(big, "wb") as handle:
            handle.seek(ss.MAX_CANDIDATE_SIZE + 1)
            handle.write(b"x")
        write(self.home / ".local" / "bin" / "small", "s\n")
        candidates = self._candidates(["~/.local/bin"])
        self.assertEqual([c["path"] for c in candidates], ["~/.local/bin/small"])

    def test_candidate_size_stops_once_over_the_cap(self) -> None:
        # `status --short` must stay fast: an over-cap directory only needs to
        # be known as "over", so the recursive walk stops at the first file
        # that pushes the total past MAX_CANDIDATE_SIZE.
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("a.bin", "b.bin"):
                with open(os.path.join(tmp, name), "wb") as handle:
                    handle.truncate(ss.MAX_CANDIDATE_SIZE + 1)
            size = ss._candidate_size(tmp)
            self.assertGreater(size, ss.MAX_CANDIDATE_SIZE)
            self.assertLess(size, 2 * (ss.MAX_CANDIDATE_SIZE + 1))

    def test_special_file_is_skipped(self) -> None:
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        os.mkfifo(bindir / "pipe")
        write(bindir / "tool", "x\n")
        candidates = self._candidates(["~/.local/bin"])
        self.assertEqual([c["path"] for c in candidates], ["~/.local/bin/tool"])


# --------------------------------------------------------------------------
# Compiled binaries (README section 5.3b item 1)
# --------------------------------------------------------------------------

MACHO_MAGICS = (
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
)


class CompiledBinaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home

    def _candidates(self, watch):
        return ss.compute_candidates({"repos": [], "watch": watch, "ignore": []})

    def test_is_compiled_binary_detects_elf_and_macho_magics(self) -> None:
        elf = self.home / "elf"
        write_bytes(elf, b"\x7fELF\x02\x01\x01\x00")
        self.assertTrue(ss.is_compiled_binary(str(elf)))
        for index, magic in enumerate(MACHO_MAGICS):
            path = self.home / f"macho-{index}"
            write_bytes(path, magic + b"\x00\x00\x00\x00")
            self.assertTrue(ss.is_compiled_binary(str(path)), magic)

    def test_is_compiled_binary_is_false_for_text_scripts_and_missing(self) -> None:
        script = self.home / "script"
        write(script, "#!/bin/sh\necho hi\n")
        self.assertFalse(ss.is_compiled_binary(str(script)))
        self.assertFalse(ss.is_compiled_binary(str(self.home / "missing")))

    def test_elf_and_macho_candidates_are_skipped_text_kept(self) -> None:
        write_bytes(self.home / ".local" / "bin" / "elf", b"\x7fELF\x02\x01\x01\x00")
        write_bytes(self.home / ".local" / "bin" / "macho", b"\xcf\xfa\xed\xfe\x00\x00\x00\x00")
        write(self.home / ".local" / "bin" / "script", "#!/bin/sh\necho hi\n")
        candidates = self._candidates(["~/.local/bin"])
        self.assertEqual([c["path"] for c in candidates], ["~/.local/bin/script"])


# --------------------------------------------------------------------------
# Candidate verdicts (README "New config candidates"): one test per rule.
# --------------------------------------------------------------------------


class CandidateVerdictTests(unittest.TestCase):
    """Deterministic verdict + reason per candidate, from the file itself."""

    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home

    def verdict(self, rel: str):
        return ss.candidate_verdict(str(self.home / rel))

    # --- never ---------------------------------------------------------

    def test_credential_store_verdict_is_never(self) -> None:
        write(self.home / ".config" / "secrets" / "store", "opaque\n")
        verdict, reason = self.verdict(".config/secrets")
        self.assertEqual(verdict, ss.VERDICT_NEVER)
        self.assertIn("credential", reason.lower())

    def test_secret_content_verdict_is_never_without_the_value(self) -> None:
        token = "ghp_" + "a1B2c3D4" * 5
        write(self.home / ".config" / "app" / "conf", "token = " + token + "\n")
        verdict, reason = self.verdict(".config/app/conf")
        self.assertEqual(verdict, ss.VERDICT_NEVER)
        self.assertIn("GitHub token", reason)
        self.assertNotIn(token, reason)

    def test_secret_inside_a_directory_is_never(self) -> None:
        write(self.home / ".config" / "app" / "conf", "x = 1\n")
        write(self.home / ".config" / "app" / "extra.env", "OPENAI=sk-" + "z9Y8x7W6" * 4 + "\n")
        verdict, reason = self.verdict(".config/app")
        self.assertEqual(verdict, ss.VERDICT_NEVER)
        self.assertIn("OpenAI key", reason)

    # --- never: credentials carried inside a URL -----------------------
    # Every fixture below is invented: only the shape is real.

    def _credential_cases(self):
        return (
            (
                "discord",
                "QS_DISCORD_WEBHOOK=https://discord.com/api/webhooks/1234567890/FAKEfakeFAKEfakeFAKE\n",
                "Discord webhook URL",
                "FAKEfakeFAKEfakeFAKE",
            ),
            (
                "discordapp",
                "HOOK=https://discordapp.com/api/webhooks/1234567890/FAKEfakeFAKEfakeFAKE\n",
                "Discord webhook URL",
                "FAKEfakeFAKEfakeFAKE",
            ),
            (
                "slack",
                "HOOK=https://hooks.slack.com/services/T00000000/B00000000/FAKEfakeFAKEfake\n",
                "Slack webhook URL",
                "FAKEfakeFAKEfake",
            ),
            (
                "teams",
                "HOOK=https://example.webhook.office.com/webhookb2/00000000-0000-0000-0000-000000000000/IncomingWebhook/FAKEfake/00000000-0000-0000-0000-000000000000\n",
                "Teams webhook URL",
                "FAKEfake",
            ),
            (
                "sentry-dsn",
                "QS_SENTRY_DSN=https://0123456789abcdef0123456789abcdef@o0.ingest.sentry.io/4500000\n",
                "Sentry DSN",
                "0123456789abcdef0123456789abcdef",
            ),
            (
                "sentry-checkin",
                "QS_SENTRY_CHECKIN=https://o0.ingest.sentry.io/api/4500000/cron/nightly/0123456789abcdef0123456789abcdef/\n",
                "Sentry check-in URL",
                "0123456789abcdef0123456789abcdef",
            ),
            (
                "url-password",
                "DATABASE_URL=https://fakeuser:fakepassword@example.com/db\n",
                "URL with a password",
                "fakepassword",
            ),
            (
                "remote",
                "REMOTE=https://fake0123456789abcdef0123456789ab@example.com/x\n",
                "URL with an embedded token",
                "fake0123456789abcdef0123456789ab",
            ),
        )

    def test_credential_urls_are_never_and_named_without_the_value(self) -> None:
        for name, content, label, value in self._credential_cases():
            with self.subTest(name):
                write(self.home / ".config" / "qs-nmr-canary" / (name + ".env"), content)
                verdict, reason = self.verdict(".config/qs-nmr-canary/" + name + ".env")
                self.assertEqual(verdict, ss.VERDICT_NEVER, name)
                self.assertIn(label, reason, name)
                self.assertNotIn(value, reason, name)

    def test_credential_url_inside_a_directory_names_the_file(self) -> None:
        # The live qs-nmr shape: one env file inside a candidate directory.
        write(
            self.home / ".config" / "qs-nmr" / "canary.env",
            "QS_DISCORD_WEBHOOK=https://discord.com/api/webhooks/1234567890/FAKEfakeFAKEfakeFAKE\n",
        )
        verdict, reason = self.verdict(".config/qs-nmr")
        self.assertEqual(verdict, ss.VERDICT_NEVER)
        self.assertTrue(reason.startswith("canary.env: "), reason)
        self.assertIn("Discord webhook URL", reason)

    # --- never: a setting whose name says secret -----------------------

    def test_secret_named_settings_are_never_without_a_known_shape(self) -> None:
        names = (
            "APP_WEBHOOK", "APP_DSN", "APP_TOKEN", "APP_SECRET", "APP_KEY",
            "APP_PASSWORD", "SERVICE_API_KEY",
        )
        for name in names:
            with self.subTest(name):
                write(self.home / ".config" / "app" / "conf.env", name + "=fakevalue\n")
                verdict, reason = self.verdict(".config/app/conf.env")
                self.assertEqual(verdict, ss.VERDICT_NEVER, name)
                self.assertIn("secret-named setting", reason, name)

    def test_secret_named_setting_accepts_quoting_and_export(self) -> None:
        for line in ("export APP_TOKEN=\"fake value\"\n", "APP_KEY='fakevalue'\n"):
            with self.subTest(line):
                write(self.home / ".config" / "app" / "conf.env", line)
                verdict, _reason = self.verdict(".config/app/conf.env")
                self.assertEqual(verdict, ss.VERDICT_NEVER, line)

    def test_empty_secret_named_setting_is_not_a_secret(self) -> None:
        write(self.home / ".config" / "app" / "conf.env", "APP_TOKEN=\nAPP_SECRET=\"\"\n")
        verdict, _reason = self.verdict(".config/app/conf.env")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_assignment_with_its_value_on_the_next_line_is_still_never(self) -> None:
        # The baseline caught a hand-edited YAML value below its key; the empty
        # assignment fix must not lose that (verifier finding B1).
        write(self.home / ".config" / "app" / "conf.yml", "db_password:\n  hunter2hunter2\n")
        verdict, reason = self.verdict(".config/app/conf.yml")
        self.assertEqual(verdict, ss.VERDICT_NEVER)
        self.assertIn("password or token setting", reason)
        self.assertNotIn("hunter2hunter2", reason)

    def test_assignment_value_on_a_blank_indented_line_is_still_never(self) -> None:
        write(self.home / ".config" / "app" / "conf.yml", "password:\n\n  hunter2hunter2\n")
        verdict, _reason = self.verdict(".config/app/conf.yml")
        self.assertEqual(verdict, ss.VERDICT_NEVER)

    def test_assignment_next_line_value_keeps_its_padding_and_colons(self) -> None:
        # A base64 value with `=` padding and a `user:pass` pair must not look
        # like another setting's name (review finding R1-assignment-nextline-bypass).
        cases = (
            "db_password:\n  QUJDREVGR0g=\n",
            "db_password:\n  alice:s3cretpass\n",
            "api_key:\n  hunter2hunter2=\n",
        )
        for content in cases:
            with self.subTest(content.splitlines()[1].strip()):
                write(self.home / ".config" / "app" / "conf.yml", content)
                verdict, reason = self.verdict(".config/app/conf.yml")
                self.assertEqual(verdict, ss.VERDICT_NEVER)
                self.assertIn("password or token setting", reason)
                self.assertNotIn(content.splitlines()[1].strip(), reason)

    def test_obvious_non_secret_names_stay_upload(self) -> None:
        write(
            self.home / ".config" / "app" / "conf.env",
            "KEYMAP=us\nKEYBOARD=us\nTOKEN_EXPIRY=60\nMONKEY=banana\nKEY=\n# APP_TOKEN=x\n",
        )
        verdict, _reason = self.verdict(".config/app/conf.env")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_harmless_urls_stay_upload(self) -> None:
        write(
            self.home / ".config" / "app" / "conf.env",
            "HOME_URL=https://example.com/docs\nSUPPORT=https://support@example.com/help\n",
        )
        verdict, _reason = self.verdict(".config/app/conf.env")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_portal_config_with_a_dbus_interface_name_stays_upload(self) -> None:
        # Live false positive: a plain desktop config whose key is the D-Bus
        # interface `org.freedesktop.impl.portal.Secret`, not a secret.
        write(
            self.home / ".config" / "xdg-desktop-portal" / "hyprland-portals.conf",
            "[preferred]\ndefault=hyprland\norg.freedesktop.impl.portal.Secret=hyprland;gtk\n",
        )
        verdict, reason = self.verdict(".config/xdg-desktop-portal/hyprland-portals.conf")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD, reason)


    # --- ignore --------------------------------------------------------

    def test_uv_launcher_verdict_is_ignore(self) -> None:
        shebang = "#!" + str(self.home / ".local/share/uv/tools/samloader/bin/python")
        write(self.home / ".local" / "bin" / "samloader", shebang + "\nimport sys\n")
        verdict, reason = self.verdict(".local/bin/samloader")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("uv", reason)
        self.assertIn("reinstalling", reason.lower())
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)

    def test_tool_managed_shebangs_are_ignore(self) -> None:
        shebangs = {
            "mise-tool": str(self.home / ".local/share/mise/installs/node/26/bin/node"),
            "pipx-tool": str(self.home / "pipx/venvs/tool/bin/python"),
            "npm-tool": str(self.home / "lib/node_modules/tool/bin/tool.js"),
        }
        for name, target in shebangs.items():
            write(self.home / ".local" / "bin" / name, "#!" + target + "\n")
            verdict, _reason = self.verdict(".local/bin/" + name)
            self.assertEqual(verdict, ss.VERDICT_IGNORE, name)

    def test_machine_state_names_are_ignore(self) -> None:
        names = (
            ".bash_history", "app.log", "package-lock.json", "app.sqlite",
            "conf.bak", "conf.tmp", "app.pid", "cache",
        )
        for name in names:
            write(self.home / ".config" / name, "x\n")
            verdict, _reason = self.verdict(".config/" + name)
            self.assertEqual(verdict, ss.VERDICT_IGNORE, name)

    def test_backup_and_editor_leftovers_are_never_upload(self) -> None:
        leftovers = (
            "x.sh.bak-2026-11-20",
            "x.bak-pre-snake",
            "x.bak.1",
            "x.backup",
            "x.orig",
            "x.old",
            "x.swp",
            "x.swo",
            "x~",
        )
        for name in leftovers:
            write(self.home / ".local" / "bin" / name, "#!/bin/sh\necho hi\n")
            verdict, reason = self.verdict(".local/bin/" + name)
            self.assertEqual(verdict, ss.VERDICT_IGNORE, name)
            self.assertIn("backup", reason.lower(), name)
            self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS, name)

        # Real config names containing bak/backup/old stay uploadable.
        for real_name in ("bakery.lua", "backup-plan.conf", "old.conf"):
            write(self.home / ".config" / real_name, "# owner config\nkey = 1\n")
            verdict, _reason = self.verdict(".config/" + real_name)
            self.assertEqual(verdict, ss.VERDICT_UPLOAD, real_name)

        # Existing suffix reasons (.log, .tmp) stay unchanged.
        write(self.home / ".config" / "run.log", "started\n")
        verdict, reason = self.verdict(".config/run.log")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, "Log file; changes on its own")
        write(self.home / ".config" / "run.tmp", "scratch\n")
        verdict, reason = self.verdict(".config/run.tmp")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, "Temporary file; not a config")

    def test_binary_database_name_is_still_ignore(self) -> None:
        # A real SQLite file is binary; its name already says machine state.
        write_bytes(self.home / ".config" / "app.sqlite", b"SQLite format 3\x00\x01\x02")
        verdict, _reason = self.verdict(".config/app.sqlite")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)

    def test_oversized_log_name_is_still_ignore(self) -> None:
        write(self.home / ".config" / "app.log", "a" * (ss.VERDICT_FILE_MAX_BYTES + 1))
        verdict, _reason = self.verdict(".config/app.log")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)

    def test_secret_in_an_oversized_log_is_never(self) -> None:
        # The readable head is still scanned, so a credential beats the name rule.
        token = "ghp_" + "q7Q7q7Q7" * 5
        write(self.home / ".config" / "session.log", "token = " + token + "\n" + "a" * ss.VERDICT_FILE_MAX_BYTES)
        verdict, reason = self.verdict(".config/session.log")
        self.assertEqual(verdict, ss.VERDICT_NEVER)
        self.assertIn("GitHub token", reason)
        self.assertNotIn(token, reason)

    def test_secret_in_a_binary_file_is_never(self) -> None:
        token = "ghp_" + "z8Z8z8Z8" * 5
        write_bytes(self.home / ".config" / "state.db", b"\x00\x01" + token.encode() + b"\x00")
        verdict, _reason = self.verdict(".config/state.db")
        self.assertEqual(verdict, ss.VERDICT_NEVER)

    def test_owner_written_shell_launcher_is_not_machine_state(self) -> None:
        # A plain shebang is the owner's script, not a tool-managed launcher.
        write(self.home / ".local" / "bin" / "mine", "#!/bin/sh\nexec foo\n")
        verdict, _reason = self.verdict(".local/bin/mine")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_a_generated_shim_marker_is_ignore(self) -> None:
        # Junie CLI rewrites this launcher on every update: stowing it would
        # churn, so it is machine state like the uv launchers.
        write(
            self.home / ".local" / "bin" / "junie",
            "#!/bin/bash\n#\n# JUNIE_MANAGED_SHIM\n#\nset -euo pipefail\n",
        )
        verdict, reason = self.verdict(".local/bin/junie")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("Junie CLI", reason)
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)

    def test_a_marker_mentioned_in_a_sentence_is_not_a_shim(self) -> None:
        # Only a marker comment line decides; the owner's own script that
        # mentions it in prose keeps its normal verdict.
        write(
            self.home / ".local" / "bin" / "mine",
            "#!/bin/sh\n# I removed the JUNIE_MANAGED_SHIM once\nexec foo\n",
        )
        verdict, _reason = self.verdict(".local/bin/mine")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_a_bare_marker_without_a_comment_sigil_is_not_a_shim(self) -> None:
        # The marker must be a comment line: a plain line of text is not a
        # generated shim, so the rule never hides an owner-written script.
        write(self.home / ".local" / "bin" / "mine", "#!/bin/sh\nJUNIE_MANAGED_SHIM\nexec foo\n")
        verdict, _reason = self.verdict(".local/bin/mine")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_a_marker_deep_in_the_body_is_not_a_shim(self) -> None:
        # Only the header is scanned: a heredoc or template quoting the marker
        # further down never makes the owner's script look generated.
        padding = "# filler\n" * (ss.GENERATED_SHIM_HEADER_LINES + 5)
        write(
            self.home / ".local" / "bin" / "mine",
            "#!/bin/sh\n" + padding + "# JUNIE_MANAGED_SHIM\nexec foo\n",
        )
        verdict, _reason = self.verdict(".local/bin/mine")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_a_marker_on_the_last_header_line_is_a_shim(self) -> None:
        # A long licence header still keeps its marker inside the window, so a
        # real shim is never turned into an adoptable config by the bound.
        # The shebang is line 1, so the marker lands on the last header line.
        padding = "# filler\n" * (ss.GENERATED_SHIM_HEADER_LINES - 2)
        write(
            self.home / ".local" / "bin" / "junie",
            "#!/bin/bash\n" + padding + "# JUNIE_MANAGED_SHIM\nexec junie-real\n",
        )
        verdict, reason = self.verdict(".local/bin/junie")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("Junie CLI", reason)

    def test_a_secret_in_a_shim_stays_never(self) -> None:
        write(
            self.home / ".local" / "bin" / "junie",
            "#!/bin/bash\n# JUNIE_MANAGED_SHIM\nTOKEN=ghp_" + "a1B2c3D4" * 5 + "\n",
        )
        verdict, _reason = self.verdict(".local/bin/junie")
        self.assertEqual(verdict, ss.VERDICT_NEVER)

    def test_tool_install_path_in_content_is_ignore(self) -> None:
        tool = str(self.home / ".local/share/uv/tools/samloader/bin")
        write(self.home / ".config" / "app" / "conf", "launcher = " + tool + "\n")
        verdict, reason = self.verdict(".config/app/conf")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("machine", reason.lower())

    # --- ignore: launchers written by a tool's own installer -----------

    def _write_launcher(
        self,
        name: str,
        body: str,
        parent: str = ".local/bin",
        mode: int = 0o755,
    ):
        """Write one launcher fixture and return its path."""
        path = self.home.joinpath(*parent.split("/")) / name
        write(path, body)
        os.chmod(path, mode)
        return path

    def _installer_launcher(
        self, name: str, store: str, extra: str = "", parent: str = ".local/bin"
    ) -> None:
        """Write ``<parent>/<name>`` in the shape Peel's installer writes."""
        self._write_launcher(
            name,
            "#!/usr/bin/env bash\n"
            "# " + name.capitalize() + " launcher\n"
            "root=" + str(self.home / ".local" / "share" / store) + "\n"
            'cd "$root/versions/$(cat "$root/current")" || exit 1\n'
            + extra
            + 'exec "$root/run" "$@"\n',
            parent,
        )

    def test_installer_launcher_verdict_is_ignore(self) -> None:
        # Peel's installer writes this launcher and rewrites it on every update.
        self._installer_launcher("peel", "peel")
        verdict, reason = self.verdict(".local/bin/peel")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("Peel", reason)
        self.assertIn("reinstalling", reason.lower())
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)

    def test_version_pointer_alone_is_ignore(self) -> None:
        # No header marker: the store plus `versions/` and `/current` decide, and
        # the reason names the launcher's own basename.
        self._write_launcher(
            "spindle",
            "#!/usr/bin/env bash\n"
            "root=$HOME/.local/share/spindle\n"
            'exec "$root/versions/$(cat "$root/current")/run" "$@"\n',
        )
        verdict, reason = self.verdict(".local/bin/spindle")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("spindle", reason)

    def test_store_spellings_are_all_recognised(self) -> None:
        # Absolute home, `~/`, `$HOME/` and `${HOME}/` are the same store.
        for index, spelling in enumerate(("<home>", "~", "$HOME", "${HOME}")):
            name = "spool" + str(index)
            root = spelling.replace("<home>", str(self.home))
            self._write_launcher(
                name,
                "#!/usr/bin/env bash\nroot=" + root + "/.local/share/" + name + "\n"
                'cd "$root/versions/$(cat "$root/current")"\n',
            )
            verdict, _reason = self.verdict(".local/bin/" + name)
            self.assertEqual(verdict, ss.VERDICT_IGNORE, spelling)

    def test_slash_slash_launcher_marker_is_recognised(self) -> None:
        self._write_launcher(
            "peel",
            "#!/usr/bin/env node\n// Peel launcher\n"
            "const root = '" + str(self.home / ".local" / "share" / "peel") + "';\n",
        )
        verdict, reason = self.verdict(".local/bin/peel")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("Peel", reason)

    def test_installer_launcher_named_after_a_different_store_stays_upload(
        self,
    ) -> None:
        # The store must carry the launcher's own name, or the match is a guess.
        self._installer_launcher("foo", "bar")
        verdict, _reason = self.verdict(".local/bin/foo")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_a_sibling_store_is_not_the_launchers_store(self) -> None:
        # `~/.local/share/peel-backup` is not `~/.local/share/peel`.
        self._write_launcher(
            "peel",
            "#!/usr/bin/env bash\n"
            "root=" + str(self.home / ".local" / "share" / "peel-backup") + "\n"
            'cd "$root/versions/$(cat "$root/current")"\n',
        )
        verdict, _reason = self.verdict(".local/bin/peel")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_private_installer_launcher_is_still_ignore(self) -> None:
        # Generation wins over the owner-only doubt: there is nothing to adopt,
        # so an installer launcher at mode 700 is not turned into a doubt.
        self._installer_launcher("peel", "peel")
        os.chmod(self.home / ".local" / "bin" / "peel", 0o700)
        verdict, reason = self.verdict(".local/bin/peel")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("Peel", reason)

    def test_owner_script_with_a_share_dir_stays_upload(self) -> None:
        # Its own store plus its own state, and no version pointer: still the
        # owner's script, still worth adopting.
        self._write_launcher(
            "spindle",
            "#!/usr/bin/env bash\n"
            'share="$HOME/.local/share/spindle"\n'
            'state="$HOME/.local/state/spindle"\n'
            'mkdir -p "$share" "$state"\n',
        )
        verdict, _reason = self.verdict(".local/bin/spindle")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_installer_launcher_outside_local_bin_stays_upload(self) -> None:
        # Same bytes somewhere else are not a launcher on the PATH.
        self._installer_launcher("peel", "peel", parent=".config/peel")
        verdict, _reason = self.verdict(".config/peel/peel")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_installer_launcher_without_the_exec_bit_stays_upload(self) -> None:
        self._installer_launcher("peel", "peel")
        os.chmod(self.home / ".local" / "bin" / "peel", 0o644)
        verdict, _reason = self.verdict(".local/bin/peel")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_launcher_marker_without_a_tool_store_stays_upload(self) -> None:
        # "# Foo launcher" alone is a comment the owner may write himself.
        self._write_launcher(
            "foo", '#!/bin/bash\n# Foo launcher\nexec "$HOME/Projects/foo/run" "$@"\n'
        )
        verdict, _reason = self.verdict(".local/bin/foo")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_the_word_current_without_a_pointer_stays_upload(self) -> None:
        # `versions/` plus the word "current" in prose is not a version pointer:
        # the owner's script keeps its own store and is still worth adopting.
        self._write_launcher(
            "peel",
            "#!/usr/bin/env bash\n"
            "root=" + str(self.home / ".local" / "share" / "peel") + "\n"
            "# list the current release, then the versions/ folder\n"
            'ls "$root/versions/" >/dev/null\n',
        )
        verdict, _reason = self.verdict(".local/bin/peel")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_launcher_marker_name_bound_is_enforced(self) -> None:
        # A name past the bound cannot be a launcher name, so the marker is prose.
        over = "a" * (ss.INSTALLER_LAUNCHER_NAME_MAX + 1)
        at = "b" * ss.INSTALLER_LAUNCHER_NAME_MAX
        for name in (over, at):
            self._write_launcher(
                name,
                "#!/usr/bin/env bash\n# " + name + " launcher\n"
                "root=" + str(self.home / ".local" / "share" / name) + "\n",
            )
        self.assertEqual(self.verdict(".local/bin/" + over)[0], ss.VERDICT_UPLOAD)
        self.assertEqual(self.verdict(".local/bin/" + at)[0], ss.VERDICT_IGNORE)

    def test_owner_script_with_a_state_path_stays_upload(self) -> None:
        # The live shape of ~/.local/bin/hyperdyne-crt: own script, own state.
        self._write_launcher(
            "hyperdyne-crt",
            "#!/bin/bash\n"
            'state_dir="$HOME/.local/state/hyperdyne"\n'
            'state_file="$state_dir/crt.conf"\n',
        )
        verdict, _reason = self.verdict(".local/bin/hyperdyne-crt")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_current_without_the_versions_dir_stays_upload(self) -> None:
        # Both halves of the version pointer are required.
        self._write_launcher(
            "peel",
            "#!/usr/bin/env bash\n"
            "root=" + str(self.home / ".local" / "share" / "peel") + "\n"
            'cat "$root/current"\n',
        )
        verdict, _reason = self.verdict(".local/bin/peel")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_installer_launcher_with_a_secret_stays_never(self) -> None:
        token = "ghp_" + "a1B2c3D4" * 5
        self._installer_launcher("peel", "peel", extra="TOKEN=" + token + "\n")
        verdict, reason = self.verdict(".local/bin/peel")
        self.assertEqual(verdict, ss.VERDICT_NEVER)
        self.assertNotIn(token, reason)

    def test_long_installer_launcher_name_is_capped(self) -> None:
        # The basename names the tool on the version-pointer branch (no marker),
        # so a long one must be truncated rather than break the panel row.
        name = "warehouse-installer-cli-with-a-long-name"
        self._write_launcher(
            name,
            "#!/usr/bin/env bash\n"
            "root=" + str(self.home / ".local" / "share" / name) + "\n"
            'cd "$root/versions/$(cat "$root/current")"\n',
        )
        verdict, reason = self.verdict(".local/bin/" + name)
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)
        self.assertIn("reinstalling", reason.lower())

    # --- upload --------------------------------------------------------

    def test_small_text_config_verdict_is_upload(self) -> None:
        write(self.home / ".config" / "nuncio" / "config.toml", "[app]\nstart_hidden = true\n")
        verdict, reason = self.verdict(".config/nuncio/config.toml")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)
        self.assertIn("no secret match", reason)

    # --- upload reasons: specific to the file, honest about the scan ----

    def test_upload_reason_names_the_file_and_the_check(self) -> None:
        write(self.home / ".config" / "app" / "config.json", '{"a": 1}\n')
        _verdict, reason = self.verdict(".config/app/config.json")
        self.assertTrue(reason.startswith("config.json: "), reason)
        self.assertIn("no secret match", reason)
        self.assertNotIn("private data", reason)

    def test_toml_reason_names_its_sections(self) -> None:
        write(
            self.home / ".config" / "nuncio" / "config.toml",
            "# nuncio configuration\n[ui]\n\n[notifications]\nenabled = true\n\n[app]\nbackground = true\n",
        )
        _verdict, reason = self.verdict(".config/nuncio/config.toml")
        self.assertIn("ui, notifications, app", reason)

    def test_jsonc_reason_mentions_the_comments(self) -> None:
        write(
            self.home / ".config" / "cockpit" / "config.json",
            '{\n  // my own note\n  "status": {"sidebar": false}\n}\n',
        )
        _verdict, reason = self.verdict(".config/cockpit/config.json")
        self.assertIn("JSON with your own comments", reason)

    def test_plain_json_reason_does_not_claim_comments(self) -> None:
        write(self.home / ".config" / "a" / "config.json", '{"ui": {"scale": 1}}\n')
        _verdict, reason = self.verdict(".config/a/config.json")
        self.assertNotIn("comment", reason)
        self.assertIn("JSON settings you can edit", reason)

    def test_script_reason_is_honest(self) -> None:
        write(self.home / ".local" / "bin" / "mine", "#!/bin/sh\nexec foo\n")
        _verdict, reason = self.verdict(".local/bin/mine")
        self.assertIn("script", reason)
        self.assertIn("no secret match", reason)

    def test_single_file_directory_reason_is_the_file_reason(self) -> None:
        write(self.home / ".config" / "nuncio" / "config.toml", "[ui]\n[notifications]\n")
        file_verdict, file_reason = self.verdict(".config/nuncio/config.toml")
        dir_verdict, dir_reason = self.verdict(".config/nuncio")
        self.assertEqual(file_verdict, ss.VERDICT_UPLOAD)
        self.assertEqual(dir_verdict, ss.VERDICT_UPLOAD)
        self.assertEqual(dir_reason, file_reason)
        self.assertTrue(dir_reason.startswith("config.toml: "), dir_reason)

    def test_multi_file_directory_reason_lists_its_files(self) -> None:
        write(self.home / ".config" / "app" / "config.toml", "[ui]\n")
        write(self.home / ".config" / "app" / "extra.conf", "key = 1\n")
        _verdict, reason = self.verdict(".config/app")
        self.assertIn("config.toml", reason)
        self.assertIn("extra.conf", reason)
        self.assertIn("no secret match", reason)

    def test_upload_reason_is_one_bounded_line(self) -> None:
        write(
            self.home / ".config" / "app" / ("x" * 60 + ".conf"),
            "[alpha]\n[beta]\n[gamma]\n[delta]\n",
        )
        _verdict, reason = self.verdict(".config/app")
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)
        self.assertIn("no secret match", reason)

    def test_reason_with_one_long_word_still_fits_the_cap(self) -> None:
        # A section name with no space to cut at used to overflow by the
        # ellipsis (review finding R3-reason-cap).
        write(
            self.home / ".config" / "app" / ("n" * 30 + ".conf"),
            "[" + "y" * 38 + "]\n",
        )
        _verdict, reason = self.verdict(".config/app")
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)
        self.assertTrue(reason.endswith(ss.NO_SECRET_NOTE), reason)

    def test_two_real_cases_get_different_specific_reasons(self) -> None:
        # The two candidates the owner sees on this machine: one TOML with
        # sections, one JSONC with comments. They must not share a reason.
        write(
            self.home / ".config" / "nuncio" / "config.toml",
            "# nuncio configuration\n[ui]\n\n[notifications]\nenabled = true\n\n[app]\nbackground = true\n",
        )
        write(
            self.home / ".config" / "opencode-cockpit" / "config.json",
            '{\n  // Status (opencode-cockpit)\n  "status": {"sidebar": false}\n}\n',
        )
        _nuncio_verdict, nuncio = self.verdict(".config/nuncio")
        _cockpit_verdict, cockpit = self.verdict(".config/opencode-cockpit")
        self.assertNotEqual(nuncio, cockpit)
        self.assertIn("config.toml", nuncio)
        self.assertIn("ui, notifications, app", nuncio)
        self.assertIn("config.json", cockpit)
        self.assertIn("JSON with your own comments", cockpit)
        for reason in (nuncio, cockpit):
            self.assertIn("no secret match", reason)
            self.assertNotIn("private data", reason)
            # Both fit the measured row width, so neither is truncated.
            self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)
            self.assertNotIn("\u2026", reason)

    def test_commented_config_gets_the_comment_reason(self) -> None:
        plain = self.home / ".config" / "a" / "config.json"
        commented = self.home / ".config" / "b" / "config.json"
        write(plain, '{"ui": {"theme": "dark"}}\n')
        write(commented, '{\n  // my own note\n  "ui": {"theme": "dark"}\n}\n')
        _plain_verdict, plain_reason = self.verdict(".config/a/config.json")
        commented_verdict, commented_reason = self.verdict(".config/b/config.json")
        self.assertEqual(commented_verdict, ss.VERDICT_UPLOAD)
        self.assertIn("comment", commented_reason.lower())
        self.assertNotEqual(commented_reason, plain_reason)

    def test_directory_of_text_files_is_upload(self) -> None:
        write(self.home / ".config" / "nuncio" / "config.toml", "[app]\nstart_hidden = true\n")
        verdict, _reason = self.verdict(".config/nuncio")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    # --- review --------------------------------------------------------

    def test_binary_content_verdict_is_review(self) -> None:
        write_bytes(self.home / ".config" / "app.dat", b"\x00\x01\x02binary\x00")
        verdict, reason = self.verdict(".config/app.dat")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertIn("check", reason.lower())

    def test_oversized_text_verdict_is_review(self) -> None:
        write(self.home / ".config" / "big.conf", "a" * (ss.VERDICT_FILE_MAX_BYTES + 1))
        verdict, _reason = self.verdict(".config/big.conf")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)

    # --- review: an owner-only file, or a unit bound to a project ------

    def test_private_file_verdict_is_review(self) -> None:
        path = self.home / ".config" / "app" / "canary.env"
        write(path, "PLAIN=fakevalue\n")
        os.chmod(path, 0o600)
        verdict, reason = self.verdict(".config/app/canary.env")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertIn("private file (mode 600)", reason)
        self.assertIn("check before stowing", reason)

    def test_group_readable_file_stays_upload(self) -> None:
        path = self.home / ".config" / "app" / "conf.env"
        write(path, "PLAIN=fakevalue\n")
        os.chmod(path, 0o640)
        verdict, _reason = self.verdict(".config/app/conf.env")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_owner_only_directory_is_review_and_names_the_file(self) -> None:
        path = self.home / ".config" / "app" / "canary.env"
        write(path, "PLAIN=fakevalue\n")
        os.chmod(path, 0o600)
        write(self.home / ".config" / "app" / "config.toml", "[app]\nx = 1\n")
        verdict, reason = self.verdict(".config/app")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertIn("canary.env: private file (mode 600)", reason)

    def test_private_file_with_a_credential_is_still_never(self) -> None:
        path = self.home / ".config" / "app" / "canary.env"
        write(
            path,
            "QS_DISCORD_WEBHOOK=https://discord.com/api/webhooks/1234567890/FAKEfakeFAKEfakeFAKE\n",
        )
        os.chmod(path, 0o600)
        verdict, reason = self.verdict(".config/app/canary.env")
        self.assertEqual(verdict, ss.VERDICT_NEVER)
        self.assertIn("Discord webhook URL", reason)

    def test_project_service_unit_is_review(self) -> None:
        write(
            self.home / ".config" / "systemd/user" / "qs-nmr-canary.service",
            "[Unit]\nDescription=fake\n[Service]\nExecStart=%h/Projects/forks/app/scripts/run.py\n",
        )
        verdict, reason = self.verdict(".config/systemd/user/qs-nmr-canary.service")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertIn("~/Projects", reason)
        self.assertIn("check before stowing", reason)

    def test_absolute_project_service_unit_is_review(self) -> None:
        write(
            self.home / ".config" / "systemd/user" / "app.service",
            "[Service]\nExecStart=" + str(self.home) + "/Projects/app/run.sh\n",
        )
        verdict, _reason = self.verdict(".config/systemd/user/app.service")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)

    def test_project_timer_is_review_through_its_service(self) -> None:
        write(
            self.home / ".config" / "systemd/user" / "app.service",
            "[Service]\nExecStart=%h/Projects/app/run.sh\n",
        )
        write(
            self.home / ".config" / "systemd/user" / "app.timer",
            "[Timer]\nOnCalendar=daily\n",
        )
        verdict, reason = self.verdict(".config/systemd/user/app.timer")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertIn("~/Projects", reason)

    def test_other_user_units_stay_upload(self) -> None:
        starts = (
            "/usr/bin/easyeffects",
            "/usr/bin/voxtype",
            "%h/.local/bin/wallpaper-tint-ask",
            "%h/.local/lib/omarchy-spotify/omarchy-spotify-backend",
        )
        for index, start in enumerate(starts):
            with self.subTest(start):
                name = "unit" + str(index) + ".service"
                write(
                    self.home / ".config" / "systemd/user" / name,
                    "[Service]\nExecStart=" + start + "\n",
                )
                verdict, _reason = self.verdict(".config/systemd/user/" + name)
                self.assertEqual(verdict, ss.VERDICT_UPLOAD, start)


    # --- copies of packaged files ---------------------------------------

    def test_identical_user_unit_is_ignore_with_its_package(self) -> None:
        # Live case: ~/.config/systemd/user/wayscriber.service is byte
        # identical to the unit wayscriber-bin installs in /usr/lib/systemd/user.
        unit = (
            "[Unit]\nDescription=Wayscriber\n\n"
            "[Service]\nExecStart=/usr/bin/wayscriber --daemon\n"
        )
        write(self.home / ".config" / "systemd/user" / "wayscriber.service", unit)
        system_dir = self.env.root / "system-units"
        write(system_dir / "wayscriber.service", unit)
        roots = ((os.path.join(".config", "systemd", "user"), str(system_dir)),)
        with patch.object(ss, "_SYSTEM_COPY_ROOTS", roots), patch.object(
            ss, "_package_owner", return_value="wayscriber-bin"
        ):
            verdict, reason = self.verdict(".config/systemd/user/wayscriber.service")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("wayscriber-bin", reason)
        self.assertIn("bypass", reason)
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)

    def test_different_user_unit_keeps_upload(self) -> None:
        # A real customisation only looks like the packaged unit; it stays a
        # candidate the owner can adopt.
        write(
            self.home / ".config" / "systemd/user" / "custom.service",
            "[Service]\nExecStart=/usr/bin/mine --with-my-flag\n",
        )
        system_dir = self.env.root / "system-units"
        write(system_dir / "custom.service", "[Service]\nExecStart=/usr/bin/original\n")
        roots = ((os.path.join(".config", "systemd", "user"), str(system_dir)),)
        with patch.object(ss, "_SYSTEM_COPY_ROOTS", roots):
            verdict, _reason = self.verdict(".config/systemd/user/custom.service")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_same_size_different_bytes_keeps_upload(self) -> None:
        # Same length, different content: the byte comparison (not the size
        # check) must see the customisation and keep the file adoptable.
        custom = "[Service]\nExecStart=/usr/bin/aaaa\n"
        packaged = "[Service]\nExecStart=/usr/bin/bbbb\n"
        self.assertEqual(len(custom), len(packaged))
        write(self.home / ".config" / "systemd/user" / "same.service", custom)
        system_dir = self.env.root / "system-units"
        write(system_dir / "same.service", packaged)
        roots = ((os.path.join(".config", "systemd", "user"), str(system_dir)),)
        with patch.object(ss, "_SYSTEM_COPY_ROOTS", roots):
            verdict, _reason = self.verdict(".config/systemd/user/same.service")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_nested_unit_is_not_compared(self) -> None:
        # Only a direct child of the root is the packaged unit; a nested copy
        # keeps its normal verdict.
        unit = "[Service]\nExecStart=/usr/bin/foo\n"
        write(self.home / ".config" / "systemd/user" / "sub" / "foo.service", unit)
        system_dir = self.env.root / "system-units"
        write(system_dir / "sub" / "foo.service", unit)
        roots = ((os.path.join(".config", "systemd", "user"), str(system_dir)),)
        with patch.object(ss, "_SYSTEM_COPY_ROOTS", roots):
            verdict, reason = self.verdict(".config/systemd/user/sub/foo.service")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)
        self.assertIn("foo.service", reason)
        self.assertNotIn("Same as", reason)
        self.assertNotIn("packaged", reason)

    def test_link_to_packaged_file_is_ignore_without_copy_claim(self) -> None:
        # A link tracks the package, so it must not claim that updates bypass
        # it; it is still nothing to copy.
        unit = "[Service]\nExecStart=/usr/bin/foo\n"
        system_dir = self.env.root / "system-units"
        write(system_dir / "foo.service", unit)
        link = self.home / ".config" / "systemd/user" / "foo.service"
        link.parent.mkdir(parents=True)
        os.symlink(system_dir / "foo.service", link)
        roots = ((os.path.join(".config", "systemd", "user"), str(system_dir)),)
        with patch.object(ss, "_SYSTEM_COPY_ROOTS", roots), patch.object(
            ss, "_package_owner"
        ) as owner:
            verdict, reason = self.verdict(".config/systemd/user/foo.service")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, ss.PACKAGED_LINK_REASON)
        owner.assert_not_called()

    def test_link_to_identical_file_is_ignore_without_copy_claim(self) -> None:
        # A link to another file with packaged-identical bytes keeps the
        # baseline ignore, and its reason does not claim updates bypass it.
        unit = "[Service]\nExecStart=/usr/bin/foo\n"
        system_dir = self.env.root / "system-units"
        write(system_dir / "foo.service", unit)
        other = self.home / "dotfiles" / "foo.service"
        write(other, unit)
        link = self.home / ".config" / "systemd/user" / "foo.service"
        link.parent.mkdir(parents=True)
        os.symlink(other, link)
        roots = ((os.path.join(".config", "systemd", "user"), str(system_dir)),)
        with patch.object(ss, "_SYSTEM_COPY_ROOTS", roots), patch.object(
            ss, "_package_owner"
        ) as owner:
            verdict, reason = self.verdict(".config/systemd/user/foo.service")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, ss.IDENTICAL_LINK_REASON)
        owner.assert_not_called()

    def test_link_to_different_file_keeps_normal_verdict(self) -> None:
        # The other direction: a link to a real customisation is not a packaged
        # copy, so it must keep its normal adoptable verdict.
        packaged = "[Service]\nExecStart=/usr/bin/foo\n"
        custom = "[Service]\nExecStart=/usr/bin/bar\n"
        system_dir = self.env.root / "system-units"
        write(system_dir / "foo.service", packaged)
        other = self.home / "custom" / "foo.service"
        write(other, custom)
        link = self.home / ".config" / "systemd/user" / "foo.service"
        link.parent.mkdir(parents=True)
        os.symlink(other, link)
        roots = ((os.path.join(".config", "systemd", "user"), str(system_dir)),)
        with patch.object(ss, "_SYSTEM_COPY_ROOTS", roots), patch.object(
            ss, "_package_owner"
        ) as owner:
            verdict, reason = self.verdict(".config/systemd/user/foo.service")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)
        self.assertIn("foo.service", reason)
        self.assertNotIn("Same as", reason)
        owner.assert_not_called()

    def test_identical_desktop_entry_is_ignore_with_its_package(self) -> None:
        entry = "[Desktop Entry]\nType=Application\nName=Foo\nExec=foo\n"
        write(self.home / ".local" / "share" / "applications" / "foo.desktop", entry)
        system_dir = self.env.root / "system-applications"
        write(system_dir / "foo.desktop", entry)
        roots = ((os.path.join(".local", "share", "applications"), str(system_dir)),)
        with patch.object(ss, "_SYSTEM_COPY_ROOTS", roots), patch.object(
            ss, "_package_owner", return_value="foo-bin"
        ):
            verdict, reason = self.verdict(".local/share/applications/foo.desktop")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("foo-bin", reason)

    def test_identical_unit_without_a_package_is_still_ignore(self) -> None:
        # pacman is optional: an unowned or unreadable owner still leaves the
        # copy shadowing whatever package ships it.
        unit = "[Service]\nExecStart=/usr/bin/foo\n"
        write(self.home / ".config" / "systemd/user" / "foo.service", unit)
        system_dir = self.env.root / "system-units"
        write(system_dir / "foo.service", unit)
        roots = ((os.path.join(".config", "systemd", "user"), str(system_dir)),)
        with patch.object(ss, "_SYSTEM_COPY_ROOTS", roots), patch.object(
            ss, "_package_owner", return_value=""
        ):
            verdict, reason = self.verdict(".config/systemd/user/foo.service")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("packaged file", reason)

    def test_package_owner_parses_pacman_output(self) -> None:
        self.assertEqual(
            ss._parse_package_owner(
                "/usr/lib/systemd/user/wayscriber.service is owned by wayscriber-bin 0.9.32-1\n"
            ),
            "wayscriber-bin",
        )
        self.assertEqual(ss._parse_package_owner("error: No package owns /tmp/x\n"), "")

    def test_package_owner_uses_a_bounded_pacman_call(self) -> None:
        result = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="/usr/lib/systemd/user/foo.service is owned by foo-bin 1.0-1\n",
            stderr="",
        )
        path = "/usr/lib/systemd/user/foo.service"
        with patch.object(ss.shutil, "which", return_value="/usr/bin/pacman"), patch.object(
            ss.subprocess, "run", return_value=result
        ) as run:
            self.assertEqual(ss._package_owner(path), "foo-bin")
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["pacman", "-Qo", path])
        self.assertEqual(kwargs["timeout"], ss._PACKAGE_OWNER_TIMEOUT)
        self.assertEqual(kwargs["env"]["LC_ALL"], "C")

    def test_package_owner_degrades_without_pacman_or_on_failure(self) -> None:
        with patch.object(ss.shutil, "which", return_value=None), patch.object(
            ss.subprocess, "run"
        ) as run:
            self.assertEqual(ss._package_owner("/usr/lib/systemd/user/foo.service"), "")
            run.assert_not_called()
        failed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="error")
        with patch.object(ss.shutil, "which", return_value="/usr/bin/pacman"), patch.object(
            ss.subprocess, "run", return_value=failed
        ):
            self.assertEqual(ss._package_owner("/usr/lib/systemd/user/foo.service"), "")
        with patch.object(ss.shutil, "which", return_value="/usr/bin/pacman"), patch.object(
            ss.subprocess, "run", side_effect=subprocess.TimeoutExpired("pacman", 2)
        ):
            self.assertEqual(ss._package_owner("/usr/lib/systemd/user/foo.service"), "")


    def test_directory_of_machine_state_is_ignore(self) -> None:
        write(self.home / ".config" / "app" / "app.log", "line\n")
        write(self.home / ".config" / "app" / "app.sqlite", "x\n")
        verdict, _reason = self.verdict(".config/app")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)

    def test_directory_of_caches_is_ignore(self) -> None:
        # A config dir that only holds a cache subdirectory is machine state:
        # the cache name decides for everything inside it.
        write(self.home / ".config" / "pi" / "web-search-cache" / "abc.json", '{"q": "x"}\n')
        verdict, reason = self.verdict(".config/pi")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("machine state", reason.lower())

    def test_secret_inside_a_cache_is_still_never(self) -> None:
        token = "ghp_" + "m3M3m3M3" * 5
        write(self.home / ".config" / "pi" / "web-search-cache" / "abc.json", '{"t": "' + token + '"}\n')
        verdict, _reason = self.verdict(".config/pi")
        self.assertEqual(verdict, ss.VERDICT_NEVER)

    def test_mixed_directory_verdict_is_review(self) -> None:
        # A directory with both useful and machine-state files is borderline:
        # review, never ignore, so nothing the owner might want disappears.
        write(self.home / ".config" / "app" / "config.toml", "[app]\nx = 1\n")
        write(self.home / ".config" / "app" / "app.log", "line\n")
        verdict, _reason = self.verdict(".config/app")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)

    def test_nextjs_telemetry_folder_is_ignore(self) -> None:
        write(
            self.home / ".config" / "nextjs-nodejs" / "config.json",
            '{\n\t"telemetry": {\n\t\t"notifiedAt": "1732145678901",\n\t\t"anonymousId": "a1b2c3d4e5f6",\n\t\t"salt": "f6e5d4c3b2a1"\n\t}\n}\n',
        )
        verdict, reason = self.verdict(".config/nextjs-nodejs")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, ss.TELEMETRY_REASON)
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)

    def test_unknown_folder_with_only_telemetry_json_is_ignore(self) -> None:
        write(
            self.home / ".config" / "turborepo" / "telemetry.json",
            '{"telemetry_enabled": true, "telemetry_id": "abc123", "telemetry_salt": "def456"}\n',
        )
        verdict, reason = self.verdict(".config/turborepo")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, ss.TELEMETRY_REASON)

    def test_telemetry_toml_file_is_ignore(self) -> None:
        write(
            self.home / ".config" / "some-cli" / "telemetry.toml",
            '[telemetry]\nmachine_id = "abc123"\nlast_ping = 1700000000\n',
        )
        verdict, reason = self.verdict(".config/some-cli/telemetry.toml")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, ss.TELEMETRY_REASON)

    def test_json_with_telemetry_and_real_setting_stays_upload(self) -> None:
        write(
            self.home / ".config" / "app" / "config.json",
            '{"telemetry": {"anonymousId": "abc123", "salt": "def456"}, "theme": "dark"}\n',
        )
        verdict, _reason = self.verdict(".config/app")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_json_bare_telemetry_opt_out_stays_upload(self) -> None:
        for idx, body in enumerate((
            '{"telemetry": false}\n',
            '{"telemetry": {"enabled": false}}\n',
        )):
            with self.subTest(body=body.strip()):
                rel = f".config/optout{idx}/config.json"
                write(self.home / rel, body)
                verdict, _reason = self.verdict(rel)
                self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_normal_settings_json_stays_upload(self) -> None:
        write(
            self.home / ".config" / "app" / "settings.json",
            '{"fontSize": 14, "theme": "gruvbox"}\n',
        )
        verdict, reason = self.verdict(".config/app")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)
        self.assertIn("JSON settings you can edit", reason)

    def test_mixed_folder_with_telemetry_and_real_config_is_review(self) -> None:
        write(
            self.home / ".config" / "app" / "telemetry.json",
            '{"telemetry": {"anonymousId": "abc123", "salt": "def456"}}\n',
        )
        write(
            self.home / ".config" / "app" / "settings.json",
            '{"fontSize": 14}\n',
        )
        verdict, reason = self.verdict(".config/app")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertIn("settings.json", reason)
        self.assertIn("telemetry.json", reason)
        self.assertIn("not config", reason)
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)

    def test_secret_inside_telemetry_folder_is_still_never(self) -> None:
        token = "ghp_" + "m3M3m3M3" * 5
        write(
            self.home / ".config" / "nextjs-nodejs" / "config.json",
            '{"telemetry": {"anonymousId": "' + token + '"}}\n',
        )
        verdict, _reason = self.verdict(".config/nextjs-nodejs")
        self.assertEqual(verdict, ss.VERDICT_NEVER)

    def test_user_script_like_agy_statusline_stays_upload(self) -> None:
        script = self.home / ".local" / "bin" / "agy-statusline.sh"
        write(script, "#!/usr/bin/env bash\necho ok\n")
        os.chmod(script, 0o755)
        verdict, _reason = self.verdict(".local/bin/agy-statusline.sh")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_credential_folder_stays_flagged(self) -> None:
        cred = self.home / ".config" / "antigravity" / "credential-user-scope"
        write(cred, '{"scope": "user"}\n')
        os.chmod(cred, 0o600)
        verdict, _reason = self.verdict(".config/antigravity")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        write(self.home / ".config" / "gh" / "hosts.yml", "github.com:\n  user: owner\n")
        gh_verdict, _gh_reason = self.verdict(".config/gh")
        self.assertEqual(gh_verdict, ss.VERDICT_NEVER)

    def test_empty_and_commented_json_not_classified_as_telemetry(self) -> None:
        for idx, body in enumerate((
            "{}\n",
            "[]\n",
            '// comment\n{"anonymousId": "abc123"}\n',
        )):
            with self.subTest(body=body.strip()):
                rel = f".config/edge{idx}/config.json"
                write(self.home / rel, body)
                verdict, _reason = self.verdict(rel)
                self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    # --- app history and state ------------------------------------------

    def test_history_folder_is_ignore(self) -> None:
        # Live case: ~/.config/omayt holds only the searches and the videos the
        # owner watched: personal app state, never config.
        write(self.home / ".config" / "omayt" / "search_history.json", '["cubi calavera"]\n')
        write(self.home / ".config" / "omayt" / "watch_history.json", "[]\n")
        verdict, reason = self.verdict(".config/omayt")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, ss.DIR_HISTORY_REASON)
        self.assertIn("history", reason.lower())
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)

    def test_folder_of_recent_and_state_json_is_history_ignore(self) -> None:
        write(self.home / ".config" / "edge" / "recent.json", "[]\n")
        write(self.home / ".config" / "edge" / "state-v2.json", "{}\n")
        verdict, reason = self.verdict(".config/edge")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, ss.DIR_HISTORY_REASON)

    def test_history_recent_and_state_json_names_are_ignore(self) -> None:
        cases = (
            ("search_history.json", ss.HISTORY_REASON),
            ("watch_history.json", ss.HISTORY_REASON),
            ("recent.json", ss.RECENT_REASON),
            ("recent-files.json", ss.RECENT_REASON),
            ("state.json", ss.APP_STATE_REASON),
            ("state-v2.json", ss.APP_STATE_REASON),
        )
        for name, expected in cases:
            with self.subTest(name=name):
                write(self.home / ".config" / "app" / name, "{}\n")
                verdict, reason = self.verdict(".config/app/" + name)
                self.assertEqual(verdict, ss.VERDICT_IGNORE, name)
                self.assertEqual(reason, expected, name)
                self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)

    def test_personal_state_folder_reasons_are_documented_vocabulary(self) -> None:
        cases = (
            ("sessions", "Session data; not config"),
            ("logs", "Log folder; not config"),
        )
        for name, expected in cases:
            with self.subTest(name=name):
                reason, personal = ss._state_classification(str(self.home / "app" / name))
                self.assertEqual(reason, expected)
                self.assertTrue(personal)

    def test_personal_history_names_are_explicit(self) -> None:
        for name in (
            ".bash_history",
            ".zsh_history",
            ".python_history",
            ".node_repl_history",
            ".lesshst",
        ):
            with self.subTest(name=name):
                reason, personal = ss._state_classification(str(self.home / "app" / name))
                self.assertEqual(reason, "Shell history; private to this machine")
                self.assertTrue(personal)
        reason, personal = ss._state_classification(str(self.home / "app" / ".wget-hsts"))
        self.assertIn("Download state", reason)
        self.assertFalse(personal)

    def test_folder_of_every_history_name_is_history_ignore(self) -> None:
        for index, name in enumerate((
            ".bash_history",
            ".zsh_history",
            ".python_history",
            ".node_repl_history",
            ".lesshst",
        )):
            with self.subTest(name=name):
                rel = ".config/hist" + str(index)
                write(self.home / rel / name, "x\n")
                verdict, reason = self.verdict(rel)
                self.assertEqual(verdict, ss.VERDICT_IGNORE)
                self.assertEqual(reason, ss.DIR_HISTORY_REASON)

    def test_folder_of_download_state_is_not_history(self) -> None:
        write(self.home / ".config" / "downloads" / ".wget-hsts", "example.com\n")
        verdict, reason = self.verdict(".config/downloads")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, ss.DIR_STATE_REASON)

    def test_state_folder_names_are_ignore(self) -> None:
        for index, folder in enumerate(("sessions", "logs")):
            with self.subTest(folder=folder):
                write(self.home / ".config" / ("app" + str(index)) / folder / "data.txt", "x\n")
                verdict, reason = self.verdict(".config/app" + str(index))
                self.assertEqual(verdict, ss.VERDICT_IGNORE, folder)
                self.assertEqual(reason, ss.DIR_HISTORY_REASON, folder)

    def test_state_toml_with_settings_stays_upload(self) -> None:
        # Conservative rule: only state*.json is state by name. A state.toml
        # that holds settings is still a config the owner may want.
        write(self.home / ".config" / "app" / "state.toml", '[ui]\ntheme = "dark"\n')
        verdict, _reason = self.verdict(".config/app/state.toml")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_mixed_folder_with_history_is_review_and_names_it(self) -> None:
        # Adopting a directory copies every file in it, so a real config next
        # to personal state stays a doubt and names what would come along.
        write(self.home / ".config" / "mixed" / "config.toml", "[app]\nx = 1\n")
        write(self.home / ".config" / "mixed" / "search_history.json", "[]\n")
        verdict, reason = self.verdict(".config/mixed")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertIn("config.toml", reason)
        self.assertIn("search_history.json", reason)
        self.assertIn("not config", reason)
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)

    def test_secret_in_history_is_still_never(self) -> None:
        token = "ghp_" + "h1H2h3H4" * 5
        write(
            self.home / ".config" / "omayt" / "search_history.json",
            '["' + token + '"]\n',
        )
        verdict, _reason = self.verdict(".config/omayt")
        self.assertEqual(verdict, ss.VERDICT_NEVER)

    def test_private_ofscraper_like_auth_stays_review(self) -> None:
        # Live case: ~/.config/ofscraper/main_profile/auth.json is mode 600.
        # The folder must keep asking, never recommend adopting the token.
        auth = self.home / ".config" / "ofscraper" / "main_profile" / "auth.json"
        write(auth, '{"user": "owner"}\n')
        os.chmod(auth, 0o600)
        write(self.home / ".config" / "ofscraper" / "config.json", '{"user": "owner"}\n')
        verdict, reason = self.verdict(".config/ofscraper")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertIn("auth.json: private file (mode 600)", reason)

    def test_empty_directory_is_ignore(self) -> None:
        # Nothing to adopt, so it must not ask the owner anything.
        (self.home / ".config" / "empty").mkdir(parents=True)
        verdict, reason = self.verdict(".config/empty")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("nothing to keep", reason)

    def test_directory_of_empty_folders_is_ignore(self) -> None:
        (self.home / ".config" / "app" / "sub").mkdir(parents=True)
        verdict, reason = self.verdict(".config/app")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("nothing to keep", reason)

    def test_directory_of_an_empty_machine_state_folder_is_ignore(self) -> None:
        # The live case on this machine: ~/.config/pi held only an empty
        # web-search-cache/, so it asked for a decision with nothing inside.
        (self.home / ".config" / "pi" / "web-search-cache").mkdir(parents=True)
        verdict, reason = self.verdict(".config/pi")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("web-search-cache", reason)
        self.assertIn("nothing to keep", reason)

    def test_directory_over_the_entry_budget_is_review(self) -> None:
        # Directory entries count too, so a tree of empty directories cannot
        # outrun the bound (review finding R3-directory-work-bound).
        root = self.home / ".config" / "many"
        for index in range(ss.VERDICT_DIR_MAX_ENTRIES + 1):
            (root / ("d" + str(index))).mkdir(parents=True)
        verdict, _reason = self.verdict(".config/many")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)

    def test_directory_at_the_entry_budget_is_still_judged(self) -> None:
        # Exactly the bound is allowed, so an off-by-one cannot hide a whole
        # directory behind "too much content".
        root = self.home / ".config" / "exact"
        for index in range(ss.VERDICT_DIR_MAX_ENTRIES - 1):
            (root / ("d" + str(index))).mkdir(parents=True)
        write(root / "config.toml", "[app]\nx = 1\n")
        verdict, _reason = self.verdict(".config/exact")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_unreadable_directory_is_review(self) -> None:
        # An entry the walk cannot open means the clean scan is unproven.
        if os.geteuid() == 0:
            self.skipTest("root ignores mode bits, so the walk stays readable")
        blocked = self.home / ".config" / "app" / "private"
        write(blocked / "conf", "x = 1\n")
        write(self.home / ".config" / "app" / "config.toml", "[app]\ny = 2\n")
        os.chmod(blocked, 0o000)
        self.addCleanup(os.chmod, blocked, 0o755)
        verdict, _reason = self.verdict(".config/app")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)

    # --- plumbing ------------------------------------------------------

    def test_annotate_verdicts_sets_unknown_candidates_only(self) -> None:
        write(self.home / ".config" / "nuncio" / "config.toml", "[app]\nx = 1\n")
        write(self.home / ".config" / "old" / "config.toml", "[app]\nx = 1\n")
        candidates = ss.compute_candidates(
            {"repos": [], "watch": ["~/.config/*"], "ignore": []},
            {"~/.config/old"},
        )
        ss.annotate_verdicts(candidates)
        by_path = {c["path"]: c for c in candidates}
        self.assertEqual(by_path["~/.config/nuncio"]["verdict"], ss.VERDICT_UPLOAD)
        self.assertIn("no secret match", by_path["~/.config/nuncio"]["reason"])
        self.assertEqual(by_path["~/.config/old"]["verdict"], "")
        self.assertEqual(by_path["~/.config/old"]["reason"], "")

    def test_badge_counts_upload_and_review_only(self) -> None:
        candidates = [
            {"group": "watched", "known": False, "verdict": "upload"},
            {"group": "watched", "known": False, "verdict": "review"},
            {"group": "watched", "known": False, "verdict": "ignore"},
            {"group": "watched", "known": False, "verdict": "never"},
            {"group": "watched", "known": True, "verdict": "upload"},
            {"group": "watched", "known": False, "credential": True, "verdict": "never"},
        ]
        self.assertEqual(ss.compute_badge(candidates), 2)

    def test_real_cases_from_the_brief(self) -> None:
        # Four candidates a real machine reported on 2026-10-25, rebuilt here in
        # a sandboxed HOME: a credential dir, a uv-generated launcher, and two
        # hand-written configs (one TOML, one JSONC with a comment).
        write(self.home / ".config" / "secrets" / "store", "opaque\n")
        write(
            self.home / ".local" / "bin" / "samloader",
            "#!" + str(self.home / ".local/share/uv/tools/samloader/bin/python") + "\nimport sys\n",
        )
        write(self.home / ".config" / "nuncio" / "config.toml", "[app]\nstart_hidden = true\n")
        write(
            self.home / ".config" / "opencode-cockpit" / "config.json",
            '{\n  // hand written\n  "ui": {"scale": 1}\n}\n',
        )
        candidates = ss.compute_candidates(
            {"repos": [], "watch": ["~/.local/bin", "~/.config/*"], "ignore": []},
        )
        ss.annotate_verdicts(candidates)
        by_path = {c["path"]: c for c in candidates}
        expected = {
            "~/.config/secrets": "never",
            "~/.local/bin/samloader": "ignore",
            "~/.config/nuncio": "upload",
            "~/.config/opencode-cockpit": "upload",
        }
        self.assertEqual({path: by_path[path]["verdict"] for path in expected}, expected)
        for candidate in candidates:
            self.assertIn(candidate["verdict"], ss.VERDICTS)
            self.assertTrue(candidate["reason"], candidate["path"])
        # The badge counts what needs a look: nuncio and opencode-cockpit (2),
        # not the credential store and not the uv launcher.
        self.assertEqual(ss.compute_badge(candidates), 2)

    def test_status_reports_the_verdict_and_the_badge(self) -> None:
        config = self.env.root / "config.json"
        write_config(config, [], watch=["~/.local/bin", "~/.config/*"])
        write(self.home / ".config" / "secrets" / "store", "opaque\n")
        write(
            self.home / ".local" / "bin" / "samloader",
            "#!" + str(self.home / ".local/share/uv/tools/samloader/bin/python") + "\n",
        )
        write(self.home / ".config" / "nuncio" / "config.toml", "[app]\nstart_hidden = true\n")
        # An existing baseline: every path below is new, so every verdict counts.
        state = ss.resolve_state_dir()
        ss.write_baseline(state, [])
        payload = ss.dispatch(["status"], str(config))
        by_path = {c["path"]: c for c in payload["candidates"]}
        self.assertEqual(by_path["~/.config/secrets"]["verdict"], "never")
        self.assertEqual(by_path["~/.local/bin/samloader"]["verdict"], "ignore")
        self.assertEqual(by_path["~/.config/nuncio"]["verdict"], "upload")
        self.assertEqual(payload["summary"]["count"], 1)


class OmarchyDefaultVerdictTests(unittest.TestCase):
    """Omarchy's own defaults are never offered as Adopt (Unit B)."""

    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self.home = self.env.home
        self.omarchy = self.env.root / "omarchy"
        (self.omarchy / "config").mkdir(parents=True)
        self._patch = patch.dict(
            os.environ,
            {"HOME": str(self.home), "OMARCHY_PATH": str(self.omarchy)},
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self._package = patch.object(ss, "_package_owner", lambda _path: "")
        self._package.start()
        self.addCleanup(self._package.stop)

    def default(self, rel: str, content: str) -> None:
        write(self.omarchy / "config" / rel, content)

    def candidate(self, rel: str, content: str) -> None:
        write(self.home / ".config" / rel, content)

    def verdict(self, rel: str):
        return ss.candidate_verdict(str(self.home / ".config" / rel))

    def plugin_file(self, plugin: str, rel: str, content: str) -> Path:
        path = self.home / ".config" / "omarchy" / "plugins" / plugin / rel
        write(path, content)
        return path

    def plugin_manifest(self, plugin: str, name: str) -> None:
        write(
            self.home / ".config" / "omarchy" / "plugins" / plugin / "manifest.json",
            '{"name": ' + json.dumps(name) + "}\n",
        )

    # --- identical default ---------------------------------------------

    def test_identical_default_folder_is_ignored(self) -> None:
        self.default("cliamp/config.toml", "[player]\nvolume = 1\n")
        self.candidate("cliamp/config.toml", "[player]\nvolume = 1\n")
        verdict, reason = self.verdict("cliamp")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, "Same as Omarchy's default; omarchy refresh restores it")

    def test_identical_default_single_file_is_ignored(self) -> None:
        self.default("mimeapps.list", "[Default Applications]\n")
        self.candidate("mimeapps.list", "[Default Applications]\n")
        verdict, reason = self.verdict("mimeapps.list")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, "Same as Omarchy's default; omarchy refresh restores it")

    def test_default_folder_with_an_extra_file_is_not_identical(self) -> None:
        self.default("cliamp/config.toml", "a = 1\n")
        self.candidate("cliamp/config.toml", "a = 1\n")
        self.candidate("cliamp/extra.toml", "b = 2\n")
        verdict, reason = self.verdict("cliamp")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertEqual(reason, "Omarchy default with your edits; check before stowing")

    # --- default written by a plugin -----------------------------------

    def test_edited_default_written_by_a_plugin_is_ignored(self) -> None:
        self.default("qtengine/config.json", '{"iconTheme": "default"}\n')
        self.candidate("qtengine/config.json", '{"iconTheme": "omarchroma"}\n')
        self.plugin_file(
            "io.github.nobledoodle.omarchroma",
            "lib/hyprchroma-icons",
            'path = $HOME/.config/qtengine/config.json\n',
        )
        self.plugin_manifest("io.github.nobledoodle.omarchroma", "Omarchroma")
        verdict, reason = self.verdict("qtengine")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, "Written by Omarchroma; let the plugin own it")

    def test_piecewise_xdg_path_names_the_plugin(self) -> None:
        self.default("qtengine/config.json", '{"iconTheme": "default"}\n')
        self.candidate("qtengine/config.json", '{"iconTheme": "omarchroma"}\n')
        self.plugin_file(
            "io.github.nobledoodle.omarchroma",
            "lib/hyprchroma-icons",
            'theme = _xdg("XDG_CONFIG_HOME", ".config") / "qtengine" / "config.json"\n',
        )
        self.plugin_manifest("io.github.nobledoodle.omarchroma", "Omarchroma")
        verdict, reason = self.verdict("qtengine")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertEqual(reason, "Written by Omarchroma; let the plugin own it")

    def test_os_path_join_names_the_plugin(self) -> None:
        self.default("qtengine/config.json", '{"iconTheme": "default"}\n')
        self.candidate("qtengine/config.json", '{"iconTheme": "omarchroma"}\n')
        self.plugin_file(
            "io.github.nobledoodle.omarchroma",
            "lib/hyprchroma-icons",
            "path = os.path.join(base, 'qtengine', 'config.json')\n",
        )
        self.plugin_manifest("io.github.nobledoodle.omarchroma", "Omarchroma")
        self.assertEqual(self.verdict("qtengine")[0], ss.VERDICT_IGNORE)

    def test_plugin_quoting_only_a_folder_is_not_a_writer(self) -> None:
        self.default("qtengine/config.json", '{"iconTheme": "default"}\n')
        self.candidate("qtengine/config.json", '{"iconTheme": "omarchroma"}\n')
        self.plugin_file("vendor.theme", "ui/Thing.qml", 'property string cfg: "folio"\n')
        verdict, reason = self.verdict("qtengine")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertEqual(reason, "Omarchy default with your edits; check before stowing")

    def test_plugin_readme_and_tests_are_not_searched(self) -> None:
        self.default("qtengine/config.json", '{"iconTheme": "default"}\n')
        self.candidate("qtengine/config.json", '{"iconTheme": "omarchroma"}\n')
        self.plugin_file("vendor.theme", "README.md", "~/.config/qtengine/config.json\n")
        self.plugin_file("vendor.theme", "tests/test.py", "'~/.config/qtengine/config.json'\n")
        verdict, reason = self.verdict("qtengine")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertEqual(reason, "Omarchy default with your edits; check before stowing")

    def test_sync_tool_plugins_are_not_searched(self) -> None:
        self.default("qtengine/config.json", '{"iconTheme": "default"}\n')
        self.candidate("qtengine/config.json", '{"iconTheme": "omarchroma"}\n')
        for plugin in ("pwnsxb.stow-sync", "gladimdim.config-sync"):
            self.plugin_file(plugin, "lib/x", '".config/qtengine/config.json"\n')
        verdict, reason = self.verdict("qtengine")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertEqual(reason, "Omarchy default with your edits; check before stowing")

    def test_edited_default_without_a_writer_is_review(self) -> None:
        self.default("cliamp/config.toml", "volume = 1\n")
        self.candidate("cliamp/config.toml", "volume = 2\n")
        verdict, reason = self.verdict("cliamp")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertEqual(reason, "Omarchy default with your edits; check before stowing")

    def test_partially_written_default_is_review(self) -> None:
        # The live hypr shape: one plugin naming one file must not hide the rest.
        self.default("hypr/hyprland.conf", "a = 1\n")
        self.default("hypr/bindings.lua", "b = 2\n")
        self.default("hypr/hyprpaper.conf", "c = 3\n")
        self.candidate("hypr/hyprland.conf", "a = 9\n")
        self.candidate("hypr/bindings.lua", "b = 9\n")
        self.candidate("hypr/hyprpaper.conf", "c = 9\n")
        self.plugin_file("vendor.snap", "bin/install", '".config/hypr/bindings.lua"\n')
        verdict, reason = self.verdict("hypr")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertEqual(reason, "Omarchy default with your edits; check before stowing")

    def test_printed_path_is_not_a_writer(self) -> None:
        self.default("qtengine/config.json", '{"iconTheme": "default"}\n')
        self.candidate("qtengine/config.json", '{"iconTheme": "omarchroma"}\n')
        for line in (
            'echo "~/.config/qtengine/config.json"\n',
            'printf "%s\\n" "XDG_CONFIG_HOME/qtengine/config.json"\n',
            'say "~/.config/qtengine/config.json"\n',
            'print("~/.config/qtengine/config.json")\n',
            'console.log("~/.config/qtengine/config.json")\n',
            'notify-send "~/.config/qtengine/config.json"\n',
        ):
            with self.subTest(line):
                self.plugin_file("vendor.echo", "lib/x", line)
                verdict, reason = self.verdict("qtengine")
                self.assertEqual(verdict, ss.VERDICT_REVIEW, line)
                self.assertEqual(
                    reason, "Omarchy default with your edits; check before stowing"
                )

    def test_private_file_reason_wins_over_the_edited_default(self) -> None:
        self.default("fcitx5/profile", "[Profile]\nDefault=keyboard\n")
        self.candidate("fcitx5/profile", "[Profile]\nDefault=anthy\n")
        os.chmod(self.home / ".config" / "fcitx5" / "profile", 0o600)
        verdict, reason = self.verdict("fcitx5")
        self.assertEqual(verdict, ss.VERDICT_REVIEW)
        self.assertIn("private file (mode 600)", reason)

    def test_identical_default_stays_ignored_when_owner_only(self) -> None:
        # The private reason outranks only the *edited* default; an identical
        # default keeps its ignore, file and folder alike.
        self.default("tool.conf", "same\n")
        self.candidate("tool.conf", "same\n")
        os.chmod(self.home / ".config" / "tool.conf", 0o600)
        self.assertEqual(self.verdict("tool.conf")[0], ss.VERDICT_IGNORE)
        self.default("tool/a.conf", "same\n")
        self.candidate("tool/a.conf", "same\n")
        os.chmod(self.home / ".config" / "tool" / "a.conf", 0o600)
        self.assertEqual(self.verdict("tool")[0], ss.VERDICT_IGNORE)

    def test_config_without_a_counterpart_keeps_todays_verdict(self) -> None:
        self.candidate("folio/config.toml", "start_hidden = true\n")
        verdict, reason = self.verdict("folio")
        self.assertEqual(verdict, ss.VERDICT_UPLOAD)
        self.assertIn("config.toml", reason)

    def test_secret_inside_an_identical_default_is_still_never(self) -> None:
        secret = "OPENAI=sk-" + "z9Y8x7W6" * 4 + "\n"
        self.default("tool/env", secret)
        self.candidate("tool/env", secret)
        verdict, reason = self.verdict("tool")
        self.assertEqual(verdict, ss.VERDICT_NEVER)
        self.assertIn("OpenAI key", reason)

    def test_omarchy_root_off_keeps_todays_verdicts(self) -> None:
        self.default("zz-nocounterpart/config.toml", "a = 1\n")
        self.candidate("zz-nocounterpart/config.toml", "a = 1\n")
        for value in ("", "relative/path", str(self.env.root / "missing")):
            with self.subTest(value):
                with patch.dict(os.environ, {"OMARCHY_PATH": value}):
                    verdict, _reason = self.verdict("zz-nocounterpart")
                self.assertEqual(verdict, ss.VERDICT_UPLOAD)

    def test_long_plugin_name_still_fits_the_reason(self) -> None:
        self.default("qtengine/config.json", '{"iconTheme": "default"}\n')
        self.candidate("qtengine/config.json", '{"iconTheme": "omarchroma"}\n')
        self.plugin_file("vendor.long", "lib/x", '".config/qtengine/config.json"\n')
        self.plugin_manifest("vendor.long", "x" * 40)
        verdict, reason = self.verdict("qtengine")
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertTrue(reason.startswith("Written by "), reason)
        self.assertLessEqual(len(reason), ss.MAX_REASON_CHARS)

    def test_writer_index_is_built_once_per_annotate_call(self) -> None:
        for name in ("qtengine", "cliamp"):
            self.default(name + "/config", "a = 1\n")
            self.candidate(name + "/config", "b = 2\n")
        candidates = [
            {"path": str(self.home / ".config" / name), "known": False}
            for name in ("qtengine", "cliamp")
        ]
        with patch.object(ss, "_plugin_writer_index", wraps=ss._plugin_writer_index) as spy:
            ss.annotate_verdicts(candidates)
        self.assertEqual(spy.call_count, 1)


# --------------------------------------------------------------------------
# T12 status integration: real package health, candidates, summary
# --------------------------------------------------------------------------


class StatusIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.config = self.env.root / "config.json"

    def status(self, *extra: str) -> dict:
        return ss.dispatch(["status", *extra], str(self.config))

    def _clean_repo(self, files: dict[str, str]) -> Path:
        repo = self.home / ".dotfiles"
        init_repo(repo)
        for rel, content in files.items():
            write(repo / rel, content)
        commit_all(repo, "c1")
        bare = self.env.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(bare)],
            check=True,
            capture_output=True,
            env=git_test_env(),
        )
        git(repo, "remote", "add", "origin", str(bare))
        git(repo, "push", "-u", "-q", "origin", "main")
        return repo

    def test_status_reports_pending_package_and_summary_state(self) -> None:
        repo = self._clean_repo({"mypkg/.config/app/conf": "hello\n"})
        write_config(self.config, [{"path": str(repo), "target": str(self.home), "packages": "auto"}])
        result = self.status()
        entry = result["repos"][0]
        self.assertEqual(entry["state"], "clean")
        self.assertEqual(
            entry["packages"],
            [
                {
                    "name": "mypkg",
                    "health": "pending",
                    "pending_links": [{"target": "~/.config", "source": "~/.dotfiles/mypkg/.config"}],
                    "conflicts": [],
                    "dangling": [],
                    "linked_files": 0,
                }
            ],
        )
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["summary"]["state"], "pending")
        self.assertEqual(result["summary"]["count"], 1)

    def test_status_uses_explicit_package_list(self) -> None:
        repo = self._clean_repo(
            {
                "mypkg/.config/app/conf": "hello\n",
                "other/.config/other/conf": "x\n",
            }
        )
        write_config(self.config, [{"path": str(repo), "target": str(self.home), "packages": ["other"]}])
        entry = self.status()["repos"][0]
        self.assertEqual([package["name"] for package in entry["packages"]], ["other"])

    def test_summary_state_is_conflict_for_stow_conflict(self) -> None:
        repo = self._clean_repo({"mypkg/.config/app/conf": "hello\n"})
        write(self.home / ".config" / "app" / "sibling", "s\n")
        write(self.home / ".config" / "app" / "conf", "real\n")
        write_config(self.config, [{"path": str(repo), "target": str(self.home), "packages": "auto"}])
        result = self.status()
        self.assertEqual(result["repos"][0]["packages"][0]["health"], "conflicts")
        self.assertEqual(result["summary"]["state"], "conflict")
        self.assertEqual(result["summary"]["count"], 1)

    def test_first_run_baseline_marks_candidates_known(self) -> None:
        repo = self._clean_repo({"mypkg/.config/app/conf": "hello\n"})
        write(self.home / ".local" / "bin" / "tool", "x\n")
        write_config(
            self.config,
            [{"path": str(repo), "target": str(self.home), "packages": "auto"}],
            watch=["~/.local/bin"],
        )
        result = self.status()
        self.assertEqual([c["path"] for c in result["candidates"]], ["~/.local/bin/tool"])
        self.assertEqual(result["candidates"][0]["group"], "watched")
        self.assertTrue(result["candidates"][0]["known"])
        self.assertEqual(result["summary"]["state"], "pending")
        # 1 pending link; the candidate is now known, so it no longer counts.
        self.assertEqual(result["summary"]["count"], 1)

    def test_summary_count_includes_dangling(self) -> None:
        repo = self._clean_repo(
            {
                "mypkg/.config/app/conf": "hello\n",
                "mypkg/.config/app/keep": "keep\n",
            }
        )
        write(self.home / ".config" / "app" / "sibling", "s\n")
        stow_apply(repo, self.home, "mypkg")
        os.remove(repo / "mypkg" / ".config" / "app" / "conf")
        commit_all(repo, "remove conf")
        git(repo, "push", "-q", "origin", "main")
        write_config(self.config, [{"path": str(repo), "target": str(self.home), "packages": "auto"}])
        result = self.status()
        entry = result["repos"][0]
        self.assertEqual(entry["state"], "clean")
        self.assertEqual(entry["packages"][0]["health"], "dangling")
        self.assertEqual(result["summary"]["state"], "dangling")
        self.assertEqual(result["summary"]["count"], 1)

    def test_package_state_rank_pins_severity_order(self) -> None:
        rank = ss._STATE_RANK
        self.assertGreater(rank["pending"], rank["clean"])
        self.assertGreater(rank["dangling"], rank["dirty"])
        self.assertGreater(rank["conflict"], rank["dirty"])
        self.assertGreater(rank["missing"], rank["conflict"])
        self.assertGreater(rank["operation"], rank["conflict"])

    # --- theme media no tool carries (read-only warning) ----------------

    def test_status_warns_about_theme_media_no_tool_carries(self) -> None:
        write_config(self.config, [])
        write(
            self.home / ".config" / "omarchy" / "themes" / "hyperdyne" / "preview.png",
            "png\n",
        )
        result = self.status()
        entries = result.get("theme_media") or []
        self.assertEqual(len(entries), 1, result)
        self.assertEqual(
            entries[0]["path"], "~/.config/omarchy/themes/hyperdyne/preview.png"
        )
        self.assertEqual(entries[0]["theme"], "hyperdyne")
        self.assertIn("config sync", entries[0]["note"].lower())
        # A warning never counts: the summary and the badge stay untouched.
        self.assertEqual(result["summary"], {"state": "clean", "count": 0})

    def test_theme_media_in_a_stowed_tree_is_not_warned(self) -> None:
        repo = self._clean_repo({"walls/.config/omarchy/backgrounds/dusk/x.png": "x\n"})
        write_config(
            self.config, [{"path": str(repo), "target": str(self.home), "packages": "auto"}]
        )
        link = self.home / ".config" / "omarchy" / "backgrounds"
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(repo / "walls" / ".config" / "omarchy" / "backgrounds", link)
        self.assertNotIn("theme_media", self.status())

    def test_theme_media_of_a_repo_theme_is_not_warned(self) -> None:
        write_config(self.config, [])
        theme = self.home / ".config" / "omarchy" / "themes" / "tsukiyo"
        (theme / ".git").mkdir(parents=True)
        write(theme / "preview.png", "png\n")
        self.assertNotIn("theme_media", self.status())

    def test_theme_media_in_the_backgrounds_tree_uses_the_theme_checkout(
        self,
    ) -> None:
        # The `.git` lives under themes/, whatever tree the file came from.
        write_config(self.config, [])
        (self.home / ".config" / "omarchy" / "themes" / "tsukiyo" / ".git").mkdir(
            parents=True
        )
        write(
            self.home / ".config" / "omarchy" / "backgrounds" / "tsukiyo" / "a.png",
            "png\n",
        )
        self.assertNotIn("theme_media", self.status())

    def test_theme_media_outside_a_theme_has_no_theme_label(self) -> None:
        write_config(self.config, [])
        write(self.home / ".config" / "omarchy" / "backgrounds" / "loose.png", "png\n")
        entries = self.status().get("theme_media") or []
        self.assertEqual(len(entries), 1, entries)
        self.assertEqual(entries[0]["theme"], "")

    def test_theme_media_scan_limit_truncates_a_sorted_list(self) -> None:
        write_config(self.config, [])
        for name in ("c.png", "a.png", "b.png"):
            write(
                self.home / ".config" / "omarchy" / "backgrounds" / "dusk" / name,
                "png\n",
            )
        config = ss.load_config(str(self.config))
        with patch.object(ss, "_THEME_MEDIA_SCAN_LIMIT", 2):
            entries = ss.compute_theme_media_uncovered(config, set())
        self.assertEqual([e["path"].rsplit("/", 1)[-1] for e in entries], ["a.png", "b.png"])

    def test_theme_media_warning_is_omitted_when_clean(self) -> None:
        write_config(self.config, [])
        self.assertNotIn("theme_media", self.status())

    def test_theme_media_owned_by_config_sync_is_not_warned(self) -> None:
        # The wiring, not just the helper: status must pass the Config Sync set.
        write_config(self.config, [])
        media = self.home / ".config" / "omarchy" / "themes" / "dusk" / "preview.png"
        write(media, "png\n")
        with patch.object(
            ss, "_config_sync_inventory", lambda: ({str(media)}, set())
        ):
            self.assertNotIn("theme_media", self.status())
        config = ss.load_config(str(self.config))
        self.assertEqual(ss.compute_theme_media_uncovered(config, {str(media)}), [])
        self.assertEqual(len(ss.compute_theme_media_uncovered(config, set())), 1)

    # --- theme backgrounds with the same name (read-only) ----------------

    def _theme_collision(
        self,
        theme: str = "dusk",
        name: str = "wall.png",
        theme_bytes: str = "theme\n",
        user_bytes: str = "user\n",
    ) -> None:
        base = self.home / ".config" / "omarchy"
        write(base / "themes" / theme / "backgrounds" / name, theme_bytes)
        write(base / "backgrounds" / theme / name, user_bytes)

    def _active_background(self, theme: str, target: Path) -> None:
        state = self.home / ".local" / "state" / "omarchy" / "current"
        write(state / "theme.name", theme + "\n")
        os.symlink(target, state / "background")

    def test_theme_name_collision_same_name_different_bytes_is_one_entry(self) -> None:
        write_config(self.config, [])
        self._theme_collision()
        result = self.status()
        entries = result.get("theme_name_collisions") or []
        self.assertEqual(len(entries), 1, result)
        self.assertEqual(entries[0]["theme"], "dusk")
        self.assertEqual(entries[0]["name"], "wall.png")
        self.assertIn("fix", entries[0])
        # A warning never counts: the summary and the badge stay untouched.
        self.assertEqual(result["summary"], {"state": "clean", "count": 0})

    def test_theme_name_collision_same_bytes_is_silent(self) -> None:
        write_config(self.config, [])
        self._theme_collision(theme_bytes="same\n", user_bytes="same\n")
        self.assertNotIn("theme_name_collisions", self.status())

    def test_theme_name_collision_one_side_only_is_silent(self) -> None:
        write_config(self.config, [])
        write(
            self.home / ".config" / "omarchy" / "themes" / "dusk" / "backgrounds" / "wall.png",
            "theme\n",
        )
        self.assertNotIn("theme_name_collisions", self.status())

    def test_theme_name_collision_symlink_on_the_user_side_is_silent(self) -> None:
        write_config(self.config, [])
        self._theme_collision()
        user = self.home / ".config" / "omarchy" / "backgrounds" / "dusk" / "wall.png"
        os.remove(user)
        os.symlink(
            self.home / ".config" / "omarchy" / "themes" / "dusk" / "backgrounds" / "wall.png",
            user,
        )
        self.assertNotIn("theme_name_collisions", self.status())

    def test_theme_name_collision_symlink_on_the_theme_side_is_silent(self) -> None:
        write_config(self.config, [])
        self._theme_collision()
        theme = self.home / ".config" / "omarchy" / "themes" / "dusk" / "backgrounds" / "wall.png"
        os.remove(theme)
        os.symlink(
            self.home / ".config" / "omarchy" / "backgrounds" / "dusk" / "wall.png",
            theme,
        )
        self.assertNotIn("theme_name_collisions", self.status())

    def test_theme_name_collision_in_a_subfolder_is_silent(self) -> None:
        write_config(self.config, [])
        base = self.home / ".config" / "omarchy"
        write(base / "themes" / "dusk" / "backgrounds" / "sub" / "wall.png", "theme\n")
        write(base / "backgrounds" / "dusk" / "sub" / "wall.png", "user\n")
        self.assertNotIn("theme_name_collisions", self.status())

    def test_theme_name_collision_active_theme_user_copy_is_named(self) -> None:
        write_config(self.config, [])
        self._theme_collision()
        self._active_background(
            "dusk",
            self.home / ".config" / "omarchy" / "backgrounds" / "dusk" / "wall.png",
        )
        entries = self.status().get("theme_name_collisions") or []
        self.assertEqual(len(entries), 1, entries)
        self.assertIn("your copy", entries[0]["note"].lower())

    def test_theme_name_collision_active_theme_theme_copy_is_named(self) -> None:
        write_config(self.config, [])
        self._theme_collision()
        state = self.home / ".local" / "state" / "omarchy" / "current"
        theme_copy = state / "theme" / "backgrounds" / "wall.png"
        write(theme_copy, "staged\n")
        self._active_background("dusk", theme_copy)
        entries = self.status().get("theme_name_collisions") or []
        self.assertEqual(len(entries), 1, entries)
        self.assertIn("theme's copy", entries[0]["note"].lower())

    def test_theme_name_collision_inactive_theme_says_both_cycle(self) -> None:
        write_config(self.config, [])
        self._theme_collision()
        self._active_background(
            "other",
            self.home / ".config" / "omarchy" / "themes" / "dusk" / "backgrounds" / "wall.png",
        )
        entries = self.status().get("theme_name_collisions") or []
        self.assertEqual(len(entries), 1, entries)
        self.assertIn("cycles through both", entries[0]["note"].lower())

    def test_theme_name_collision_git_theme_gets_the_sparse_checkout_fix(self) -> None:
        write_config(self.config, [])
        self._theme_collision()
        (self.home / ".config" / "omarchy" / "themes" / "dusk" / ".git").mkdir()
        entries = self.status().get("theme_name_collisions") or []
        self.assertEqual(len(entries), 1, entries)
        fix = entries[0]["fix"]
        self.assertIn(".git/info/sparse-checkout", fix)
        self.assertIn("!/backgrounds/wall.png", fix)
        self.assertIn("git sparse-checkout reapply", fix)

    def test_theme_name_collision_plain_theme_gets_the_rename_fix(self) -> None:
        write_config(self.config, [])
        self._theme_collision()
        entries = self.status().get("theme_name_collisions") or []
        self.assertEqual(len(entries), 1, entries)
        self.assertIn("rename", entries[0]["fix"].lower())

    def test_theme_name_collision_note_fits_the_panel(self) -> None:
        write_config(self.config, [])
        self._theme_collision()
        entries = self.status().get("theme_name_collisions") or []
        self.assertEqual(len(entries), 1, entries)
        self.assertLessEqual(len(entries[0]["note"]), ss.MAX_REASON_CHARS)

    def test_theme_name_collisions_are_sorted_by_theme_then_name(self) -> None:
        write_config(self.config, [])
        for theme in ("zeta", "alpha"):
            for name in ("b.png", "a.png"):
                self._theme_collision(theme=theme, name=name)
        entries = self.status().get("theme_name_collisions") or []
        self.assertEqual(
            [(entry["theme"], entry["name"]) for entry in entries],
            [
                ("alpha", "a.png"),
                ("alpha", "b.png"),
                ("zeta", "a.png"),
                ("zeta", "b.png"),
            ],
        )

    def test_theme_name_collision_and_theme_media_are_independent(self) -> None:
        write_config(self.config, [])
        self._theme_collision()
        result = self.status()
        self.assertEqual(len(result.get("theme_name_collisions") or []), 1, result)
        # Both trees carry nothing but these copies, and the warning is never
        # deduplicated against theme media: the same file may appear in both.
        media = result.get("theme_media") or []
        self.assertEqual(len(media), 2, result)
        self.assertIn(
            "~/.config/omarchy/themes/dusk/backgrounds/wall.png",
            [entry["path"] for entry in media],
        )


# --------------------------------------------------------------------------
# T6/T8 status command and CLI
# --------------------------------------------------------------------------


def write_config(
    path: Path,
    repos: list[dict],
    watch: list[str] | None = None,
    ignore: list[str] | None = None,
    machines: dict | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "version": 1,
        "repos": repos,
        "watch": watch or [],
        "ignore": ignore or [],
        "fetch_minutes": 15,
        "refresh_minutes": 5,
        "notify_after_hours": 0,
    }
    # A config without the key is the "no machines section" case S3 pins.
    if machines is not None:
        data["machines"] = machines
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# First-run baseline (README section 5.3b items 2-6)
# --------------------------------------------------------------------------


class BaselineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        os.environ.pop("STOW_SYNC_STATE_DIR", None)
        self.addCleanup(lambda: os.environ.pop("STOW_SYNC_STATE_DIR", None))
        self.home = self.env.home
        self.config = self.env.root / "config.json"
        self.state_dir = self.env.root / "state"
        write_config(self.config, [], watch=["~/.local/bin"])
        self.baseline_file = self.state_dir / "baseline.json"

    def status(self, *extra: str) -> dict:
        return ss.dispatch(["status", *extra], str(self.config), str(self.state_dir))

    def baseline(self, *extra: str) -> dict:
        return ss.dispatch(["baseline", *extra], str(self.config), str(self.state_dir))

    def test_resolve_state_dir_precedence(self) -> None:
        explicit = self.env.root / "explicit"
        self.assertEqual(ss.resolve_state_dir(str(explicit)), str(explicit))
        with patch.dict(os.environ, {"STOW_SYNC_STATE_DIR": "~/envstate"}):
            self.assertEqual(ss.resolve_state_dir(None), str(self.home / "envstate"))
        os.environ.pop("STOW_SYNC_STATE_DIR", None)
        self.assertEqual(
            ss.resolve_state_dir(None),
            str(self.home / ".local" / "state" / "stow-sync"),
        )

    def test_first_status_creates_baseline_with_current_candidates(self) -> None:
        write(self.home / ".local" / "bin" / "tool", "x\n")
        write(self.home / ".local" / "bin" / "other", "y\n")
        self.assertFalse(self.baseline_file.exists())
        result = self.status()
        self.assertTrue(result["ok"])
        paths = {c["path"] for c in result["candidates"]}
        self.assertEqual(paths, {"~/.local/bin/tool", "~/.local/bin/other"})
        self.assertIsNone(result["baseline_error"])
        data = json.loads(self.baseline_file.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(set(data["paths"]), paths)
        self.assertIsNotNone(data["created"])
        self.assertEqual(os.stat(self.baseline_file).st_mode & 0o777, 0o600)
        self.assertTrue(all(c["known"] for c in result["candidates"]))
        self.assertEqual(result["summary"]["count"], 0)

    def test_second_run_reads_baseline_and_marks_known(self) -> None:
        write(self.home / ".local" / "bin" / "tool", "x\n")
        self.status()
        result = self.status()
        self.assertEqual([c["path"] for c in result["candidates"]], ["~/.local/bin/tool"])
        self.assertTrue(result["candidates"][0]["known"])
        self.assertIsNone(result["baseline_error"])
        self.assertEqual(result["summary"]["count"], 0)

    def test_file_created_after_baseline_is_unknown_and_counted(self) -> None:
        write(self.home / ".local" / "bin" / "tool", "x\n")
        self.status()
        write(self.home / ".local" / "bin" / "newtool", "n\n")
        result = self.status()
        by_path = {c["path"]: c for c in result["candidates"]}
        self.assertTrue(by_path["~/.local/bin/tool"]["known"])
        self.assertFalse(by_path["~/.local/bin/newtool"]["known"])
        self.assertEqual(ss.compute_badge(result["candidates"]), 1)
        self.assertEqual(result["summary"]["count"], 1)

    def test_known_file_modified_later_stays_known(self) -> None:
        target = self.home / ".local" / "bin" / "tool"
        write(target, "x\n")
        self.status()
        write(target, "changed\n")
        stamp = time.time() + 100
        os.utime(target, (stamp, stamp))
        result = self.status()
        self.assertTrue(result["candidates"][0]["known"])
        self.assertEqual(result["summary"]["count"], 0)

    def test_baseline_reset_picks_up_new_file(self) -> None:
        write(self.home / ".local" / "bin" / "tool", "x\n")
        self.status()
        write(self.home / ".local" / "bin" / "newtool", "n\n")
        self.assertEqual(self.status()["summary"]["count"], 1)
        reset = self.baseline("--reset")
        self.assertTrue(reset["ok"])
        self.assertFalse(reset["dry_run"])
        self.assertEqual(reset["paths"], 2)
        self.assertIsNotNone(reset["created"])
        after = self.status()
        self.assertTrue(all(c["known"] for c in after["candidates"]))
        self.assertEqual(after["summary"]["count"], 0)

    def test_baseline_dry_run_writes_nothing(self) -> None:
        write(self.home / ".local" / "bin" / "tool", "x\n")
        result = self.baseline("--dry-run")
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["paths"], 1)
        self.assertIsNone(result["created"])
        self.assertFalse(self.baseline_file.exists())

    def test_readonly_state_dir_without_baseline_reports_error_not_crash(self) -> None:
        write(self.home / ".local" / "bin" / "tool", "x\n")
        os.makedirs(self.state_dir, 0o555, exist_ok=True)
        try:
            result = self.status()
        finally:
            os.chmod(self.state_dir, 0o755)
        self.assertTrue(result["ok"])
        self.assertIsNotNone(result["baseline_error"])
        self.assertEqual(len(result["candidates"]), 1)
        self.assertFalse(result["candidates"][0]["known"])
        self.assertFalse(self.baseline_file.exists())


class StatusCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.config = self.env.root / "config.json"

    def status(self, *extra: str) -> dict:
        return ss.dispatch(["status", *extra], str(self.config))

    def test_clean_repo_reports_stowed_package_health(self) -> None:
        bare, repo = make_bare_and_clone(self.env.root)
        (repo / "fish").mkdir()
        write(repo / "fish" / ".config", "x\n")
        (repo / "odd").mkdir()
        write(repo / "odd" / ".stow-local-ignore", ".*\n")
        commit_all(repo, "c1")
        git(repo, "push", "-q", "origin", "main")
        stow_apply(repo, self.env.home, "fish")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])

        result = self.status()
        self.assertTrue(result["ok"])
        self.assertEqual(result["candidates"], [])
        self.assertEqual(len(result["repos"]), 1)
        entry = result["repos"][0]
        self.assertTrue(entry["exists"])
        self.assertEqual(entry["state"], "clean")
        self.assertEqual(entry["branch"], "main")
        self.assertEqual(
            entry["packages"],
            [
                {
                    "name": "fish",
                    "health": "ok",
                    "pending_links": [],
                    "conflicts": [],
                    "dangling": [],
                    "linked_files": 1,
                }
            ],
        )
        self.assertIsNone(entry["operation"])
        self.assertIsNone(entry["last_fetch"])
        self.assertIsNone(entry["fetch_error"])

    def test_missing_repo_is_missing_without_exception(self) -> None:
        write_config(self.config, [{"path": str(self.env.root / "nope"), "target": "~", "packages": "auto"}])
        result = self.status()
        self.assertTrue(result["ok"])
        entry = result["repos"][0]
        self.assertFalse(entry["exists"])
        self.assertEqual(entry["state"], "missing")

    def test_dirty_repo(self) -> None:
        bare, repo = make_bare_and_clone(self.env.root)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        git(repo, "push", "-q", "origin", "main")
        write(repo / "a.txt", "changed\n")
        write(repo / "new.txt", "n\n")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        entry = self.status()["repos"][0]
        self.assertEqual(entry["state"], "dirty")
        self.assertEqual([c["path"] for c in entry["changes"]], ["a.txt"])
        self.assertEqual([u["path"] for u in entry["untracked"]], ["new.txt"])

    def test_ahead(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        write(work / "b.txt", "b\n")
        commit_all(work, "c2")
        write_config(self.config, [{"path": str(work), "target": "~", "packages": "auto"}])
        entry = self.status()["repos"][0]
        self.assertEqual(entry["state"], "ahead")
        self.assertEqual(entry["ahead"], 1)
        self.assertEqual(entry["behind"], 0)

    def test_behind(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        other = self.env.root / "other"
        subprocess.run(["git", "clone", str(bare), str(other)], check=True, capture_output=True, env=git_test_env())
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        write(other / "b.txt", "b\n")
        commit_all(other, "c2")
        git(other, "push", "-q", "origin", "main")
        git(work, "fetch", "-q", "origin")
        write_config(self.config, [{"path": str(work), "target": "~", "packages": "auto"}])
        entry = self.status()["repos"][0]
        self.assertEqual(entry["state"], "behind")
        self.assertEqual(entry["behind"], 1)

    def test_diverged(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        other = self.env.root / "other"
        subprocess.run(["git", "clone", str(bare), str(other)], check=True, capture_output=True, env=git_test_env())
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        write(other / "b.txt", "b\n")
        commit_all(other, "c2")
        git(other, "push", "-q", "origin", "main")
        write(work / "c.txt", "c\n")
        commit_all(work, "c3")
        git(work, "fetch", "-q", "origin")
        write_config(self.config, [{"path": str(work), "target": "~", "packages": "auto"}])
        entry = self.status()["repos"][0]
        self.assertEqual(entry["state"], "diverged")
        self.assertEqual(entry["ahead"], 1)
        self.assertEqual(entry["behind"], 1)

    def test_no_upstream(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        entry = self.status()["repos"][0]
        self.assertEqual(entry["state"], "no-upstream")
        self.assertEqual(entry["upstream"], "")

    def test_detached(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        git(repo, "checkout", "-q", "--detach", "HEAD")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        entry = self.status()["repos"][0]
        self.assertEqual(entry["state"], "detached")
        self.assertEqual(entry["branch"], "(detached)")

    def test_operation(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "conflict.txt", "base\n")
        commit_all(repo, "base")
        git(repo, "checkout", "-q", "-b", "feature")
        write(repo / "conflict.txt", "feature\n")
        commit_all(repo, "feature")
        git(repo, "checkout", "-q", "main")
        write(repo / "conflict.txt", "main\n")
        commit_all(repo, "main")
        git(repo, "merge", "feature", check=False)
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        entry = self.status()["repos"][0]
        self.assertEqual(entry["state"], "operation")
        self.assertEqual(entry["operation"], "merge")

    def test_summary_is_worst_state_and_count(self) -> None:
        bare_a, clean = make_bare_and_clone(self.env.root / "a")
        write(clean / "a.txt", "a\n")
        commit_all(clean, "c1")
        git(clean, "push", "-q", "origin", "main")
        bare_b, dirty = make_bare_and_clone(self.env.root / "b")
        write(dirty / "a.txt", "a\n")
        commit_all(dirty, "c1")
        git(dirty, "push", "-q", "origin", "main")
        write(dirty / "a.txt", "changed\n")
        write(dirty / "new.txt", "n\n")
        write_config(
            self.config,
            [
                {"path": str(clean), "target": "~", "packages": "auto"},
                {"path": str(dirty), "target": "~", "packages": "auto"},
            ],
        )
        summary = self.status()["summary"]
        self.assertEqual(summary["state"], "dirty")
        self.assertEqual(summary["count"], 2)

    def test_fetch_success_sets_last_fetch(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        other = self.env.root / "other"
        subprocess.run(["git", "clone", str(bare), str(other)], check=True, capture_output=True, env=git_test_env())
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        write(other / "b.txt", "b\n")
        commit_all(other, "c2")
        git(other, "push", "-q", "origin", "main")
        write_config(self.config, [{"path": str(work), "target": "~", "packages": "auto"}])
        result = self.status("--fetch")
        self.assertTrue(result["ok"])
        entry = result["repos"][0]
        self.assertIsNone(entry["fetch_error"])
        self.assertIsNotNone(entry["last_fetch"])
        self.assertEqual(entry["behind"], 1)

    def test_fetch_failure_is_non_fatal(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        git(repo, "remote", "add", "origin", str(self.env.root / "nonexistent.git"))
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        result = self.status("--fetch")
        self.assertTrue(result["ok"])
        entry = result["repos"][0]
        self.assertIsNotNone(entry["fetch_error"])
        self.assertIsNone(entry["last_fetch"])

    def test_status_is_read_only(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        write(repo / "a.txt", "changed\n")
        write(repo / "new.txt", "n\n")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        before_status = git(repo, "status", "--porcelain").stdout
        before_head = git(repo, "rev-parse", "HEAD").stdout
        self.status()
        self.status("--fetch")
        self.assertEqual(git(repo, "status", "--porcelain").stdout, before_status)
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout, before_head)


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def run_main(self, argv: list[str]) -> tuple[int, str]:
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = ss.main(argv)
        return code, buffer.getvalue()

    def test_version_prints_json_and_exits_zero(self) -> None:
        code, out = self.run_main(["version"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"ok": True, "version": "0.4.0"})

    def test_unknown_command_exits_one(self) -> None:
        code, out = self.run_main(["bogus"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

    def test_status_with_config_flag(self) -> None:
        bare, repo = make_bare_and_clone(self.env.root)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        git(repo, "push", "-q", "origin", "main")
        config = write_config(
            self.env.root / "custom.json",
            [{"path": str(repo), "target": "~", "packages": "auto"}],
        )
        code, out = self.run_main(["--config", str(config), "status"])
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["repos"][0]["state"], "clean")

    def test_status_with_state_dir_flag(self) -> None:
        write(self.env.home / ".local" / "bin" / "tool", "x\n")
        config = write_config(
            self.env.root / "custom.json",
            [],
            watch=["~/.local/bin"],
        )
        state = self.env.root / "state"
        code, out = self.run_main(["--config", str(config), "--state-dir", str(state), "status"])
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertTrue(parsed["ok"])
        self.assertEqual([c["path"] for c in parsed["candidates"]], ["~/.local/bin/tool"])
        self.assertTrue(parsed["candidates"][0]["known"])
        self.assertIsNone(parsed["baseline_error"])
        self.assertTrue((state / "baseline.json").exists())

    def test_state_dir_equals_form_is_accepted(self) -> None:
        write(self.env.home / ".local" / "bin" / "tool", "x\n")
        config = write_config(self.env.root / "custom.json", [], watch=["~/.local/bin"])
        state = self.env.root / "state-eq"
        code, out = self.run_main([f"--config={config}", f"--state-dir={state}", "status"])
        self.assertEqual(code, 0)
        self.assertTrue((state / "baseline.json").exists())

    def test_response_is_capped_at_two_megabytes(self) -> None:
        huge = {"ok": True, "blob": "x" * (3 * 1024 * 1024)}
        with patch.object(ss, "dispatch", return_value=huge):
            code, out = self.run_main(["version"])
        self.assertEqual(code, 1)
        self.assertLessEqual(len(out.encode("utf-8")), ss.MAX_RESPONSE_BYTES + 1)
        self.assertFalse(json.loads(out)["ok"])


# --------------------------------------------------------------------------
# Unit 3: shared repo resolution and path validation
# --------------------------------------------------------------------------


class ResolveRepoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.repo = self.env.home / "repo"
        self.config = {
            "repos": [{"path": "~/repo", "target": "~", "packages": "auto"}],
            "watch": [],
            "ignore": [],
        }

    def test_resolves_expanded_path(self) -> None:
        found = ss.resolve_repo(self.config, "~/repo")
        self.assertEqual(found["path"], str(self.repo))

    def test_unknown_repo_raises_command_error(self) -> None:
        with self.assertRaises(ss.CommandError):
            ss.resolve_repo(self.config, "~/other")
        with self.assertRaises(ss.CommandError):
            ss.resolve_repo(self.config, None)


class ValidateRelpathTests(unittest.TestCase):
    def test_accepts_relative(self) -> None:
        self.assertEqual(
            ss.validate_repo_relpath("fish/.config/fish/config.fish"),
            "fish/.config/fish/config.fish",
        )

    def test_rejects_absolute(self) -> None:
        with self.assertRaises(ss.CommandError):
            ss.validate_repo_relpath("/etc/passwd")

    def test_rejects_parent_traversal(self) -> None:
        with self.assertRaises(ss.CommandError):
            ss.validate_repo_relpath("../secret")
        with self.assertRaises(ss.CommandError):
            ss.validate_repo_relpath("fish/../../secret")

    def test_rejects_nul_and_tilde(self) -> None:
        with self.assertRaises(ss.CommandError):
            ss.validate_repo_relpath("a\x00b")
        with self.assertRaises(ss.CommandError):
            ss.validate_repo_relpath("~/x")


class RunGitStdinTests(unittest.TestCase):
    def test_run_git_forwards_stdin(self) -> None:
        result = ss.run_git(None, ["hash-object", "--stdin"], stdin="hello\n")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), b"ce013625030ba8dba906f756967f9e9ca394464a")


class DiffCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.config = self.env.root / "config.json"

    def _repo(self) -> Path:
        repo = self.env.home / ".dotfiles"
        init_repo(repo)
        write(repo / "a.txt", "old\n")
        commit_all(repo, "c1")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        return repo

    def diff(self, repo: Path, path: str) -> dict:
        return ss.dispatch(["diff", "--repo", str(repo), "--path", path], str(self.config))

    def test_unstaged_diff_text_and_not_truncated(self) -> None:
        repo = self._repo()
        write(repo / "a.txt", "new\n")
        result = self.diff(repo, "a.txt")
        self.assertTrue(result["ok"])
        self.assertIn("-old", result["text"])
        self.assertIn("+new", result["text"])
        self.assertFalse(result["truncated"])

    def test_falls_back_to_cached_diff(self) -> None:
        repo = self._repo()
        write(repo / "a.txt", "staged\n")
        git(repo, "add", "a.txt")
        result = self.diff(repo, "a.txt")
        self.assertTrue(result["ok"])
        self.assertIn("+staged", result["text"])
        self.assertFalse(result["truncated"])

    def test_truncates_at_400_lines(self) -> None:
        repo = self._repo()
        write(repo / "big.txt", "".join(f"line-{i}\n" for i in range(600)))
        commit_all(repo, "big")
        write(repo / "big.txt", "".join(f"changed-{i}\n" for i in range(600)))
        result = self.diff(repo, "big.txt")
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["text"].splitlines()), ss.DIFF_MAX_LINES)

    def test_truncates_at_32_kilobytes(self) -> None:
        repo = self._repo()
        write(repo / "long.txt", "seed\n")
        commit_all(repo, "long")
        write(repo / "long.txt", ("y" * 60000) + "\n")
        result = self.diff(repo, "long.txt")
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["text"].encode("utf-8")), ss.DIFF_MAX_BYTES)

    def test_unknown_repo_is_error(self) -> None:
        self._repo()
        result = ss.dispatch(["diff", "--repo", str(self.env.home / "nope"), "--path", "a.txt"], str(self.config))
        self.assertFalse(result["ok"])
        self.assertIn("repo", result["error"].lower())

    def test_absolute_path_is_rejected(self) -> None:
        repo = self._repo()
        result = self.diff(repo, "/etc/passwd")
        self.assertFalse(result["ok"])


# --------------------------------------------------------------------------
# Unit 3: secret scan (README section 6)
# --------------------------------------------------------------------------

SECRET_SAMPLES = [
    ("private-key", "-----BEGIN RSA PRIVATE KEY-----"),
    ("github-token", "ghp_" + "A" * 36),
    ("github-pat", "github_pat_" + "A" * 60),
    ("aws-access-key", "AKIA" + "A" * 16),
    ("slack-token", "xoxb-" + "A" * 10),
    ("openai-key", "sk-" + "A" * 32),
    ("google-api-key", "AIza" + "A" * 35),
    ("discord-webhook", "https://discord.com/api/webhooks/1234567890/FAKEfakeFAKEfakeFAKE"),
    ("slack-webhook", "https://hooks.slack.com/services/T00000000/B00000000/FAKEfakeFAKEfake"),
    (
        "teams-webhook",
        "https://example.webhook.office.com/webhookb2/00000000-0000-0000-0000-000000000000/IncomingWebhook/FAKEfake/00000000-0000-0000-0000-000000000000",
    ),
    (
        "sentry-dsn",
        "https://0123456789abcdef0123456789abcdef@o0.ingest.sentry.io/4500000",
    ),
    (
        "sentry-checkin",
        "https://o0.ingest.sentry.io/api/4500000/cron/nightly/0123456789abcdef0123456789abcdef/",
    ),
    ("url-credentials", "https://fakeuser:fakepassword@example.com/db"),
    ("url-token", "https://fake0123456789abcdef0123456789ab@example.com/x"),
    ("secret-setting", "QS_DISCORD_WEBHOOK=fakevalue"),
    ("assignment", "password = \"supersecretvalue\""),
]


def synthetic_diff(path: str, line: str) -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -0,0 +1 @@\n"
        f"+{line}\n"
    )


class SecretScanTests(unittest.TestCase):
    def test_every_rule_is_detected(self) -> None:
        for rule, sample in SECRET_SAMPLES:
            found = ss.scan_secrets(synthetic_diff("file.txt", sample))
            # A line can carry two rules at once (a Sentry DSN is also a URL
            # with a token), so the proof is that the named rule is among them.
            self.assertIn(rule, [entry["rule"] for entry in found], sample)

    def test_clean_line_has_no_secrets(self) -> None:
        self.assertEqual(ss.scan_secrets(synthetic_diff("file.txt", "just a normal line")), [])

    def test_dotted_interface_name_is_not_a_secret_assignment(self) -> None:
        # A D-Bus interface name ends in a segment that reads like a setting:
        # `org.freedesktop.impl.portal.Secret=...` is a portal config, not a
        # password.
        line = "org.freedesktop.impl.portal.Secret=hyprland;gtk"
        self.assertEqual(ss.scan_secrets(synthetic_diff("portals.conf", line)), [])

    def test_real_secret_assignments_still_match(self) -> None:
        for line in ("secret=fakevalue", "client_secret=fakevalue", "API_SECRET=fakevalue"):
            with self.subTest(line):
                found = ss.scan_secrets(synthetic_diff("conf.env", line))
                self.assertIn("assignment", [entry["rule"] for entry in found], line)

    def test_namespaced_secret_assignments_still_match(self) -> None:
        # The D-Bus exemption is the freedesktop interface shape only; a
        # namespaced property that carries a credential stays a secret.
        for line in (
            "com.example.service.secret=fakevalue",
            "spring.datasource.password=fakevalue",
            "com.example.service.Secret=fakevalue",
        ):
            with self.subTest(line):
                found = ss.scan_secrets(synthetic_diff("conf.properties", line))
                self.assertIn("assignment", [entry["rule"] for entry in found], line)

    def test_path_and_line_number_are_reported(self) -> None:
        found = ss.scan_secrets(synthetic_diff("dir/secret.env", "ghp_" + "A" * 36))
        self.assertEqual(found[0]["path"], "dir/secret.env")
        self.assertEqual(found[0]["line"], 1)

    def test_line_numbers_track_hunks(self) -> None:
        diff = (
            "diff --git a/f b/f\n"
            "--- a/f\n"
            "+++ b/f\n"
            "@@ -1,2 +1,3 @@\n"
            " context\n"
            "-old\n"
            "+new\n"
            "+ghp_" + "A" * 36 + "\n"
        )
        found = ss.scan_secrets(diff)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["path"], "f")
        self.assertEqual(found[0]["line"], 3)


class CommitCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.config = self.env.root / "config.json"
        self.repo = self.env.home / ".dotfiles"
        init_repo(self.repo)
        write(self.repo / "a.txt", "a\n")
        commit_all(self.repo, "c1")
        write_config(self.config, [{"path": str(self.repo), "target": "~", "packages": "auto"}])

    def run_stdin(self, payload, *extra: str) -> dict:
        argv = ["commit", "--repo", str(self.repo), *extra]
        with patch("sys.stdin", io.StringIO(json.dumps(payload))):
            return ss.dispatch(argv, str(self.config))

    def test_commit_only_selected_paths(self) -> None:
        write(self.repo / "b.txt", "b\n")
        write(self.repo / "c.txt", "c\n")
        result = self.run_stdin({"message": "chore: add b", "paths": ["b.txt"]})
        self.assertTrue(result["ok"])
        self.assertRegex(result["commit"], r"^[0-9a-f]{7,40}$")
        self.assertEqual(result["secrets"], [])
        message = git(self.repo, "log", "-1", "--format=%s").stdout.strip()
        self.assertEqual(message, "chore: add b")
        porcelain = git(self.repo, "status", "--porcelain").stdout
        self.assertIn("?? c.txt", porcelain)
        self.assertNotIn("b.txt", porcelain)

    def test_empty_message_is_refused(self) -> None:
        write(self.repo / "b.txt", "b\n")
        result = self.run_stdin({"message": "   ", "paths": ["b.txt"]})
        self.assertFalse(result["ok"])
        self.assertEqual(git(self.repo, "log", "--oneline").stdout.count("\n"), 1)

    def test_missing_path_is_refused(self) -> None:
        result = self.run_stdin({"message": "chore: nope", "paths": ["missing.txt"]})
        self.assertFalse(result["ok"])
        self.assertIn("missing.txt", result["error"])

    def test_each_secret_rule_blocks_the_commit(self) -> None:
        for index, (rule, sample) in enumerate(SECRET_SAMPLES):
            name = f"secret-{index}.txt"
            write(self.repo / name, sample + "\n")
            result = self.run_stdin({"message": "chore: secret", "paths": [name]})
            self.assertFalse(result["ok"], rule)
            self.assertIn(rule, [entry["rule"] for entry in result["secrets"]], rule)
            self.assertEqual(result["secrets"][0]["path"], name)
            git(self.repo, "reset", "-q")
            os.remove(self.repo / name)

    def test_secret_value_is_never_echoed(self) -> None:
        token = "ghp_" + "A" * 36
        write(self.repo / "leak.txt", "token = " + token + "\n")
        result = self.run_stdin({"message": "chore: leak", "paths": ["leak.txt"]})
        self.assertFalse(result["ok"])
        self.assertNotIn(token, json.dumps(result))

    def test_secret_block_leaves_index_staged_and_retry_succeeds(self) -> None:
        token = "ghp_" + "A" * 36
        write(self.repo / "leak.txt", token + "\n")
        blocked = self.run_stdin({"message": "chore: leak", "paths": ["leak.txt"]})
        self.assertFalse(blocked["ok"])
        staged = git(self.repo, "diff", "--cached", "--name-only").stdout
        self.assertIn("leak.txt", staged)
        retry = self.run_stdin(
            {"message": "chore: leak", "paths": ["leak.txt"], "allow_secrets": True}
        )
        self.assertTrue(retry["ok"])
        self.assertEqual(retry["secrets"], [])
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s").stdout.strip(), "chore: leak")

    # --- Unit 16 (marketplace #11141): fail closed on an incomplete scan -----

    def _commit_count(self) -> str:
        return git(self.repo, "rev-list", "--count", "HEAD").stdout.strip()

    def _big_file_with_trailing_secret(self) -> None:
        # > 2 MiB of staged diff, with a secret after the cap.
        filler = "\n".join("line %d" % i for i in range(400000))
        write(self.repo / "big.txt", filler + "\nghp_" + "A" * 36 + "\n")

    def test_secret_beyond_the_scan_cap_blocks_the_commit(self) -> None:
        before = self._commit_count()
        self._big_file_with_trailing_secret()
        result = self.run_stdin({"message": "chore: big", "paths": ["big.txt"]})
        self.assertFalse(result["ok"])
        self.assertIn("blocked", result["error"].lower())
        self.assertEqual(self._commit_count(), before)

    def test_allow_secrets_does_not_bypass_an_incomplete_scan(self) -> None:
        before = self._commit_count()
        self._big_file_with_trailing_secret()
        result = self.run_stdin(
            {"message": "chore: big", "paths": ["big.txt"], "allow_secrets": True}
        )
        self.assertFalse(result["ok"])
        self.assertIn("blocked", result["error"].lower())
        self.assertEqual(self._commit_count(), before)

    def test_failed_diff_blocks_the_commit(self) -> None:
        write(self.repo / "small.txt", "hello\n")
        before = self._commit_count()
        real = ss.run_git

        def fake(repo, argv, *args, **kwargs):
            if list(argv[:2]) == ["diff", "--cached"]:
                return subprocess.CompletedProcess(argv, 128, b"", b"fatal: diff failed")
            return real(repo, argv, *args, **kwargs)

        with patch.object(ss, "run_git", side_effect=fake):
            result = self.run_stdin({"message": "chore: small", "paths": ["small.txt"]})
        self.assertFalse(result["ok"])
        self.assertIn("blocked", result["error"].lower())
        self.assertEqual(self._commit_count(), before)

    def test_unselected_staged_secret_is_not_committed(self) -> None:
        # A secret staged outside the selection must not be committed, and the
        # selection itself must commit normally (Unit 16 scope fix).
        write(self.repo / "other.txt", "ghp_" + "A" * 36 + "\n")
        git(self.repo, "add", "other.txt")
        write(self.repo / "sel.txt", "safe\n")
        result = self.run_stdin({"message": "chore: sel", "paths": ["sel.txt"]})
        self.assertTrue(result["ok"], result)
        committed = git(self.repo, "show", "--stat", "--oneline", "HEAD").stdout
        self.assertIn("sel.txt", committed)
        self.assertNotIn("other.txt", committed)
        staged = git(self.repo, "diff", "--cached", "--name-only").stdout
        self.assertIn("other.txt", staged)

    def test_small_commit_still_works(self) -> None:
        write(self.repo / "small.txt", "hello\n")
        result = self.run_stdin({"message": "chore: small", "paths": ["small.txt"]})
        self.assertTrue(result["ok"], result)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s").stdout.strip(), "chore: small")

    # --- Unit 18: deleted paths publish (S1/S3/S6) --------------------------

    def _show_name_status(self) -> str:
        return git(self.repo, "show", "--name-status", "--format=", "HEAD").stdout

    def _clean_status(self) -> str:
        return git(self.repo, "status", "--porcelain").stdout

    def test_unstaged_deletion_commits(self) -> None:
        os.remove(self.repo / "a.txt")
        self.assertIn(" D a.txt", self._clean_status())
        result = self.run_stdin({"message": "chore: drop a", "paths": ["a.txt"]})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["secrets"], [])
        self.assertIn("D\ta.txt", self._show_name_status())
        self.assertEqual(self._clean_status(), "")

    def test_staged_deletion_commits(self) -> None:
        git(self.repo, "rm", "a.txt")
        self.assertIn("D  a.txt", self._clean_status())
        result = self.run_stdin({"message": "chore: drop a", "paths": ["a.txt"]})
        self.assertTrue(result["ok"], result)
        self.assertIn("D\ta.txt", self._show_name_status())
        self.assertEqual(self._clean_status(), "")

    def test_mixed_selection_with_invalid_path_fails_closed(self) -> None:
        write(self.repo / "a.txt", "changed\n")
        before = self._commit_count()
        result = self.run_stdin({"message": "chore: mixed", "paths": ["a.txt", "ghost.txt"]})
        self.assertFalse(result["ok"])
        self.assertEqual(result["invalid_paths"], ["ghost.txt"])
        self.assertIn("ghost.txt", result["error"])
        self.assertIn("Refresh the list and try again", result["error"])
        self.assertEqual(self._commit_count(), before)
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only").stdout, "")
        self.assertIn(" M a.txt", self._clean_status())

    def test_error_lists_every_invalid_path(self) -> None:
        result = self.run_stdin(
            {"message": "chore: ghosts", "paths": ["ghost-1.txt", "ghost-2.txt"]}
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["invalid_paths"], ["ghost-1.txt", "ghost-2.txt"])
        self.assertIn("ghost-1.txt", result["error"])
        self.assertIn("ghost-2.txt", result["error"])
        self.assertIn("2 selected files", result["error"])

    def test_deleted_file_with_secret_content_still_commits(self) -> None:
        token = "ghp_" + "A" * 36
        write(self.repo / "leak.txt", "token = " + token + "\n")
        commit_all(self.repo, "c2")
        os.remove(self.repo / "leak.txt")
        result = self.run_stdin({"message": "chore: drop leak", "paths": ["leak.txt"]})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["secrets"], [])
        self.assertIn("D\tleak.txt", self._show_name_status())
        self.assertEqual(self._clean_status(), "")

    # --- Unit 18: renames commit whole (S2) ---------------------------------

    def test_status_reports_the_original_path_of_a_rename(self) -> None:
        git(self.repo, "mv", "a.txt", "b.txt")
        status = ss.dispatch(["status"], str(self.config))
        self.assertTrue(status["ok"], status)
        change = next(c for c in status["repos"][0]["changes"] if c["path"] == "b.txt")
        self.assertEqual(change["orig_path"], "a.txt")
        self.assertEqual(change["kind"], "renamed")

    def test_publishing_a_rename_commits_both_paths(self) -> None:
        git(self.repo, "mv", "a.txt", "b.txt")
        result = self.run_stdin({"message": "chore: rename a", "paths": ["b.txt"]})
        self.assertTrue(result["ok"], result)
        shown = git(self.repo, "show", "-M", "--name-status", "--format=", "HEAD").stdout
        self.assertIn("R100\ta.txt\tb.txt", shown)
        self.assertEqual(self._clean_status(), "")

    def test_pure_rename_with_secret_looking_content_commits(self) -> None:
        # Scanning only the new path would report the whole renamed file as
        # added and false-positive; both paths make the staged diff a rename.
        token = "ghp_" + "A" * 36
        write(self.repo / "secret.txt", "token = " + token + "\n")
        commit_all(self.repo, "c2")
        git(self.repo, "mv", "secret.txt", "public.txt")
        result = self.run_stdin({"message": "chore: rename secret", "paths": ["public.txt"]})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["secrets"], [])
        shown = git(self.repo, "show", "-M", "--name-status", "--format=", "HEAD").stdout
        self.assertIn("R100\tsecret.txt\tpublic.txt", shown)
        self.assertEqual(self._clean_status(), "")

    def test_rename_with_an_added_secret_is_blocked(self) -> None:
        token = "ghp_" + "A" * 36
        git(self.repo, "mv", "a.txt", "b.txt")
        write(self.repo / "b.txt", "a\n" + token + "\n")
        before = self._commit_count()
        result = self.run_stdin({"message": "chore: rename leak", "paths": ["b.txt"]})
        self.assertFalse(result["ok"])
        self.assertEqual([entry["rule"] for entry in result["secrets"]], ["github-token"])
        self.assertEqual(self._commit_count(), before)

    # --- Round 2: selected paths are literal pathspecs, never globs ---------

    def test_glob_path_selection_is_invalid_and_commits_nothing(self) -> None:
        # `*.txt` is not a file; as a pathspec it would match the modified,
        # secret-bearing a.txt, skip the staged scan and commit it unscanned.
        token = "ghp_" + "A" * 36
        write(self.repo / "a.txt", token + "\n")
        before = self._commit_count()
        result = self.run_stdin({"message": "chore: glob", "paths": ["*.txt"]})
        self.assertFalse(result["ok"])
        self.assertEqual(result["invalid_paths"], ["*.txt"])
        self.assertIn("Refresh the list and try again", result["error"])
        self.assertEqual(self._commit_count(), before)
        self.assertIn(" M a.txt", self._clean_status())
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only").stdout, "")

    def test_magic_pathspec_selection_is_invalid_and_commits_nothing(self) -> None:
        write(self.repo / "a.txt", "changed\n")
        before = self._commit_count()
        result = self.run_stdin({"message": "chore: magic", "paths": [":/"]})
        self.assertFalse(result["ok"])
        self.assertEqual(result["invalid_paths"], [":"])
        self.assertEqual(self._commit_count(), before)
        self.assertIn(" M a.txt", self._clean_status())

    def test_bracketed_filename_commits_only_that_file(self) -> None:
        # `[a].txt` as a pathspec matches a.txt; it must be a literal filename.
        write(self.repo / "a.txt", "changed\n")
        write(self.repo / "[a].txt", "bracket\n")
        result = self.run_stdin({"message": "chore: bracket", "paths": ["[a].txt"]})
        self.assertTrue(result["ok"], result)
        shown = git(self.repo, "show", "--name-status", "--format=", "HEAD").stdout
        self.assertIn("A\t[a].txt", shown)
        self.assertNotIn("a.txt", shown)
        self.assertIn(" M a.txt", self._clean_status())


# --------------------------------------------------------------------------
# Unit 3: push and pull
# --------------------------------------------------------------------------


class PushPullCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.config = self.env.root / "config.json"

    def _use(self, repo: Path) -> None:
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])

    def _clone_other(self, bare: Path) -> Path:
        other = self.env.root / "other"
        subprocess.run(
            ["git", "clone", str(bare), str(other)],
            check=True,
            capture_output=True,
            env=git_test_env(),
        )
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        return other

    def push(self, repo: Path) -> dict:
        return ss.dispatch(["push", "--repo", str(repo)], str(self.config))

    def pull(self, repo: Path) -> dict:
        return ss.dispatch(["pull", "--repo", str(repo)], str(self.config))

    def test_push_success(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        write(work / "b.txt", "b\n")
        commit_all(work, "c2")
        self._use(work)
        result = self.push(work)
        self.assertTrue(result["ok"])
        self.assertTrue(result["pushed"])
        remote_head = git(bare, "rev-parse", "main").stdout.strip()
        local_head = git(work, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(remote_head, local_head)

    def test_push_non_fast_forward_is_non_fatal(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        other = self._clone_other(bare)
        write(other / "b.txt", "b\n")
        commit_all(other, "c2")
        git(other, "push", "-q", "origin", "main")
        write(work / "c.txt", "c\n")
        commit_all(work, "c3")
        self._use(work)
        result = self.push(work)
        self.assertTrue(result["ok"])
        self.assertNotIn("pushed", result)
        self.assertIn("push_error", result)
        self.assertIn("Pull first", result["push_error"])

    def test_pull_fast_forward(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        other = self._clone_other(bare)
        write(other / "b.txt", "b\n")
        commit_all(other, "c2")
        git(other, "push", "-q", "origin", "main")
        git(work, "fetch", "-q", "origin")
        self._use(work)
        result = self.pull(work)
        self.assertTrue(result["ok"])
        self.assertTrue(result["pulled"])
        self.assertEqual(
            git(work, "rev-parse", "HEAD").stdout.strip(),
            git(bare, "rev-parse", "main").stdout.strip(),
        )

    def test_pull_refuses_dirty_worktree(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        other = self._clone_other(bare)
        write(other / "b.txt", "b\n")
        commit_all(other, "c2")
        git(other, "push", "-q", "origin", "main")
        git(work, "fetch", "-q", "origin")
        write(work / "a.txt", "changed\n")
        self._use(work)
        result = self.pull(work)
        self.assertFalse(result["ok"])
        self.assertIn("uncommitted", result["error"])

    def test_pull_refuses_untracked_worktree(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        write(work / "new.txt", "n\n")
        self._use(work)
        result = self.pull(work)
        self.assertFalse(result["ok"])
        self.assertIn("uncommitted", result["error"])

    def test_pull_refuses_diverged(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        other = self._clone_other(bare)
        write(other / "b.txt", "b\n")
        commit_all(other, "c2")
        git(other, "push", "-q", "origin", "main")
        write(work / "c.txt", "c\n")
        commit_all(work, "c3")
        git(work, "fetch", "-q", "origin")
        self._use(work)
        result = self.pull(work)
        self.assertFalse(result["ok"])
        self.assertIn("diverged", result["error"].lower())

    def test_pull_refuses_no_upstream(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        self._use(repo)
        result = self.pull(repo)
        self.assertFalse(result["ok"])
        self.assertIn("upstream", result["error"].lower())


# --------------------------------------------------------------------------
# Unit 3: stow actions and restow
# --------------------------------------------------------------------------


class ParseStowActionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home

    def test_link_actions_are_resolved_and_warning_skipped(self) -> None:
        text = (
            "LINK: .config/app/conf => ../../.dotfiles/mypkg/.config/app/conf\n"
            "WARNING: in simulation mode so not modifying filesystem.\n"
        )
        actions = ss.parse_stow_actions(text, str(self.home))
        self.assertEqual(
            actions,
            [
                {
                    "action": "LINK",
                    "target": "~/.config/app/conf",
                    "source": "~/.dotfiles/mypkg/.config/app/conf",
                }
            ],
        )

    def test_non_link_action_is_target_only(self) -> None:
        actions = ss.parse_stow_actions("MKDIR: .config/app\n", str(self.home))
        self.assertEqual(actions, [{"action": "MKDIR", "target": "~/.config/app"}])

    def test_a_reverted_action_is_dropped_from_the_plan(self) -> None:
        text = (
            "UNLINK: .config\n"
            "MKDIR: .config\n"
            "LINK: .config/mise => ../.dotfiles/mise-mac/.config/mise\n"
            "UNLINK: .config/mise (reverts previous action)\n"
            "MKDIR: .config/mise\n"
            "LINK: .config/mise/config.toml => ../../.dotfiles/mise-mac/.config/mise/config.toml\n"
        )
        actions = ss.parse_stow_actions(text, str(self.home))
        self.assertEqual(
            actions,
            [
                {"action": "UNLINK", "target": "~/.config"},
                {"action": "MKDIR", "target": "~/.config"},
                {"action": "MKDIR", "target": "~/.config/mise"},
                {
                    "action": "LINK",
                    "target": "~/.config/mise/config.toml",
                    "source": "~/.dotfiles/mise-mac/.config/mise/config.toml",
                },
            ],
        )


class RestowCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.repo = self.home / ".dotfiles"
        self.config = self.env.root / "config.json"
        write(self.repo / "mypkg" / ".config" / "app" / "conf", "hello\n")
        write(self.repo / "mypkg" / ".config" / "app" / "keep", "keep\n")
        # A real sibling forces per-file linking instead of folding the tree.
        write(self.home / ".config" / "app" / "sibling", "s\n")
        write_config(self.config, [{"path": str(self.repo), "target": str(self.home), "packages": "auto"}])

    def restow(self, *extra: str) -> dict:
        return ss.dispatch(
            ["restow", "--repo", str(self.repo), "--package", "mypkg", *extra],
            str(self.config),
        )

    def test_dry_run_reports_actions_and_touches_nothing(self) -> None:
        result = self.restow("--dry-run")
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(
            result["actions"],
            [
                {"action": "LINK", "target": "~/.config/app/conf", "source": "~/.dotfiles/mypkg/.config/app/conf"},
                {"action": "LINK", "target": "~/.config/app/keep", "source": "~/.dotfiles/mypkg/.config/app/keep"},
            ],
        )
        self.assertFalse(os.path.islink(self.home / ".config" / "app" / "conf"))

    def test_real_restow_links_the_files(self) -> None:
        result = self.restow()
        self.assertTrue(result["ok"])
        self.assertFalse(result["dry_run"])
        self.assertEqual(len(result["actions"]), 2)
        link = self.home / ".config" / "app" / "conf"
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.path.realpath(link), str(self.repo / "mypkg" / ".config" / "app" / "conf"))

    def test_conflict_refuses_without_mutating(self) -> None:
        os.remove(self.repo / "mypkg" / ".config" / "app" / "keep")
        write(self.home / ".config" / "app" / "conf", "real\n")
        result = self.restow()
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["conflicts"]), 1)
        self.assertIn("conflict", result["error"].lower())
        real = self.home / ".config" / "app" / "conf"
        self.assertFalse(os.path.islink(real))
        self.assertEqual(real.read_text(encoding="utf-8"), "real\n")

    def test_unknown_package_name_is_rejected(self) -> None:
        result = ss.dispatch(
            ["restow", "--repo", str(self.repo), "--package", "../evil"], str(self.config)
        )
        self.assertFalse(result["ok"])


# --------------------------------------------------------------------------
# Unit 3: adopt (README section 5.3)
# --------------------------------------------------------------------------


class AdoptCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.repo = self.home / ".dotfiles"
        self.config = self.env.root / "config.json"

    def _write_config(self, watch: list[str]) -> None:
        write_config(
            self.config,
            [{"path": str(self.repo), "target": str(self.home), "packages": "auto"}],
            watch=watch,
        )

    def _mypkg_with_sibling(self) -> None:
        write(self.repo / "mypkg" / "watch" / "existing", "e\n")

    def adopt(self, package: str, path: Path, *extra: str, rename=None) -> dict:
        argv = [
            "adopt",
            "--repo",
            str(self.repo),
            "--package",
            package,
            "--path",
            str(path),
            *extra,
        ]
        if rename is None:
            return ss.dispatch(argv, str(self.config))
        return ss.cmd_adopt(argv[1:], str(self.config), None, rename=rename)

    def test_dry_run_reports_and_touches_nothing(self) -> None:
        self._mypkg_with_sibling()
        write(self.home / "watch" / "keep", "k\n")
        target = self.home / "watch" / "new.conf"
        write(target, "content\n")
        self._write_config(["~/watch"])
        result = self.adopt("mypkg", target, "--dry-run")
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["moved_to"], "~/.dotfiles/mypkg/watch/new.conf")
        self.assertTrue(target.is_file() and not target.is_symlink())
        self.assertFalse((self.repo / "mypkg" / "watch" / "new.conf").exists())

    def test_happy_path_moves_and_links(self) -> None:
        self._mypkg_with_sibling()
        write(self.home / "watch" / "keep", "k\n")
        target = self.home / "watch" / "new.conf"
        write(target, "content\n")
        self._write_config(["~/watch"])
        result = self.adopt("mypkg", target)
        self.assertTrue(result["ok"])
        self.assertNotIn("dry_run", result)
        self.assertEqual(result["moved_to"], "~/.dotfiles/mypkg/watch/new.conf")
        dest = self.repo / "mypkg" / "watch" / "new.conf"
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.read_text(encoding="utf-8"), "content\n")
        self.assertTrue(os.path.islink(target))
        self.assertEqual(os.path.realpath(target), str(dest))
        self.assertTrue(result["actions"])
        self.assertTrue(all(a["action"] == "LINK" for a in result["actions"]))
        self.assertIn(
            {"action": "LINK", "target": "~/watch/new.conf", "source": "~/.dotfiles/mypkg/watch/new.conf"},
            result["actions"],
        )

    def test_destination_exists_is_refused(self) -> None:
        self._mypkg_with_sibling()
        write(self.repo / "mypkg" / "watch" / "new.conf", "already\n")
        write(self.home / "watch" / "new.conf", "content\n")
        self._write_config(["~/watch"])
        result = self.adopt("mypkg", self.home / "watch" / "new.conf")
        self.assertFalse(result["ok"])
        self.assertIn("destination already exists", result["error"])

    def test_conflict_rolls_back(self) -> None:
        write(self.repo / "mypkg" / ".config" / "app" / "keep", "keep\n")
        write(self.home / ".config" / "app" / "keep", "real\n")  # conflict
        write(self.home / ".config" / "app" / "sibling", "s\n")  # anti-fold
        target = self.home / ".config" / "app" / "newfile"
        write(target, "original\n")
        self._write_config(["~/.config/app"])
        result = self.adopt("mypkg", target)
        self.assertFalse(result["ok"])
        self.assertIn("conflict", result["error"].lower())
        self.assertTrue(target.is_file() and not target.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")
        self.assertFalse((self.repo / "mypkg" / ".config" / "app" / "newfile").exists())

    def test_exdev_falls_back_to_copy(self) -> None:
        self._mypkg_with_sibling()
        write(self.home / "watch" / "keep", "k\n")
        target = self.home / "watch" / "new.conf"
        write(target, "content\n")
        self._write_config(["~/watch"])

        def always_exdev(src: str, dst: str) -> None:
            raise OSError(errno.EXDEV, "cross-device link")

        result = self.adopt("mypkg", target, rename=always_exdev)
        self.assertTrue(result["ok"])
        dest = self.repo / "mypkg" / "watch" / "new.conf"
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.read_text(encoding="utf-8"), "content\n")
        self.assertTrue(os.path.islink(target))

    def test_path_outside_watch_area_is_refused(self) -> None:
        self._mypkg_with_sibling()
        target = self.home / "elsewhere" / "x.conf"
        write(target, "x\n")
        self._write_config(["~/watch"])
        result = self.adopt("mypkg", target)
        self.assertFalse(result["ok"])
        self.assertIn("watch", result["error"].lower())

    def test_path_outside_home_is_refused(self) -> None:
        self._mypkg_with_sibling()
        self._write_config(["~"])
        result = self.adopt("mypkg", Path("/etc/hosts"))
        self.assertFalse(result["ok"])

    def test_invalid_package_name_is_refused(self) -> None:
        self._mypkg_with_sibling()
        target = self.home / "watch" / "x.conf"
        write(target, "x\n")
        self._write_config(["~/watch"])
        result = self.adopt("../evil", target)
        self.assertFalse(result["ok"])


# --------------------------------------------------------------------------
# Unit 3: ignore / unignore
# --------------------------------------------------------------------------


class IgnoreCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.config = self.env.root / "config.json"
        write_config(self.config, [], watch=["~/.local/bin"], ignore=["~/.config/hypr"])

    def run_cmd(self, command: str, payload) -> dict:
        with patch("sys.stdin", io.StringIO(json.dumps(payload))):
            return ss.dispatch([command], str(self.config))

    def raw(self) -> dict:
        return json.loads(self.config.read_text(encoding="utf-8"))

    def test_ignore_bare_string_adds_tilde_path(self) -> None:
        result = self.run_cmd("ignore", "~/.config/foo")
        self.assertTrue(result["ok"])
        self.assertEqual(result["ignore"], ["~/.config/hypr", "~/.config/foo"])
        self.assertEqual(self.raw()["ignore"], ["~/.config/hypr", "~/.config/foo"])

    def test_ignore_list_dedupes(self) -> None:
        result = self.run_cmd("ignore", ["~/.config/a", "~/.config/a", "~/.config/b"])
        self.assertEqual(result["ignore"], ["~/.config/hypr", "~/.config/a", "~/.config/b"])

    def test_ignore_normalizes_absolute_path_under_home(self) -> None:
        result = self.run_cmd("ignore", str(self.home / ".config" / "x"))
        self.assertEqual(result["ignore"], ["~/.config/hypr", "~/.config/x"])

    def test_ignore_preserves_other_config_keys(self) -> None:
        before = self.raw()
        self.run_cmd("ignore", "~/.config/foo")
        after = self.raw()
        for key in ("version", "repos", "watch", "fetch_minutes", "refresh_minutes", "notify_after_hours"):
            self.assertEqual(after[key], before[key], key)

    def test_unignore_removes_exact_match(self) -> None:
        result = self.run_cmd("unignore", "~/.config/hypr")
        self.assertTrue(result["ok"])
        self.assertEqual(result["ignore"], [])
        self.assertEqual(self.raw()["ignore"], [])

    def test_unignore_unknown_is_noop(self) -> None:
        result = self.run_cmd("unignore", "~/.config/absent")
        self.assertTrue(result["ok"])
        self.assertEqual(result["ignore"], ["~/.config/hypr"])

    def run_args(self, command: str, *args: str) -> dict:
        with patch("sys.stdin", io.StringIO("")):
            return ss.dispatch([command, *args], str(self.config))

    def test_ignore_positional_path_is_added(self) -> None:
        # `stow_sync.py ignore ~/x` used to answer ok and write nothing.
        result = self.run_args("ignore", "~/.config/foo")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.raw()["ignore"], ["~/.config/hypr", "~/.config/foo"])

    def test_ignore_positional_absolute_path_is_normalized(self) -> None:
        result = self.run_args("ignore", str(self.home / ".config" / "bar"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.raw()["ignore"], ["~/.config/hypr", "~/.config/bar"])

    def test_unignore_positional_path_is_removed(self) -> None:
        result = self.run_args("unignore", "~/.config/hypr")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.raw()["ignore"], [])

    def test_ignore_positional_paths_and_stdin_are_merged(self) -> None:
        with patch("sys.stdin", io.StringIO(json.dumps(["~/.config/from-stdin"]))):
            result = ss.dispatch(
                ["ignore", "~/.config/from-arg", "~/.config/from-stdin"], str(self.config)
            )
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            self.raw()["ignore"],
            ["~/.config/hypr", "~/.config/from-stdin", "~/.config/from-arg"],
        )

    def test_ignore_unknown_option_is_a_clear_error(self) -> None:
        for command in ("ignore", "unignore"):
            result = self.run_args(command, "--path", "~/.config/foo")
            self.assertFalse(result["ok"], command)
            self.assertIn("--path", result["error"], command)
            self.assertIn("stdin", result["error"], command)
            self.assertEqual(self.raw()["ignore"], ["~/.config/hypr"], command)

    def test_ignore_never_reads_a_terminal(self) -> None:
        # A human typing `ignore ~/x` has a terminal on stdin: reading it would
        # wait for an EOF that never comes, so the arguments alone decide.
        class NoReadTerminal(io.StringIO):
            def isatty(self) -> bool:
                return True

            def read(self, *args, **kwargs):  # pragma: no cover - must not run
                raise AssertionError("stdin was read on a terminal")

        with patch("sys.stdin", NoReadTerminal()):
            result = ss.dispatch(["ignore", "~/.config/from-arg"], str(self.config))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.raw()["ignore"], ["~/.config/hypr", "~/.config/from-arg"])


# --------------------------------------------------------------------------
# Unit 3: suggest-message (README section 5.4)
# --------------------------------------------------------------------------


class SuggestMessagePureTests(unittest.TestCase):
    def test_one_package_modified(self) -> None:
        paths = ["fish/.config/fish/config.fish"]
        statuses = {paths[0]: "modified"}
        self.assertEqual(
            ss.suggest_message(paths, statuses),
            "chore(fish): update config.fish",
        )

    def test_one_package_many_files(self) -> None:
        paths = [
            "fish/.config/fish/config.fish",
            "fish/.config/fish/a.fish",
            "fish/.config/fish/b.fish",
            "fish/.config/fish/c.fish",
            "fish/.config/fish/d.fish",
        ]
        statuses = {p: "modified" for p in paths}
        self.assertEqual(
            ss.suggest_message(paths, statuses),
            "chore(fish): update config.fish, a.fish, b.fish, +2 more",
        )

    def test_several_packages(self) -> None:
        paths = ["fish/.config/fish/config.fish", "nvim/.config/nvim/init.lua"]
        statuses = {p: "modified" for p in paths}
        self.assertEqual(ss.suggest_message(paths, statuses), "chore: update fish, nvim")

    def test_several_packages_more_than_two(self) -> None:
        paths = ["a/x", "b/y", "c/z", "d/w"]
        statuses = {p: "modified" for p in paths}
        self.assertEqual(ss.suggest_message(paths, statuses), "chore: update a, b, +2 more")

    def test_only_additions(self) -> None:
        paths = ["fish/.config/fish/new.fish"]
        statuses = {paths[0]: "untracked"}
        self.assertEqual(ss.suggest_message(paths, statuses), "feat(fish): add new.fish")

    def test_added_status_is_also_an_addition(self) -> None:
        paths = ["fish/.config/fish/new.fish"]
        statuses = {paths[0]: "added"}
        self.assertEqual(ss.suggest_message(paths, statuses), "feat(fish): add new.fish")


class SuggestMessageCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.config = self.env.root / "config.json"
        self.repo = self.env.home / ".dotfiles"
        init_repo(self.repo)
        write(self.repo / "fish" / ".config" / "fish" / "config.fish", "old\n")
        commit_all(self.repo, "c1")
        write_config(self.config, [{"path": str(self.repo), "target": "~", "packages": "auto"}])

    def suggest(self, payload) -> dict:
        with patch("sys.stdin", io.StringIO(json.dumps(payload))):
            return ss.dispatch(["suggest-message", "--repo", str(self.repo)], str(self.config))

    def test_modified_file_message(self) -> None:
        write(self.repo / "fish" / ".config" / "fish" / "config.fish", "new\n")
        result = self.suggest(["fish/.config/fish/config.fish"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "chore(fish): update config.fish")

    def test_untracked_file_is_feat(self) -> None:
        write(self.repo / "fish" / ".config" / "fish" / "new.fish", "n\n")
        result = self.suggest(["fish/.config/fish/new.fish"])
        self.assertEqual(result["message"], "feat(fish): add new.fish")

    def test_dict_payload_and_several_packages(self) -> None:
        write(self.repo / "nvim" / ".config" / "nvim" / "init.lua", "l\n")
        commit_all(self.repo, "add nvim")
        write(self.repo / "fish" / ".config" / "fish" / "config.fish", "new\n")
        write(self.repo / "nvim" / ".config" / "nvim" / "init.lua", "changed\n")
        result = self.suggest(
            {"paths": ["fish/.config/fish/config.fish", "nvim/.config/nvim/init.lua"]}
        )
        self.assertEqual(result["message"], "chore: update fish, nvim")

    def test_tilde_path_is_accepted(self) -> None:
        write(self.repo / "fish" / ".config" / "fish" / "config.fish", "new\n")
        result = self.suggest(["~/.dotfiles/fish/.config/fish/config.fish"])
        self.assertEqual(result["message"], "chore(fish): update config.fish")


# --------------------------------------------------------------------------
# Unit 3: status --short (README section 7)
# --------------------------------------------------------------------------


class StatusShortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        os.environ.pop("STOW_SYNC_STATE_DIR", None)
        self.addCleanup(lambda: os.environ.pop("STOW_SYNC_STATE_DIR", None))
        self.home = self.env.home
        self.config = self.env.root / "config.json"
        self.state_dir = self.env.root / "state"

    def short(self) -> str:
        return ss.cmd_status_short(["--short"], str(self.config), str(self.state_dir))

    def _repo_with_remote(self, name: str) -> Path:
        repo = self.home / name
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        bare = self.env.root / f"{name}.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(bare)],
            check=True,
            capture_output=True,
            env=git_test_env(),
        )
        git(repo, "remote", "add", "origin", str(bare))
        git(repo, "push", "-u", "-q", "origin", "main")
        return repo

    def test_clean_repo_is_empty(self) -> None:
        repo = self._repo_with_remote(".dotfiles")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        self.assertEqual(self.short(), "")

    def test_changed_and_untracked_segments(self) -> None:
        repo = self._repo_with_remote(".dotfiles")
        write(repo / "a.txt", "changed\n")
        write(repo / "new.txt", "n\n")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        self.assertEqual(self.short(), "dotfiles: 1 changed, 1 untracked")

    def test_unpushed_segment(self) -> None:
        repo = self._repo_with_remote(".dotfiles")
        write(repo / "b.txt", "b\n")
        commit_all(repo, "c2")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        self.assertEqual(self.short(), "dotfiles: 1 unpushed")

    def test_behind_segment(self) -> None:
        repo = self._repo_with_remote(".dotfiles")
        bare = self.env.root / ".dotfiles.git"
        other = self.env.root / "other"
        subprocess.run(["git", "clone", str(bare), str(other)], check=True, capture_output=True, env=git_test_env())
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        write(other / "b.txt", "b\n")
        commit_all(other, "c2")
        git(other, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        self.assertEqual(self.short(), "dotfiles: 1 behind")

    def test_multiple_repos_are_joined(self) -> None:
        one = self._repo_with_remote(".dotfiles")
        two = self._repo_with_remote("wallpapers")
        write(one / "a.txt", "changed\n")
        write(two / "a.txt", "changed\n")
        write_config(
            self.config,
            [
                {"path": str(one), "target": "~", "packages": "auto"},
                {"path": str(two), "target": "~", "packages": "auto"},
            ],
        )
        self.assertEqual(self.short(), "dotfiles: 1 changed · wallpapers: 1 changed")

    def test_first_run_creates_baseline_and_prints_nothing(self) -> None:
        # §5.3b: --short shares the baseline logic. A fresh state dir creates
        # baseline.json from the current candidates, so pre-existing files are
        # known and never reported as "new config".
        write(self.home / ".local" / "bin" / "tool", "x\n")
        write_config(self.config, [], watch=["~/.local/bin"])
        self.assertEqual(self.short(), "")
        self.assertTrue((self.state_dir / "baseline.json").exists())

    def test_known_candidate_does_not_add_segment(self) -> None:
        write(self.home / ".local" / "bin" / "tool", "x\n")
        write_config(self.config, [], watch=["~/.local/bin"])
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "baseline.json").write_text(
            json.dumps({"version": 1, "created": "x", "paths": ["~/.local/bin/tool"]}),
            encoding="utf-8",
        )
        self.assertEqual(self.short(), "")

    def test_new_file_after_baseline_shows_new_config(self) -> None:
        write(self.home / ".local" / "bin" / "tool", "x\n")
        write_config(self.config, [], watch=["~/.local/bin"])
        self.short()  # first run creates the baseline
        write(self.home / ".local" / "bin" / "another", "y\n")
        self.assertEqual(self.short(), "1 new config")

    def test_skips_stow_health(self) -> None:
        repo = self._repo_with_remote(".dotfiles")
        write(repo / "mypkg" / ".config" / "app" / "conf", "x\n")
        commit_all(repo, "add pkg")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        with patch.object(ss, "package_health", side_effect=AssertionError("stow health must be skipped")):
            self.assertEqual(self.short(), "dotfiles: 1 unpushed")

    def test_main_prints_plain_line(self) -> None:
        repo = self._repo_with_remote(".dotfiles")
        write(repo / "a.txt", "changed\n")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = ss.main(["--config", str(self.config), "--state-dir", str(self.state_dir), "status", "--short"])
        self.assertEqual(code, 0)
        self.assertEqual(buffer.getvalue(), "dotfiles: 1 changed\n")

    def test_main_prints_nothing_when_clean(self) -> None:
        repo = self._repo_with_remote(".dotfiles")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = ss.main(["--config", str(self.config), "--state-dir", str(self.state_dir), "status", "--short"])
        self.assertEqual(code, 0)
        self.assertEqual(buffer.getvalue(), "")


# --------------------------------------------------------------------------
# Recognise config-sync (README "Config-sync ownership")
# --------------------------------------------------------------------------


def empty_baseline(state_dir: Path) -> None:
    """Seed an empty baseline so every candidate is judged, not "known"."""
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "baseline.json").write_text(
        json.dumps({"version": 1, "created": "2026-01-01T00:00:00+00:00", "paths": []}),
        encoding="utf-8",
    )


def config_sync_plugin(home: Path) -> Path:
    """Create the installed config-sync plugin directory; return it."""
    plugin = home / ".config" / "omarchy" / "plugins" / "gladimdim.config-sync"
    plugin.mkdir(parents=True, exist_ok=True)
    write(plugin / "manifest.json", "{}\n")
    return plugin


def config_sync_clone() -> Path:
    """The default clone location config-sync uses under this temp XDG_DATA_HOME."""
    clone = Path(os.environ["XDG_DATA_HOME"]) / "omarchy-config-sync" / "repo"
    init_repo(clone)
    return clone


def commit_config_sync(clone: Path, rels: list, marker: dict | None = None) -> None:
    """Commit the given repo-relative paths, with an optional marker file."""
    for rel in rels:
        write(clone / rel, "carried\n")
    if marker is not None:
        write(clone / ".omarchy-config.json", json.dumps(marker) + "\n")
    git(clone, "add", "-A")
    # The author is set per command, so the fake clone never reads a global
    # identity (GIT_CONFIG_GLOBAL is /dev/null through git_test_env).
    git(
        clone,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "config-sync",
    )


class ConfigSyncTestBase(unittest.TestCase):
    """Shared temp HOME/XDG_DATA_HOME and a real fake config-sync clone.

    Every test also puts stubs for the desktop commands on ``PATH``, so a stray
    ``hyprctl``/``omarchy-shell``/``omarchy-restart-*``/notifier call is logged
    and fails the test instead of touching the owner's session.
    """

    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(
            os.environ,
            {"HOME": str(self.env.home), "XDG_DATA_HOME": str(self.env.root / "xdg-data")},
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)
        os.environ.pop("STOW_SYNC_STATE_DIR", None)
        self.addCleanup(lambda: os.environ.pop("STOW_SYNC_STATE_DIR", None))
        self.home = self.env.home
        self.config = self.env.root / "config.json"
        self.state_dir = self.env.root / "state"
        empty_baseline(self.state_dir)
        self.stub_log = self.env.root / "desktop-calls.log"
        self.stub_desktop_commands()

    def stub_desktop_commands(self) -> Path:
        """Prepend a stub dir so no test can reach the real desktop."""
        bin_dir = self.env.root / "stub-bin"
        bin_dir.mkdir(exist_ok=True)
        for name in (
            "hyprctl",
            "omarchy-shell",
            "omarchy-restart-waybar",
            "omarchy-restart-hyprctl",
            "notify-send",
        ):
            path = bin_dir / name
            path.write_text(
                "#!/bin/sh\n"
                'printf "%s\\n" "$(basename "$0")" >> ' + str(self.stub_log) + "\n",
                encoding="utf-8",
            )
            path.chmod(0o755)
        self._path_patch = patch.dict(
            os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}
        )
        self._path_patch.start()
        self.addCleanup(self._path_patch.stop)
        self.addCleanup(self.assert_no_desktop_command)
        return bin_dir

    def assert_no_desktop_command(self) -> None:
        calls = self.stub_log.read_text(encoding="utf-8") if self.stub_log.exists() else ""
        self.assertEqual(calls, "", "a desktop command ran during the tests")

    def status(self) -> dict:
        return ss.dispatch(["status"], str(self.config), str(self.state_dir))

    def candidates(self) -> dict:
        return {c["path"]: c for c in self.status()["candidates"]}

    def install(self, rels: list, marker: dict | None = None) -> Path:
        """A present config-sync: plugin dir plus a real clone with a commit."""
        config_sync_plugin(self.home)
        clone = config_sync_clone()
        commit_config_sync(clone, rels, marker)
        return clone


class ConfigSyncOwnershipTests(ConfigSyncTestBase):
    """S1: what config-sync owns on this machine, read from its clone."""

    # --- absent ---------------------------------------------------------

    def test_absent_config_sync_keeps_todays_payload(self) -> None:
        write(self.home / ".config" / "kitty" / "kitty.conf", "font_size 11\n")
        write(self.home / ".local" / "bin" / "my-tool", "#!/bin/sh\ntrue\n")
        write_config(self.config, [], watch=["~/.config/kitty", "~/.local/bin"])
        result = self.status()
        fixture = json.loads((FIXTURES / "status-candidates.json").read_text(encoding="utf-8"))
        # Nothing new except the notification count the fixtures predate: the
        # absent case must stay byte-identical in shape to today's payload.
        self.assertEqual(set(result) - set(fixture), {"notifications_sent"})
        self.assertNotIn("config_sync_crossings", result)
        self.assertIsNone(ss.config_sync_owned_paths())
        self.assertEqual(
            [c for c in result["candidates"] if c["reason"] == ss.CONFIG_SYNC_REASON], []
        )

    def test_absent_config_sync_runs_no_git(self) -> None:
        self.install(["bin/hyprglass-bar"])
        shutil.rmtree(self.home / ".config" / "omarchy" / "plugins" / "gladimdim.config-sync")
        write_config(self.config, [], watch=["~/.local/bin"])
        calls: list = []
        real = ss.run_git

        def counting(repo, args, *rest, **kwargs):
            if list(args) == ["ls-files", "-z"]:
                calls.append(repo)
            return real(repo, args, *rest, **kwargs)

        with patch.object(ss, "run_git", counting):
            self.status()
        self.assertEqual(calls, [])

    def test_a_clone_without_git_means_absent(self) -> None:
        config_sync_plugin(self.home)
        clone = Path(os.environ["XDG_DATA_HOME"]) / "omarchy-config-sync" / "repo"
        write(clone / "bin" / "hyprglass-bar", "carried\n")
        write(self.home / ".local" / "bin" / "hyprglass-bar", "#!/bin/sh\ntrue\n")
        write_config(self.config, [], watch=["~/.local/bin"])
        self.assertIsNone(ss.config_sync_owned_paths())
        self.assertNotEqual(self.candidates()["~/.local/bin/hyprglass-bar"]["reason"], ss.CONFIG_SYNC_REASON)

    # --- present --------------------------------------------------------

    def test_state_json_clone_path_wins_over_the_default(self) -> None:
        config_sync_plugin(self.home)
        custom = self.env.root / "elsewhere"
        init_repo(custom)
        commit_config_sync(custom, ["bin/hyprglass-bar"])
        state = Path(os.environ["XDG_DATA_HOME"]) / "omarchy-config-sync" / "state.json"
        write(state, json.dumps({"version": 1, "clone_path": str(custom)}) + "\n")
        write(self.home / ".local" / "bin" / "hyprglass-bar", "#!/bin/sh\ntrue\n")
        write_config(self.config, [], watch=["~/.local/bin"])
        self.assertIn(
            str(self.home / ".local" / "bin" / "hyprglass-bar"),
            ss.config_sync_owned_paths(),
        )

    def test_the_mapping_covers_every_carried_root(self) -> None:
        self.install(
            [
                "hypr/input.lua",
                "hypr/dev-webview.conf",
                "omarchy/branding/about.txt",
                "omarchy/extensions/omarchy-menu.jsonc",
                "omarchy/hooks/font-set.d/ghostty-resize.sh",
                "omarchy/agents/agent.md",
                "omarchy/shell.json",
                "omarchy/shell.toml",
                "omarchy/themes/heavengirl/theme.toml",
                "omarchy/theme.name",
                "terminals/alacritty.toml",
                "terminals/kitty.conf",
                "terminals/foot.ini",
                "plugins/pwnsxb.stow-sync/manifest.json",
                "bin/hyprglass-bar",
                "plugins.json",
            ],
            {"format": "omarchy-config", "version": 1},
        )
        owned = ss.config_sync_owned_paths()
        expected = {
            ".config/hypr/input.lua",
            ".config/hypr/dev-webview.conf",
            ".config/omarchy/branding/about.txt",
            ".config/omarchy/extensions/omarchy-menu.jsonc",
            ".config/omarchy/hooks/font-set.d/ghostty-resize.sh",
            ".config/omarchy/agents/agent.md",
            ".config/omarchy/shell.json",
            ".config/omarchy/shell.toml",
            ".config/omarchy/themes/heavengirl/theme.toml",
            ".local/state/omarchy/current/theme.name",
            ".config/alacritty/alacritty.toml",
            ".config/kitty/kitty.conf",
            ".config/foot/foot.ini",
            ".config/omarchy/plugins/pwnsxb.stow-sync/manifest.json",
            ".local/bin/hyprglass-bar",
        }
        self.assertEqual({ss.to_tilde(p) for p in owned}, {"~/" + rel for rel in expected})

    def test_machine_local_blocks_ownership_of_its_folder(self) -> None:
        self.install(
            ["terminals/ghostty.config"],
            {"format": "omarchy-config", "version": 1, "machine_local": ["terminals/ghostty.config"]},
        )
        write(self.home / ".config" / "ghostty" / "config", "font-size = 11\n")
        write_config(self.config, [], watch=["~/.config"])
        owned = ss.config_sync_owned_paths()
        self.assertNotIn(str(self.home / ".config" / "ghostty" / "config"), owned)
        self.assertNotEqual(self.candidates()["~/.config/ghostty"]["reason"], ss.CONFIG_SYNC_REASON)

    def test_an_unreadable_marker_means_absent(self) -> None:
        # The marker is this machine's own statement of what stays local, so a
        # marker that cannot be parsed must never turn a machine-local path into
        # an owned one: the whole answer degrades to "absent".
        config_sync_plugin(self.home)
        clone = config_sync_clone()
        write(clone / "terminals" / "ghostty.config", "carried\n")
        write(clone / ".omarchy-config.json", "{not json\n")
        git(clone, "add", "-A")
        git(
            clone,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "broken marker",
        )
        write(self.home / ".config" / "ghostty" / "config", "font-size = 11\n")
        write_config(self.config, [], watch=["~/.config"])
        self.assertIsNone(ss.config_sync_owned_paths())
        self.assertNotEqual(self.candidates()["~/.config/ghostty"]["reason"], ss.CONFIG_SYNC_REASON)

    def test_hypr_monitors_is_machine_local_by_default(self) -> None:
        self.install(["hypr/input.lua", "hypr/monitors.lua"])
        owned = ss.config_sync_owned_paths()
        self.assertIn(str(self.home / ".config" / "hypr" / "input.lua"), owned)
        self.assertNotIn(str(self.home / ".config" / "hypr" / "monitors.lua"), owned)

    def test_skip_names_match_config_sync_1_6(self) -> None:
        # Mirrors config-sync v1.6.0 BackupNameTests (PR #38).
        for name in (
            "kitty.conf.bak",
            "kitty.conf.bak.1",
            "kitty.conf.bak-spaces-merged",
            "kitty.conf.backup",
            "kitty.conf.orig",
            "kitty.conf.old",
            "kitty.conf~",
            "kitty.conf.swp",
            "kitty.conf.swo",
        ):
            self.assertTrue(ss._config_sync_skip_name(name), name)
        for name in (
            "bakery.lua",
            "kitty.conf",
            "backup-plan.conf",
            "notes.bakery.md",
            "old.conf",
        ):
            self.assertFalse(ss._config_sync_skip_name(name), name)

    def test_skipped_names_and_dirs_in_clone_are_not_owned(self) -> None:
        # Even if a clone tracks editor/backup leftovers, skipped dirs, or
        # unmanaged root files (PR #37 / PR #38), Stow Sync must not treat
        # them as owned by config-sync.
        self.install(
            [
                "hypr/bakery.lua",
                "hypr/backup-plan.conf",
                "hypr/old.conf",
                "hypr/bindings.lua.bak-merged",
                "omarchy/hooks/post-update.d/setup-agent.hook",
                "omarchy/hooks/post-update.d/plugin-patches-update.bak-spaces-merged",
                "plugins/demo.widget/Main.qml",
                "plugins/demo.widget/Main.qml.backup",
                "plugins/demo.widget/Main.qml.swp",
                "plugins/demo.widget/__pycache__/helper.pyc",
                "bin/hyprglass-bar",
                "bin/hyprglass-bar.orig",
                "omarchy/themes/heavengirl/theme.toml",
                "omarchy/themes/heavengirl/theme.toml.old",
                "notes.txt",
            ],
            {"format": "omarchy-config", "version": 1},
        )
        owned = {ss.to_tilde(p) for p in ss.config_sync_owned_paths()}
        self.assertEqual(
            owned,
            {
                "~/.config/hypr/bakery.lua",
                "~/.config/hypr/backup-plan.conf",
                "~/.config/hypr/old.conf",
                "~/.config/omarchy/hooks/post-update.d/setup-agent.hook",
                "~/.config/omarchy/plugins/demo.widget/Main.qml",
                "~/.local/bin/hyprglass-bar",
                "~/.config/omarchy/themes/heavengirl/theme.toml",
            },
        )

    def test_plugins_json_ids_only_option_in_marker_is_tolerated(self) -> None:
        # PR #39: `.omarchy-config.json` may set `plugin_list.track_versions: false`
        # and `plugins.json` may omit version/commit fields.
        clone = self.install(
            ["terminals/kitty.conf", "terminals/ghostty.config"],
            {
                "format": "omarchy-config",
                "version": 1,
                "machine_local": ["terminals/ghostty.config"],
                "plugin_list": {"track_versions": False},
            },
        )
        write(
            clone / "plugins.json",
            json.dumps(
                {
                    "format": "omarchy-config-plugins",
                    "version": 1,
                    "plugins": {
                        "demo.widget": {
                            "name": "Demo",
                            "source": "https://github.com/example/demo-widget",
                        }
                    },
                }
            )
            + "\n",
        )
        git(clone, "add", "plugins.json")
        git(
            clone,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "ids-only plugins.json",
        )
        owned = ss.config_sync_owned_paths()
        self.assertEqual(
            {ss.to_tilde(p) for p in owned},
            {"~/.config/kitty/kitty.conf"},
        )

    def test_ownership_is_read_once_per_command(self) -> None:
        self.install(["terminals/kitty.conf"])
        write(self.home / ".config" / "kitty" / "kitty.conf", "font_size 11\n")
        write_config(self.config, [], watch=["~/.config/kitty"])
        real = ss.run_git
        self.calls: list = []

        def counting(repo, args, *rest, **kwargs):
            if list(args) == ["ls-files", "-z"]:
                self.calls.append(repo)
            return real(repo, args, *rest, **kwargs)

        with patch.object(ss, "run_git", counting):
            self.status()
            self.assertEqual(len(self.calls), 1)
            ss.cmd_status_short(["--short"], str(self.config), str(self.state_dir))
            self.assertEqual(len(self.calls), 2)

    def test_status_never_runs_a_desktop_command(self) -> None:
        self.install(["bin/hyprglass-bar"])
        write(self.home / ".local" / "bin" / "hyprglass-bar", "#!/bin/sh\ntrue\n")
        write_config(self.config, [], watch=["~/.local/bin"])
        self.status()
        self.assertFalse(self.stub_log.exists())

    # --- lexical comparison --------------------------------------------

    def test_a_symlinked_parent_still_matches_lexically(self) -> None:
        owned = {str(self.home / ".config" / "omarchy" / "shell.json")}
        elsewhere = self.env.root / "folded-omarchy"
        write(elsewhere / "shell.json", "{}\n")
        (self.home / ".config").mkdir(parents=True, exist_ok=True)
        (self.home / ".config" / "omarchy").symlink_to(elsewhere, target_is_directory=True)
        candidate = str(self.home / ".config" / "omarchy" / "shell.json")
        self.assertNotEqual(os.path.realpath(candidate), candidate)
        self.assertTrue(ss.config_sync_owns(candidate, owned))

    # --- local referenced helpers (Config Sync v1.6.0 helper scan) -----

    def test_referenced_local_helper_not_yet_in_clone_is_owned(self) -> None:
        self.install(["terminals/kitty.conf"])
        write(
            self.home / ".config" / "hypr" / "autostart.lua",
            'o.exec_once(os.getenv("HOME") .. "/.local/bin/hyprglass-patched-swap")\n',
        )
        write(
            self.home / ".config" / "hypr" / "bindings.lua",
            'o.bind("SUPER", "K", "my-bind-helper --flag")\n',
        )
        write(
            self.home / ".config" / "omarchy" / "hooks" / "theme-set",
            '#!/bin/sh\nexec "$HOME/.local/bin/hook-helper"\n',
        )
        write(
            self.home / ".config" / "omarchy" / "plugins" / "demo.plugin" / "run",
            '#!/bin/sh\n"$HOME/.local/bin/plugin-helper"\n',
        )
        for name in (
            "hyprglass-patched-swap",
            "my-bind-helper",
            "hook-helper",
            "plugin-helper",
            "unreferenced-helper",
        ):
            write(self.home / ".local" / "bin" / name, "#!/bin/sh\ntrue\n")

        owned = ss.config_sync_owned_paths()
        self.assertIsNotNone(owned)
        tilde = {ss.to_tilde(p) for p in owned}
        for name in (
            "hyprglass-patched-swap",
            "my-bind-helper",
            "hook-helper",
            "plugin-helper",
        ):
            self.assertIn(f"~/.local/bin/{name}", tilde)
        self.assertNotIn("~/.local/bin/unreferenced-helper", tilde)

    def test_referenced_local_helper_filters_symlinks_backups_and_machine_local(self) -> None:
        self.install(
            ["terminals/kitty.conf"],
            marker={"machine_local": ["bin/local-only-helper"]},
        )
        write(
            self.home / ".config" / "hypr" / "autostart.lua",
            "\n".join(
                [
                    'o.exec_once("~/.local/bin/stowed-helper")',
                    'o.exec_once("~/.local/bin/foo.bak-2026-11-20")',
                    'o.exec_once("~/.local/bin/local-only-helper")',
                    'o.exec_once("~/.local/bin/missing-helper")',
                ]
            )
            + "\n",
        )
        real_target = self.env.root / "dotfiles" / "bin" / ".local" / "bin" / "stowed-helper"
        write(real_target, "#!/bin/sh\ntrue\n")
        (self.home / ".local" / "bin").mkdir(parents=True, exist_ok=True)
        (self.home / ".local" / "bin" / "stowed-helper").symlink_to(real_target)
        write(self.home / ".local" / "bin" / "foo.bak-2026-11-20", "#!/bin/sh\ntrue\n")
        write(self.home / ".local" / "bin" / "local-only-helper", "#!/bin/sh\ntrue\n")

        owned = ss.config_sync_owned_paths()
        self.assertIsNotNone(owned)
        tilde = {ss.to_tilde(p) for p in owned}
        self.assertNotIn("~/.local/bin/stowed-helper", tilde)
        self.assertNotIn("~/.local/bin/foo.bak-2026-11-20", tilde)
        self.assertNotIn("~/.local/bin/local-only-helper", tilde)
        self.assertNotIn("~/.local/bin/missing-helper", tilde)


class ConfigSyncVerdictTests(ConfigSyncTestBase):
    """S2: an owned path is recommended Ignore, and never overrides `never`."""

    def test_owned_file_and_folder_are_ignored(self) -> None:
        self.install(["bin/hyprglass-bar", "terminals/kitty.conf"])
        write(self.home / ".local" / "bin" / "hyprglass-bar", "#!/bin/sh\nexec true\n")
        write(self.home / ".config" / "kitty" / "kitty.conf", "font_size 11\n")
        write_config(self.config, [], watch=["~/.local/bin", "~/.config"])
        candidates = self.candidates()
        for path in ("~/.local/bin/hyprglass-bar", "~/.config/kitty"):
            self.assertEqual(candidates[path]["verdict"], ss.VERDICT_IGNORE, path)
            self.assertEqual(candidates[path]["reason"], ss.CONFIG_SYNC_REASON, path)
        self.assertEqual(ss.CONFIG_SYNC_REASON, "Managed by config-sync")
        self.assertLessEqual(len(ss.CONFIG_SYNC_REASON), ss.MAX_REASON_CHARS)

    def test_pending_referenced_helper_gets_plain_pending_reason(self) -> None:
        self.install(["bin/already-tracked"])
        write(
            self.home / ".config" / "hypr" / "autostart.lua",
            'o.exec_once(os.getenv("HOME") .. "/.local/bin/hyprglass-patched-swap")\n',
        )
        write(self.home / ".local" / "bin" / "already-tracked", "#!/bin/sh\ntrue\n")
        write(self.home / ".local" / "bin" / "hyprglass-patched-swap", "#!/bin/sh\ntrue\n")
        write_config(self.config, [], watch=["~/.local/bin"])
        candidates = self.candidates()
        tracked = candidates["~/.local/bin/already-tracked"]
        pending = candidates["~/.local/bin/hyprglass-patched-swap"]
        self.assertEqual(tracked["verdict"], ss.VERDICT_IGNORE)
        self.assertEqual(tracked["reason"], ss.CONFIG_SYNC_REASON)
        self.assertEqual(pending["verdict"], ss.VERDICT_IGNORE)
        self.assertEqual(pending["reason"], ss.CONFIG_SYNC_PENDING_REASON)
        self.assertNotEqual(ss.CONFIG_SYNC_PENDING_REASON, ss.CONFIG_SYNC_REASON)
        self.assertLessEqual(len(ss.CONFIG_SYNC_PENDING_REASON), ss.MAX_REASON_CHARS)

    def test_a_secret_inside_a_pending_helper_stays_never(self) -> None:
        self.install(["terminals/kitty.conf"])
        write(
            self.home / ".config" / "hypr" / "autostart.lua",
            'o.exec_once("~/.local/bin/leaky-pending")\n',
        )
        write(
            self.home / ".local" / "bin" / "leaky-pending",
            "#!/bin/sh\nTOKEN=ghp_" + "a1B2c3D4" * 5 + "\n",
        )
        write_config(self.config, [], watch=["~/.local/bin"])
        candidate = self.candidates()["~/.local/bin/leaky-pending"]
        self.assertEqual(candidate["verdict"], ss.VERDICT_NEVER)
        self.assertNotEqual(candidate["reason"], ss.CONFIG_SYNC_PENDING_REASON)

    def test_a_folder_is_owned_only_when_every_file_is_owned(self) -> None:
        self.install(["terminals/kitty.conf"])
        write(self.home / ".config" / "kitty" / "kitty.conf", "font_size 11\n")
        write(self.home / ".config" / "kitty" / "theme.conf", "background #000000\n")
        write_config(self.config, [], watch=["~/.config"])
        candidate = self.candidates()["~/.config/kitty"]
        self.assertNotEqual(candidate["verdict"], ss.VERDICT_IGNORE)
        self.assertNotEqual(candidate["reason"], ss.CONFIG_SYNC_REASON)

    def test_a_backup_file_neither_owns_nor_blocks_a_folder(self) -> None:
        # config-sync skips backup and editor leftovers, so they are not its
        # material: the folder stays owned, and on its own a backup keeps
        # today's reason.
        self.install(["terminals/kitty.conf"])
        write(self.home / ".config" / "kitty" / "kitty.conf", "font_size 11\n")
        backup = self.home / ".config" / "kitty" / "kitty.conf.bak"
        write(backup, "font_size 10\n")
        write_config(self.config, [], watch=["~/.config"])
        self.assertEqual(self.candidates()["~/.config/kitty"]["reason"], ss.CONFIG_SYNC_REASON)
        verdict, reason = ss.candidate_verdict(str(backup))
        self.assertEqual(verdict, ss.VERDICT_IGNORE)
        self.assertIn("backup", reason.lower())

    def test_v1_6_backup_and_editor_leftovers_do_not_block_owned_folder(self) -> None:
        self.install(["terminals/kitty.conf"])
        kitty = self.home / ".config" / "kitty"
        write(kitty / "kitty.conf", "font_size 11\n")
        for leftover in (
            "kitty.conf.bak-spaces-merged",
            "kitty.conf.backup",
            "kitty.conf.orig",
            "kitty.conf.old",
            "kitty.conf.swp",
            "kitty.conf.swo",
            "kitty.conf~",
        ):
            write(kitty / leftover, "leftover\n")
        write_config(self.config, [], watch=["~/.config"])
        self.assertEqual(self.candidates()["~/.config/kitty"]["verdict"], ss.VERDICT_IGNORE)
        self.assertEqual(self.candidates()["~/.config/kitty"]["reason"], ss.CONFIG_SYNC_REASON)

        # A real file whose name merely contains "bak"/"backup"/"old" still
        # blocks ownership when config-sync does not carry it.
        for real_name in ("bakery.lua", "backup-plan.conf", "old.conf"):
            extra = kitty / real_name
            write(extra, "real config\n")
            self.assertNotEqual(
                self.candidates()["~/.config/kitty"]["reason"],
                ss.CONFIG_SYNC_REASON,
                real_name,
            )
            extra.unlink()

    def test_a_secret_inside_an_owned_path_stays_never(self) -> None:
        self.install(["bin/hyprglass-bar"])
        write(
            self.home / ".local" / "bin" / "hyprglass-bar",
            "#!/bin/sh\nTOKEN=ghp_" + "a1B2c3D4" * 5 + "\n",
        )
        write_config(self.config, [], watch=["~/.local/bin"])
        candidate = self.candidates()["~/.local/bin/hyprglass-bar"]
        self.assertEqual(candidate["verdict"], ss.VERDICT_NEVER)
        self.assertNotEqual(candidate["reason"], ss.CONFIG_SYNC_REASON)

    def test_the_real_terminal_layout_is_ignored_even_when_known(self) -> None:
        # The owner's machine: each terminal folder holds only the file
        # config-sync carries as `terminals/*`, kitty also keeps a stray
        # `*.bak.<suffix>` file (config-sync's SKIP_NAME_RE skips it), and all
        # three folders are already in the baseline from an earlier run, so
        # their candidates are `known`. They must still report config-sync's
        # verdict instead of an empty one: the owner drops the now-redundant
        # ignore entries and the panel keeps hiding them with the right reason.
        self.install(
            ["terminals/alacritty.toml", "terminals/foot.ini", "terminals/kitty.conf"],
            {"machine_local": ["terminals/ghostty.config"]},
        )
        write(self.home / ".config" / "alacritty" / "alacritty.toml", "font_size = 11\n")
        write(self.home / ".config" / "foot" / "foot.ini", "font=monospace:size=11\n")
        write(self.home / ".config" / "kitty" / "kitty.conf", "font_size 11\n")
        write(self.home / ".config" / "kitty" / "kitty.conf.bak.DIbKyz", "font_size 10\n")
        known = ["~/.config/alacritty", "~/.config/foot", "~/.config/kitty"]
        (self.state_dir / "baseline.json").write_text(
            json.dumps({"version": 1, "created": "2026-10-09T20:08:53+00:00", "paths": known}),
            encoding="utf-8",
        )
        write_config(self.config, [], watch=["~/.config/*"])
        candidates = self.candidates()
        for path in known:
            candidate = candidates[path]
            self.assertTrue(candidate["known"], path)
            self.assertEqual(candidate["verdict"], ss.VERDICT_IGNORE, path)
            self.assertEqual(candidate["reason"], ss.CONFIG_SYNC_REASON, path)

    def test_a_known_candidate_without_config_sync_keeps_an_empty_verdict(self) -> None:
        write(self.home / ".config" / "kitty" / "kitty.conf", "font_size 11\n")
        (self.state_dir / "baseline.json").write_text(
            json.dumps({"version": 1, "created": "2026-01-01T00:00:00+00:00",
                        "paths": ["~/.config/kitty"]}),
            encoding="utf-8",
        )
        write_config(self.config, [], watch=["~/.config/*"])
        candidate = self.candidates()["~/.config/kitty"]
        self.assertEqual(candidate["verdict"], "")
        self.assertEqual(candidate["reason"], "")

    def test_the_badge_and_the_short_line_both_use_ownership(self) -> None:
        self.install(["bin/hyprglass-bar"])
        write(self.home / ".local" / "bin" / "hyprglass-bar", "#!/bin/sh\ntrue\n")
        write_config(self.config, [], watch=["~/.local/bin"])
        self.assertEqual(self.status()["summary"]["count"], 0)
        self.assertEqual(ss.cmd_status_short(["--short"], str(self.config), str(self.state_dir)), "")
        write(self.home / ".local" / "bin" / "my-tool", "#!/bin/sh\ntrue\n")
        self.assertEqual(
            ss.cmd_status_short(["--short"], str(self.config), str(self.state_dir)),
            "1 new config",
        )


class ConfigSyncPushClashTests(ConfigSyncTestBase):
    """Improvement 4: warn before a Stow Sync upload that clashes with Config Sync."""

    def _setup_repo_ahead(self, files: dict[str, str]) -> tuple[Path, Path]:
        remote = self.env.root / "remote.git"
        git(self.env.root, "init", "--bare", str(remote))
        repo = self.home / ".dotfiles"
        init_repo(repo)
        write(repo / "README.md", "# dotfiles\n")
        commit_all(repo, "init")
        git(repo, "remote", "add", "origin", str(remote))
        git(repo, "push", "-u", "origin", "main")
        for rel, content in files.items():
            write(repo / rel, content)
        commit_all(repo, "add files")
        write_config(self.config, [{"path": "~/.dotfiles", "target": "~", "packages": "auto"}])
        return repo, remote

    def _install_stub_config_sync(self, body: str, install_clone: bool = True) -> Path:
        if install_clone:
            self.install(["terminals/kitty.conf"])
        script = self.home / ss.CONFIG_SYNC_PLUGIN_REL / "scripts" / "config_sync.py"
        write(script, body)
        return script

    def _remote_head(self, remote: Path) -> str:
        return git(remote, "rev-parse", "main").stdout.strip()

    def _local_head(self, repo: Path) -> str:
        return git(repo, "rev-parse", "HEAD").stdout.strip()

    def test_push_warns_on_overlap_and_pushes_with_allow_clash(self) -> None:
        repo, remote = self._setup_repo_ahead({
            "bin/.local/bin/hyprglass-patched-swap": "#!/bin/sh\ntrue\n",
            "kitty/.config/kitty/kitty.conf": "font_size 12\n",
        })
        argv_log = self.env.root / "cs-argv.log"
        payload = {
            "ok": True,
            "configured": True,
            "diff": {
                "files": [
                    {
                        "path": "terminals/kitty.conf",
                        "status": "local",
                        "default_publish": True,
                        "hidden": False,
                        "removal": False,
                    }
                ],
                "bundles": [
                    {
                        "id": "helpers",
                        "status": "added-local",
                        "default_publish": True,
                        "hidden": False,
                        "removal": False,
                        "files": ["bin/hyprglass-patched-swap"],
                    }
                ],
                "plugin_list": [],
            },
        }
        self._install_stub_config_sync(
            "import json, sys\n"
            f"open({str(argv_log)!r}, 'a', encoding='utf-8').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"print(json.dumps({payload!r}))\n"
        )
        before_remote = self._remote_head(remote)
        res = ss.cmd_push(["--repo", "~/.dotfiles"], str(self.config), str(self.state_dir))
        self.assertTrue(res["ok"])
        self.assertFalse(res.get("pushed"))
        self.assertTrue(res.get("clash"))
        self.assertEqual(
            res.get("clashes"),
            ["~/.config/kitty/kitty.conf", "~/.local/bin/hyprglass-patched-swap"],
        )
        # Never pushed, and config_sync.py was called ONLY with ["status"].
        self.assertEqual(self._remote_head(remote), before_remote)
        self.assertEqual(
            [json.loads(line) for line in argv_log.read_text(encoding="utf-8").splitlines()],
            [["status"]],
        )
        # --allow-clash proceeds with the push.
        forced = ss.cmd_push(
            ["--repo", "~/.dotfiles", "--allow-clash"], str(self.config), str(self.state_dir)
        )
        self.assertEqual(forced, {"ok": True, "pushed": True})
        self.assertEqual(self._remote_head(remote), self._local_head(repo))

    def test_push_stays_silent_when_no_overlap_or_non_publishable(self) -> None:
        repo, remote = self._setup_repo_ahead({
            "bin/.local/bin/hyprglass-patched-swap": "#!/bin/sh\ntrue\n",
        })
        payload = {
            "ok": True,
            "configured": True,
            "diff": {
                "files": [
                    {"path": "terminals/alacritty.toml", "status": "local", "default_publish": True},
                    {"path": "bin/hyprglass-patched-swap", "status": "identical", "default_publish": True},
                    {"path": "bin/hyprglass-patched-swap", "status": "local", "default_publish": False},
                    {"path": "bin/hyprglass-patched-swap", "status": "local", "default_publish": True, "hidden": True},
                    {"path": "bin/hyprglass-patched-swap", "status": "local", "default_publish": True, "removal": True},
                ],
                "bundles": [
                    {
                        "id": "hidden-helpers",
                        "status": "added-local",
                        "default_publish": True,
                        "hidden": True,
                        "files": ["bin/hyprglass-patched-swap"],
                    }
                ],
            },
        }
        self._install_stub_config_sync(f"import json\nprint(json.dumps({payload!r}))\n")
        res = ss.cmd_push(["--repo", "~/.dotfiles"], str(self.config), str(self.state_dir))
        self.assertEqual(res, {"ok": True, "pushed": True})
        self.assertEqual(self._remote_head(remote), self._local_head(repo))

    def test_push_skips_warning_on_every_config_sync_failure(self) -> None:
        self.install(["terminals/kitty.conf"])
        cases = (
            ("absent", None),
            ("nonzero", "import sys\nsys.exit(2)\n"),
            ("invalid_json", "print('not json')\n"),
            ("unconfigured", "import json\nprint(json.dumps({'ok': True, 'configured': False, 'diff': {}}))\n"),
            ("timeout", "import time\ntime.sleep(5)\n"),
        )
        for idx, (label, stub_body) in enumerate(cases):
            with self.subTest(label):
                repo = self.home / ".dotfiles"
                if idx == 0:
                    repo, remote = self._setup_repo_ahead({
                        "bin/.local/bin/helper-0": "#!/bin/sh\ntrue\n",
                    })
                else:
                    write(repo / f"bin/.local/bin/helper-{idx}", "#!/bin/sh\ntrue\n")
                    commit_all(repo, f"add helper-{idx}")
                script = self.home / ss.CONFIG_SYNC_PLUGIN_REL / "scripts" / "config_sync.py"
                if stub_body is None:
                    if script.exists():
                        script.unlink()
                else:
                    self._install_stub_config_sync(stub_body, install_clone=False)
                with patch.object(ss, "CONFIG_SYNC_STATUS_TIMEOUT", 0.2):
                    res = ss.cmd_push(["--repo", "~/.dotfiles"], str(self.config), str(self.state_dir))
                self.assertEqual(res, {"ok": True, "pushed": True}, label)
                self.assertEqual(self._remote_head(remote), self._local_head(repo), label)


class ConfigSyncCrossingTests(ConfigSyncTestBase):
    """S3: Stow-managed paths config-sync also carries, listed read-only."""

    def test_a_crossing_is_listed_and_never_counted(self) -> None:
        repo = self.home / ".dotfiles"
        init_repo(repo)
        write(repo / "omarchy" / ".config" / "omarchy" / "hooks" / "post-update.d" / "my-hook", "#!/bin/sh\ntrue\n")
        commit_all(repo, "c1")
        # config-sync is installed first, so its plugin dir exists inside
        # ~/.config/omarchy before Stow links into that tree.
        self.install(["omarchy/hooks/post-update.d/my-hook"])
        stow_apply(repo, self.home, "omarchy")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        result = self.status()
        self.assertEqual(
            result["config_sync_crossings"],
            [
                {
                    "path": "~/.config/omarchy/hooks/post-update.d/my-hook",
                    "package": "omarchy",
                    "repo_rel": "omarchy/.config/omarchy/hooks/post-update.d/my-hook",
                }
            ],
        )
        self.assertEqual(result["summary"]["count"], 0)

    def test_no_crossing_key_when_the_list_is_empty(self) -> None:
        repo = self.home / ".dotfiles"
        init_repo(repo)
        write(repo / "fish" / ".config" / "fish" / "config.fish", "set -g x A 1\n")
        commit_all(repo, "c1")
        self.install(["terminals/kitty.conf"])
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        self.assertNotIn("config_sync_crossings", self.status())

    def test_an_absent_config_sync_has_no_crossings(self) -> None:
        repo = self.home / ".dotfiles"
        init_repo(repo)
        write(repo / "omarchy" / ".config" / "omarchy" / "hooks" / "my-hook", "#!/bin/sh\ntrue\n")
        commit_all(repo, "c1")
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])
        self.assertNotIn("config_sync_crossings", self.status())


# --------------------------------------------------------------------------
# Unit 4d Task 1: repo info fields (README section 8, Unit 4d)
# --------------------------------------------------------------------------


ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


class SanitizeUrlTests(unittest.TestCase):
    def test_strips_user_and_password(self) -> None:
        self.assertEqual(
            ss.sanitize_url("https://user:secret@github.com/u/r.git"),
            "https://github.com/u/r.git",
        )

    def test_strips_token_only_userinfo(self) -> None:
        self.assertEqual(
            ss.sanitize_url("https://ghp_secretToken123@github.com/u/r.git"),
            "https://github.com/u/r.git",
        )

    def test_keeps_conventional_ssh_username(self) -> None:
        # ``git@`` is the standard SSH user, not a credential.
        self.assertEqual(
            ss.sanitize_url("ssh://git@github.com/u/r.git"),
            "ssh://git@github.com/u/r.git",
        )
        self.assertEqual(
            ss.sanitize_url("git@github.com:u/r.git"),
            "git@github.com:u/r.git",
        )

    def test_plain_and_empty_values_pass_through(self) -> None:
        self.assertEqual(ss.sanitize_url("https://github.com/u/r.git"), "https://github.com/u/r.git")
        self.assertEqual(ss.sanitize_url(""), "")
        self.assertEqual(ss.sanitize_url(None), "")


class StatusInfoFieldTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.config = self.env.root / "config.json"
        self.state_dir = self.env.root / "state"

    def status(self, *extra: str) -> dict:
        return ss.dispatch(["status", *extra], str(self.config), str(self.state_dir))

    def _use(self, repo: Path, packages="auto") -> None:
        write_config(
            self.config,
            [{"path": str(repo), "target": str(self.home), "packages": packages}],
        )

    def test_remote_head_subject_and_time(self) -> None:
        bare, repo = make_bare_and_clone(self.env.root)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1 first commit")
        git(repo, "push", "-q", "origin", "main")
        self._use(repo)
        entry = self.status()["repos"][0]
        self.assertEqual(entry["remote_url"], str(bare))
        self.assertEqual(entry["head"], git(repo, "rev-parse", "--short", "HEAD").stdout.strip())
        self.assertEqual(entry["head_subject"], "c1 first commit")
        self.assertIsNotNone(entry["head_time"])
        self.assertRegex(entry["head_time"], ISO_RE)

    def test_remote_url_strips_embedded_credentials(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        git(repo, "remote", "add", "origin", "https://user:secret@example.com/x.git")
        self._use(repo)
        entry = self.status()["repos"][0]
        self.assertEqual(entry["remote_url"], "https://example.com/x.git")
        self.assertNotIn("secret", entry["remote_url"])

    def test_no_origin_has_empty_remote_url(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        self._use(repo)
        self.assertEqual(self.status()["repos"][0]["remote_url"], "")

    def test_missing_repo_info_defaults(self) -> None:
        self._use(self.env.root / "nope")
        entry = self.status()["repos"][0]
        self.assertFalse(entry["exists"])
        self.assertEqual(entry["remote_url"], "")
        self.assertEqual(entry["head"], "")
        self.assertEqual(entry["head_subject"], "")
        self.assertIsNone(entry["head_time"])
        self.assertEqual(entry["stowed_packages"], 0)
        self.assertEqual(entry["stowed_files"], 0)
        self.assertIsNone(entry["last_publish"])
        self.assertEqual(entry["incoming_commits"], [])

    def test_stowed_packages_and_files_count_only_healthy(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "fish" / ".config" / "fish" / "config.fish", "set -gx X 1\n")
        write(repo / "fish" / ".config" / "fish" / "conf.d" / "abbr.fish", "abbr -a g git\n")
        write(repo / "extra" / ".config" / "extra" / "conf", "x\n")
        commit_all(repo, "c1")
        stow_apply(repo, self.home, "fish")
        self._use(repo)
        entry = self.status()["repos"][0]
        health = {p["name"]: p["health"] for p in entry["packages"]}
        self.assertEqual(health, {"fish": "ok", "extra": "pending"})
        self.assertEqual(entry["stowed_packages"], 1)
        self.assertEqual(entry["stowed_files"], 2)

    def test_last_publish_reads_state_dir_file(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        when = "2026-10-09T12:34:56-05:00"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "publish.json").write_text(
            json.dumps({str(repo): when}), encoding="utf-8"
        )
        self._use(repo)
        self.assertEqual(self.status()["repos"][0]["last_publish"], when)

    def test_last_publish_null_without_file(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        self._use(repo)
        self.assertIsNone(self.status()["repos"][0]["last_publish"])

    def test_incoming_commits_lists_remote_commits_when_behind(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        other = self.env.root / "other"
        subprocess.run(["git", "clone", str(bare), str(other)], check=True, capture_output=True, env=git_test_env())
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        write(other / "b.txt", "b\n")
        commit_all(other, "c2 from remote")
        git(other, "push", "-q", "origin", "main")
        git(work, "fetch", "-q", "origin")
        self._use(work)
        entry = self.status()["repos"][0]
        self.assertEqual(entry["behind"], 1)
        self.assertEqual([c["subject"] for c in entry["incoming_commits"]], ["c2 from remote"])
        self.assertTrue(entry["incoming_commits"][0]["hash"])

    def test_status_info_fields_do_not_mutate_repo(self) -> None:
        repo = self.env.root / "repo"
        init_repo(repo)
        write(repo / "a.txt", "a\n")
        commit_all(repo, "c1")
        before = git(repo, "status", "--porcelain").stdout
        before_head = git(repo, "rev-parse", "HEAD").stdout
        self._use(repo)
        self.status()
        self.assertEqual(git(repo, "status", "--porcelain").stdout, before)
        self.assertEqual(git(repo, "rev-parse", "HEAD").stdout, before_head)


class PublishStampTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.config = self.env.root / "config.json"
        self.state_dir = self.env.root / "state"
        self.publish_file = self.state_dir / "publish.json"

    def _use(self, repo: Path) -> None:
        write_config(self.config, [{"path": str(repo), "target": "~", "packages": "auto"}])

    def push(self, repo: Path) -> dict:
        return ss.dispatch(["push", "--repo", str(repo)], str(self.config), str(self.state_dir))

    def test_successful_push_records_publish_time(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        write(work / "b.txt", "b\n")
        commit_all(work, "c2")
        self._use(work)
        result = self.push(work)
        self.assertTrue(result.get("pushed"))
        data = json.loads(self.publish_file.read_text(encoding="utf-8"))
        self.assertIn(str(work), data)
        self.assertRegex(data[str(work)], ISO_RE)
        self.assertEqual(self.publish_file.stat().st_mode & 0o777, 0o600)

    def test_failed_push_does_not_record(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        other = self.env.root / "other"
        subprocess.run(["git", "clone", str(bare), str(other)], check=True, capture_output=True, env=git_test_env())
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.com")
        write(other / "b.txt", "b\n")
        commit_all(other, "c2")
        git(other, "push", "-q", "origin", "main")
        write(work / "c.txt", "c\n")
        commit_all(work, "c3")
        self._use(work)
        result = self.push(work)
        self.assertIn("push_error", result)
        recorded = {}
        if self.publish_file.exists():
            recorded = json.loads(self.publish_file.read_text(encoding="utf-8"))
        self.assertNotIn(str(work), recorded)

    def test_successful_push_refreshes_existing_stamp(self) -> None:
        bare, work = make_bare_and_clone(self.env.root)
        write(work / "a.txt", "a\n")
        commit_all(work, "c1")
        git(work, "push", "-q", "origin", "main")
        write(work / "b.txt", "b\n")
        commit_all(work, "c2")
        self._use(work)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.publish_file.write_text(
            json.dumps({str(work): "2000-01-01T00:00:00+00:00"}), encoding="utf-8"
        )
        self.push(work)
        data = json.loads(self.publish_file.read_text(encoding="utf-8"))
        self.assertNotEqual(data[str(work)], "2000-01-01T00:00:00+00:00")


# --------------------------------------------------------------------------
# Unit 5: notify_after_hours desktop notifications (README section 4/8)
# --------------------------------------------------------------------------


def notify_repo(
    path: str = "~/.dotfiles",
    changes: list | None = None,
    untracked: list | None = None,
    ahead: int = 0,
    behind: int = 0,
    packages: list | None = None,
) -> dict:
    return {
        "path": path,
        "changes": changes if changes is not None else [],
        "untracked": untracked if untracked is not None else [],
        "ahead": ahead,
        "behind": behind,
        "packages": packages if packages is not None else [],
    }


class NotifyDecisionPureTests(unittest.TestCase):
    NOW = "2026-10-09T12:00:00+00:00"

    def decide(self, repos, prior, after_hours=6):
        return ss.notify_decision(repos, prior, self.NOW, after_hours)

    def test_clean_repo_never_sends_and_clears_state(self) -> None:
        result = self.decide(
            [notify_repo()],
            {"~/.dotfiles": {"first_pending": "2026-10-01T00:00:00+00:00", "last_notified": None}},
        )
        self.assertEqual(result["sends"], [])
        self.assertEqual(result["state"], {})

    def test_first_pending_sets_timestamp_without_sending(self) -> None:
        result = self.decide([notify_repo(changes=[{"path": "a"}])], {})
        self.assertEqual(result["sends"], [])
        entry = result["state"]["~/.dotfiles"]
        self.assertEqual(entry["first_pending"], self.NOW)
        self.assertIsNone(entry["last_notified"])

    def test_pending_for_threshold_sends_and_stamps(self) -> None:
        prior = {
            "~/.dotfiles": {
                "first_pending": "2026-10-09T02:00:00+00:00",
                "last_notified": None,
            }
        }
        result = self.decide([notify_repo(untracked=[{"path": "b"}])], prior)
        self.assertEqual(result["sends"], ["~/.dotfiles"])
        entry = result["state"]["~/.dotfiles"]
        self.assertEqual(entry["last_notified"], self.NOW)
        self.assertEqual(entry["first_pending"], "2026-10-09T02:00:00+00:00")

    def test_below_threshold_does_not_send(self) -> None:
        prior = {
            "~/.dotfiles": {
                "first_pending": "2026-10-09T11:00:00+00:00",
                "last_notified": None,
            }
        }
        result = self.decide([notify_repo(untracked=[{"path": "b"}])], prior)
        self.assertEqual(result["sends"], [])
        self.assertIsNone(result["state"]["~/.dotfiles"]["last_notified"])

    def test_already_notified_today_does_not_send(self) -> None:
        prior = {
            "~/.dotfiles": {
                "first_pending": "2026-10-09T02:00:00+00:00",
                "last_notified": "2026-10-09T09:00:00+00:00",
            }
        }
        result = self.decide([notify_repo(ahead=2)], prior)
        self.assertEqual(result["sends"], [])
        self.assertEqual(result["state"]["~/.dotfiles"]["last_notified"], "2026-10-09T09:00:00+00:00")

    def test_notified_previous_day_sends_again(self) -> None:
        prior = {
            "~/.dotfiles": {
                "first_pending": "2026-10-08T00:00:00+00:00",
                "last_notified": "2026-10-08T09:00:00+00:00",
            }
        }
        result = self.decide([notify_repo(behind=1)], prior)
        self.assertEqual(result["sends"], ["~/.dotfiles"])

    def test_after_hours_zero_is_off(self) -> None:
        prior = {
            "~/.dotfiles": {
                "first_pending": "2026-10-01T00:00:00+00:00",
                "last_notified": None,
            }
        }
        result = self.decide([notify_repo(changes=[{"path": "a"}])], prior, after_hours=0)
        self.assertEqual(result["sends"], [])

    def test_ahead_behind_and_unhealthy_package_are_pending(self) -> None:
        self.assertTrue(ss.repo_pending(notify_repo(ahead=1)))
        self.assertTrue(ss.repo_pending(notify_repo(behind=1)))
        self.assertTrue(
            ss.repo_pending(
                notify_repo(packages=[{"name": "p", "health": "pending"}])
            )
        )
        self.assertFalse(ss.repo_pending(notify_repo()))

    def test_counts_attention_items(self) -> None:
        repo = notify_repo(
            changes=[{"path": "a"}, {"path": "b"}],
            untracked=[{"path": "c"}],
            ahead=2,
            behind=1,
            packages=[
                {"name": "p", "health": "conflicts", "pending_links": [], "conflicts": [{"x": 1}], "dangling": []},
            ],
        )
        self.assertEqual(ss.repo_pending_count(repo), 6)

    def test_sends_once_per_repo_in_order(self) -> None:
        prior = {
            "~/.dotfiles": {"first_pending": "2026-10-01T00:00:00+00:00", "last_notified": None},
            "~/wallpapers": {"first_pending": "2026-10-01T00:00:00+00:00", "last_notified": None},
        }
        repos = [notify_repo("~/.dotfiles", ahead=1), notify_repo("~/wallpapers", behind=1)]
        result = self.decide(repos, prior)
        self.assertEqual(result["sends"], ["~/.dotfiles", "~/wallpapers"])

    def test_malformed_first_pending_restarts_clock(self) -> None:
        prior = {"~/.dotfiles": {"first_pending": "not-a-date", "last_notified": None}}
        result = self.decide([notify_repo(ahead=1)], prior)
        self.assertEqual(result["sends"], [])
        self.assertEqual(result["state"]["~/.dotfiles"]["first_pending"], self.NOW)

    def test_naive_timestamps_do_not_crash(self) -> None:
        prior = {"~/.dotfiles": {"first_pending": "2026-10-09T02:00:00", "last_notified": None}}
        result = ss.notify_decision(
            [notify_repo(ahead=1)], prior, "2026-10-09T12:00:00", 6
        )
        self.assertEqual(result["sends"], ["~/.dotfiles"])


class NotifyWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        os.environ.pop("STOW_SYNC_STATE_DIR", None)
        self.addCleanup(lambda: os.environ.pop("STOW_SYNC_STATE_DIR", None))
        self.config = self.env.root / "config.json"
        self.state_dir = self.env.root / "state"
        self.notify_file = self.state_dir / "notify.json"
        self.repo = self.env.root / "repo"
        init_repo(self.repo)
        write(self.repo / "a.txt", "a\n")
        commit_all(self.repo, "c1")
        write(self.repo / "new.txt", "n\n")  # untracked -> pending
        self.cfg = {
            "version": 1,
            "repos": [{"path": str(self.repo), "target": "~", "packages": "auto"}],
            "watch": [],
            "ignore": [],
            "fetch_minutes": 15,
            "refresh_minutes": 5,
            "notify_after_hours": 1,
        }

    def write_config(self, after_hours: int = 1) -> None:
        self.cfg["notify_after_hours"] = after_hours
        self.config.write_text(json.dumps(self.cfg), encoding="utf-8")

    def seed_pending_since(self, when: str = "2000-01-01T00:00:00+00:00") -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.notify_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "repos": {
                        str(self.repo): {"first_pending": when, "last_notified": None}
                    },
                }
            ),
            encoding="utf-8",
        )

    def status(self) -> dict:
        return ss.dispatch(["status"], str(self.config), str(self.state_dir))

    def test_status_writes_notify_state_and_spawns_detached(self) -> None:
        self.write_config(1)
        self.seed_pending_since()
        calls: list[tuple] = []
        with patch.object(ss, "spawn_notify", side_effect=lambda *a: calls.append(a)):
            result = self.status()
        self.assertTrue(result["ok"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], str(self.repo))
        self.assertGreaterEqual(calls[0][1], 1)
        data = json.loads(self.notify_file.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        entry = data["repos"][str(self.repo)]
        self.assertRegex(entry["last_notified"], ISO_RE)
        self.assertEqual(self.notify_file.stat().st_mode & 0o777, 0o600)

    def test_status_off_never_spawns(self) -> None:
        self.write_config(0)
        self.seed_pending_since()
        calls: list[tuple] = []
        with patch.object(ss, "spawn_notify", side_effect=lambda *a: calls.append(a)):
            result = self.status()
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [])
        self.assertEqual(result.get("notifications_sent"), [])

    def test_missing_notify_send_is_swallowed(self) -> None:
        self.write_config(1)
        self.seed_pending_since()
        real_popen = subprocess.Popen

        def fake_popen(argv, *args, **kwargs):
            if isinstance(argv, (list, tuple)) and argv and argv[0] == "notify-send":
                raise FileNotFoundError("notify-send")
            return real_popen(argv, *args, **kwargs)

        with patch.object(ss.subprocess, "Popen", side_effect=fake_popen):
            result = self.status()
        self.assertTrue(result["ok"])
        self.assertEqual([str(self.repo)], result.get("notifications_sent"))

    def test_status_short_does_not_touch_notify_state(self) -> None:
        self.write_config(1)
        self.seed_pending_since()
        before = self.notify_file.read_text(encoding="utf-8")
        with patch("sys.stdout", new_callable=io.StringIO):
            ss.main(["status", "--short", "--config", str(self.config), "--state-dir", str(self.state_dir)])
        self.assertEqual(self.notify_file.read_text(encoding="utf-8"), before)


# --------------------------------------------------------------------------
# Unit 8a: "Set up this machine" backend (README section 8a)
# --------------------------------------------------------------------------

SETUP_EXAMPLE = ROOT / "docs" / "setup-recipe.example.json"


def valid_setup_recipe() -> dict:
    """A fresh, valid copy of the documented example recipe."""
    return json.loads(SETUP_EXAMPLE.read_text(encoding="utf-8"))


# A scriptable ``gh`` stub for the candidate-detection tests (README 11c.1):
# routes are a list of {"match": [tokens], "exit": N, "stdout"/"stderr": ...,
# "sleep": seconds} and the first route whose tokens are all substrings of the
# joined argv wins. No test ever reaches the real GitHub API.
_GH_ROUTER = '''#!/usr/bin/env python3
import json
import os
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "gh_routes.json"), "r", encoding="utf-8") as handle:
    spec = json.load(handle)
joined = " ".join(sys.argv[1:])
for route in spec.get("routes", []):
    if all(token in joined for token in route.get("match", [])):
        delay = float(route.get("sleep", 0.0))
        if delay:
            time.sleep(delay)
        if route.get("stdout"):
            sys.stdout.write(route["stdout"])
        if route.get("stderr"):
            sys.stderr.write(route["stderr"])
        sys.exit(int(route.get("exit", 0)))
sys.stderr.write("gh: no fake route for: " + joined + "\\n")
sys.exit(1)
'''


def gh_missing_patch():
    """Patch ``shutil.which`` so only ``gh`` looks absent (README 11c.3)."""
    real = ss.shutil.which

    def which(cmd, *args, **kwargs):
        return None if cmd == "gh" else real(cmd, *args, **kwargs)

    return patch.object(ss.shutil, "which", side_effect=which)


class FreshOmarchyHome:
    """Temp HOME that simulates a fresh Omarchy install plus two remotes.

    Seeds the Omarchy default files the recipe packages collide with, two bare
    remotes (dotfiles with a recipe and packages, and wallpapers) and a third
    bare with no recipe. Every setup test runs inside this HOME; a fake
    ``systemctl`` earlier on ``PATH`` keeps service detection hermetic.
    """

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="stow-sync-setup-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.remotes = self.root / "remotes"
        self.remotes.mkdir()
        self.state = self.root / "state"
        self.fakebin = self.root / "fakebin"
        self.fakebin.mkdir()
        self.systemctl_log = self.root / "systemctl.log"
        self.real_stow = shutil.which("stow")
        self.fish_default = "fish default\n"
        self.ghostty_default = "ghostty default\n"
        self.nvim_default = "nvim default\n"
        self.config_default = '{\n  "version": 1\n}\n'
        self._install_fake_systemctl()
        self._seed_defaults()
        self.dotfiles_bare = self.remotes / "dotfiles.git"
        self.wallpapers_bare = self.remotes / "wallpapers.git"
        self.plain_bare = self.remotes / "plain.git"
        self._seed_dotfiles_remote()
        self._seed_wallpapers_remote()
        self._seed_plain_remote()

    def close(self) -> None:
        self._tmp.cleanup()

    def __enter__(self) -> "FreshOmarchyHome":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _install_fake_systemctl(self) -> None:
        script = self.fakebin / "systemctl"
        write(
            script,
            "#!/bin/sh\n"
            f'echo "$@" >> "{self.systemctl_log}"\n'
            'case "$*" in\n'
            "  *is-enabled*) echo disabled ;;\n"
            "esac\n"
            'case "$*" in\n'
            "  *disable*)\n"
            '    for u in "$@"; do\n'
            '      case "$u" in\n'
            '        -*|"") ;;\n'
            '        *.*) rm -f "$HOME"/.config/systemd/user/*.wants/"$u" 2>/dev/null ;;\n'
            "      esac\n"
            "    done\n"
            "    ;;\n"
            "esac\n"
            "exit 0\n",
        )
        os.chmod(script, 0o755)

    def install_fake_gh(self, exit_code: int = 0) -> Path:
        """Install a ``gh`` on the fake PATH that always exits ``exit_code``."""
        script = self.fakebin / "gh"
        write(script, "#!/bin/sh\n" + f"exit {exit_code}\n")
        os.chmod(script, 0o755)
        return script

    def install_fake_gh_output(self, output: str, exit_code: int = 0) -> Path:
        """Install a ``gh`` that prints ``output`` (via a quoted heredoc)."""
        script = self.fakebin / "gh"
        write(script, "#!/bin/sh\ncat <<'STOW_SYNC_GH_EOF'\n" + output + "\nSTOW_SYNC_GH_EOF\nexit " + str(exit_code) + "\n")
        os.chmod(script, 0o755)
        return script

    def install_fake_gh_routes(self, routes: list[dict]) -> Path:
        """Install a scriptable ``gh`` stub for the candidate-detection tests."""
        script = self.fakebin / "gh"
        write(script, _GH_ROUTER)
        os.chmod(script, 0o755)
        (self.fakebin / "gh_routes.json").write_text(
            json.dumps({"routes": routes}), encoding="utf-8"
        )
        return script

    def install_fake_stow_wrapper(self, log: Path) -> Path:
        """Front ``stow`` with a wrapper that logs its argv, then execs it."""
        script = self.fakebin / "stow"
        write(
            script,
            "#!/bin/sh\n" f'echo "stow $@" >> "{log}"\n' f'exec "{self.real_stow}" "$@"\n',
        )
        os.chmod(script, 0o755)
        return script

    def install_fake_slow_git(self, sleep: float = 0.15) -> Path:
        """A ``git`` that emits clone progress with delays, then creates the dest."""
        script = self.fakebin / "git"
        write(
            script,
            "#!/bin/sh\n"
            'case "$*" in\n'
            "  *clone*)\n"
            '    for arg in "$@"; do dest="$arg"; done\n'
            f"    printf 'Receiving objects:  10%% (10/100), 1.00 MiB | 1.00 MiB/s\\r' >&2; sleep {sleep}\n"
            f"    printf 'Receiving objects:  55%% (55/100), 5.00 MiB | 5.00 MiB/s\\r' >&2; sleep {sleep}\n"
            "    printf 'Receiving objects: 100%% (100/100), 10.00 MiB | 5.00 MiB/s, done.\\n' >&2\n"
            "    mkdir -p \"$dest\"; printf 'x\\n' > \"$dest/README.md\"; exit 0 ;;\n"
            "esac\n"
            "exit 0\n",
        )
        os.chmod(script, 0o755)
        return script

    def install_fake_slow_stow(self, sleep: float = 0.12) -> Path:
        """Front ``stow`` with a wrapper that sleeps, then execs the real stow."""
        script = self.fakebin / "stow"
        write(script, "#!/bin/sh\n" f"sleep {sleep}\n" f'exec "{self.real_stow}" "$@"\n')
        os.chmod(script, 0o755)
        return script

    def _seed_defaults(self) -> None:
        home = self.home
        write(home / ".config" / "fish" / "config.fish", self.fish_default)
        write(home / ".config" / "ghostty" / "config", self.ghostty_default)
        write(home / ".config" / "nvim" / "init.lua", self.nvim_default)
        write(
            home / ".config" / "omarchy" / "backgrounds" / "everforest" / "existing.png",
            "existing\n",
        )
        write(home / ".config" / "stow-sync" / "config.json", self.config_default)

    def _init_bare(self, bare: Path) -> None:
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(bare)],
            check=True,
            capture_output=True,
            env=git_test_env(),
        )

    def _seed_dotfiles_remote(self) -> None:
        self._init_bare(self.dotfiles_bare)
        work = self.root / "seed-dotfiles"
        init_repo(work)
        recipe = {
            "version": 1,
            "repos": [
                {
                    "path": "~/wallpapers",
                    "url": str(self.wallpapers_bare),
                    "packages": ["walls"],
                    "order": 1,
                    "private": True,
                },
                {
                    "path": "~/.dotfiles",
                    "url": str(self.dotfiles_bare),
                    "packages": "auto",
                    "order": 2,
                },
            ],
            "skip_packages": ["odd"],
            "services": ["ai-tools-check.timer"],
            "requires": ["git", "stow"],
            "post": [
                {
                    "id": "hello",
                    "label": "Say hello",
                    "argv": ["~/.local/bin/hello"],
                    "default": True,
                    "timeout_s": 30,
                },
                {
                    "id": "slow",
                    "label": "Sleep",
                    "argv": ["~/.local/bin/slow"],
                    "default": False,
                    "timeout_s": 1,
                },
                {
                    "id": "needy",
                    "label": "Needs a tool",
                    "argv": ["~/.local/bin/needy"],
                    "default": False,
                    "timeout_s": 30,
                    "needs": ["stow-sync-missing-tool"],
                },
            ],
            "notes": ["note one", "note two"],
        }
        write(work / ".stow-sync" / "setup.json", json.dumps(recipe, indent=2))
        write(work / "fish" / ".config" / "fish" / "config.fish", self.fish_default)
        write(work / "ghostty" / ".config" / "ghostty" / "config", "repo ghostty\n")
        write(work / "nvim" / ".config" / "nvim" / "init.lua", "repo nvim\n")
        write(
            work / "omarchy" / ".config" / "omarchy" / "backgrounds" / "everforest" / "wall.png",
            "wall\n",
        )
        write(work / "app" / ".config" / "app" / "conf", "app repo\n")
        write(
            work / "stow-sync" / ".config" / "stow-sync" / "config.json",
            '{"version": 1, "repos": []}\n',
        )
        write(work / "odd" / ".stow-local-ignore", ".*\n")
        write(work / "odd" / "junk", "junk\n")
        commit_all(work, "seed")
        git(work, "remote", "add", "origin", str(self.dotfiles_bare))
        git(work, "push", "-q", "origin", "main")

    def _seed_wallpapers_remote(self) -> None:
        self._init_bare(self.wallpapers_bare)
        work = self.root / "seed-wallpapers"
        init_repo(work)
        write(work / "walls" / ".config" / "walls" / "wall.png", "wall\n")
        commit_all(work, "seed")
        git(work, "remote", "add", "origin", str(self.wallpapers_bare))
        git(work, "push", "-q", "origin", "main")

    def _seed_plain_remote(self) -> None:
        self._init_bare(self.plain_bare)
        work = self.root / "seed-plain"
        init_repo(work)
        write(work / "README.md", "plain\n")
        commit_all(work, "seed")
        git(work, "remote", "add", "origin", str(self.plain_bare))
        git(work, "push", "-q", "origin", "main")

    def clone_dotfiles(self) -> Path:
        dest = self.home / ".dotfiles"
        subprocess.run(
            ["git", "clone", str(self.dotfiles_bare), str(dest)],
            check=True,
            capture_output=True,
            env=git_test_env(),
        )
        return dest

    def install_script(self, name: str, body: str) -> Path:
        path = self.home / ".local" / "bin" / name
        write(path, body)
        os.chmod(path, 0o755)
        return path


class SetupTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FreshOmarchyHome()
        self.addCleanup(self.env.close)
        os.environ.pop("STOW_SYNC_STATE_DIR", None)
        self.addCleanup(lambda: os.environ.pop("STOW_SYNC_STATE_DIR", None))
        self._env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.env.home),
                "PATH": str(self.env.fakebin) + os.pathsep + os.environ.get("PATH", ""),
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.home = self.env.home
        self.state = self.env.state
        self.dotfiles = self.home / ".dotfiles"

    def plan(self, recipe: Path | None = None) -> dict:
        args = ["setup-plan"]
        if recipe is not None:
            args += ["--recipe", str(recipe)]
        return ss.dispatch(args, None, str(self.state))

    def apply(self, token: str, extra: list[str] | None = None) -> dict:
        args = ["setup-apply", "--token", token]
        if extra:
            args += extra
        return ss.dispatch(args, None, str(self.state))

    def plan_and_apply(self, extra: list[str] | None = None) -> dict:
        plan = self.plan()
        self.assertTrue(plan["ok"], plan)
        return self.apply(plan["token"], extra)

    def connect(self) -> dict:
        """Connect (clone dotfiles), then clone every other recipe repo.

        Mirrors the wizard: one request per repo so each clone has its own
        timeout (README 10a.2).
        """
        result = ss.dispatch(
            ["setup-connect", "--url", str(self.env.dotfiles_bare)], None, str(self.state)
        )
        self.assertTrue(result["ok"], result)
        for entry in result["repos"]:
            clone = ss.dispatch(["setup-clone", "--path", entry["path"]], None, str(self.state))
            self.assertTrue(clone["ok"], clone)
            self.assertIn(clone["state"], ("cloned", "ready"), clone)
        return result

    def link_entry(self, plan: dict, package: str) -> dict:
        for entry in plan["plan"]["link"]:
            if entry["package"] == package:
                return entry
        raise AssertionError("no link entry for package " + package)


# --------------------------------------------------------------------------
# Recipe validation
# --------------------------------------------------------------------------


class SetupRecipeValidationTests(SetupTestBase):
    def test_example_recipe_is_valid(self) -> None:
        recipe = valid_setup_recipe()
        result = ss.validate_setup_recipe(recipe)
        self.assertEqual(result["version"], 1)
        self.assertEqual(len(result["repos"]), 2)
        self.assertEqual(result["repos"][0]["path"], "~/wallpapers")
        self.assertTrue(result["repos"][0]["private"])
        self.assertEqual(result["skip_packages"], ["odd", "zen"])
        self.assertEqual(result["post"][0]["timeout_s"], 900)
        self.assertFalse(result["post"][1]["default"])

    def _invalid(self, mutate) -> str:
        recipe = copy.deepcopy(valid_setup_recipe())
        mutate(recipe)
        with self.assertRaises(ss.CommandError) as ctx:
            ss.validate_setup_recipe(recipe)
        return str(ctx.exception)

    def test_version_must_be_one(self) -> None:
        self.assertIn("version must be 1", self._invalid(lambda r: r.update(version=2)))

    def test_unknown_top_level_key_rejected(self) -> None:
        message = self._invalid(lambda r: r.update(extra=1))
        self.assertIn("unknown key", message)
        self.assertIn("extra", message)

    def test_repos_must_be_a_list(self) -> None:
        self.assertIn("repos must be a list", self._invalid(lambda r: r.update(repos="x")))

    def test_unknown_repo_key_rejected(self) -> None:
        message = self._invalid(lambda r: r["repos"][0].update(bogus=1))
        self.assertIn("repos[0] has unknown key", message)

    def test_repo_path_must_be_non_empty_string(self) -> None:
        message = self._invalid(lambda r: r["repos"][0].update(path=""))
        self.assertIn("path must be a non-empty string", message)

    def test_repo_url_must_be_non_empty_string(self) -> None:
        message = self._invalid(lambda r: r["repos"][0].update(url=""))
        self.assertIn("url must be a non-empty string", message)

    def test_repo_packages_must_be_auto_or_list(self) -> None:
        message = self._invalid(lambda r: r["repos"][0].update(packages="all"))
        self.assertIn("auto", message)

    def test_repo_packages_rejects_invalid_name(self) -> None:
        message = self._invalid(lambda r: r["repos"][0].update(packages=["bad/name"]))
        self.assertIn("invalid package name", message)

    def test_repo_private_must_be_boolean(self) -> None:
        message = self._invalid(lambda r: r["repos"][0].update(private="yes"))
        self.assertIn("private must be a boolean", message)

    def test_repo_order_must_be_integer(self) -> None:
        message = self._invalid(lambda r: r["repos"][0].update(order="1"))
        self.assertIn("order must be an integer", message)

    def test_duplicate_order_rejected(self) -> None:
        message = self._invalid(lambda r: r["repos"][1].update(order=1))
        self.assertIn("duplicate order: 1", message)

    def test_skip_packages_must_be_list(self) -> None:
        message = self._invalid(lambda r: r.update(skip_packages="odd"))
        self.assertIn("skip_packages", message)

    def test_post_unknown_key_rejected(self) -> None:
        message = self._invalid(lambda r: r["post"][0].update(extra=True))
        self.assertIn("post[0] has unknown key", message)

    def test_post_id_must_be_non_empty(self) -> None:
        message = self._invalid(lambda r: r["post"][0].update(id=""))
        self.assertIn("id must be a non-empty string", message)

    def test_duplicate_post_id_rejected(self) -> None:
        message = self._invalid(lambda r: r["post"][1].update(id="wallpaper-tint"))
        self.assertIn("duplicate post id", message)

    def test_post_argv_must_be_non_empty_list(self) -> None:
        message = self._invalid(lambda r: r["post"][0].update(argv=[]))
        self.assertIn("argv must be a non-empty list", message)

    def test_post_argv0_must_resolve_inside_home(self) -> None:
        message = self._invalid(lambda r: r["post"][0].update(argv=["/usr/bin/env"]))
        self.assertIn("$HOME", message)

    def test_post_timeout_must_be_positive_integer(self) -> None:
        message = self._invalid(lambda r: r["post"][0].update(timeout_s=0))
        self.assertIn("timeout_s must be a positive integer", message)

    def test_services_must_be_strings(self) -> None:
        message = self._invalid(lambda r: r.update(services=[1]))
        self.assertIn("services must be a list of strings", message)

    def test_post_needs_must_be_a_list_of_strings(self) -> None:
        message = self._invalid(lambda r: r["post"][0].update(needs="gowall"))
        self.assertIn("needs", message)
        message = self._invalid(lambda r: r["post"][0].update(needs=[""]))
        self.assertIn("needs", message)

    def test_post_needs_is_normalized(self) -> None:
        recipe = valid_setup_recipe()
        recipe["post"][0]["needs"] = ["gowall", "jq"]
        result = ss.validate_setup_recipe(recipe)
        self.assertEqual(result["post"][0]["needs"], ["gowall", "jq"])
        self.assertEqual(result["post"][1]["needs"], [])

    def test_example_recipe_declares_needs_and_mise_step(self) -> None:
        recipe = valid_setup_recipe()
        by_id = {entry["id"]: entry for entry in recipe["post"]}
        self.assertEqual(by_id["wallpaper-tint"]["needs"], ["gowall"])
        self.assertIn("mise-install", by_id)
        self.assertTrue(by_id["mise-install"]["argv"][0].startswith("~/"))


# --------------------------------------------------------------------------
# .stow-sync is never a package; connect
# --------------------------------------------------------------------------


class SetupConnectTests(SetupTestBase):
    def test_stow_sync_directory_is_never_a_package(self) -> None:
        self.env.clone_dotfiles()
        self.assertNotIn(".stow-sync", ss.detect_packages(str(self.dotfiles)))
        plan = self.plan()
        self.assertTrue(plan["ok"], plan)
        self.assertNotIn(".stow-sync", [entry["package"] for entry in plan["plan"]["link"]])

    def test_connect_fresh_clone_returns_recipe(self) -> None:
        result = ss.dispatch(
            ["setup-connect", "--url", str(self.env.dotfiles_bare)], None, str(self.state)
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], "cloned")
        self.assertEqual(result["path"], "~/.dotfiles")
        self.assertEqual([entry["path"] for entry in result["repos"]], ["~/wallpapers"])
        self.assertFalse((self.home / "wallpapers").exists())
        self.assertEqual(result["recipe"]["version"], 1)
        self.assertTrue((self.dotfiles / ".stow-sync" / "setup.json").is_file())

    def test_connect_second_time_reports_ready(self) -> None:
        first = ss.dispatch(
            ["setup-connect", "--url", str(self.env.dotfiles_bare)], None, str(self.state)
        )
        self.assertEqual(first["state"], "cloned")
        second = ss.dispatch(
            ["setup-connect", "--url", str(self.env.dotfiles_bare)], None, str(self.state)
        )
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["state"], "ready")

    def test_connect_wrong_remote_refuses(self) -> None:
        self.env.clone_dotfiles()
        result = ss.dispatch(
            ["setup-connect", "--url", str(self.env.plain_bare)], None, str(self.state)
        )
        self.assertFalse(result["ok"])
        self.assertIn("different remote", result["error"])

    def test_connect_not_a_repo_refuses(self) -> None:
        self.dotfiles.mkdir(parents=True)
        result = ss.dispatch(
            ["setup-connect", "--url", str(self.env.dotfiles_bare)], None, str(self.state)
        )
        self.assertFalse(result["ok"])
        self.assertIn("not a git repository", result["error"])

    def test_connect_missing_recipe_returns_hint(self) -> None:
        result = ss.dispatch(
            [
                "setup-connect",
                "--url",
                str(self.env.plain_bare),
                "--path",
                str(self.home / "plain"),
            ],
            None,
            str(self.state),
        )
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["recipe"])
        self.assertIn(".stow-sync/setup.json", result["hint"])

    def test_connect_clones_dotfiles_and_lists_other_repos(self) -> None:
        result = ss.dispatch(
            ["setup-connect", "--url", str(self.env.dotfiles_bare)], None, str(self.state)
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue((self.dotfiles / ".stow-sync" / "setup.json").is_file())
        self.assertFalse((self.home / "wallpapers").exists())
        self.assertEqual([entry["path"] for entry in result["repos"]], ["~/wallpapers"])
        clone = ss.dispatch(["setup-clone", "--path", "~/wallpapers"], None, str(self.state))
        self.assertTrue(clone["ok"], clone)
        self.assertEqual(clone["state"], "cloned")
        self.assertTrue((self.home / "wallpapers").is_dir())

    def test_connect_reports_private_repo_auth_failure(self) -> None:
        real_run_bounded = ss.run_bounded

        def fake_run_bounded(argv, timeout, *rest, **kwargs):
            if any("clone" in str(a) for a in argv) and any("wallpapers" in str(a) for a in argv):
                return subprocess.CompletedProcess(
                    argv,
                    128,
                    b"",
                    b"fatal: could not read Username for 'https://github.com': "
                    b"terminal prompts disabled",
                )
            return real_run_bounded(argv, timeout, *rest, **kwargs)

        result = ss.dispatch(
            ["setup-connect", "--url", str(self.env.dotfiles_bare)], None, str(self.state)
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue((self.dotfiles / ".stow-sync" / "setup.json").is_file())
        self.assertFalse((self.home / "wallpapers").exists())
        with patch.object(ss, "run_bounded", side_effect=fake_run_bounded):
            clone = ss.dispatch(["setup-clone", "--path", "~/wallpapers"], None, str(self.state))
        self.assertTrue(clone["ok"], clone)
        self.assertEqual(clone["state"], "error")
        self.assertIn("private", clone["error"])
        self.assertIn("gh auth login", clone["error"])

    def test_connect_auth_failure_marks_auth_error(self) -> None:
        # Finding 29: the dotfiles clone failing on auth must carry auth_error so
        # the Connect step can show the fix and "Check again".
        real_run_bounded = ss.run_bounded

        def fake_run_bounded(argv, timeout, *rest, **kwargs):
            if any("clone" in str(a) for a in argv) and any(
                "dotfiles.git" in str(a) for a in argv
            ):
                return subprocess.CompletedProcess(
                    argv,
                    128,
                    b"",
                    b"fatal: could not read Username for 'https://github.com': "
                    b"terminal prompts disabled",
                )
            return real_run_bounded(argv, timeout, *rest, **kwargs)

        with patch.object(ss, "run_bounded", side_effect=fake_run_bounded):
            result = ss.dispatch(
                ["setup-connect", "--url", str(self.env.dotfiles_bare)], None, str(self.state)
            )
        self.assertFalse(result["ok"])
        self.assertTrue(result["auth_error"])
        self.assertIn("gh auth login", result["error"])

    def test_clone_auth_failure_marks_auth_error(self) -> None:
        self.env.clone_dotfiles()
        real_run_bounded = ss.run_bounded

        def fake_run_bounded(argv, timeout, *rest, **kwargs):
            if any("clone" in str(a) for a in argv) and any(
                "wallpapers" in str(a) for a in argv
            ):
                return subprocess.CompletedProcess(
                    argv,
                    128,
                    b"",
                    b"fatal: could not read Username for 'https://github.com': "
                    b"terminal prompts disabled",
                )
            return real_run_bounded(argv, timeout, *rest, **kwargs)

        with patch.object(ss, "run_bounded", side_effect=fake_run_bounded):
            clone = ss.dispatch(["setup-clone", "--path", "~/wallpapers"], None, str(self.state))
        self.assertTrue(clone["ok"], clone)
        self.assertEqual(clone["state"], "error")
        self.assertTrue(clone["auth_error"])
        self.assertIn("gh auth login", clone["error"])



# --------------------------------------------------------------------------
# Plan classification
# --------------------------------------------------------------------------


class SetupPlanTests(SetupTestBase):
    def test_plan_classifies_identical_different_new_and_already(self) -> None:
        self.env.clone_dotfiles()
        stow_apply(self.dotfiles, self.home, "omarchy")
        plan = self.plan()
        self.assertTrue(plan["ok"], plan)

        fish = self.link_entry(plan, "fish")
        self.assertEqual(fish["status"], "conflicts")
        self.assertEqual(fish["conflicts"][0]["kind"], "identical")
        self.assertEqual(fish["files_to_backup"], 1)

        ghostty = self.link_entry(plan, "ghostty")
        self.assertEqual(ghostty["status"], "conflicts")
        self.assertEqual(ghostty["conflicts"][0]["kind"], "different")

        nvim = self.link_entry(plan, "nvim")
        self.assertEqual(nvim["conflicts"][0]["kind"], "different")

        omarchy = self.link_entry(plan, "omarchy")
        self.assertEqual(omarchy["status"], "already")

        app = self.link_entry(plan, "app")
        self.assertEqual(app["status"], "new")

        summary = plan["plan"]["summary"]
        self.assertEqual(summary["blocked_packages"], 0)
        self.assertFalse(summary["nothing_to_do"])

    def test_plan_flags_blocked_symlink(self) -> None:
        self.env.clone_dotfiles()
        foreign = self.env.root / "foreign.txt"
        write(foreign, "foreign\n")
        target = self.home / ".config" / "app" / "conf"
        target.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(foreign, target)
        plan = self.plan()
        app = self.link_entry(plan, "app")
        self.assertEqual(app["status"], "blocked")
        self.assertEqual(app["conflicts"][0]["kind"], "blocked")
        self.assertEqual(plan["plan"]["summary"]["blocked_packages"], 1)

    def test_plan_treats_plugin_config_as_different_conflict(self) -> None:
        self.env.clone_dotfiles()
        plan = self.plan()
        entry = self.link_entry(plan, "stow-sync")
        self.assertEqual(entry["status"], "conflicts")
        self.assertEqual(entry["conflicts"][0]["kind"], "different")
        self.assertEqual(
            entry["conflicts"][0]["target"], "~/.config/stow-sync/config.json"
        )

    def test_plan_skips_packages_on_missing_repo_as_clone(self) -> None:
        # dotfiles is present, wallpapers is not -> clone step, no link entry.
        self.env.clone_dotfiles()
        plan = self.plan()
        self.assertEqual([entry["path"] for entry in plan["plan"]["clone"]], ["~/wallpapers"])
        self.assertNotIn("walls", [entry["package"] for entry in plan["plan"]["link"]])

    def test_plan_lists_walls_package_after_connect(self) -> None:
        # Connect clones every recipe repo, so the plan sees and reviews walls.
        self.connect()
        plan = self.plan()
        walls = self.link_entry(plan, "walls")
        self.assertEqual(walls["status"], "new")
        self.assertEqual(plan["plan"]["summary"]["repos_to_clone"], 0)
        self.assertEqual([entry["path"] for entry in plan["plan"]["clone"]], [])

    def test_plan_lists_recipe_services_requires_and_notes(self) -> None:
        self.env.clone_dotfiles()
        plan = self.plan()
        self.assertEqual([s["unit"] for s in plan["plan"]["services"]], ["ai-tools-check.timer"])
        requires = {entry["name"]: entry["found"] for entry in plan["plan"]["requires"]}
        self.assertTrue(requires["git"])
        self.assertTrue(requires["stow"])
        self.assertEqual(plan["plan"]["notes"], ["note one", "note two"])

    def test_plan_builds_and_writes_a_real_token(self) -> None:
        # Equivalent coverage for the removed hidden `setupFixture` hook
        # (README 11): `setup-plan` always builds a real plan, writes a real
        # token to the state dir, and returns no fixture echo. A stray
        # `--fixture` argument is not a backend option any more.
        self.env.clone_dotfiles()
        stray = self.env.root / "stray-plan.json"
        stray.write_text(json.dumps({"version": 1, "link": []}), encoding="utf-8")
        result = ss.dispatch(["setup-plan", "--fixture", str(stray)], None, str(self.state))
        self.assertTrue(result["ok"], result)
        self.assertNotIn("fixture", result)
        self.assertNotEqual(result["token"], "fixture")
        self.assertGreaterEqual(len(result["plan"]["link"]), 1)
        # The real token file exists and no arbitrary JSON was echoed back.
        self.assertTrue((self.state / "setup-plan.json").exists())


# --------------------------------------------------------------------------
# Token lifecycle
# --------------------------------------------------------------------------


class SetupTokenTests(SetupTestBase):
    def _plan_file(self) -> Path:
        return self.state / "setup-plan.json"

    def test_token_fresh_accepted(self) -> None:
        self.env.clone_dotfiles()
        result = self.plan_and_apply()
        self.assertTrue(result["ok"], result)
        self.assertIn("backup", result)

    def test_missing_token_rejected(self) -> None:
        result = self.apply("deadbeef")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "The setup plan changed. Review it again.")

    def test_stale_token_rejected(self) -> None:
        self.env.clone_dotfiles()
        plan = self.plan()
        stored = json.loads(self._plan_file().read_text(encoding="utf-8"))
        stored["created"] = (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat(
            timespec="seconds"
        )
        self._plan_file().write_text(json.dumps(stored), encoding="utf-8")
        result = self.apply(plan["token"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "The setup plan changed. Review it again.")

    def test_mismatched_plan_rejected(self) -> None:
        self.env.clone_dotfiles()
        plan = self.plan()
        recipe_path = self.dotfiles / ".stow-sync" / "setup.json"
        recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
        recipe["notes"].append("changed after review")
        recipe_path.write_text(json.dumps(recipe, indent=2), encoding="utf-8")
        result = self.apply(plan["token"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "The setup plan changed. Review it again.")

    def test_tampered_canonical_rejected(self) -> None:
        self.env.clone_dotfiles()
        plan = self.plan()
        stored = json.loads(self._plan_file().read_text(encoding="utf-8"))
        stored["canonical"] = stored["canonical"].replace("version", "verison", 1)
        self._plan_file().write_text(json.dumps(stored), encoding="utf-8")
        result = self.apply(plan["token"])
        self.assertFalse(result["ok"])


# --------------------------------------------------------------------------
# Apply
# --------------------------------------------------------------------------


class SetupApplyTests(SetupTestBase):
    def test_apply_reports_a_missing_repo_and_never_links_unreviewed(self) -> None:
        # Only dotfiles is on disk: the plan lists wallpapers as a clone step
        # and has no "walls" link, so apply must neither clone nor link it.
        self.env.clone_dotfiles()
        plan = self.plan()
        self.assertEqual([entry["path"] for entry in plan["plan"]["clone"]], ["~/wallpapers"])
        self.assertNotIn("walls", [entry["package"] for entry in plan["plan"]["link"]])
        result = self.apply(plan["token"])
        self.assertTrue(result["ok"], result)
        skipped = {entry["path"]: entry for entry in result["skipped"] if "path" in entry}
        self.assertEqual(skipped["~/wallpapers"]["reason"], "Run Connect again")
        self.assertFalse((self.home / "wallpapers").exists())
        self.assertFalse((self.home / ".config" / "walls").exists())
        self.assertNotIn("walls", [entry["package"] for entry in result["applied"]])
        self.assertIn("fish", [entry["package"] for entry in result["applied"]])

    def test_apply_happy_path_links_backs_up_and_preserves_modes(self) -> None:
        self.connect()
        os.chmod(self.home / ".config" / "fish" / "config.fish", 0o600)
        os.chmod(self.home / ".config" / "ghostty" / "config", 0o640)
        result = self.plan_and_apply()
        self.assertTrue(result["ok"], result)

        fish = self.home / ".config" / "fish" / "config.fish"
        self.assertTrue(fish.is_symlink())
        self.assertEqual(os.path.realpath(fish), os.path.realpath(self.dotfiles / "fish" / ".config" / "fish" / "config.fish"))
        config = self.home / ".config" / "stow-sync" / "config.json"
        self.assertTrue(config.is_symlink())
        self.assertTrue(result["config_reloaded"])

        manifest_path = self.state / "setup-backups" / result["backup"] / "manifest.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["moves"]), 4)
        by_path = {move["path"]: move for move in manifest["moves"]}
        backup_root = self.state / "setup-backups" / result["backup"] / "files"
        fish_move = by_path["~/.config/fish/config.fish"]
        fish_backup = backup_root / fish_move["backup"]
        self.assertEqual(fish_backup.read_text(encoding="utf-8"), self.env.fish_default)
        self.assertEqual(fish_backup.stat().st_mode & 0o777, 0o600)
        ghostty_move = by_path["~/.config/ghostty/config"]
        ghostty_backup = backup_root / ghostty_move["backup"]
        self.assertEqual(ghostty_backup.read_text(encoding="utf-8"), self.env.ghostty_default)
        self.assertEqual(ghostty_backup.stat().st_mode & 0o777, 0o640)

    def test_apply_with_one_failing_package_rolls_it_back(self) -> None:
        self.connect()
        real_stow = ss.stow_real

        def fake_stow(repo_dir, target_dir, package, timeout=30):
            if package == "ghostty":
                return subprocess.CompletedProcess(["stow"], 1, b"", b"stow: simulated failure")
            return real_stow(repo_dir, target_dir, package, timeout)

        plan = self.plan()
        with patch.object(ss, "stow_real", side_effect=fake_stow):
            result = self.apply(plan["token"])
        self.assertTrue(result["ok"], result)
        self.assertEqual([entry["package"] for entry in result["failed"]], ["ghostty"])
        ghostty = self.home / ".config" / "ghostty" / "config"
        self.assertFalse(ghostty.is_symlink())
        self.assertEqual(ghostty.read_text(encoding="utf-8"), self.env.ghostty_default)
        fish = self.home / ".config" / "fish" / "config.fish"
        self.assertTrue(fish.is_symlink())

    def test_apply_enables_services_via_fake_systemctl(self) -> None:
        self.connect()
        result = self.plan_and_apply()
        self.assertTrue(result["ok"], result)
        self.assertEqual([entry["unit"] for entry in result["services"]], ["ai-tools-check.timer"])
        self.assertTrue(all(entry["ok"] for entry in result["services"]))
        log = self.env.systemctl_log.read_text(encoding="utf-8")
        self.assertIn("--user daemon-reload", log)
        self.assertIn("--user enable --now ai-tools-check.timer", log)

    def test_steps_only_run_writes_no_backup(self) -> None:
        # Finding 89: re-running with only post steps changes no files, so it
        # must not create an empty, un-undoable backup entry.
        self.connect()
        self.env.install_script("hello", "#!/bin/sh\nexit 0\n")
        first = self.plan_and_apply()
        self.assertTrue(first["ok"], first)
        self.assertNotEqual(first["backup"], "")
        backups_dir = self.state / "setup-backups"
        before = sorted(path.name for path in backups_dir.iterdir())
        again = self.plan()
        self.assertTrue(again["plan"]["summary"]["nothing_to_do"], again["plan"]["summary"])
        self.assertEqual(again["plan"]["summary"]["packages_to_link"], 0)
        second = self.apply(again["token"])
        self.assertTrue(second["ok"], second)
        self.assertTrue(second.get("steps_only"), second)
        self.assertEqual(second["backup"], "")
        self.assertEqual(sorted(path.name for path in backups_dir.iterdir()), before)
        listed = ss.dispatch(["setup-backups"], None, str(self.state))
        self.assertEqual([row["id"] for row in listed["backups"]], before)

    def test_post_default_selection_runs_only_defaults(self) -> None:
        self.connect()
        self.env.install_script("hello", "#!/bin/sh\nexit 0\n")
        result = self.plan_and_apply()
        self.assertTrue(result["ok"], result)
        self.assertEqual([entry["id"] for entry in result["post"]], ["hello"])
        self.assertTrue(result["post"][0]["ok"])

    def test_post_override_and_timeout_are_reported(self) -> None:
        self.connect()
        self.env.install_script("slow", "#!/bin/sh\nsleep 5\n")
        result = self.plan_and_apply(["--post", "slow"])
        self.assertTrue(result["ok"], result)
        self.assertEqual([entry["id"] for entry in result["post"]], ["slow"])
        self.assertFalse(result["post"][0]["ok"])
        self.assertIn("timed out", result["post"][0]["error"])

    def test_second_plan_is_idempotent(self) -> None:
        self.connect()
        self.env.install_script("hello", "#!/bin/sh\nexit 0\n")
        result = self.plan_and_apply()
        self.assertTrue(result["ok"], result)
        second = self.plan()
        summary = second["plan"]["summary"]
        self.assertEqual(summary["repos_to_clone"], 0)
        self.assertEqual(summary["files_to_backup"], 0)
        self.assertEqual(summary["packages_to_link"], 0)
        self.assertTrue(summary["nothing_to_do"])
        self.assertTrue(all(entry["status"] in ("already",) for entry in second["plan"]["link"]))

    def test_apply_returns_rich_result(self) -> None:
        self.connect()
        result = self.plan_and_apply()
        self.assertTrue(result["ok"], result)
        self.assertTrue(os.path.isabs(result["backup_dir"]))
        self.assertTrue(os.path.isdir(result["backup_dir"]))
        self.assertEqual(result["notes"], ["note one", "note two"])
        packages = {entry["package"]: entry for entry in result["packages"]}
        self.assertEqual(packages["fish"]["state"], "applied")
        self.assertIn("repo", packages["fish"])
        moved = {entry["path"]: entry for entry in result["moved"]}
        self.assertIn("~/.config/fish/config.fish", moved)
        self.assertTrue(os.path.isabs(moved["~/.config/fish/config.fish"]["backup"]))
        self.assertEqual(result["services"][0]["unit"], "ai-tools-check.timer")
        self.assertEqual(result["services"][0]["state"], "enabled")


# --------------------------------------------------------------------------
# Undo and backups
# --------------------------------------------------------------------------


class SetupUndoTests(SetupTestBase):
    def _apply(self) -> dict:
        self.connect()
        os.chmod(self.home / ".config" / "fish" / "config.fish", 0o600)
        return self.plan_and_apply()

    def test_undo_restores_byte_identical_originals_and_modes(self) -> None:
        result = self._apply()
        undo = ss.dispatch(["setup-undo", "--backup", result["backup"]], None, str(self.state))
        self.assertTrue(undo["ok"], undo)
        self.assertEqual(undo["errors"], [])
        fish = self.home / ".config" / "fish" / "config.fish"
        self.assertFalse(fish.is_symlink())
        self.assertEqual(fish.read_text(encoding="utf-8"), self.env.fish_default)
        self.assertEqual(fish.stat().st_mode & 0o777, 0o600)
        nvim = self.home / ".config" / "nvim" / "init.lua"
        self.assertEqual(nvim.read_text(encoding="utf-8"), self.env.nvim_default)

    def test_undo_refuses_a_destination_that_changed(self) -> None:
        result = self._apply()
        fish = self.home / ".config" / "fish" / "config.fish"
        os.unlink(fish)
        write(fish, "tampered\n")
        undo = ss.dispatch(["setup-undo", "--backup", result["backup"]], None, str(self.state))
        self.assertTrue(undo["ok"], undo)
        self.assertIn("fish", [entry["package"] for entry in undo["refused"]])
        self.assertEqual(fish.read_text(encoding="utf-8"), "tampered\n")
        self.assertTrue(any("~/.config/fish/config.fish" == entry["path"] for entry in undo["errors"]))

    def test_crash_mid_apply_is_undoable(self) -> None:
        self.env.clone_dotfiles()
        plan = self.plan()
        real_move = ss._setup_perform_move
        calls = {"count": 0}

        def crashing_move(src, dst):
            calls["count"] += 1
            if calls["count"] > 2:
                raise RuntimeError("simulated crash")
            return real_move(src, dst)

        with patch.object(ss, "_setup_perform_move", side_effect=crashing_move):
            with self.assertRaises(RuntimeError):
                self.apply(plan["token"])

        backups = list((self.state / "setup-backups").iterdir())
        self.assertEqual(len(backups), 1)
        manifest_path = backups[0] / "manifest.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(manifest["moves"]), 2)

        undo = ss.dispatch(["setup-undo", "--backup", backups[0].name], None, str(self.state))
        self.assertTrue(undo["ok"], undo)
        self.assertEqual(
            (self.home / ".config" / "fish" / "config.fish").read_text(encoding="utf-8"),
            self.env.fish_default,
        )
        self.assertEqual(
            (self.home / ".config" / "ghostty" / "config").read_text(encoding="utf-8"),
            self.env.ghostty_default,
        )
        self.assertEqual(
            (self.home / ".config" / "nvim" / "init.lua").read_text(encoding="utf-8"),
            self.env.nvim_default,
        )

    def test_setup_backups_lists_counts(self) -> None:
        result = self._apply()
        listing = ss.dispatch(["setup-backups"], None, str(self.state))
        self.assertTrue(listing["ok"], listing)
        self.assertEqual(len(listing["backups"]), 1)
        entry = listing["backups"][0]
        self.assertEqual(entry["id"], result["backup"])
        self.assertEqual(entry["counts"]["moved"], 4)
        self.assertEqual(entry["counts"]["packages"], 7)
        self.assertEqual(entry["counts"]["services"], 1)
        self.assertFalse(entry["undone"])

    def test_second_undo_refuses_already_undone(self) -> None:
        result = self._apply()
        first = ss.dispatch(["setup-undo", "--backup", result["backup"]], None, str(self.state))
        self.assertTrue(first["ok"], first)
        listing = ss.dispatch(["setup-backups"], None, str(self.state))
        self.assertTrue(listing["backups"][0]["undone"])
        second = ss.dispatch(["setup-undo", "--backup", result["backup"]], None, str(self.state))
        self.assertFalse(second["ok"])
        self.assertIn("already undone", second["error"])

    def test_undo_disables_services_before_unstow_and_clears_wants(self) -> None:
        result = self._apply()
        wants = (
            self.home
            / ".config"
            / "systemd"
            / "user"
            / "timers.target.wants"
            / "ai-tools-check.timer"
        )
        wants.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(
            str(self.dotfiles / "ai-tools" / ".config" / "systemd" / "user" / "ai-tools-check.timer"),
            wants,
        )
        wrapper = self.env.install_fake_stow_wrapper(self.env.systemctl_log)
        self.addCleanup(lambda: wrapper.unlink(missing_ok=True))
        undo = ss.dispatch(["setup-undo", "--backup", result["backup"]], None, str(self.state))
        self.assertTrue(undo["ok"], undo)
        self.assertEqual(
            [entry["unit"] for entry in undo["services_disabled"]], ["ai-tools-check.timer"]
        )
        self.assertTrue(all(entry["ok"] for entry in undo["services_disabled"]))
        self.assertFalse(wants.exists())
        log = self.env.systemctl_log.read_text(encoding="utf-8")
        self.assertIn("--user disable --now ai-tools-check.timer", log)
        self.assertLess(
            log.index("--user disable --now ai-tools-check.timer"),
            log.index("stow -D"),
        )

    def _install_breakable_systemctl(self, healed: Path) -> None:
        """A systemctl whose ``disable --now`` fails until ``healed`` exists.

        While it fails the unit still reports ``active``/``enabled``, so the
        shutdown is not confirmed and Undo must stay pending (B3).
        """
        script = self.env.fakebin / "systemctl"
        write(
            script,
            "#!/bin/sh\n"
            f'echo "$@" >> "{self.env.systemctl_log}"\n'
            'case "$*" in\n'
            "  *is-active*)\n"
            f'    if [ -f "{healed}" ]; then echo inactive; else echo active; fi ;;\n'
            "  *is-enabled*)\n"
            f'    if [ -f "{healed}" ]; then echo disabled; else echo enabled; fi ;;\n'
            "  *disable*)\n"
            f'    if [ -f "{healed}" ]; then exit 0; fi\n'
            '    echo "Failed to disable unit: Unit is masked." >&2; exit 1 ;;\n'
            "esac\n"
            "exit 0\n",
        )
        os.chmod(script, 0o755)

    def _manifest(self, backup_id: str) -> dict:
        path = self.state / "setup-backups" / backup_id / "manifest.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_a_failed_service_shutdown_keeps_undo_pending_until_it_retries(self) -> None:
        result = self._apply()
        healed = self.env.root / "systemctl-healed"
        self._install_breakable_systemctl(healed)
        undo = ss.dispatch(["setup-undo", "--backup", result["backup"]], None, str(self.state))
        # Undo answered, but it is not done and says which unit refused.
        self.assertTrue(undo["ok"], undo)
        self.assertFalse(undo["undone"], undo)
        self.assertEqual(
            [(entry["unit"], entry["ok"]) for entry in undo["services_disabled"]],
            [("ai-tools-check.timer", False)],
        )
        self.assertIn("masked", undo["services_disabled"][0]["error"])
        # Nothing was unstowed before the shutdown was confirmed.
        self.assertEqual(undo["unstowed"], [])
        fish = self.home / ".config" / "fish" / "config.fish"
        self.assertTrue(fish.is_symlink())
        self.assertFalse(self._manifest(result["backup"]).get("undone"))

        # The retry re-runs the (idempotent) disable and only then finishes.
        healed.write_text("ok\n", encoding="utf-8")
        retry = ss.dispatch(["setup-undo", "--backup", result["backup"]], None, str(self.state))
        self.assertTrue(retry["ok"], retry)
        self.assertTrue(retry["undone"], retry)
        self.assertTrue(all(entry["ok"] for entry in retry["services_disabled"]))
        self.assertFalse(fish.is_symlink())
        self.assertTrue(self._manifest(result["backup"]).get("undone"))

    def test_a_timed_out_service_shutdown_keeps_undo_pending(self) -> None:
        result = self._apply()
        real = ss.run_bounded

        def hanging_disable(argv, *args, **kwargs):
            if list(argv[:4]) == ["systemctl", "--user", "disable", "--now"]:
                raise subprocess.TimeoutExpired(argv, 60)
            if list(argv[:3]) == ["systemctl", "--user", "is-active"]:
                return subprocess.CompletedProcess(argv, 0, b"active\n", b"")
            if list(argv[:3]) == ["systemctl", "--user", "is-enabled"]:
                return subprocess.CompletedProcess(argv, 0, b"enabled\n", b"")
            return real(argv, *args, **kwargs)

        with patch.object(ss, "run_bounded", side_effect=hanging_disable):
            undo = ss.dispatch(["setup-undo", "--backup", result["backup"]], None, str(self.state))
        self.assertTrue(undo["ok"], undo)
        self.assertFalse(undo["undone"], undo)
        self.assertEqual(undo["services_disabled"][0]["error"], "systemctl timed out")
        self.assertEqual(undo["unstowed"], [])
        self.assertTrue((self.home / ".config" / "fish" / "config.fish").is_symlink())
        self.assertFalse(self._manifest(result["backup"]).get("undone"))

    def test_a_gone_unit_that_prints_no_state_confirms_the_shutdown(self) -> None:
        # An older systemd prints nothing for a unit it no longer knows; the
        # same rule as _systemctl_state reads that as not-found.
        result = self._apply()
        script = self.env.fakebin / "systemctl"
        write(
            script,
            "#!/bin/sh\n"
            'case "$*" in\n'
            "  *is-active*) echo inactive ;;\n"
            "  *is-enabled*) exit 1 ;;\n"
            '  *disable*) echo "Unit ai-tools-check.timer not loaded." >&2; exit 1 ;;\n'
            "esac\n"
            "exit 0\n",
        )
        os.chmod(script, 0o755)
        undo = ss.dispatch(["setup-undo", "--backup", result["backup"]], None, str(self.state))
        self.assertTrue(undo["undone"], undo)

    def test_a_gone_unit_confirms_the_shutdown_after_a_nonzero_disable(self) -> None:
        result = self._apply()
        script = self.env.fakebin / "systemctl"
        write(
            script,
            "#!/bin/sh\n"
            'case "$*" in\n'
            "  *is-active*) echo inactive ;;\n"
            "  *is-enabled*) echo not-found ;;\n"
            '  *disable*) echo "Unit ai-tools-check.timer not loaded." >&2; exit 1 ;;\n'
            "esac\n"
            "exit 0\n",
        )
        os.chmod(script, 0o755)
        undo = ss.dispatch(["setup-undo", "--backup", result["backup"]], None, str(self.state))
        self.assertTrue(undo["ok"], undo)
        self.assertTrue(undo["undone"], undo)
        self.assertTrue(undo["services_disabled"][0]["ok"])
        self.assertFalse((self.home / ".config" / "fish" / "config.fish").is_symlink())


class SetupPrereqsTests(SetupTestBase):
    def prereqs(self, extra: list[str] | None = None) -> dict:
        args = ["setup-prereqs"]
        if extra:
            args += extra
        return ss.dispatch(args, None, str(self.state))

    def check(self, result: dict, cid: str) -> dict:
        for entry in result["checks"]:
            if entry["id"] == cid:
                return entry
        raise AssertionError("no prerequisite check " + cid)

    def _db(self) -> str:
        path = self.env.root / "core.db"
        path.write_text("x", encoding="utf-8")
        return str(path)

    def _gh_missing(self):
        """Patch ``which`` so only ``gh`` looks absent (README 11c.3)."""
        return gh_missing_patch()

    def test_all_present_and_no_github(self) -> None:
        with self._gh_missing(), patch.object(ss, "PACMAN_SYNC_DB", self._db()):
            result = self.prereqs()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["ok_to_connect"])
        self.assertFalse(result["needs_gh"])
        self.assertEqual({c["id"] for c in result["checks"]}, {"stow", "git", "pacman-db"})

    def test_gh_login_row_present_when_gh_installed(self) -> None:
        # Finding 29: with gh installed, Check must always show a GitHub login
        # row even before any private repo is known; it never blocks by itself.
        self.env.install_fake_gh_output(
            "github.com\n  - Active account: true\n"
            "  Logged in to github.com account tester (keyring)\n",
            0,
        )
        with patch.object(ss, "PACMAN_SYNC_DB", self._db()):
            result = self.prereqs()
        self.assertFalse(result["needs_gh"])
        self.assertIn("gh", [c["id"] for c in result["checks"]])
        auth = self.check(result, "gh-auth")
        self.assertTrue(auth["ok"])
        self.assertEqual(auth["detail"], "signed in as tester")
        self.assertTrue(result["ok_to_connect"])

    def test_gh_login_row_not_signed_in_is_non_blocking(self) -> None:
        self.env.install_fake_gh(1)
        with patch.object(ss, "PACMAN_SYNC_DB", self._db()):
            result = self.prereqs()
        auth = self.check(result, "gh-auth")
        self.assertFalse(auth["ok"])
        self.assertEqual(auth["detail"], "not signed in")
        self.assertIn("gh auth login", auth["fix"])
        self.assertFalse(result["needs_gh"])
        self.assertTrue(result["ok_to_connect"])
        self.assertNotIn("gh-auth", result["blocking"])


    def test_missing_stow_and_git_block(self) -> None:
        with patch.object(ss.shutil, "which", return_value=None):
            result = self.prereqs()
        self.assertFalse(self.check(result, "stow")["ok"])
        self.assertIn("omarchy pkg add stow", self.check(result, "stow")["fix"])
        self.assertFalse(self.check(result, "git")["ok"])
        self.assertIn("omarchy pkg add git", self.check(result, "git")["fix"])
        self.assertFalse(result["ok_to_connect"])

    def test_pacman_db_missing_blocks_only_when_tool_missing(self) -> None:
        absent = str(self.env.root / "no-such-core.db")
        with patch.object(ss, "PACMAN_SYNC_DB", absent), patch.object(
            ss.shutil, "which", return_value=None
        ):
            result = self.prereqs()
        db = self.check(result, "pacman-db")
        self.assertFalse(db["ok"])
        self.assertIn("omarchy update", db["fix"])
        self.assertIn("pacman -Syu", db["detail"])
        self.assertFalse(result["ok_to_connect"])
        with patch.object(ss, "PACMAN_SYNC_DB", absent):
            ok = self.prereqs()
        self.assertFalse(self.check(ok, "pacman-db")["ok"])
        self.assertTrue(ok["ok_to_connect"])

    def test_gh_checks_only_for_private_recipe(self) -> None:
        self.env.clone_dotfiles()
        self.env.install_fake_gh(0)
        with patch.object(ss, "PACMAN_SYNC_DB", self._db()):
            result = self.prereqs()
        self.assertTrue(result["needs_gh"], result)
        self.assertTrue(self.check(result, "gh")["ok"])
        self.assertTrue(self.check(result, "gh-auth")["ok"])
        self.assertTrue(result["ok_to_connect"])

    def test_gh_auth_failure_blocks_for_private_recipe(self) -> None:
        self.env.clone_dotfiles()
        self.env.install_fake_gh(1)
        with patch.object(ss, "PACMAN_SYNC_DB", self._db()):
            result = self.prereqs()
        self.assertTrue(self.check(result, "gh")["ok"])
        auth = self.check(result, "gh-auth")
        self.assertFalse(auth["ok"])
        self.assertIn("gh auth login", auth["fix"])
        self.assertFalse(result["ok_to_connect"])

    def test_github_url_requires_gh_without_recipe(self) -> None:
        self.env.install_fake_gh(1)
        result = self.prereqs(["--url", "https://github.com/me/dotfiles.git"])
        self.assertTrue(result["needs_gh"], result)
        self.assertIn("gh-auth", [c["id"] for c in result["checks"]])
        self.assertFalse(result["ok_to_connect"])

    def test_non_github_url_without_recipe_skips_gh(self) -> None:
        with self._gh_missing():
            result = self.prereqs(["--url", "/tmp/whatever.git"])
        self.assertFalse(result["needs_gh"])
        self.assertNotIn("gh-auth", [c["id"] for c in result["checks"]])


class SetupCloneTests(SetupTestBase):
    def test_clone_clones_one_recipe_repo(self) -> None:
        self.env.clone_dotfiles()
        result = ss.dispatch(["setup-clone", "--path", "~/wallpapers"], None, str(self.state))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], "cloned")
        self.assertTrue((self.home / "wallpapers").is_dir())

    def test_clone_ready_when_already_present(self) -> None:
        self.env.clone_dotfiles()
        ss.dispatch(["setup-clone", "--path", "~/wallpapers"], None, str(self.state))
        again = ss.dispatch(["setup-clone", "--path", "~/wallpapers"], None, str(self.state))
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["state"], "ready")

    def test_clone_unknown_path_refuses(self) -> None:
        self.env.clone_dotfiles()
        result = ss.dispatch(["setup-clone", "--path", "~/nope"], None, str(self.state))
        self.assertFalse(result["ok"])
        self.assertIn("recipe", result["error"])

    def test_clone_uses_900_second_timeout(self) -> None:
        self.env.clone_dotfiles()
        captured: dict = {}
        real_run_bounded = ss.run_bounded

        def spy(argv, timeout, *rest, **kwargs):
            if any("clone" in str(a) for a in argv):
                captured["timeout"] = timeout
            return real_run_bounded(argv, timeout, *rest, **kwargs)

        with patch.object(ss, "run_bounded", side_effect=spy):
            result = ss.dispatch(["setup-clone", "--path", "~/wallpapers"], None, str(self.state))
        self.assertTrue(result["ok"], result)
        self.assertEqual(captured.get("timeout"), 900)


class SetupPostNeedsTests(SetupTestBase):
    def _recipe_with_zen(self, requires_path: str) -> Path:
        recipe = valid_setup_recipe()
        recipe["post"].append(
            {
                "id": "zen-link",
                "label": "Link the Zen Browser config",
                "argv": ["~/.dotfiles/zen/zen-sync", "link"],
                "default": True,
                "timeout_s": 120,
                "requires_path": requires_path,
                "requires_hint": "Install Zen and open it once first",
            }
        )
        path = self.env.root / "recipe-zen.json"
        path.write_text(json.dumps(recipe), encoding="utf-8")
        return path

    def test_plan_marks_unavailable_post_by_requires_path(self) -> None:
        # README 12c answer 3: a requires_path glob that matches nothing disables
        # the step with the plain hint.
        self.env.clone_dotfiles()
        path = self._recipe_with_zen("~/.zen/*/prefs.js")
        plan = ss.dispatch(["setup-plan", "--recipe", str(path)], None, str(self.state))
        by_id = {entry["id"]: entry for entry in plan["plan"]["post"]}
        zen = by_id["zen-link"]
        self.assertFalse(zen["available"])
        self.assertIn("~/.zen/*/prefs.js", zen["missing"])
        self.assertEqual(zen["reason"], "Install Zen and open it once first")
        self.assertFalse(zen["default"])

    def test_plan_available_when_requires_path_matches(self) -> None:
        self.env.clone_dotfiles()
        write(self.home / ".zen" / "abc" / "prefs.js", "x\n")
        path = self._recipe_with_zen("~/.zen/*/prefs.js")
        plan = ss.dispatch(["setup-plan", "--recipe", str(path)], None, str(self.state))
        by_id = {entry["id"]: entry for entry in plan["plan"]["post"]}
        self.assertTrue(by_id["zen-link"]["available"])
        self.assertEqual(by_id["zen-link"]["reason"], "")

    def test_recipe_rejects_bad_requires_path(self) -> None:
        recipe = copy.deepcopy(valid_setup_recipe())
        recipe["post"][0]["requires_path"] = 5
        with self.assertRaises(ss.CommandError) as ctx:
            ss.validate_setup_recipe(recipe)
        self.assertIn("requires_path must be a non-empty string", str(ctx.exception))

    def test_plan_marks_unavailable_post(self) -> None:
        self.env.clone_dotfiles()
        plan = self.plan()
        by_id = {entry["id"]: entry for entry in plan["plan"]["post"]}
        needy = by_id["needy"]
        self.assertFalse(needy["available"])
        self.assertEqual(needy["missing"], ["stow-sync-missing-tool"])
        self.assertFalse(needy["default"])
        hello = by_id["hello"]
        self.assertTrue(hello["available"])
        self.assertEqual(hello["missing"], [])

    def test_apply_skips_unavailable_post_with_reason(self) -> None:
        self.connect()
        self.env.install_script("needy", "#!/bin/sh\necho should-not-run\nexit 0\n")
        result = self.plan_and_apply(["--post", "needy"])
        self.assertTrue(result["ok"], result)
        entry = result["post"][0]
        self.assertEqual(entry["id"], "needy")
        self.assertEqual(entry["state"], "skipped")
        self.assertEqual(entry["reason"], "needs stow-sync-missing-tool")
        self.assertFalse(entry["ok"])

    def test_post_result_records_exit_and_last_line(self) -> None:
        self.connect()
        self.env.install_script("hello", "#!/bin/sh\necho first\necho hello world\nexit 0\n")
        result = self.plan_and_apply()
        self.assertTrue(result["ok"], result)
        entry = result["post"][0]
        self.assertEqual(entry["state"], "ran")
        self.assertEqual(entry["exit"], 0)
        self.assertEqual(entry["last_line"], "hello world")

    def test_post_failure_records_last_line(self) -> None:
        self.connect()
        self.env.install_script("hello", "#!/bin/sh\necho boom >&2\nexit 3\n")
        result = self.plan_and_apply()
        self.assertTrue(result["ok"], result)
        entry = result["post"][0]
        self.assertEqual(entry["state"], "failed")
        self.assertEqual(entry["exit"], 3)
        self.assertEqual(entry["last_line"], "boom")


class SetupReposTests(SetupTestBase):
    def repos(self) -> dict:
        return ss.dispatch(["setup-repos"], None, str(self.state))

    def test_lists_gh_repos(self) -> None:
        self.env.install_fake_gh_output(
            '[{"name":"dotfiles","url":"https://github.com/me/dotfiles","isPrivate":false},'
            ' {"name":"wallpapers","url":"https://github.com/me/wallpapers","isPrivate":true}]'
        )
        result = self.repos()
        self.assertTrue(result["ok"], result)
        self.assertEqual([r["name"] for r in result["repos"]], ["dotfiles", "wallpapers"])
        self.assertTrue(result["repos"][1]["private"])
        self.assertFalse(result["repos"][0]["private"])

    def test_missing_gh(self) -> None:
        with patch.object(ss.shutil, "which", return_value=None):
            result = self.repos()
        self.assertFalse(result["ok"])
        self.assertIn("not installed", result["error"])

    def test_gh_failure_is_reported(self) -> None:
        self.env.install_fake_gh_output("gh: not logged in", exit_code=1)
        result = self.repos()
        self.assertFalse(result["ok"])
        self.assertIn("not logged in", result["error"])

    def test_bad_json_is_reported(self) -> None:
        self.env.install_fake_gh_output("definitely not json", exit_code=0)
        result = self.repos()
        self.assertFalse(result["ok"])
        self.assertIn("parse", result["error"])


class SetupCandidatesTests(SetupTestBase):
    CANDIDATE_REPO_LIST = json.dumps(
        [
            {
                "name": "dotfiles",
                "url": "https://github.com/me/dotfiles",
                "isPrivate": False,
                "description": "my dotfiles",
                "repositoryTopics": [{"name": "dotfiles"}],
            },
            {
                "name": "OldDotfiles",
                "url": "https://github.com/me/OldDotfiles",
                "isPrivate": False,
                "description": "old backup",
                "repositoryTopics": [],
            },
            {
                "name": "myconf",
                "url": "https://github.com/me/myconf",
                "isPrivate": False,
                "description": "",
                "repositoryTopics": [],
            },
            {
                "name": "zsh-dots",
                "url": "https://github.com/me/zsh-dots",
                "isPrivate": False,
                "description": "",
                "repositoryTopics": [],
            },
            {
                "name": "TRJS",
                "url": "https://github.com/me/TRJS",
                "isPrivate": False,
                "description": "a web portfolio",
                "repositoryTopics": [],
            },
            {
                "name": "portfolio",
                "url": "https://github.com/me/portfolio",
                "isPrivate": False,
                "description": "a website",
                "repositoryTopics": [],
            },
            {
                "name": "notes",
                "url": "https://github.com/me/notes",
                "isPrivate": False,
                "description": "",
                "repositoryTopics": [],
            },
        ]
    )

    def routes(self, search: str | None = None) -> list[dict]:
        routes: list[dict] = [
            {"match": ["repo", "list"], "stdout": self.CANDIDATE_REPO_LIST, "exit": 0},
        ]
        if search is not None:
            routes.append({"match": ["search", "code"], "stdout": search, "exit": 0})
        else:
            routes.append({"match": ["search", "code"], "exit": 1})
        routes += [
            {"match": ["contents/.stow-sync/setup.json", "dotfiles"], "stdout": "{}", "exit": 0},
            {"match": ["contents/.stow-sync/setup.json"], "exit": 1},
            {"match": ["git/trees", "myconf"], "stdout": '{"tree":[{"path":"fish/.config/fish/config.fish"},{"path":"fish/.config"}]}', "exit": 0},
            {"match": ["git/trees", "zsh-dots"], "stdout": '{"tree":[{"path":".zshrc"},{"path":"README.md"}]}', "exit": 0},
            {"match": ["git/trees", "OldDotfiles"], "stdout": '{"tree":[{"path":"README.md"},{"path":"kitty/kitty.conf"},{"path":"nvim/init.lua"},{"path":"starship.toml"},{"path":"zshrc.txt"}]}', "exit": 0},
            {"match": ["git/trees", "TRJS"], "stdout": '{"tree":[{"path":"package.json"},{"path":"app/main.tsx"},{"path":".github/workflows/ci.yml"},{"path":".gitignore"}]}', "exit": 0},
            {"match": ["git/trees", "portfolio"], "stdout": '{"tree":[{"path":"README.md"},{"path":"src/main.js"},{"path":"package.json"}]}', "exit": 0},
            {"match": ["git/trees", "notes"], "stdout": '{"tree":[{"path":"README.md"}]}', "exit": 0},
            {"match": ["auth", "status"], "stdout": "Logged in to github.com account me (keyring)\n", "exit": 0},
        ]
        return routes

    def candidates(self) -> dict:
        return ss.dispatch(["setup-candidates"], None, str(self.state))

    def test_detection_groups_definitive_likely_and_others(self) -> None:
        self.env.install_fake_gh_routes(self.routes())
        result = self.candidates()
        self.assertTrue(result["ok"], result)
        self.assertEqual([r["name"] for r in result["definitive"]], ["dotfiles"])
        self.assertEqual([r["name"] for r in result["likely"]], ["myconf", "zsh-dots"])
        self.assertEqual(
            [r["name"] for r in result["others"]],
            ["OldDotfiles", "TRJS", "portfolio", "notes"],
        )
        self.assertIn("took_ms", result)
        self.assertFalse(result["partial"])
        self.assertEqual(result["owner"], "me")
        self.assertEqual(result["definitive"][0]["detail"], "setup recipe")
        # TRJS (a web portfolio) is not stow-like; OldDotfiles matches by name only.
        trjs = [r for r in result["others"] if r["name"] == "TRJS"][0]
        self.assertFalse(trjs["hint"])
        old = [r for r in result["others"] if r["name"] == "OldDotfiles"][0]
        self.assertTrue(old["hint"])

    def test_definitive_from_code_search(self) -> None:
        search = '[{"repository":{"nameWithOwner":"me/dotfiles","name":"dotfiles"}}]'
        self.env.install_fake_gh_routes(self.routes(search=search))
        result = self.candidates()
        self.assertTrue(result["ok"], result)
        self.assertEqual([r["name"] for r in result["definitive"]], ["dotfiles"])
        self.assertNotIn("myconf", [r["name"] for r in result["definitive"]])

    def test_missing_gh_reports_error(self) -> None:
        with gh_missing_patch():
            result = self.candidates()
        self.assertFalse(result["ok"])
        self.assertIn("not installed", result["error"])


class RepoShapeTests(unittest.TestCase):
    """Likely-dotfiles heuristic (README 12a/finding 50)."""

    def test_stow_shaped_repo_is_likely(self) -> None:
        self.assertTrue(
            ss._repo_looks_like_stow(
                ["fish/.config/fish/config.fish", "nvim/.config/nvim/init.lua", "README.md"]
            )
        )
        self.assertTrue(ss._repo_looks_like_stow([".zshrc", "README.md"]))
        self.assertTrue(ss._repo_looks_like_stow(["zsh/.zshrc", "README.md"]))
        self.assertTrue(ss._repo_looks_like_stow(["local/.local/share/x"]))

    def test_generic_web_project_is_not_likely(self) -> None:
        trjs = [
            "package.json",
            "app/main.tsx",
            "app/components/Scene.tsx",
            "app/lib/lang.ts",
            ".github/workflows/ci.yml",
            ".gitignore",
            ".env.example",
            ".eslintrc.json",
            "biome.json",
            "src/main.js",
        ]
        self.assertFalse(ss._repo_looks_like_stow(trjs))

    def test_olddotfiles_shaped_repo_is_not_likely(self) -> None:
        # Real pwn27sbx/OldDotfiles: per-app folders with direct config files, no
        # .config/.local anywhere and no shell dotfile (zshrc.txt, not .zshrc).
        old = [
            "README.md",
            "kitty/kitty.conf",
            "fastfetch/config.jsonc",
            "nvim/init.lua",
            "nvim/lua/config/lazy.lua",
            "starship.toml",
            "zshrc.txt",
            "nvim/.gitignore",
        ]
        self.assertFalse(ss._repo_looks_like_stow(old))

    def test_generic_project_dotfiles_do_not_count(self) -> None:
        self.assertFalse(
            ss._repo_looks_like_stow(
                [".gitignore", ".eslintrc.json", ".prettierrc", ".github/workflows/ci.yml", ".vscode/settings.json", ".env.local"]
            )
        )

    def test_non_list_is_not_likely(self) -> None:
        self.assertFalse(ss._repo_looks_like_stow(None))
        self.assertFalse(ss._repo_looks_like_stow([]))


class SetupRepoSizesTests(SetupTestBase):
    """GitHub download estimates (README 12c answer 2)."""

    def test_github_owner_repo_parses_urls(self) -> None:
        self.assertEqual(ss._github_owner_repo("https://github.com/me/dotfiles.git"), ("me", "dotfiles"))
        self.assertEqual(ss._github_owner_repo("git@github.com:me/wallpapers.git"), ("me", "wallpapers"))
        self.assertIsNone(ss._github_owner_repo("/tmp/local/repo.git"))

    def test_github_size_is_read_and_unknown_is_none(self) -> None:
        self.env.install_fake_gh_routes([
            {"match": ["repos/me/dotfiles"], "stdout": '{"size": 3072}', "exit": 0},
            {"match": ["repos/me/empty"], "stdout": '{"size": 0}', "exit": 0},
        ])
        self.assertEqual(
            ss._gh_repo_size_bytes("https://github.com/me/dotfiles.git", ss._gh_env()),
            3072 * 1024,
        )
        self.assertIsNone(ss._gh_repo_size_bytes("https://github.com/me/empty", ss._gh_env()))
        self.assertIsNone(ss._gh_repo_size_bytes("file:///tmp/x", ss._gh_env()))


class RunWithDeadlineTests(unittest.TestCase):
    def test_maps_all_items_when_fast(self) -> None:
        results, pending = ss._run_with_deadline(
            [1, 2, 3, 4, 5], lambda x: x * 2, time.monotonic() + 5, 4
        )
        self.assertEqual(dict(results), {1: 2, 2: 4, 3: 6, 4: 8, 5: 10})
        self.assertEqual(pending, [])

    def test_partial_results_when_deadline_is_missed(self) -> None:
        def slow(x):
            time.sleep(0.4)
            return x

        results, pending = ss._run_with_deadline(
            list(range(8)), slow, time.monotonic() + 0.2, 2
        )
        self.assertEqual(results, {})
        self.assertEqual(sorted(pending), list(range(8)))

    def test_worker_exception_is_unknown_not_fatal(self) -> None:
        def boom(x):
            if x == 2:
                raise RuntimeError("boom")
            return x

        results, pending = ss._run_with_deadline([1, 2, 3], boom, time.monotonic() + 5, 4)
        self.assertEqual(results[1], 1)
        self.assertIsNone(results[2])
        self.assertEqual(results[3], 3)


class SetupFixtureRemovalTests(SetupTestBase):
    """The pre-release checklist removes the hidden fixture hooks (README 11).

    Equivalent coverage: the real apply result renders the Report step (node
    `setupReport` tests plus the apply tests above); these tests pin that the
    removed commands/options no longer exist so they cannot creep back.
    """

    def test_setup_fixture_command_is_gone(self) -> None:
        path = self.env.root / "apply.json"
        path.write_text(json.dumps({"ok": True, "backup": "x"}), encoding="utf-8")
        result = ss.dispatch(["setup-fixture", "--path", str(path)], None, str(self.state))
        self.assertFalse(result["ok"])
        self.assertIn("unknown command", result["error"])

    def test_setup_fixture_is_not_in_commands(self) -> None:
        self.assertNotIn("setup-fixture", ss.COMMANDS)


class SetupApplyProgressTests(SetupTestBase):
    def test_apply_writes_progress_file(self) -> None:
        self.connect()
        self.env.install_script("hello", "#!/bin/sh\nexit 0\n")
        result = self.plan_and_apply()
        self.assertTrue(result["ok"], result)
        path = self.state / "setup-progress.json"
        self.assertTrue(path.is_file(), "setup-progress.json was not written")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["phase"], "apply")
        self.assertEqual(data["total"], len(data["items"]))
        self.assertEqual({item["kind"] for item in data["items"]}, {"package", "service", "post"})
        states = {item["state"] for item in data["items"]}
        self.assertFalse(states & {"waiting", "running"}, states)
        self.assertEqual(data["done"], data["total"])

    def test_apply_progress_is_read_only_safe(self) -> None:
        # A failed plan (stale token) never writes a progress file.
        self.env.clone_dotfiles()
        result = self.apply("nope")
        self.assertFalse(result["ok"])
        self.assertFalse((self.state / "setup-progress.json").exists())


class SetupStatusAfterApplyTests(SetupTestBase):
    def test_status_after_apply_reports_no_conflicts(self) -> None:
        # Regression for finding 47: a fresh status right after a successful
        # apply must not report the pre-apply conflicts.
        self.connect()
        result = self.plan_and_apply()
        self.assertTrue(result["ok"], result)
        status = ss.dispatch(["status"], None, str(self.state))
        self.assertTrue(status["ok"], status)
        for repo in status["repos"]:
            for package in repo.get("packages", []):
                self.assertNotEqual(package.get("health"), "conflicts", package)


class SetupOverlayOrderTests(unittest.TestCase):
    def test_confirm_card_is_declared_after_the_wizard(self) -> None:
        # Regression for finding 45: the confirm overlay must stack above the
        # wizard, so it is declared later in Panel.qml.
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        self.assertGreater(
            panel.index("ConfirmCard {"),
            panel.index("SetupWizard {"),
            "ConfirmCard must be declared after SetupWizard so it stacks on top",
        )


class ConfirmCardLayoutTests(unittest.TestCase):
    """Regression for finding 46: the wrapped sentence must sit on its own row
    above the buttons, and the card must reserve room for the button row so the
    text can never run under Cancel (README 11d.5)."""

    def test_card_height_reserves_the_button_row(self) -> None:
        source = (ROOT / "ConfirmCard.qml").read_text(encoding="utf-8")
        height_line = next(
            line
            for line in source.splitlines()
            if "chrome.implicitHeight" in line and "height:" not in line
        )
        self.assertIn("buttonRow.implicitHeight", height_line)
        # The message is declared before the buttons (title, sentence, buttons).
        self.assertLess(source.index("text: root.message"), source.index("id: buttonRow"))


class SetupGroupHeaderSourceTests(unittest.TestCase):
    """Finding 11d regression: every group count renders exactly once."""

    def test_header_renders_the_count_through_one_helper(self) -> None:
        header = (ROOT / "SetupGroupHeader.qml").read_text(encoding="utf-8")
        self.assertIn('import "Model.js" as Model', header)
        self.assertIn("Model.groupCountLabel(", header)
        # The header must not concatenate the raw count itself, which doubled it.
        self.assertNotIn("String(root.count)", header)

    def test_review_and_report_share_the_header(self) -> None:
        for name in ("SetupReview.qml", "SetupReport.qml"):
            source = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("SetupGroupHeader {", source)


class OverviewCrossingRowSourceTests(unittest.TestCase):
    """The crossings group rides the generic ItemRow, with its note as subtitle."""

    def test_repo_section_renders_the_crossing_note(self) -> None:
        source = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn('modelData.type === "crossing"', source)
        self.assertIn("String(modelData.note)", source)
        # The same ItemRow still renders it: no new row component, no action.
        self.assertIn("ItemRow {", source)
        self.assertNotIn("crossingRequested", source)


class SetupWizardFocusTests(unittest.TestCase):
    """Regression: while the URL field is focused the panel must not eat keys
    (README 12c fix)."""

    def test_url_field_focus_reaches_the_panel_gate(self) -> None:
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        picker = (ROOT / "SetupRepoPicker.qml").read_text(encoding="utf-8")
        connect = (ROOT / "SetupConnect.qml").read_text(encoding="utf-8")
        step = (ROOT / "SetupStep.qml").read_text(encoding="utf-8")
        # The picker reports the real field focus...
        self.assertIn("onActiveFocusChanged", picker)
        self.assertIn("urlFocusChanged", picker)
        # ...threaded through SetupConnect and SetupStep...
        self.assertIn("urlFocusChanged", connect)
        self.assertIn("urlFocusChanged", step)
        # ...into the panel gate, which is no longer hard-coded false.
        self.assertIn("contentActiveFocus: root.urlFocused", wizard)
        self.assertNotIn("contentActiveFocus: false", wizard)

    def test_stepper_draws_connector_lines(self) -> None:
        stepper = (ROOT / "SetupStepper.qml").read_text(encoding="utf-8")
        self.assertIn("connectorLeft", stepper)
        self.assertIn("connectorRight", stepper)


class SetupWizardSpacingTests(unittest.TestCase):
    """Finding 63: the wizard header and the repo picker follow the 4/8/12/16
    scale so the title, stepper and step content never feel cramped."""

    def test_header_vertical_rhythm(self) -> None:
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        # Title -> stepper is 12; stepper block -> step content is 16.
        self.assertIn("spacing: Style.space(12)", wizard)
        self.assertIn("anchors.topMargin: Style.space(16)", wizard)

    def test_stepper_dots_and_labels_are_spaced(self) -> None:
        stepper = (ROOT / "SetupStepper.qml").read_text(encoding="utf-8")
        self.assertIn("spacing: Style.space(8)", stepper)
        self.assertNotIn("spacing: 2", stepper)

    def test_repo_picker_section_gaps(self) -> None:
        picker = (ROOT / "SetupRepoPicker.qml").read_text(encoding="utf-8")
        # Both section columns ("Your setup repo" and "Looks like a dotfiles
        # repo") use an 8px label -> card gap.
        self.assertEqual(picker.count("spacing: Style.space(8)"), 2)


class SetupWizardFooterTests(unittest.TestCase):
    """Finding 68: Back and the primary share one vertical centre, so the Undo,
    Back and primary footer buttons all carry the same vertical padding."""

    def test_every_footer_button_has_the_same_vertical_padding(self) -> None:
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        self.assertEqual(wizard.count("verticalPadding: Style.space(8)"), 3)


class SetupApplyReportLayoutTests(unittest.TestCase):
    """Finding 72: the Apply status line and bar stay pinned above the scrolling
    list. Finding 73: in the undone Report the undo result comes first."""

    def test_apply_status_is_pinned_above_a_bounded_list(self) -> None:
        step = (ROOT / "SetupStep.qml").read_text(encoding="utf-8")
        self.assertIn("property real bodyHeight: 0", step)
        self.assertIn("id: applyHeader", step)
        self.assertIn("id: applyList", step)
        self.assertIn("clip: true", step)
        self.assertIn("function scrollBy(dy)", step)

    def test_wizard_passes_the_body_height_and_delegates_scroll(self) -> None:
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        self.assertIn("bodyHeight: bodyArea.height", wizard)
        self.assertIn("body.item.scrollBy", wizard)

    def test_undo_result_precedes_the_greyed_sections(self) -> None:
        report = (ROOT / "SetupReport.qml").read_text(encoding="utf-8")
        undo = report.index("// Undo result card")
        self.assertGreaterEqual(undo, 0)
        self.assertLess(undo, report.index("model: root.sections"))
        self.assertLess(undo, report.index("// Elide in the middle"))


class RepoSectionOverviewTests(unittest.TestCase):
    """Finding 76: on a not-set-up (or just-undone) machine the Overview shows
    only the not-set-up card and hides Fix packages / Needs fixing."""

    def test_overview_uses_the_overview_state_helper(self) -> None:
        source = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn("Model.overviewState(root.statusData", source)
        self.assertIn("root.overview.showSetupCard", source)
        self.assertIn("root.overview.showManagement", source)
        self.assertIn("root.overview.showUpdateHint", source)
        self.assertIn("root.overview.updateHint", source)


class SetupReviewRowsTests(unittest.TestCase):
    """Finding 70: every Afterwards row shares one style; unavailable steps are
    greyed with their reason in place of the toggle."""

    def test_afterwards_uses_one_row_style(self) -> None:
        review = (ROOT / "SetupReview.qml").read_text(encoding="utf-8")
        self.assertIn("id: postRow", review)
        self.assertIn("ToggleSwitch {", review)
        self.assertIn("visible: modelData.available === false", review)
        self.assertIn("Model.setupToggleLabel(", review)
        # The old split card/disabled branches are gone.
        self.assertNotIn("id: disabledRow", review)
        self.assertNotIn("id: postToggle", review)


class SetupSmallFixesTests(unittest.TestCase):
    """Findings 62, 64 and 75: Check again only after the check finishes, the
    collapsed rows use a right chevron, and the confirm card bounds its text."""

    def test_check_again_hides_while_checking(self) -> None:
        check = (ROOT / "SetupCheck.qml").read_text(encoding="utf-8")
        connect = (ROOT / "SetupConnect.qml").read_text(encoding="utf-8")
        step = (ROOT / "SetupStep.qml").read_text(encoding="utf-8")
        self.assertIn("visible: !root.checking", check)
        self.assertIn("property bool checking: false", connect)
        self.assertIn("visible: !root.checking", connect)
        self.assertIn("checking: root.checking", step)

    def test_collapsed_rows_use_a_right_chevron(self) -> None:
        picker = (ROOT / "SetupRepoPicker.qml").read_text(encoding="utf-8")
        # Collapsed is \uf054 (right), expanded is \uf078 (down), for both rows.
        self.assertIn('iconText: root.showAll ? "\\uf078" : "\\uf054"', picker)
        self.assertIn('iconText: root.urlOpen ? "\\uf078" : "\\uf054"', picker)

    def test_confirm_card_chrome_clips_above_the_buttons(self) -> None:
        source = (ROOT / "ConfirmCard.qml").read_text(encoding="utf-8")
        self.assertIn(
            "Math.min(implicitHeight, inner.height - buttonRow.height - Style.space(12))",
            source,
        )
        chrome = source.index("id: chrome")
        body = source.index("id: bodyArea")
        self.assertIn("clip: true", source[chrome:body])


class SetupConnectRateTests(unittest.TestCase):
    """Finding 67: the active download card shows a speed and ETA line computed
    from two consecutive clone samples."""

    def test_connect_computes_and_renders_the_rate(self) -> None:
        connect = (ROOT / "SetupConnect.qml").read_text(encoding="utf-8")
        self.assertIn("Model.downloadRate(", connect)
        self.assertIn("Model.setupDownloadCards(root.connectEntries, root.clone, root.rate)", connect)
        self.assertIn("modelData.speed", connect)


class SettingsReadyGateTests(unittest.TestCase):
    """Regression for the real-config leak: the helper must never run before
    BarWidget.injectPanel() has injected settings (README 11a fix)."""
    def test_inject_panel_sets_settings_ready(self) -> None:
        barwidget = (ROOT / "BarWidget.qml").read_text(encoding="utf-8")
        self.assertIn("settingsReady", barwidget, "injectPanel must set settingsReady")

    def test_on_opened_changed_does_not_start_anything(self) -> None:
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        line = next(l for l in panel.splitlines() if "onOpenedChanged" in l)
        self.assertNotIn("ensureStarted", line)
        self.assertNotIn("refresh", line)

    def test_runner_gates_on_settings_ready(self) -> None:
        runner = (ROOT / "Runner.qml").read_text(encoding="utf-8")
        self.assertIn("settingsReady", runner)
        self.assertIn("Model.runnerMayStart", runner)

    def test_runner_passes_its_own_budget_down_as_a_deadline(self) -> None:
        runner = (ROOT / "Runner.qml").read_text(encoding="utf-8")
        # One source for the numbers: the work table and both reserves live in
        # Model.js (B4), and the Runner only reads them.
        self.assertIn("Model.runnerDeadlineSeconds", runner)
        self.assertIn("Model.runnerTimeoutMs", runner)
        self.assertIn('args.concat(["--deadline", String(Model.runnerDeadlineSeconds(tag))])', runner)


class SetupUndoSurfaceTests(unittest.TestCase):
    """B3/A6: an Undo is only shown as done when the backend says `undone`."""

    def test_setup_flow_passes_the_backend_undone_flag(self) -> None:
        flow = (ROOT / "SetupFlow.qml").read_text(encoding="utf-8")
        self.assertIn(
            "Model.setupReport(flow.applyResult, flow.plan, flow.undoResult !== null && flow.undoResult.undone === true)",
            flow,
        )

    def test_setup_report_reads_the_undone_flag(self) -> None:
        report = (ROOT / "SetupReport.qml").read_text(encoding="utf-8")
        self.assertIn("readonly property bool undone: root.undoResult !== null && root.undoResult.undone === true", report)
        self.assertIn('"This setup was undone.', report)
        self.assertIn("root.undone", report)
        self.assertIn('(root.undone ? "  \\u00b7  undone" : "")', report)


    def test_setup_backups_names_each_failed_unit(self) -> None:
        backups = (ROOT / "SetupBackups.qml").read_text(encoding="utf-8")
        self.assertIn("readonly property var undoProblems: Model.setupUndoProblems(root.undoResult)", backups)
        self.assertIn("model: root.undoProblems", backups)
        self.assertIn("color: Color.urgent", backups)
        # A pending undo is not shown in the success colour.
        self.assertIn("color: root.undoResult !== null && root.undoResult.undone === true ? Color.accent : Color.urgent", backups)

    def test_wizard_keeps_undo_while_the_backend_says_pending(self) -> None:
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        self.assertIn("(flow.undoResult === null || flow.undoResult.undone !== true)", wizard)
        self.assertNotIn("&& flow.undoResult === null\n", wizard)


class RunnerDeadlineTests(unittest.TestCase):
    """B4: the backend bounds itself and answers before the Runner gives up."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="stow-sync-deadline-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = Path(self.tmp)
        self.home = self.root / "home"
        self.home.mkdir()
        self.fakebin = self.root / "fakebin"
        self.fakebin.mkdir()
        self.state = self.root / "state"
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.config = self.home / ".config" / "stow-sync" / "config.json"
        write(self.config, json.dumps({"version": 1, "repos": [{"path": "~/repo"}]}))
        # A git that hangs: the marker (this tmp dir) is in every stub argv.
        write(
            self.fakebin / "git",
            "#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n",
        )
        os.chmod(self.fakebin / "git", 0o755)
        self.gitconfig = self.root / "gitconfig"
        self.gitconfig.write_text("", encoding="utf-8")

    def _env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if k != "STOW_SYNC_STATE_DIR"}
        env["HOME"] = str(self.home)
        env["PATH"] = str(self.fakebin) + os.pathsep + os.environ.get("PATH", "")
        env["GIT_CONFIG_GLOBAL"] = str(self.gitconfig)
        return env

    def _stub_pids(self) -> list:
        result = subprocess.run(
            ["pgrep", "-f", str(self.fakebin)], capture_output=True, text=True
        )
        return [pid for pid in result.stdout.split() if pid.strip()]

    def test_a_deadline_answers_in_time_and_leaves_no_child(self) -> None:
        started = time.monotonic()
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "stow_sync.py"),
                "push",
                "--repo",
                str(self.repo),
                "--config",
                str(self.config),
                "--state-dir",
                str(self.state),
                "--deadline",
                "2",
            ],
            capture_output=True,
            text=True,
            env=self._env(),
            timeout=20,
        )
        elapsed = time.monotonic() - started
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"], payload)
        self.assertIn("timed out", payload["push_error"])
        self.assertLess(elapsed, 7, "the helper ignored --deadline")
        self.assertEqual(self._stub_pids(), [])

    def test_an_unusable_deadline_is_refused(self) -> None:
        """A deadline the caller asked for is never silently dropped."""
        for bad in ("abc", "0", "-5", "inf"):
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "stow_sync.py"),
                    "version",
                    "--deadline",
                    bad,
                ],
                capture_output=True,
                text=True,
                env=self._env(),
                timeout=30,
            )
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"], bad)
            self.assertIn("--deadline", payload["error"], bad)
            self.assertEqual(proc.returncode, 1, bad)

    def test_sigterm_kills_the_child_process_group(self) -> None:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "scripts" / "stow_sync.py"),
                "push",
                "--repo",
                str(self.repo),
                "--config",
                str(self.config),
                "--state-dir",
                str(self.state),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self._env(),
        )
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        # Wait until the stub is really running, then terminate the helper.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not self._stub_pids():
            time.sleep(0.05)
        self.assertNotEqual(self._stub_pids(), [], "the stub never started")
        proc.terminate()
        proc.wait(timeout=15)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self._stub_pids():
            time.sleep(0.05)
        self.assertEqual(self._stub_pids(), [], "a child survived the SIGTERM")


class RunnerFailedStartTests(unittest.TestCase):
    """B1: a native FailedToStart settles its invocation exactly once and the
    queue keeps working, with the real Quickshell Process (offscreen qs)."""

    def test_a_failed_start_settles_and_the_next_requests_complete(self) -> None:
        if shutil.which("qs") is None:
            self.skipTest("qs is not installed")
        runtime_dir = tempfile.mkdtemp(prefix="stow-sync-qs-")
        self.addCleanup(shutil.rmtree, runtime_dir, True)
        home = tempfile.mkdtemp(prefix="stow-sync-qs-home-")
        self.addCleanup(shutil.rmtree, home, True)
        env = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY")}
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["QT_QPA_PLATFORMTHEME"] = ""
        env["XDG_RUNTIME_DIR"] = runtime_dir
        env["HOME"] = home
        env["STOW_SYNC_TEST_RUNNER"] = str(ROOT / "Runner.qml")
        env["STOW_SYNC_TEST_STUB"] = str(ROOT / "tests" / "fixtures" / "runner_stub.py")
        proc = subprocess.run(
            ["timeout", "30", "qs", "-p", str(ROOT / "tests" / "runner_failed_start.qml")],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        self.assertIn("PASS", output, output)
        self.assertNotIn("FAIL", output, output)


class SetupRealHomeRefusalTests(unittest.TestCase):
    """The backend refuses mutating setup commands on the real HOME unless the
    caller passes an explicit --state-dir or opts in (README 10.0 incident)."""

    def test_apply_and_undo_refuse_without_state_dir_or_optin(self) -> None:
        for argv in (["setup-apply", "--token", "x"], ["setup-undo", "--backup", "x"]):
            result = ss.dispatch(argv, None, None)
            self.assertFalse(result["ok"], argv)
            self.assertIn("state-dir", result["error"])

    def test_optin_env_allows_the_real_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"STOW_SYNC_ALLOW_REAL_SETUP": "1", "STOW_SYNC_STATE_DIR": tmp}
        ):
            result = ss.dispatch(["setup-apply", "--token", "x"], None, None)
        self.assertFalse(result["ok"])
        self.assertNotIn("state-dir", result.get("error", ""))

    def test_explicit_state_dir_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = ss.dispatch(["setup-apply", "--token", "x"], None, tmp)
            self.assertFalse(result["ok"])
            self.assertNotIn("state-dir", result.get("error", ""))


class CloneProgressTests(SetupTestBase):
    def test_parse_git_clone_progress(self) -> None:
        text = (
            "Cloning into 'x'...\n"
            "remote: Enumerating objects: 100% (10/10), done.\r"
            "Receiving objects:  45% (1234/2742), 410.20 MiB | 5.2 MiB/s\r"
            "Receiving objects: 100% (2742/2742), 1.02 GiB | 8.0 MiB/s, done.\r"
            "Resolving deltas:  67% (2/3)\r"
        )
        progress = ss.parse_git_clone_progress(text)
        self.assertEqual(progress["phase"], "Resolving deltas")
        self.assertEqual(progress["percent"], 67)
        self.assertIsNone(ss.parse_git_clone_progress("no progress here"))

    def test_setup_clone_writes_progress(self) -> None:
        self.env.clone_dotfiles()
        result = ss.dispatch(["setup-clone", "--path", "~/wallpapers"], None, str(self.state))
        self.assertTrue(result["ok"], result)
        data = json.loads((self.state / "setup-progress.json").read_text(encoding="utf-8"))
        self.assertEqual(data["phase"], "clone")
        self.assertEqual(data["item"], "~/wallpapers")
        self.assertEqual(data["state"], "done")


class SetupPerformMoveTests(unittest.TestCase):
    def test_refuses_an_existing_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "dst"
            write(src, "src\n")
            write(dst, "dst\n")
            with self.assertRaises(ss.CommandError) as ctx:
                ss._setup_perform_move(str(src), str(dst))
            message = str(ctx.exception)
            self.assertIn(str(src), message)
            self.assertIn(str(dst), message)
            self.assertEqual(src.read_text(encoding="utf-8"), "src\n")
            self.assertEqual(dst.read_text(encoding="utf-8"), "dst\n")

    def test_refuses_a_cross_filesystem_move(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "dst"
            write(src, "src\n")
            with patch.object(ss.os, "replace", side_effect=OSError(errno.EXDEV, "cross-device")):
                with self.assertRaises(ss.CommandError) as ctx:
                    ss._setup_perform_move(str(src), str(dst))
            self.assertIn("filesystem", str(ctx.exception))


class SetupProgressStreamingTests(SetupTestBase):
    """End-to-end live progress (README 12a findings 52/56): the progress file
    must carry intermediate states WHILE the long request runs."""

    def _poll_until(self, path: Path, stop: threading.Event, seen: list) -> None:
        while not stop.is_set():
            try:
                seen.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass
            time.sleep(0.02)

    def test_clone_writes_intermediate_percent_while_running(self) -> None:
        self.env.install_fake_slow_git()
        progress = self.state / "setup-progress.json"
        seen: list = []
        stop = threading.Event()
        thread = threading.Thread(target=self._poll_until, args=(progress, stop, seen))
        thread.start()
        try:
            result = ss._setup_repo_state(
                str(self.home / ".dotfiles"),
                "https://example.invalid/dotfiles.git",
                False,
                timeout=10,
                state_dir=str(self.state),
                item="~/.dotfiles",
            )
        finally:
            stop.set()
            thread.join()
        self.assertEqual(result["state"], "cloned", result)
        intermediate = [
            entry.get("percent")
            for entry in seen
            if isinstance(entry.get("percent"), int) and 0 < entry["percent"] < 100
        ]
        self.assertTrue(intermediate, "no intermediate percent observed: " + repr(seen))

    def test_apply_writes_intermediate_item_states(self) -> None:
        self.connect()
        self.env.install_fake_slow_stow()
        self.env.install_script("hello", "#!/bin/sh\necho hi\nexit 0\n")
        progress = self.state / "setup-progress.json"
        seen: list = []
        stop = threading.Event()
        thread = threading.Thread(target=self._poll_until, args=(progress, stop, seen))
        plan = self.plan()
        thread.start()
        try:
            result = self.apply(plan["token"])
        finally:
            stop.set()
            thread.join()
        self.assertTrue(result["ok"], result)
        partial = [
            entry
            for entry in seen
            if isinstance(entry.get("done"), int)
            and isinstance(entry.get("total"), int)
            and 0 < entry["done"] < entry["total"]
        ]
        self.assertTrue(partial, "no intermediate apply state observed: " + repr(seen))


class CleanOutputTests(unittest.TestCase):
    """Post-step output cleaning (README 11d.2 / finding 42)."""

    def _fixture(self) -> str:
        with open(ROOT / "tests" / "fixtures" / "mise_progress.txt", encoding="utf-8", newline="") as handle:
            return handle.read()

    def test_last_line_keeps_the_final_summary_sentence(self) -> None:
        line = ss._last_nonempty_line(self._fixture())
        self.assertEqual(line, "mise 7/7 \u00b7 installed 6 tools \u00b7 1 already installed in 41.7s")
        self.assertNotIn("\x1b", line)
        self.assertNotIn("\r", line)
        for glyph in "\u2588\u2589\u258a\u258b\u258c\u258d\u258e\u258f\u2591\u2592\u2593":
            self.assertNotIn(glyph, line)

    def test_clean_output_text_removes_each_artifact(self) -> None:
        self.assertEqual(ss.clean_output_text("\x1b[31mred\x1b[0m"), "red")
        self.assertEqual(ss.clean_output_text("early\rmiddle\rfinal"), "final")
        self.assertEqual(ss.clean_output_text("go \u2588\u2588\u2589\u2591 done"), "go done")
        self.assertEqual(ss.clean_output_text("  spaced   out  "), "spaced out")
        self.assertEqual(ss.clean_output_text(""), "")

    def test_last_line_handles_empty_and_caps_length(self) -> None:
        self.assertIsNone(ss._last_nonempty_line(""))
        self.assertIsNone(ss._last_nonempty_line("   \n \r\n"))
        self.assertEqual(len(ss._last_nonempty_line("x" * 500)), 200)


# --------------------------------------------------------------------------
# Pre-release hardening audit (README 11)
# --------------------------------------------------------------------------


class HardeningAuditTests(unittest.TestCase):
    """Every fix from the README 11 hardening audit, pinned by a test.

    Covers: atomic dir-fd writes that never follow a planted symlink, bounded
    and owner-checked reads, argv-safe clone URLs, recipe path containment and
    credential scrubbing in diagnostics.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="stow-sync-hard-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._home = patch.dict(os.environ, {"HOME": str(self.root)})
        self._home.start()
        self.addCleanup(self._home.stop)

    # --- atomic, directory-fd relative writes ------------------------------

    def test_atomic_write_replaces_a_symlink_leaf(self) -> None:
        target = self.root / "target.json"
        target.write_text('{"old": true}\n', encoding="utf-8")
        link = self.root / "link.json"
        link.symlink_to(target)
        ss._write_json_atomic(str(link), {"new": 1}, 0o600)
        self.assertFalse(link.is_symlink())
        self.assertEqual(json.loads(link.read_text(encoding="utf-8")), {"new": 1})
        # The symlink target was replaced, never written through.
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"old": True})

    def test_atomic_write_through_a_symlinked_parent_dir(self) -> None:
        real_dir = self.root / "real"
        real_dir.mkdir()
        link_dir = self.root / "linked"
        link_dir.symlink_to(real_dir)
        ss._write_json_atomic(str(link_dir / "f.json"), {"v": 2}, 0o600)
        self.assertEqual(
            json.loads((real_dir / "f.json").read_text(encoding="utf-8")), {"v": 2}
        )

    def test_atomic_write_is_owner_only_and_leaves_no_temp(self) -> None:
        path = self.root / "f.json"
        ss._write_json_atomic(str(path), {"a": 1}, 0o600)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.root.iterdir() if ".tmp" in p.name], [])

    # --- bounded, owner-checked reads --------------------------------------

    def test_read_text_bounded_refuses_a_symlink_leaf(self) -> None:
        target = self.root / "t.txt"
        target.write_text("hi", encoding="utf-8")
        link = self.root / "l.txt"
        link.symlink_to(target)
        with self.assertRaises(ss.CommandError):
            ss.read_text_bounded(str(link), 100)

    def test_read_text_bounded_follows_a_user_symlink_inside_home(self) -> None:
        target = self.root / "real.txt"
        target.write_text("hello", encoding="utf-8")
        link = self.root / "cfg.json"
        link.symlink_to(target)
        self.assertEqual(ss.read_text_bounded(str(link), 100, allow_symlink=True), "hello")

    def test_read_text_bounded_rejects_oversized(self) -> None:
        big = self.root / "big.txt"
        big.write_text("x" * 200, encoding="utf-8")
        with self.assertRaises(ss.CommandError):
            ss.read_text_bounded(str(big), 100)

    def test_read_text_bounded_missing_is_none(self) -> None:
        self.assertIsNone(ss.read_text_bounded(str(self.root / "nope"), 100))

    def test_read_text_bounded_rejects_a_directory(self) -> None:
        sub = self.root / "sub"
        sub.mkdir()
        with self.assertRaises(ss.CommandError):
            ss.read_text_bounded(str(sub), 100)

    def test_read_text_bounded_rejects_a_foreign_owner(self) -> None:
        owned = self.root / "owned.txt"
        owned.write_text("x", encoding="utf-8")
        with patch.object(ss.os, "geteuid", return_value=os.geteuid() + 12345):
            with self.assertRaises(ss.CommandError):
                ss.read_text_bounded(str(owned), 100)

    def test_config_read_through_a_symlinked_directory(self) -> None:
        # Mirrors the owner's machine: ~/.config/stow-sync is a dir symlink
        # into the dotfiles repo and config.json is a regular file inside.
        repo_dir = self.root / ".dotfiles" / "stow-sync" / ".config" / "stow-sync"
        repo_dir.mkdir(parents=True)
        (repo_dir / "config.json").write_text(
            json.dumps({"version": 1, "repos": [{"path": "~/.dotfiles"}]}), encoding="utf-8"
        )
        cfg = self.root / ".config" / "stow-sync"
        cfg.parent.mkdir(parents=True)
        cfg.symlink_to(repo_dir)
        config = ss.load_config()
        self.assertEqual(len(config["repos"]), 1)

    def test_config_symlink_leaf_inside_home_is_followed(self) -> None:
        real = self.root / "real-config.json"
        real.write_text(json.dumps({"version": 1, "repos": []}), encoding="utf-8")
        cfg = self.root / ".config" / "stow-sync"
        cfg.mkdir(parents=True)
        (cfg / "config.json").symlink_to(real)
        self.assertEqual(ss.load_config()["repos"], [])

    def test_config_symlink_outside_home_is_refused(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            handle.write('{"version": 1, "repos": []}')
            outside = handle.name
        self.addCleanup(lambda: os.path.exists(outside) and os.unlink(outside))
        cfg = self.root / ".config" / "stow-sync"
        cfg.mkdir(parents=True)
        (cfg / "config.json").symlink_to(outside)
        with self.assertRaises(ss.CommandError):
            ss.load_config()

    def test_recipe_over_cap_is_refused(self) -> None:
        big = self.root / "recipe.json"
        big.write_text("{" + " " * (ss.MAX_RECIPE_BYTES + 10) + "}", encoding="utf-8")
        with self.assertRaises(ss.CommandError):
            ss.load_setup_recipe_file(str(big))

    # --- argv safety -------------------------------------------------------

    def test_validate_clone_url_allows_and_refuses(self) -> None:
        self.assertEqual(
            ss.validate_clone_url("https://github.com/a/b.git"), "https://github.com/a/b.git"
        )
        self.assertEqual(
            ss.validate_clone_url("git@github.com:a/b.git"), "git@github.com:a/b.git"
        )
        local = str(self.root / "x.git")
        self.assertEqual(ss.validate_clone_url(local), local)
        for bad in (
            "--upload-pack=/evil",
            "-x",
            "https://tok@github.com/a/b.git",
            "https://user:pw@github.com/a/b.git",
            "https://x y/z",
            "ftp://github.com/a/b",
        ):
            with self.assertRaises(ss.CommandError, msg=bad):
                ss.validate_clone_url(bad)

    def test_recipe_rejects_path_outside_home_and_unsafe_url(self) -> None:
        base = {
            "version": 1,
            "repos": [
                {
                    "path": "~/ok",
                    "url": "https://github.com/a/b.git",
                    "packages": "auto",
                    "order": 1,
                }
            ],
        }
        ss.validate_setup_recipe(copy.deepcopy(base))
        outside = copy.deepcopy(base)
        outside["repos"][0]["path"] = "/etc"
        with self.assertRaises(ss.CommandError):
            ss.validate_setup_recipe(outside)
        bad_url = copy.deepcopy(base)
        bad_url["repos"][0]["url"] = "--evil"
        with self.assertRaises(ss.CommandError):
            ss.validate_setup_recipe(bad_url)
        creds = copy.deepcopy(base)
        creds["repos"][0]["url"] = "https://tok@github.com/a/b.git"
        with self.assertRaises(ss.CommandError):
            ss.validate_setup_recipe(creds)

    def test_setup_connect_rejects_a_path_outside_home(self) -> None:
        result = ss.dispatch(
            ["setup-connect", "--url", "https://github.com/a/b.git", "--path", "/etc"],
            None,
            str(self.root / "state"),
        )
        self.assertFalse(result["ok"])
        self.assertIn("inside $HOME", result["error"])

    def test_scrub_credentials_removes_userinfo(self) -> None:
        cleaned = ss.scrub_credentials(
            "fatal: could not read from https://ghp_SECRET@github.com/a/b.git"
        )
        self.assertNotIn("ghp_SECRET", cleaned)
        self.assertIn("https://github.com/a/b.git", cleaned)
        result = subprocess.CompletedProcess(
            [], 1, b"", b"clone https://user:pw@host/x failed"
        )
        self.assertNotIn("user:pw", ss._short_error(result))
        self.assertNotIn("tok@", ss._push_error_text("error: https://tok@host/x"))

    def test_stdin_payload_over_cap_is_refused(self) -> None:
        payload = io.StringIO("x" * (ss.MAX_STDIN_BYTES + 1))
        with patch.object(ss.sys, "stdin", payload):
            with self.assertRaises(ss.CommandError):
                ss.read_stdin_json()


# --------------------------------------------------------------------------
# Unit 15 (fifth VM run) wiring checks
# --------------------------------------------------------------------------


class Unit15SourceTests(unittest.TestCase):
    """README Unit 15 wiring that the pure node tests cannot see."""

    def test_wizard_close_and_setup_mutations_refresh_the_overview(self) -> None:
        # Finding 78: refresh status + backups when Apply/Undo finishes and when
        # the wizard closes, so the Overview is never stale.
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        self.assertIn("function refreshAfterSetup()", panel)
        self.assertIn("onClosed: { root.setupOpen = false; root.refreshAfterSetup() }", panel)
        self.assertIn('tag === "setup-undo" || tag === "setup-apply"', panel)
        self.assertIn('tag === "setup-apply" || tag === "setup-undo"', panel)

    def test_undo_failure_is_rendered_outside_error_text(self) -> None:
        # Finding 80: the undo failure survives a status refresh because it lives
        # in flow.undoError and is rendered by the backups view and the Report.
        flow = (ROOT / "SetupFlow.qml").read_text(encoding="utf-8")
        self.assertIn("property string undoError", flow)
        self.assertIn("flow.undoError = String(payload && payload.error", flow)
        backups = (ROOT / "SetupBackups.qml").read_text(encoding="utf-8")
        self.assertIn("Model.setupUndoSummary(root.undoResult)", backups)
        self.assertIn("root.undoError", backups)
        report = (ROOT / "SetupReport.qml").read_text(encoding="utf-8")
        self.assertIn("root.undoError", report)
        step = (ROOT / "SetupStep.qml").read_text(encoding="utf-8")
        self.assertIn("property string undoError", step)
        self.assertIn("undoError: root.undoError", step)
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        self.assertIn("undoError: flow.undoError", wizard)

    def test_overview_setup_line_has_the_undo_glyph(self) -> None:
        # Finding 83, moved to the Overview by 15d: md-undo with the "Undo setup"
        # label; the header is icons only again.
        line = (ROOT / "SetupLine.qml").read_text(encoding="utf-8")
        self.assertIn('iconText: "\\u{F054C}"', line)
        self.assertIn('text: "Undo setup"', line)
        header = (ROOT / "Header.qml").read_text(encoding="utf-8")
        self.assertNotIn("\\uf0c7", header)
        self.assertNotIn("Undo setup", header)
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        self.assertIn("onUndoSetupRequested: root.undoSetupFromHeader()", panel)

    def test_overview_groups_are_one_accordion(self) -> None:
        # Finding 84: one expanded key for the repo lanes and the group cards.
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn("property string expandedKey", section)
        self.assertIn("Model.accordionKey(", section)
        self.assertNotIn("expandedGroups", section)
        self.assertNotIn("expandedRepos", section)
        flow = (ROOT / "SetupFlow.qml").read_text(encoding="utf-8")
        self.assertIn("Model.setupAccordionToggle(", flow)
        report = (ROOT / "SetupReport.qml").read_text(encoding="utf-8")
        self.assertIn("Model.setupAccordionToggle(", report)

    def test_scroll_area_ends_above_the_footer(self) -> None:
        # Finding 85: the body is anchored to the footer top, not a computed
        # height that could run under the buttons.
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        self.assertIn("anchors.bottom: buttonRow.top", wizard)
        self.assertIn("anchors.bottomMargin: Style.space(12)", wizard)
        self.assertNotIn("inner.height - chrome.height - buttonRow.height", wizard)

    def test_footer_buttons_share_one_height_and_centre(self) -> None:
        # Finding 86: one shared height and one vertical centre for every step.
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        self.assertIn(
            "height: Math.max(undoFooterButton.implicitHeight, backFooterButton.implicitHeight, primaryFooterButton.implicitHeight)",
            wizard,
        )
        self.assertEqual(wizard.count("height: buttonRow.height"), 3)
        self.assertEqual(wizard.count("anchors.verticalCenter: parent.verticalCenter"), 3)


class Unit15bSourceTests(unittest.TestCase):
    """Sixth VM run (findings 87, 88, 85) wiring that QML must keep."""

    def test_overview_undo_uses_the_panel_decision(self) -> None:
        # Finding 87 fixed the wiring; 15d moved the entry point to the Overview.
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        self.assertIn("Model.headerUndo(setupWizard.backups)", panel)
        self.assertNotIn("setupWizard.headerUndo", panel)
        # The handler sets the confirm card state, and the overlay opens on it.
        self.assertIn('root.confirmKind = "setup-undo"', panel)
        self.assertIn('root.overlayMode = "confirm"', panel)
        self.assertIn('opened: root.overlayMode !== ""', panel)
        self.assertIn("onUndoSetupRequested: root.undoSetupFromHeader()", panel)
        line = (ROOT / "SetupLine.qml").read_text(encoding="utf-8")
        self.assertIn("onClicked: root.undoRequested()", line)
        # SetupFlow no longer carries a headerUndo the shell forgot to forward.
        flow = (ROOT / "SetupFlow.qml").read_text(encoding="utf-8")
        self.assertNotIn("function headerUndo()", flow)

    def test_overview_undo_is_a_labelled_button(self) -> None:
        # Finding 88, moved to the Overview setup line by 15d.
        line = (ROOT / "SetupLine.qml").read_text(encoding="utf-8")
        self.assertIn('text: "Undo setup"', line)
        self.assertIn('tooltipText: "Undo setup"', line)
        self.assertIn('iconText: "\\u{F054C}"', line)

    def test_report_scroll_area_shows_a_cue(self) -> None:
        # Finding 85: a bottom fade + chevron when more content is below.
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        self.assertIn("ScrollHint {", wizard)
        self.assertIn("flick: bodyArea", wizard)
        hint = (ROOT / "ScrollHint.qml").read_text(encoding="utf-8")
        self.assertIn("contentHeight > root.flick.height", hint)
        self.assertIn("Gradient {", hint)


class Unit15dSourceTests(unittest.TestCase):
    """Owner decision 2026-10-11: Undo moves from the header to the Overview."""

    def test_header_is_icons_only_again(self) -> None:
        header = (ROOT / "Header.qml").read_text(encoding="utf-8")
        self.assertNotIn("showSetupBackups", header)
        self.assertNotIn("undoSetupClicked", header)
        self.assertNotIn('text: "Undo setup"', header)
        # The Setup entry point and the icon buttons remain.
        self.assertIn('iconText: "\\uf109"', header)

    def test_overview_shows_the_setup_line(self) -> None:
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn("SetupLine {", section)
        self.assertIn("backups: root.setupBackups", section)
        self.assertIn("onUndoRequested: root.undoSetupRequested()", section)
        line = (ROOT / "SetupLine.qml").read_text(encoding="utf-8")
        self.assertIn("Model.setupLine(root.backups", line)
        self.assertIn('text: "Undo setup"', line)
        self.assertIn('iconText: "\\u{F054C}"', line)
        self.assertIn('foreground: (hot || activeFocus) ? Color.urgent', line)
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        self.assertIn("setupBackups: setupWizard.backups", panel)
        self.assertIn("onUndoSetupRequested: root.undoSetupFromHeader()", panel)
        # Panel width unchanged (config-sync parity).
        self.assertIn("Style.space(560)", panel)

    def test_setup_backups_subtitle_is_not_duplicated(self) -> None:
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        # The chrome title still names the view; the duplicate subtitle Text is
        # gone (its old `visible: flow.mode === "backups"` is removed).
        self.assertIn('text: flow.mode === "backups" ? "Setup backups"', wizard)
        self.assertNotIn('visible: flow.mode === "backups"', wizard)


class Unit15eSourceTests(unittest.TestCase):
    """Finding 91: a backup that did nothing is not a setup."""

    def test_backups_list_hides_undo_for_empty_backups(self) -> None:
        backups = (ROOT / "SetupBackups.qml").read_text(encoding="utf-8")
        self.assertIn("modelData.empty", backups)
        self.assertIn('text: "nothing to undo"', backups)
        # Undo is hidden for both undone and empty rows.
        self.assertIn("visible: modelData.undone !== true && modelData.empty !== true", backups)


class Unit15fSourceTests(unittest.TestCase):
    """Findings 92-93: Report scroll cue and the Done button."""

    def test_scroll_hint_chevron_sits_in_the_footer_gap(self) -> None:
        # Finding 92: the chevron must never sit over the sliced last line.
        wizard = (ROOT / "SetupWizard.qml").read_text(encoding="utf-8")
        self.assertIn("anchors.bottom: buttonRow.top; flick: bodyArea", wizard)
        hint = (ROOT / "ScrollHint.qml").read_text(encoding="utf-8")
        # The hint spans the flickable's bottom band plus the 12 px footer gap:
        # the fade covers the content bottom, the chevron lands in the gap.
        self.assertIn("height: Style.space(24) + Style.space(12)", hint)
        self.assertIn("anchors.top: parent.top", hint)
        self.assertIn("Gradient {", hint)
        self.assertIn("anchors.bottom: parent.bottom", hint)

    def test_report_done_is_never_disabled(self) -> None:
        # Finding 93: Done only closes the dialog, so a background refresh must
        # never grey it out.
        flow = (ROOT / "SetupFlow.qml").read_text(encoding="utf-8")
        body = flow[flow.index("function primaryEnabled()") :]
        body = body[: body.index("\n  }", 0)]
        self.assertIn("if (flow.step === 4) return true", body)
        self.assertLess(
            body.index("if (flow.step === 4) return true"),
            body.index("if (flow.running) return false"),
        )


class Unit17aSourceTests(unittest.TestCase):
    """Findings 96-98: Changes tab expansion + gutter, Publish message field."""

    def test_changes_group_expands_without_a_missing_helper(self) -> None:
        # Finding 96: togglePackage still called the removed setKey helper, so
        # the click threw and the Changes group never expanded.
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertNotIn("setKey", section)
        self.assertIn('expanded: root.groupExpanded("repo:" + modelData.key)', section)
        self.assertIn('onToggled: root.toggleGroup("repo:" + modelData.key)', section)

    def test_changes_tab_body_ends_on_the_tab_edge(self) -> None:
        # Findings 97/102: the body ends on the tab bar's right edge (the Unit 17
        # gutter is gone); the scrollbar lives in the panel inset.
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        body = section[section.index("id: changesBody") :][:400]
        self.assertIn("width: root.width", body)
        self.assertNotIn("Style.space(12)", body)

    def test_publish_message_field_is_not_clipped(self) -> None:
        # Finding 98: the card height reserves the content insets and the gap
        # above the buttons, so the message field is never cut off.
        card = (ROOT / "ConfirmCard.qml").read_text(encoding="utf-8")
        self.assertIn("card.contentTopInset + card.contentBottomInset", card)
        self.assertNotIn("buttonRow.implicitHeight + Style.space(28)", card)


class Unit17bSourceTests(unittest.TestCase):
    """Finding 94: credential candidates are never offered for adoption."""

    def test_credential_candidates_hide_adopt(self) -> None:
        row = (ROOT / "CandidateRow.qml").read_text(encoding="utf-8")
        self.assertIn("property bool credential", row)
        self.assertIn("contains credentials", row)
        # The model decides the actions: a credential row is never, so no Adopt.
        self.assertIn("Model.candidateRowActions(root.candidate)", row)
        self.assertIn('readonly property bool adoptVisible: root.actions.adopt !== "none" && !root.credential', row)
        # A suggested (secondary) action is never a row-click target.
        self.assertIn('readonly property bool rowActivates: root.adoptPrimary', row)
        self.assertIn("enabled: root.rowActivates", row)


class CandidateRecommendationUiTests(unittest.TestCase):
    """Round 2/3: every candidate row names its pick and colours that button."""

    def test_row_renders_the_recommendation_above_the_reason(self) -> None:
        row = (ROOT / "CandidateRow.qml").read_text(encoding="utf-8")
        self.assertIn("Model.candidateRowActions(root.candidate)", row)
        # The pick sits above the backend reason, which stays the why line.
        self.assertLess(
            row.index("root.actions.label"),
            row.index("String(root.candidate.reason"),
        )
        self.assertIn('root.actions.tone === "never" ? Color.urgent', row)

    def test_the_picked_button_is_filled_and_the_other_stays_quiet(self) -> None:
        row = (ROOT / "CandidateRow.qml").read_text(encoding="utf-8")
        # Primary: accent fill. Secondary: no fill, a border and muted text.
        self.assertIn("background: root.adoptPrimary ? Color.accent", row)
        self.assertIn("background: root.ignorePrimary ? Color.accent", row)
        self.assertIn("foreground: root.adoptPrimary ? Color.background", row)
        self.assertIn('background: root.adoptPrimary ? Color.accent : "transparent"', row)
        self.assertIn("bordered: !root.adoptPrimary", row)
        self.assertIn("bordered: !root.ignorePrimary", row)

    def test_an_ignored_hidden_row_shows_a_chip_and_a_quiet_way_out(self) -> None:
        row = (ROOT / "CandidateRow.qml").read_text(encoding="utf-8")
        # The check and the word are one unit (round 8): a separate glyph Text
        # next to the chip text, not one string with padded spaces.
        self.assertIn('text: "\\uf00c"', row)
        self.assertIn("text: String(root.actions.chip || \"\")", row)
        self.assertIn('text: root.actions.chip !== "" ? "Adopt anyway" : "Adopt"', row)
        # The Ignore button exists only when the model allows it.
        self.assertIn("visible: root.ignoreVisible", row)
        self.assertIn('readonly property bool ignoreVisible: root.actions.ignore !== "none"', row)

    def test_the_legend_sits_under_the_status_sentence(self) -> None:
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn("Model.recommendationLegend()", section)
        # It is inside the same column as the Bridge sentence, not a tooltip.
        window = section[section.index("id: overviewBody") :]
        self.assertLess(window.index("Bridge {"), window.index("Model.recommendationLegend()"))

    def test_the_legend_is_the_c1_strip_without_an_icon(self) -> None:
        # Round 7: C1 (soft border, accent fill, roomier padding) with the
        # icon removed; the text comes from the model, never re-typed here.
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        start = section.index("// Legend")
        end = section.index("\n      }", start)  # the strip's own closing brace
        block = section[start:end]
        self.assertIn("Util.alpha(Color.accent, 0.08)", block)
        self.assertIn(
            "Border.flat(Util.alpha(Color.accent, 0.35), Style.normalBorderWidth)",
            block,
        )
        self.assertIn("radius: Style.cornerRadius", block)
        self.assertIn("padding: Style.spacing.lg", block)
        self.assertIn("text: Model.recommendationLegend()", block)
        self.assertIn("Style.font.bodySmall", block)
        self.assertIn("Util.alpha(root.foreground, 0.92)", block)
        # No icon at all: no italic "i" circle and no Nerd Font glyph.
        self.assertNotIn("font.italic", block)
        self.assertNotIn('text: "i"', block)
        self.assertNotIn("\\uf05a", block)
        self.assertNotIn("Rectangle", block)
        self.assertEqual(block.count('"The highlighted button'), 0)

    def test_the_group_accept_action_uses_the_same_colour_rule(self) -> None:
        card = (ROOT / "GroupCard.qml").read_text(encoding="utf-8")
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn("property bool actionEmphasis: false", card)
        self.assertIn("background: root.actionEmphasis ? Color.accent", card)
        self.assertIn('actionEmphasis: String(modelData.key) === "newConfigs"', section)
        # The Overview banner carries the second Accept recommendations button.
        banner = section[section.index('text: "Accept recommendations (" + root.recommended + ")"') :][:500]
        self.assertIn("background: Color.accent", banner)
        self.assertIn("foreground: Color.background", banner)

    def test_the_ignored_chip_is_a_neutral_state_indicator(self) -> None:
        # Round 8: the chip is information, not a second recommendation. Muted
        # text, no accent, the panel's button radius, and the check sits next to
        # the word as one unit.
        row = (ROOT / "CandidateRow.qml").read_text(encoding="utf-8")
        start = row.index("// The Ignored chip")
        end = row.index("\n      }", start)  # the chip's own closing brace
        block = row[start:end]
        self.assertIn("radius: Style.cornerRadius", block)
        self.assertNotIn("height / 2", block)
        self.assertNotIn("Color.accent", block)
        self.assertIn("Util.alpha(root.foreground, 0.06)", block)
        self.assertIn('text: "\\uf00c"', block)
        self.assertIn("spacing: Style.spacing.xs", block)
        self.assertIn("Util.alpha(root.foreground, 0.72)", block)
        # Information, not a control: the chip has no hover or press handler.
        self.assertNotIn("MouseArea", block)

    def test_the_help_states_the_one_colour_rule(self) -> None:
        help_text = (ROOT / "HelpOverlay.qml").read_text(encoding="utf-8")
        self.assertIn("Accent marks the recommendation", help_text)
        self.assertIn("grey is state", help_text)
        self.assertIn("red is never", help_text)
        help_text = (ROOT / "HelpOverlay.qml").read_text(encoding="utf-8")
        self.assertIn("Model.recommendationLegend()", help_text)
        self.assertIn("Recommended when the verdict decided", help_text)
        self.assertIn("Suggested when Ignore is the safe choice", help_text)


class PanelScrollTests(unittest.TestCase):
    """Round 6: no visible scrollbar anywhere; wheel, touchpad and keys scroll."""

    def test_no_qml_file_installs_a_scrollbar(self) -> None:
        for path in sorted(ROOT.glob("*.qml")):
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("ScrollBar", source, path.name)

    def test_the_panel_body_still_scrolls_without_the_bar(self) -> None:
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        start = panel.index("id: flick")
        body = panel[start : start + 700]
        self.assertIn("flickableDirection: Flickable.VerticalFlick", body)
        self.assertIn("boundsBehavior: Flickable.StopAtBounds", body)
        self.assertIn("clip: true", body)
        self.assertIn("contentWidth: width", body)
        # The content keeps the panel's own padding; nothing needs to clear a bar.
        self.assertNotIn("ScrollBar", body)


class Unit17ChangesPolishTests(unittest.TestCase):
    """Findings 99-101: Result banner, Publish selected button, untracked card."""

    def test_result_banner_is_a_padded_status_line(self) -> None:
        header = (ROOT / "Header.qml").read_text(encoding="utf-8")
        # Full padding on both sides (was + one side, so it clipped).
        self.assertIn("messageRow.implicitHeight + Style.spacing.lg * 2", header)
        # An icon marks success vs error.
        self.assertIn('text: root.isError ? "\\uf00d" : "\\uf00c"', header)
        # Success uses the neutral foreground tone, not the accent orange.
        self.assertIn("Util.alpha(root.isError ? Color.urgent : Color.foreground, 0.08)", header)

    def test_publish_selected_reads_as_a_button(self) -> None:
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn("Model.anyChecked(root.changeView.rows, root.checkedPaths)", section)
        window = section[section.index('text: "Publish selected"') :][:300]
        self.assertIn("background: Color.accent", window)
        self.assertIn("enabled: root.anySelected", window)

    def test_untracked_card_has_standard_padding(self) -> None:
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn("implicitHeight: toggleRow.implicitHeight + Style.spacing.xxl * 2", section)


class Unit17cSourceTests(unittest.TestCase):
    """Finding 101: BorderSurface.padding does not inset children by itself."""

    def test_toggle_card_positions_its_row_with_the_content_insets(self) -> None:
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        window = section[section.index("implicitHeight: toggleRow.implicitHeight") :][:420]
        self.assertIn("x: parent.contentLeftInset", window)
        self.assertIn("y: parent.contentTopInset", window)
        self.assertIn(
            "width: parent.width - parent.contentLeftInset - parent.contentRightInset",
            window,
        )

    def test_header_banner_positions_its_row_with_the_content_insets(self) -> None:
        header = (ROOT / "Header.qml").read_text(encoding="utf-8")
        window = header[header.index("id: messageRow") :][:320]
        self.assertIn("x: parent.contentLeftInset", window)
        self.assertIn("y: parent.contentTopInset", window)
        self.assertIn(
            "width: parent.width - parent.contentLeftInset - parent.contentRightInset",
            window,
        )

    def test_package_chips_are_a_uniform_grid(self) -> None:
        # Finding 103: equal columns stretched to the width, not a ragged Flow.
        grid = (ROOT / "PackageGrid.qml").read_text(encoding="utf-8")
        self.assertIn("Model.packageGrid(root.packages", grid)
        self.assertIn("width: root.gridLayout.chipWidth", grid)
        chip = (ROOT / "PackageChip.qml").read_text(encoding="utf-8")
        self.assertIn("Layout.fillWidth: true", chip)
        self.assertIn("anchors.right: parent.right", chip)


class HiddenButtonHeightTests(unittest.TestCase):
    """Round 3 / S8: the Hidden button must not outgrow its text-only siblings."""

    def _line_with(self, label: str) -> str:
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        start = section.index('text: "' + label)
        return section[start : section.index("\n", start)]

    def test_hidden_button_icon_cannot_drive_its_height(self) -> None:
        # Button.implicitHeight is driven by its tallest child Text. The icon
        # stays, but at the caption size its line box equals the label's.
        line = self._line_with("Hidden (")
        self.assertIn('iconText: "\\uf070"', line)
        self.assertIn("fontSize: Style.font.caption", line)
        self.assertIn("iconSize: Style.font.caption", line)

    def test_sibling_buttons_keep_their_size(self) -> None:
        for label in ("Select all", "Select repo", "Clear"):
            self.assertIn("fontSize: Style.font.caption", self._line_with(label))


if __name__ == "__main__":
    unittest.main()

class CandidateVerdictSourceTests(unittest.TestCase):
    """Candidate verdicts: the panel shows, hides and accepts from Model.js."""

    def read(self, name: str) -> str:
        return (ROOT / name).read_text(encoding="utf-8")

    def test_candidate_row_shows_the_reason(self) -> None:
        row = self.read("CandidateRow.qml")
        self.assertIn("root.candidate.reason", row)
        # The Adopt/Ignore rule lives in the model now; the row only turns it
        # into visibility. A `never` row offers no Adopt and no Ignore, and an
        # `ignore` row keeps a quiet "Adopt anyway".
        self.assertIn("Model.candidateRowActions(root.candidate)", row)
        self.assertIn(
            'readonly property bool adoptVisible: root.actions.adopt !== "none" && !root.credential',
            row,
        )
        self.assertIn('readonly property bool ignoreVisible: root.actions.ignore !== "none"', row)
        model = self.read("Model.js")
        actions = model[model.index("function candidateRowActions") :]
        actions = actions[: actions.index("\n}\n")]
        self.assertIn('if (r.tone === "never") return actions', actions)
        ignored = actions[actions.index('} else if (verdict === "ignore")') + 1 :]
        ignored = ignored[: ignored.index("}")]
        self.assertIn('actions.chip = "Ignored"', ignored)
        self.assertIn('actions.adopt = "secondary"', ignored)

    def test_repo_section_wires_the_hidden_group_and_the_action(self) -> None:
        section = self.read("RepoSection.qml")
        self.assertIn("Model.newCandidateCount(root.statusData)", section)
        self.assertIn("Model.recommendedCandidates(root.statusData).length", section)
        self.assertIn("hasAction: String(modelData.actionText || \"\") !== \"\"", section)
        self.assertIn("onActionClicked: root.acceptRecommendationsRequested()", section)
        # The row receives the whole candidate and applies the model rule there.
        self.assertIn("row: modelData", section)
        self.assertIn("onAdoptRequested: root.adoptRequested(modelData)", section)
        self.assertIn("onIgnoreRequested: root.ignoreRequested(modelData)", section)
        self.assertIn('text: "Accept recommendations (" + root.recommended + ")"', section)
        # The banner link and the button share the card: the mouse area is
        # declared first so the button still receives its click.
        banner = section[section.index("id: bannerRow") - 900 : section.index("id: bannerRow")]
        self.assertIn("MouseArea", banner)

    def test_accept_recommendations_replays_the_frozen_plan(self) -> None:
        panel = self.read("Panel.qml")
        accept = panel[panel.index("function acceptRecommendations()") :]
        accept = accept[: accept.index("function adoptConfirmed()")]
        self.assertIn("steps: plan.steps", accept)
        self.assertIn('root.confirmKind = "accept-recommendations"', accept)
        confirm = panel[panel.index("function acceptConfirm()") :]
        confirm = confirm[: confirm.index("function startBatch(")]
        self.assertIn('root.confirmKind === "accept-recommendations"', confirm)
        self.assertIn("Model.confirmationSteps(root.confirmPayload)", confirm)
        # The reviewed candidate must never recompute the plan when confirming.
        self.assertNotIn("Model.recommendationPlan", confirm)
        self.assertIn("onAcceptRecommendationsRequested: root.acceptRecommendations()", panel)

    def test_no_reason_claims_more_than_the_scan(self) -> None:
        # Only SECRET_RULES ran, so no reason may claim "no private data".
        source = (SCRIPTS / "stow_sync.py").read_text(encoding="utf-8")
        self.assertNotIn("no private data", source)
        self.assertIn("no secret match", source)

    def test_adopt_batch_reports_its_summary(self) -> None:
        panel = self.read("Panel.qml")
        self.assertIn('root.batchKind === "adopt" ? Model.adoptSummaryText(done, root.batchTotal)', panel)
        self.assertIn('kind === "adopt" ? "Adopting"', panel)


# --------------------------------------------------------------------------
# 0.3.1 S3: per-machine skips (`machines.<host>`)
# --------------------------------------------------------------------------


class MachineOverridesTests(unittest.TestCase):
    """The named validator C7 asks for: shape errors never crash a command."""

    def test_missing_section_and_missing_key_are_todays_behaviour(self) -> None:
        empty = ss._machine_overrides({}, host="pwnsxb")
        self.assertEqual(empty["skip_packages"], [])
        self.assertEqual(empty["skip_paths"], [])
        self.assertEqual(empty["error"], "")
        other = ss._machine_overrides({"machines": {"mac": {"skip_packages": ["mise-mac"]}}}, host="pwnsxb")
        self.assertEqual(other["skip_packages"], [])
        self.assertEqual(other["skip_paths"], [])
        self.assertEqual(other["error"], "")
        partial = ss._machine_overrides({"machines": {"pwnsxb": {}}}, host="pwnsxb")
        self.assertEqual(partial["skip_packages"], [])
        self.assertEqual(partial["error"], "")

    def test_valid_section_is_read_for_this_host_only(self) -> None:
        config = {
            "machines": {
                "pwnsxb": {
                    "skip_packages": ["mise-mac"],
                    "skip_paths": ["~/Pictures/Wallpapers/solarized-osaka-mac"],
                },
                "mac": {"skip_packages": ["omarchy"]},
            }
        }
        result = ss._machine_overrides(config, host="pwnsxb")
        self.assertEqual(result["skip_packages"], ["mise-mac"])
        self.assertEqual(
            result["skip_paths"],
            [os.path.join(os.path.expanduser("~"), "Pictures/Wallpapers/solarized-osaka-mac")],
        )
        self.assertEqual(result["error"], "")
        mac = ss._machine_overrides(config, host="mac")
        self.assertEqual(mac["skip_packages"], ["omarchy"])
        self.assertEqual(mac["skip_paths"], [])

    def test_wrong_types_are_one_error_and_the_section_is_ignored(self) -> None:
        cases = [
            ({"machines": []}, "machines must be an object"),
            ({"machines": {"pwnsxb": "x"}}, "machines.pwnsxb must be an object"),
            ({"machines": {"pwnsxb": {"skip_packages": "mise-mac"}}}, "skip_packages must be a list"),
            ({"machines": {"pwnsxb": {"skip_packages": [1]}}}, "skip_packages must be a list"),
            ({"machines": {"pwnsxb": {"skip_paths": "~/x"}}}, "skip_paths must be a list"),
            ({"machines": {"pwnsxb": {"skip_paths": [None]}}}, "skip_paths must be a list"),
            ({"machines": {"pwnsxb": {"skip_packages": ["../evil"]}}}, "invalid package name"),
        ]
        for config, message in cases:
            result = ss._machine_overrides(config, host="pwnsxb")
            self.assertIn(message, result["error"], config)
            self.assertEqual(result["skip_packages"], [], config)
            self.assertEqual(result["skip_paths"], [], config)

    def test_another_hosts_broken_section_never_affects_this_one(self) -> None:
        config = {"machines": {"mac": {"skip_packages": "nope"}}}
        result = ss._machine_overrides(config, host="pwnsxb")
        self.assertEqual(result["error"], "")
        self.assertEqual(result["skip_packages"], [])


class MachineSkipStatusTests(unittest.TestCase):
    """C6: the skips are applied once, in ``_repo_status``."""

    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.config = self.env.root / "config.json"
        self.state = self.env.root / "state"
        self.host = ss.current_hostname()
        self.repo = self.home / ".dotfiles"
        init_repo(self.repo)
        bare = self.env.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(bare)],
            check=True,
            capture_output=True,
            env=git_test_env(),
        )
        git(self.repo, "remote", "add", "origin", str(bare))

    def status(self, machines=None, extra: str | None = None) -> dict:
        write_config(
            self.config,
            [{"path": str(self.repo), "target": str(self.home), "packages": "auto"}],
            machines=machines,
        )
        return ss.dispatch(["status", *([extra] if extra else [])], str(self.config), str(self.state))

    def _commit(self, files: dict[str, str]) -> None:
        for rel, content in files.items():
            write(self.repo / rel, content)
        commit_all(self.repo, "c1")
        git(self.repo, "push", "-q", "-u", "origin", "main")

    def test_skip_packages_leaves_the_package_out_of_health_and_summary(self) -> None:
        self._commit({"mise-mac/.config/mise/config.toml": "mac\n", "nuncio/.config/nuncio/x": "n\n"})
        plain = self.status()
        self.assertEqual(
            sorted(p["name"] for p in plain["repos"][0]["packages"] if p["health"] != "ok"),
            ["mise-mac", "nuncio"],
        )
        skipped = self.status(machines={self.host: {"skip_packages": ["mise-mac"]}})
        entry = skipped["repos"][0]
        package = next(p for p in entry["packages"] if p["name"] == "mise-mac")
        self.assertEqual(package["skipped"], True)
        self.assertEqual(package["health"], "ok")
        self.assertEqual(package["pending_links"], [])
        self.assertNotIn("skipped", next(p for p in entry["packages"] if p["name"] == "nuncio"))
        # nuncio alone keeps the summary pending, with its single link.
        self.assertEqual(skipped["summary"]["state"], "pending")
        self.assertEqual(skipped["summary"]["count"], 1)
        self.assertEqual(ss.repo_pending(entry), True)
        self.assertEqual(ss.repo_pending_count(entry), 1)
        # A skipped package is not counted as a stowed package on this machine.
        self.assertEqual(entry["stowed_packages"], 0)

    def test_skip_packages_alone_makes_the_repo_clean(self) -> None:
        self._commit({"mise-mac/.config/mise/config.toml": "mac\n"})
        result = self.status(machines={self.host: {"skip_packages": ["mise-mac"]}})
        self.assertEqual(result["summary"], {"state": "clean", "count": 0})
        self.assertFalse(ss.repo_pending(result["repos"][0]))
        self.assertEqual(result["repos"][0]["stowed_packages"], 0)

    def test_skip_paths_drops_a_pending_link_under_the_path(self) -> None:
        self._commit({"omarchy/Pictures/Wallpapers/solarized-osaka-mac": "wall\n"})
        plain = self.status()
        self.assertEqual(plain["repos"][0]["packages"][0]["health"], "pending")
        result = self.status(
            machines={self.host: {"skip_paths": ["~/Pictures/Wallpapers/solarized-osaka-mac"]}}
        )
        package = result["repos"][0]["packages"][0]
        self.assertEqual(package["pending_links"], [])
        self.assertEqual(package["health"], "ok")
        self.assertEqual(result["summary"]["count"], 0)

    def test_skip_paths_matches_a_parent_link_that_folds_the_skipped_path(self) -> None:
        # Stow folds the whole directory into one link when nothing is in the way.
        self._commit(
            {
                "omarchy/Pictures/Wallpapers/solarized-osaka-mac": "wall\n",
                "omarchy/Pictures/Wallpapers/other": "other\n",
            }
        )
        plain = self.status()
        self.assertEqual(
            plain["repos"][0]["packages"][0]["pending_links"],
            [{"target": "~/Pictures", "source": "~/.dotfiles/omarchy/Pictures"}],
        )
        result = self.status(
            machines={self.host: {"skip_paths": ["~/Pictures/Wallpapers/solarized-osaka-mac"]}}
        )
        package = result["repos"][0]["packages"][0]
        self.assertEqual(package["pending_links"], [])
        self.assertEqual(package["health"], "ok")

    def test_skip_paths_keeps_an_unrelated_link_pending(self) -> None:
        self._commit({"nuncio/.config/nuncio/x": "n\n"})
        result = self.status(
            machines={self.host: {"skip_paths": ["~/Pictures/Wallpapers/solarized-osaka-mac"]}}
        )
        package = result["repos"][0]["packages"][0]
        self.assertEqual(package["health"], "pending")
        self.assertEqual([link["target"] for link in package["pending_links"]], ["~/.config"])

    def test_a_section_for_another_host_changes_nothing(self) -> None:
        self._commit({"mise-mac/.config/mise/config.toml": "mac\n"})
        plain = self.status()
        other = self.status(machines={"some-other-host": {"skip_packages": ["mise-mac"]}})
        self.assertEqual(json.dumps(plain, sort_keys=True), json.dumps(other, sort_keys=True))

    def test_a_broken_section_reports_one_error_and_keeps_todays_output(self) -> None:
        self._commit({"mise-mac/.config/mise/config.toml": "mac\n"})
        plain = self.status()
        broken = self.status(machines={self.host: {"skip_packages": "mise-mac"}})
        self.assertIn("skip_packages must be a list", broken["machine_error"])
        self.assertNotIn("machine_error", plain)
        broken.pop("machine_error")
        self.assertEqual(json.dumps(plain, sort_keys=True), json.dumps(broken, sort_keys=True))


class SkipCommandTests(unittest.TestCase):
    """`skip --package|--path`: preview, write, and the symlinked config (C2)."""

    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.host = ss.current_hostname()
        self.config = self.home / ".config" / "stow-sync" / "config.json"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(
            json.dumps(
                {
                    "version": 1,
                    "repos": [{"path": "~/.dotfiles", "target": "~", "packages": "auto"}],
                    "watch": [],
                    "ignore": [],
                    "machines": {"mac": {"skip_packages": ["omarchy"]}},
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def skip(self, *args: str) -> dict:
        return ss.dispatch(["skip", *args], str(self.config))

    def test_dry_run_shows_the_change_and_writes_nothing(self) -> None:
        before = self.config.read_bytes()
        result = self.skip("--package", "mise-mac", "--dry-run")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["dry_run"])
        self.assertTrue(result["changed"])
        self.assertEqual(result["host"], self.host)
        self.assertEqual(result["skip_packages"], ["mise-mac"])
        self.assertEqual(
            result["lines"], ["machines." + self.host + ".skip_packages += mise-mac"]
        )
        self.assertIn("saves your choice", result["message"])
        self.assertEqual(self.config.read_bytes(), before)

    def test_write_adds_the_entry_and_keeps_the_rest_of_the_file(self) -> None:
        result = self.skip("--package", "mise-mac")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["dry_run"])
        data = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(data["machines"]["mac"], {"skip_packages": ["omarchy"]})
        self.assertEqual(data["machines"][self.host]["skip_packages"], ["mise-mac"])
        self.assertEqual(data["repos"][0]["packages"], "auto")
        self.assertEqual(data["version"], 1)
        self.assertEqual(ss._machine_overrides(data, host=self.host)["skip_packages"], ["mise-mac"])
        # Running it twice reports the entry is already there and changes nothing.
        again = self.skip("--package", "mise-mac")
        self.assertFalse(again["changed"])
        self.assertEqual(again["skip_packages"], ["mise-mac"])

    def test_several_paths_are_previewed_and_written_together(self) -> None:
        first = str(self.home / "Pictures" / "Wallpapers" / "a")
        second = str(self.home / "Pictures" / "Wallpapers" / "b")
        before = self.config.read_bytes()
        preview = self.skip("--path", first, "--path", second, "--dry-run")
        self.assertTrue(preview["ok"], preview)
        self.assertEqual(preview["scope"], "paths")
        self.assertEqual(preview["paths"], ["~/Pictures/Wallpapers/a", "~/Pictures/Wallpapers/b"])
        self.assertEqual(
            preview["lines"],
            [
                "machines." + self.host + ".skip_paths += ~/Pictures/Wallpapers/a",
                "machines." + self.host + ".skip_paths += ~/Pictures/Wallpapers/b",
            ],
        )
        self.assertEqual(self.config.read_bytes(), before)
        result = self.skip("--path", first, "--path", second)
        self.assertTrue(result["ok"], result)
        data = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(
            data["machines"][self.host]["skip_paths"],
            ["~/Pictures/Wallpapers/a", "~/Pictures/Wallpapers/b"],
        )
        # A repeated path is listed once and changes nothing the second time.
        again = self.skip("--path", first, "--dry-run")
        self.assertFalse(again["changed"])
        self.assertEqual(
            again["lines"],
            ["machines." + self.host + ".skip_paths already lists ~/Pictures/Wallpapers/a"],
        )

    def test_a_package_and_a_path_cannot_be_mixed(self) -> None:
        self.assertFalse(self.skip("--package", "mise-mac", "--path", "~/x")["ok"])

    def test_skip_path_is_stored_in_tilde_form(self) -> None:
        path = str(self.home / "Pictures" / "Wallpapers" / "solarized-osaka-mac")
        result = self.skip("--path", path)
        self.assertTrue(result["ok"], result)
        # The single-path response keeps the 0.3.1 `path` key (0.3.1b adds `paths`).
        self.assertEqual(result["path"], "~/Pictures/Wallpapers/solarized-osaka-mac")
        data = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(
            data["machines"][self.host]["skip_paths"],
            ["~/Pictures/Wallpapers/solarized-osaka-mac"],
        )

    def test_one_of_package_or_path_is_required(self) -> None:
        self.assertFalse(self.skip()["ok"])
        self.assertFalse(self.skip("--package", "a", "--path", "~/b")["ok"])
        self.assertFalse(self.skip("--package", "../evil")["ok"])

    def test_a_symlinked_config_is_written_through_never_replaced(self) -> None:
        real = self.home / ".dotfiles" / "stow-sync" / "config.json"
        real.parent.mkdir(parents=True)
        os.replace(self.config, real)
        os.symlink(real, self.config)
        result = self.skip("--package", "mise-mac")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["config_is_link"])
        self.assertTrue(os.path.islink(self.config))
        self.assertEqual(os.path.realpath(self.config), str(real))
        data = json.loads(real.read_text(encoding="utf-8"))
        self.assertEqual(data["machines"][self.host]["skip_packages"], ["mise-mac"])
        self.assertIn("dotfiles will show 1 change to publish", result["message"])

    def test_a_symlinked_config_directory_still_writes_the_real_file(self) -> None:
        # The owner's layout: ~/.config/stow-sync is the Stow link and
        # config.json inside it is a regular file.
        real_dir = self.home / ".dotfiles" / "stow-sync"
        real_dir.mkdir(parents=True)
        os.replace(self.config, real_dir / "config.json")
        os.rmdir(self.config.parent)
        os.symlink(real_dir, self.config.parent)
        result = self.skip("--package", "mise-mac")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["config_is_link"])
        self.assertTrue(os.path.islink(self.config.parent))
        self.assertFalse(os.path.islink(self.config))
        data = json.loads((real_dir / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(data["machines"][self.host]["skip_packages"], ["mise-mac"])
        self.assertIn("dotfiles will show 1 change to publish", result["message"])

    def test_a_symlink_outside_home_is_refused_without_writing(self) -> None:
        outside = self.env.root / "elsewhere.json"
        outside.write_text('{"version": 1}\n', encoding="utf-8")
        os.unlink(self.config)
        os.symlink(outside, self.config)
        result = self.skip("--package", "mise-mac")
        self.assertFalse(result["ok"])
        # Reading already refuses a link that leaves $HOME; the write path has
        # the same rule and is exercised directly below.
        self.assertIn("not a user-owned regular file", result["error"])
        self.assertEqual(outside.read_text(encoding="utf-8"), '{"version": 1}\n')
        self.assertTrue(os.path.islink(self.config))

    def test_write_config_atomic_refuses_a_link_outside_home(self) -> None:
        outside = self.env.root / "elsewhere.json"
        outside.write_text('{"version": 1}\n', encoding="utf-8")
        os.unlink(self.config)
        os.symlink(outside, self.config)
        with self.assertRaises(ss.CommandError) as ctx:
            ss._write_config_atomic(str(self.config), {"version": 2})
        self.assertIn("outside your home folder", str(ctx.exception))
        self.assertEqual(outside.read_text(encoding="utf-8"), '{"version": 1}\n')
        self.assertTrue(os.path.islink(self.config))

    def test_a_broken_machines_section_is_refused_instead_of_overwritten(self) -> None:
        self.config.write_text('{"version": 1, "machines": []}\n', encoding="utf-8")
        result = self.skip("--package", "mise-mac")
        self.assertFalse(result["ok"])
        self.assertIn("machines must be an object", result["error"])
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["machines"], [])


class RestowSkipRefusalTests(unittest.TestCase):
    """C6: Link this refuses a skipped package or a skipped path."""

    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.host = ss.current_hostname()
        self.repo = self.home / ".dotfiles"
        self.config = self.env.root / "config.json"
        write(self.repo / "mypkg" / ".config" / "app" / "conf", "hello\n")
        write(self.repo / "omarchy" / "Pictures" / "Wallpapers" / "solarized-osaka-mac", "wall\n")
        init_repo(self.repo)
        commit_all(self.repo, "c1")

    def restow(self, package: str, *extra: str, machines=None) -> dict:
        write_config(
            self.config,
            [{"path": str(self.repo), "target": str(self.home), "packages": "auto"}],
            machines=machines,
        )
        return ss.dispatch(
            ["restow", "--repo", str(self.repo), "--package", package, *extra], str(self.config)
        )

    def test_a_skipped_package_is_refused_before_the_dry_run(self) -> None:
        result = self.restow("mypkg", machines={self.host: {"skip_packages": ["mypkg"]}})
        self.assertFalse(result["ok"])
        self.assertIn("skipped on this machine", result["error"])
        self.assertFalse(os.path.islink(self.home / ".config" / "app" / "conf"))

    def test_a_plan_that_touches_a_skipped_path_is_refused(self) -> None:
        machines = {self.host: {"skip_paths": ["~/Pictures/Wallpapers/solarized-osaka-mac"]}}
        preview = self.restow("omarchy", "--dry-run", machines=machines)
        self.assertTrue(preview["ok"], preview)
        self.assertIn("skipped on this machine", preview["refused"])
        result = self.restow("omarchy", machines=machines)
        self.assertFalse(result["ok"])
        self.assertIn("skipped on this machine", result["error"])
        self.assertFalse(os.path.lexists(self.home / "Pictures"))

    def test_without_a_machines_section_the_restow_is_unchanged(self) -> None:
        preview = self.restow("mypkg", "--dry-run")
        self.assertEqual(preview["refused"], "")
        self.assertEqual(len(preview["actions"]), 1)
        result = self.restow("mypkg")
        self.assertTrue(result["ok"], result)
        # One file under a fresh HOME lets stow fold the tree into one link.
        self.assertTrue(os.path.islink(self.home / ".config"))
        self.assertEqual(
            os.path.realpath(self.home / ".config" / "app" / "conf"),
            str(self.repo / "mypkg" / ".config" / "app" / "conf"),
        )

    def test_dry_run_lists_conflicts_instead_of_failing(self) -> None:
        write(self.home / ".config" / "app" / "conf", "real\n")
        preview = self.restow("mypkg", "--dry-run")
        self.assertTrue(preview["ok"], preview)
        self.assertEqual(len(preview["conflicts"]), 1)
        self.assertEqual(preview["conflicts"][0]["target"], "~/.config/app/conf")
        real = self.restow("mypkg")
        self.assertFalse(real["ok"])
        self.assertEqual((self.home / ".config" / "app" / "conf").read_text(encoding="utf-8"), "real\n")


class SetupPlanMachineSkipTests(SetupTestBase):
    """C7: the setup plan honours `machines.<host>.skip_packages`."""

    def setUp(self) -> None:
        super().setUp()
        self.connect()

    def test_a_package_skipped_on_this_host_is_not_in_the_plan(self) -> None:
        host = ss.current_hostname()
        config = self.home / ".config" / "stow-sync" / "config.json"
        write(config, json.dumps({"version": 1, "machines": {host: {"skip_packages": ["app"]}}}))
        plan = self.plan()
        self.assertTrue(plan["ok"], plan)
        packages = [entry["package"] for entry in plan["plan"]["link"]]
        self.assertNotIn("app", packages)
        self.assertIn("fish", packages)
        self.assertNotIn("odd", packages)  # the recipe's own skip still applies

    def test_no_machines_section_keeps_the_recipe_plan(self) -> None:
        plan = self.plan()
        packages = [entry["package"] for entry in plan["plan"]["link"]]
        self.assertIn("app", packages)
        self.assertNotIn("machine_error", plan)

    def test_apply_revalidates_with_the_same_machine_skips(self) -> None:
        """B2: the plan Apply revalidates is built with this machine's skips."""
        host = ss.current_hostname()
        config = self.home / ".config" / "stow-sync" / "config.json"
        write(config, json.dumps({"version": 1, "machines": {host: {"skip_packages": ["app"]}}}))
        plan = self.plan()
        self.assertTrue(plan["ok"], plan)
        self.assertNotIn("app", [entry["package"] for entry in plan["plan"]["link"]])
        applied = self.apply(plan["token"])
        self.assertTrue(applied["ok"], applied)
        # The skipped package is not linked and its target is left untouched.
        self.assertNotIn("app", [entry["package"] for entry in applied["packages"]])
        self.assertFalse((self.home / ".config" / "app" / "conf").is_symlink())
        self.assertFalse((self.home / ".config" / "app" / "conf").exists())
        self.assertTrue((self.home / ".config" / "fish" / "config.fish").is_symlink())

    def test_a_changed_machine_skip_still_invalidates_the_stored_plan(self) -> None:
        host = ss.current_hostname()
        config = self.home / ".config" / "stow-sync" / "config.json"
        write(config, json.dumps({"version": 1, "machines": {host: {"skip_packages": ["app"]}}}))
        plan = self.plan()
        self.assertTrue(plan["ok"], plan)
        # The effective selection changes: app is linked again and fish is skipped.
        write(config, json.dumps({"version": 1, "machines": {host: {"skip_packages": ["fish"]}}}))
        stale = self.apply(plan["token"])
        self.assertFalse(stale["ok"], stale)
        self.assertEqual(stale["error"], "The setup plan changed. Review it again.")
        self.assertFalse((self.home / ".config" / "app" / "conf").exists())


# --------------------------------------------------------------------------
# 0.3.1 S1/S2/C1/C3/C5: the panel surfaces (QML source regressions)
# --------------------------------------------------------------------------


class UploadControlSourceTests(unittest.TestCase):
    """S1/C1: Upload is reachable whenever commits are ahead."""

    def _row(self) -> str:
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        start = section.index("visible: root.overview.showManagement && (root.changes > 0")
        return section[start : section.index("Repeater {", start)]

    def test_the_button_row_stays_visible_and_carries_upload(self) -> None:
        row = self._row()
        self.assertIn("root.ahead > 0", row)
        self.assertIn('text: "Upload"', row)
        self.assertIn("onClicked: root.uploadRequested()", row)
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn(
            'readonly property int ahead: Model.flowTotals(root.statusData, "ahead").count', section
        )

    def test_the_changes_tab_offers_the_same_control(self) -> None:
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn('text: "Upload " + Model.pluralCount(root.ahead, "commit")', section)
        self.assertIn("onClicked: root.uploadRequested()", section)

    def test_panel_uploads_through_one_function(self) -> None:
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        upload = panel[panel.index("function requestUpload()") :]
        upload = upload[: upload.index("function requestPackagePlan(")]
        self.assertIn('root.confirmKind = "upload"', upload)
        self.assertIn('root.confirmPayload = { repos: Model.repoNames(root.statusData, "ahead") }', upload)
        self.assertIn('root.overlayMode = "confirm"', upload)
        confirm = panel[panel.index("function acceptConfirm()") :]
        confirm = confirm[: confirm.index("function startBatch(")]
        self.assertIn('root.startBatch("push", Model.uploadPlan(root.statusData))', confirm)
        self.assertIn('else if (kind === "upload") root.requestUpload()', panel)
        self.assertIn("onUploadRequested: root.requestUpload()", panel)

    def test_the_multi_package_fix_walk_is_gone(self) -> None:
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertNotIn("Fix packages", section)
        self.assertNotIn("root.firstUnhealthy", section)
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        self.assertNotIn('root.openConfirm("restow"', panel)


class PackageGuidanceSourceTests(unittest.TestCase):
    """S2/C3/C5: the per-package row, the plan card and the skip card."""

    def test_needs_fixing_rows_use_the_package_row(self) -> None:
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn("PackageFixRow {", section)
        self.assertIn("onPlanRequested: root.packagePlanRequested(", section)
        self.assertIn("onSkipPackageRequested: root.skipPackageRequested(", section)
        row = (ROOT / "PackageFixRow.qml").read_text(encoding="utf-8")
        self.assertIn('"Skip on this machine"', row)
        self.assertIn("String(root.fix.pathsText || \"\")", row)

    def test_panel_shows_the_dry_run_plan_before_a_restow(self) -> None:
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        plan = panel[panel.index("function requestPackagePlan(repo, packageName)") :]
        plan = plan[: plan.index("function requestSkipPackage(")]
        self.assertIn('"--dry-run"', plan)
        self.assertIn('"restow"', plan)
        self.assertIn('if (tag === "restow-plan")', panel)
        self.assertIn("Model.packagePlanCard(", panel)
        self.assertIn("Model.packageByName(", panel)
        confirm = panel[panel.index("function acceptConfirm()") :]
        confirm = confirm[: confirm.index("function startBatch(")]
        self.assertIn('root.confirmKind === "package-plan"', confirm)
        self.assertIn("root.confirmPayload.canLink !== true", confirm)
        self.assertNotIn('root.confirmKind === "restow"', confirm)

    def test_panel_shows_the_skip_change_before_saving(self) -> None:
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        skip = panel[panel.index("function requestSkipPackage(repo, packageName)") :]
        skip = skip[: skip.index("function requestSkipPaths(")]
        self.assertIn('"skip-preview"', skip)
        self.assertIn('"--dry-run"', skip)
        self.assertIn('if (tag === "skip-preview")', panel)
        self.assertIn('root.confirmKind = scope === "paths" ? "skip-paths" : "skip-package"', panel)

    def test_panel_surfaces_a_broken_machines_section(self) -> None:
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        self.assertIn('String((payload && payload.machine_error) || "")', panel)

    def test_packages_tab_shows_a_skip_and_a_failed_check(self) -> None:
        grid = (ROOT / "PackageGrid.qml").read_text(encoding="utf-8")
        self.assertIn("text: root.detailText()", grid)
        self.assertIn('"Skipped on this machine: left out of health and Fix here."', grid)
        self.assertIn('"Check failed: " + String(card.error)', grid)
        self.assertIn('"Needs fixing: " + state', grid)


# --------------------------------------------------------------------------
# 0.3.1b: a row knows what a package already has linked
# --------------------------------------------------------------------------


class PackageLinkedFilesTests(unittest.TestCase):
    """The panel needs to tell "nothing linked" from "only some paths pending"."""

    def setUp(self) -> None:
        self.env = TempHome()
        self.addCleanup(self.env.close)
        self._patch = patch.dict(os.environ, {"HOME": str(self.env.home)})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.home = self.env.home
        self.config = self.env.root / "config.json"
        self.state = self.env.root / "state"
        self.repo = self.home / ".dotfiles"
        write(self.repo / "app" / ".config" / "app" / "conf", "hello\n")
        write(self.repo / "app" / ".config" / "app" / "keep", "keep\n")
        # A real sibling in the target folder forces per-file links.
        write(self.home / ".config" / "app" / "sibling", "s\n")
        init_repo(self.repo)
        commit_all(self.repo, "c1")
        write_config(self.config, [{"path": str(self.repo), "target": str(self.home), "packages": "auto"}])

    def status(self, machines=None) -> dict:
        write_config(
            self.config,
            [{"path": str(self.repo), "target": str(self.home), "packages": "auto"}],
            machines=machines,
        )
        return ss.dispatch(["status"], str(self.config), str(self.state))

    def test_nothing_linked_is_zero(self) -> None:
        package = self.status()["repos"][0]["packages"][0]
        self.assertEqual(package["linked_files"], 0)
        self.assertEqual(package["health"], "pending")

    def test_a_partly_linked_package_counts_only_its_own_links(self) -> None:
        stow_apply(self.repo, self.home, "app")
        write(self.repo / "app" / ".config" / "app" / "new", "new\n")
        commit_all(self.repo, "c2")
        package = self.status()["repos"][0]["packages"][0]
        self.assertEqual(package["linked_files"], 2)
        self.assertEqual(package["health"], "pending")
        self.assertEqual([link["target"] for link in package["pending_links"]], ["~/.config/app/new"])

    def test_a_folded_directory_link_counts_as_linked(self) -> None:
        # With no real sibling in the way, stow folds the whole tree into one
        # directory link; the files under it are linked even though no file
        # path is a symlink of its own.
        write(self.repo / "solo" / ".config" / "solo" / "x", "x\n")
        commit_all(self.repo, "c2")
        stow_apply(self.repo, self.home, "solo")
        self.assertTrue(os.path.islink(self.home / ".config" / "solo"))
        package = next(
            p for p in self.status()["repos"][0]["packages"] if p["name"] == "solo"
        )
        self.assertEqual(package["linked_files"], 1)
        self.assertEqual(package["health"], "ok")

    def test_a_skipped_package_reports_no_links(self) -> None:
        stow_apply(self.repo, self.home, "app")
        package = self.status(machines={ss.current_hostname(): {"skip_packages": ["app"]}})[
            "repos"
        ][0]["packages"][0]
        self.assertTrue(package["skipped"])
        self.assertEqual(package["linked_files"], 0)


class FixRowStyleTests(unittest.TestCase):
    """Owner live check: no button in a Needs fixing row is the recommended one.

    A Mac-only package must not look like the plugin recommends linking it, so
    every row button shares the neutral outline style.
    """

    def test_no_row_button_is_filled_with_the_accent(self) -> None:
        row = (ROOT / "PackageFixRow.qml").read_text(encoding="utf-8")
        self.assertNotIn("background: Color.accent", row)
        self.assertNotIn("foreground: Color.background", row)

    def test_every_row_button_is_a_quiet_outline(self) -> None:
        row = (ROOT / "PackageFixRow.qml").read_text(encoding="utf-8")
        segments = row.split("Button {")[1:]
        self.assertGreaterEqual(len(segments), 2)
        for segment in segments:
            block = segment[: segment.index("}\n")]
            self.assertIn("bordered: true", block, block)


class PathSkipSourceTests(unittest.TestCase):
    """0.3.1b: a partly linked package offers the path-level skip."""

    def test_the_row_offers_the_path_skip_and_the_package_skip(self) -> None:
        row = (ROOT / "PackageFixRow.qml").read_text(encoding="utf-8")
        self.assertIn("String(root.fix.skipPathsLabel || \"\")", row)
        self.assertIn("root.fix.skipLabel", row)
        self.assertIn("signal skipPathsRequested()", row)
        self.assertIn("signal skipPackageRequested()", row)
        section = (ROOT / "RepoSection.qml").read_text(encoding="utf-8")
        self.assertIn("onSkipPathsRequested: root.skipPathsRequested(", section)
        self.assertIn("signal skipPathsRequested(string repo, string packageName)", section)

    def test_panel_previews_the_path_skip_through_skip_path(self) -> None:
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        paths = panel[panel.index("function requestSkipPaths(") :]
        paths = paths[: paths.index("function acceptConfirm(")]
        self.assertIn('"--path"', paths)
        self.assertIn("Model.packagePendingPaths(", paths)
        self.assertIn('"skip-preview"', paths)
        self.assertIn("Model.packageSkipWarning(", panel)
        self.assertIn('"skip-paths"', panel)
        self.assertIn("onSkipPathsRequested: function(repo, packageName) { root.requestSkipPaths(repo, packageName) }", panel)

    def test_the_package_skip_preview_carries_the_warning(self) -> None:
        panel = (ROOT / "Panel.qml").read_text(encoding="utf-8")
        preview = panel[panel.index('if (tag === "skip-preview")') :]
        preview = preview[: preview.index("if (root.batchKind === \"publish\")")]
        self.assertIn("Model.packageSkipWarning(", preview)
        self.assertIn("scope === \"package\"", preview)
