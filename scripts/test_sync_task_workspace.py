from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import sync_task_workspace as sync_script


class SyncWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.repo = self.root / "task"
        self.seed.mkdir()
        self.git(self.remote.parent, "init", "--bare", "-b", "master", str(self.remote))
        self.git(self.seed, "init", "-b", "master")
        self.configure(self.seed)
        (self.seed / "data.txt").write_text("base\n")
        self.git(self.seed, "add", "data.txt")
        self.git(self.seed, "commit", "-m", "baseline")
        self.git(self.seed, "remote", "add", "origin", str(self.remote))
        self.git(self.seed, "push", "-u", "origin", "master")
        self.git(self.root, "clone", str(self.remote), str(self.repo))
        self.configure(self.repo)
        self.git(self.repo, "checkout", "-b", "task")
        (self.repo / "task.txt").write_text("task work\n")
        self.git(self.repo, "add", "task.txt")
        self.git(self.repo, "commit", "-m", "task work")
        self.git(self.repo, "push", "-u", "origin", "task")
        self.initial_head = self.git(self.repo, "rev-parse", "HEAD")
        self.advance_master("upstream\n")

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], check=True, text=True, capture_output=True
        ).stdout.strip()

    def configure(self, repo: Path) -> None:
        self.git(repo, "config", "user.name", "Sync Test")
        self.git(repo, "config", "user.email", "sync@example.invalid")
        self.git(repo, "config", "commit.gpgsign", "false")

    def advance_master(self, content: str) -> str:
        (self.seed / "data.txt").write_text(content)
        self.git(self.seed, "add", "data.txt")
        self.git(self.seed, "commit", "-m", "upstream work")
        self.git(self.seed, "push", "origin", "master")
        return self.git(self.seed, "rev-parse", "HEAD")

    def job(self, **extra: object) -> dict[str, object]:
        return {
            "repo_key": "demo",
            "repo_path": self.repo,
            "expected_branch": "task",
            **extra,
        }

    def finish(self) -> dict[str, object]:
        return sync_script.run_sync_job(self.job(
            finish=True,
            expected_head=self.git(self.repo, "rev-parse", "HEAD"),
            expected_tree=self.git(self.repo, "write-tree"),
        ))

    def remote_task(self) -> str:
        return self.git(self.remote, "rev-parse", "refs/heads/task")

    def make_conflict(self) -> None:
        (self.repo / "data.txt").write_text("local task version\n")
        self.git(self.repo, "add", "data.txt")
        self.git(self.repo, "commit", "-m", "local task change")

    def test_prepare_merge_waits_for_validation_without_commit_or_push(self) -> None:
        result = sync_script.run_sync_job(self.job())
        self.assertEqual(result["status"], "merge_pending")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.initial_head)
        self.assertEqual(self.remote_task(), self.initial_head)
        self.assertEqual(result["merge_head"], self.git(self.repo, "rev-parse", "MERGE_HEAD"))

    def test_conflict_is_actionable_and_resume_keeps_original_merge_target(self) -> None:
        self.make_conflict()
        result = sync_script.run_sync_job(self.job())
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["unmerged_files"], ["data.txt"])
        original_target = result["merge_head"]
        self.advance_master("later upstream\n")
        resumed = sync_script.run_sync_job(self.job())
        self.assertEqual(resumed["status"], "conflict")
        self.assertEqual(resumed["merge_head"], original_target)
        (self.repo / "data.txt").write_text("combined task and upstream version\n")
        self.git(self.repo, "add", "data.txt")
        resumed = sync_script.run_sync_job(self.job())
        self.assertEqual(resumed["status"], "merge_pending")
        self.assertEqual(resumed["merge_head"], original_target)
        self.assertEqual(self.finish()["status"], "pushed")
        self.assertEqual(self.remote_task(), self.git(self.repo, "rev-parse", "HEAD"))

    def test_finish_commits_merge_and_verifies_remote(self) -> None:
        sync_script.run_sync_job(self.job())
        result = self.finish()
        self.assertEqual(result["status"], "pushed")
        self.assertEqual(self.remote_task(), self.git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(len(self.git(self.repo, "show", "-s", "--format=%P").split()), 2)
        self.assertIn("同步", self.git(self.repo, "show", "-s", "--format=%s"))
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(self.git(self.repo, "rev-list", "--left-right", "--count", "HEAD...@{upstream}"), "0\t0")

    def test_already_synced_does_not_create_an_empty_commit(self) -> None:
        sync_script.run_sync_job(self.job())
        self.finish()
        head = self.git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(sync_script.run_sync_job(self.job())["status"], "ready")
        self.assertEqual(self.finish()["status"], "pushed")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), head)

    def test_fast_forward_is_reported_without_an_extra_merge_commit(self) -> None:
        self.git(self.repo, "checkout", "-b", "fast", "origin/master")
        result = sync_script.run_sync_job(self.job(expected_branch="fast"))
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.git(self.seed, "rev-parse", "HEAD"))
        self.assertEqual(self.remote_task(), self.initial_head)

    def test_finish_rejects_unresolved_conflict(self) -> None:
        self.make_conflict()
        sync_script.run_sync_job(self.job())
        result = sync_script.run_sync_job(self.job(
            finish=True,
            expected_head=self.git(self.repo, "rev-parse", "HEAD"),
            expected_tree=self.git(self.repo, "rev-parse", "HEAD^{tree}"),
        ))
        self.assertEqual(result["status"], "failed")
        self.assertIn("unmerged", str(result["reason"]))
        self.assertEqual(self.remote_task(), self.initial_head)

    def test_finish_rejects_changed_verified_tree(self) -> None:
        sync_script.run_sync_job(self.job())
        tree = self.git(self.repo, "write-tree")
        (self.repo / "data.txt").write_text("changed after validation\n")
        self.git(self.repo, "add", "data.txt")
        result = sync_script.run_sync_job(self.job(
            finish=True, expected_head=self.initial_head, expected_tree=tree,
        ))
        self.assertEqual(result["status"], "failed")
        self.assertIn("tree", str(result["reason"]))
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.initial_head)

    def test_commit_hook_failure_keeps_merge_and_does_not_push(self) -> None:
        sync_script.run_sync_job(self.job())
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        result = self.finish()
        self.assertEqual(result["status"], "failed")
        self.assertIn("commit", str(result["reason"]))
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.initial_head)
        self.assertEqual(self.remote_task(), self.initial_head)
        self.git(self.repo, "rev-parse", "MERGE_HEAD")

    def test_hook_tree_change_prevents_push(self) -> None:
        sync_script.run_sync_job(self.job())
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nprintf 'hook change\\n' > data.txt\ngit add data.txt\n")
        hook.chmod(0o755)
        result = self.finish()
        self.assertEqual(result["status"], "failed")
        self.assertIn("tree", str(result["reason"]))
        self.assertEqual(self.remote_task(), self.initial_head)

    def test_pre_push_hook_head_change_is_reported_as_uncertain(self) -> None:
        sync_script.run_sync_job(self.job())
        hook = self.repo / ".git" / "hooks" / "pre-push"
        hook.write_text("#!/bin/sh\ngit commit --allow-empty -m 'concurrent local commit'\n")
        hook.chmod(0o755)
        result = self.finish()
        self.assertEqual(result["status"], "uncertain")
        self.assertNotEqual(self.git(self.repo, "rev-parse", "HEAD"), self.remote_task())
        self.assertEqual(result["remote_head"], self.remote_task())

    def test_concurrent_commit_before_push_is_not_published(self) -> None:
        sync_script.run_sync_job(self.job())
        run_command = sync_script._run_git_command

        def add_concurrent_commit(repo_path: Path, *args: str):
            if args[0] == "push":
                (self.repo / "unverified.txt").write_text("new work after validation\n")
                self.git(self.repo, "add", "unverified.txt")
                self.git(self.repo, "commit", "-m", "concurrent work")
            return run_command(repo_path, *args)

        with mock.patch.object(sync_script, "_run_git_command", side_effect=add_concurrent_commit):
            result = self.finish()
        self.assertEqual(result["status"], "uncertain")
        self.assertNotEqual(self.remote_task(), self.git(self.repo, "rev-parse", "HEAD"))
        self.assertNotIn("unverified.txt", self.git(self.remote, "ls-tree", "--name-only", "task"))

    def test_finish_establishes_upstream_for_a_new_remote_task_branch(self) -> None:
        sync_script.run_sync_job(self.job())
        self.git(self.repo, "push", "origin", "--delete", "task")
        self.git(self.repo, "branch", "--unset-upstream")
        self.assertEqual(self.finish()["status"], "pushed")
        self.assertEqual(self.git(self.repo, "rev-parse", "--abbrev-ref", "@{upstream}"), "origin/task")

    def test_hook_cannot_drop_the_upstream_parent_while_preserving_tree(self) -> None:
        sync_script.run_sync_job(self.job())
        hook = self.repo / ".git" / "hooks" / "post-commit"
        hook.write_text(
            "#!/bin/sh\n"
            "tree=$(git rev-parse 'HEAD^{tree}')\n"
            "parent=$(git rev-parse 'HEAD^1')\n"
            "replacement=$(printf 'rewritten history\\n' | git commit-tree \"$tree\" -p \"$parent\")\n"
            "git update-ref HEAD \"$replacement\"\n"
        )
        hook.chmod(0o755)
        result = self.finish()
        self.assertEqual(result["status"], "failed")
        self.assertIn("ancestor", str(result["reason"]))
        self.assertEqual(self.remote_task(), self.initial_head)

    def test_push_failure_is_retryable_without_another_merge_commit(self) -> None:
        sync_script.run_sync_job(self.job())
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        result = self.finish()
        self.assertEqual(result["status"], "failed")
        self.assertIn("push", str(result["reason"]))
        merged_head = self.git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.remote_task(), self.initial_head)
        hook.unlink()
        self.assertEqual(self.finish()["status"], "pushed")
        self.assertEqual(self.remote_task(), merged_head)
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), merged_head)

    def test_foreign_merge_is_not_claimed_as_sync(self) -> None:
        self.git(self.repo, "checkout", "-b", "other")
        (self.repo / "other.txt").write_text("unrelated work\n")
        self.git(self.repo, "add", "other.txt")
        self.git(self.repo, "commit", "-m", "other work")
        self.git(self.repo, "checkout", "task")
        self.git(self.repo, "commit", "--allow-empty", "-m", "task continuation")
        self.git(self.repo, "merge", "--no-commit", "other")
        before = self.git(self.repo, "rev-parse", "MERGE_HEAD")
        result = sync_script.run_sync_job(self.job())
        self.assertEqual(result["status"], "failed")
        self.assertIn("merge source", str(result["reason"]))
        self.assertEqual(self.git(self.repo, "rev-parse", "MERGE_HEAD"), before)

    def test_multi_source_merge_is_not_claimed_as_sync(self) -> None:
        self.git(self.repo, "fetch", "origin")
        self.git(self.repo, "checkout", "-b", "other", "origin/task")
        (self.repo / "other.txt").write_text("other branch work\n")
        self.git(self.repo, "add", "other.txt")
        self.git(self.repo, "commit", "-m", "other work")
        self.git(self.repo, "checkout", "task")
        self.git(self.repo, "commit", "--allow-empty", "-m", "task continuation")
        self.git(self.repo, "merge", "--no-commit", "origin/master", "other")
        merge_file = self.repo / ".git" / "MERGE_HEAD"
        before = merge_file.read_text()
        self.assertEqual(len(before.splitlines()), 2)
        result = sync_script.run_sync_job(self.job())
        self.assertEqual(result["status"], "failed")
        self.assertIn("merge source", str(result["reason"]))
        self.assertEqual(merge_file.read_text(), before)
        self.assertEqual(self.remote_task(), self.initial_head)

    def test_one_repository_failure_does_not_hide_another_ready_repository(self) -> None:
        config = self.root / "config"
        docs = self.root / "docs" / "demo-task"
        config.mkdir()
        docs.mkdir(parents=True)
        (config / "workspace.yaml").write_text(json.dumps({
            "docs_root": str(docs.parent), "tasks_root": str(self.root / "tasks"),
        }))
        (config / "repositories.yaml").write_text(json.dumps({"repositories": []}))
        (docs / "meta.yaml").write_text(json.dumps({"repos": [
            {"key": "good", "path": str(self.repo), "branch": "task"},
            {"key": "missing", "path": str(self.root / "missing"), "branch": "task"},
        ]}))
        output = io.StringIO()
        with mock.patch.object(sys, "argv", ["sync_task_workspace.py", "demo-task", "--config-root", str(config)]), contextlib.redirect_stdout(output):
            exit_code = sync_script.main()
        self.assertEqual(exit_code, 1)
        self.assertIn("[MERGE_PENDING] good", output.getvalue())
        self.assertIn("[FAILED] missing", output.getvalue())
        self.assertEqual(self.remote_task(), self.initial_head)


if __name__ == "__main__":
    unittest.main()
