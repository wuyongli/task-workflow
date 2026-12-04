#!/usr/bin/env python3

from __future__ import annotations

import argparse
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from task_workflow_lib import (
    load_task_meta,
    load_yaml,
    read_current_branch,
    read_status_short,
    resolve_origin_default_branch,
    resolve_repo_path,
    resolve_requested_repo_keys,
)


DEFAULT_CONFIG_ROOT = Path("/Users/wuyongli/Documents/sg-project/_workspace/config")


def _run_git_command(repo_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_path), *args],
        text=True,
        capture_output=True,
    )


def _read_merge_head(repo_path: Path) -> str:
    result = _run_git_command(repo_path, "rev-parse", "--git-path", "MERGE_HEAD")
    if result.returncode != 0:
        raise ValueError("cannot locate Git merge state")
    merge_path = Path(result.stdout.strip())
    if not merge_path.is_absolute():
        merge_path = repo_path / merge_path
    return merge_path.read_text().strip() if merge_path.exists() else ""


def run_sync_job(job: dict[str, object]) -> dict[str, object]:
    repo_key = str(job["repo_key"])
    repo_path = Path(str(job["repo_path"]))
    expected_branch = str(job.get("expected_branch") or "")

    def result(
        status: str,
        reason: str,
        command: subprocess.CompletedProcess[str] | None = None,
        **facts: object,
    ) -> dict[str, object]:
        return {
            "repo_key": repo_key,
            "status": status,
            "reason": reason,
            "stdout": command.stdout if command is not None else "",
            "stderr": command.stderr if command is not None else "",
            **facts,
        }

    actual_branch = read_current_branch(repo_path)
    if actual_branch in {"missing", "not-a-git-repo", "detached"}:
        return result("failed", f"repo is not syncable: {actual_branch}")
    if expected_branch and actual_branch != expected_branch:
        return result("failed", f"current branch is {actual_branch}, expected {expected_branch}")

    merge_head = _read_merge_head(repo_path)
    if len(merge_head.splitlines()) > 1:
        return result("failed", "multiple pending merge sources require source verification", merge_head=merge_head)
    status_output = read_status_short(repo_path)
    finishing = bool(job.get("finish"))
    if status_output.strip() and not merge_head and not finishing:
        return result("failed", "working tree has uncommitted changes", stdout=status_output)

    # A pending merge belongs to its original target; do not fetch a new target on resume.
    if not merge_head and not finishing:
        fetch_result = _run_git_command(repo_path, "fetch", "origin", "--prune")
        if fetch_result.returncode != 0:
            return result("failed", "git fetch failed", fetch_result)

    try:
        default_branch = resolve_origin_default_branch(repo_path)
    except ValueError as exc:
        return result("failed", str(exc))

    merge_ref = f"origin/{default_branch}"
    if merge_head:
        source_check = _run_git_command(repo_path, "merge-base", "--is-ancestor", merge_head, merge_ref)
        if source_check.returncode != 0:
            return result("failed", "pending merge source is not a verified origin default-branch revision", source_check, merge_head=merge_head)

    if finishing:
        if not expected_branch or actual_branch == default_branch:
            return result("failed", "finish requires a recorded task branch distinct from the origin default branch")
        expected_head = str(job.get("expected_head") or "")
        expected_tree = str(job.get("expected_tree") or "")
        if not expected_head or not expected_tree:
            return result("failed", "finish requires the HEAD and index tree captured for validation")
        target_result = _run_git_command(repo_path, "rev-parse", "--verify", merge_head or merge_ref)
        if target_result.returncode != 0:
            return result("failed", "cannot resolve the sync source revision", target_result)
        sync_target = target_result.stdout.strip()

        unmerged = _run_git_command(repo_path, "diff", "--name-only", "--diff-filter=U", "-z")
        if unmerged.returncode != 0 or unmerged.stdout:
            return result("failed", "unmerged files remain or cannot be inspected", unmerged)
        head_result = _run_git_command(repo_path, "rev-parse", "HEAD")
        if head_result.returncode != 0 or head_result.stdout.strip() != expected_head:
            return result("failed", "HEAD changed after validation", head_result)
        tree_result = _run_git_command(repo_path, "write-tree")
        if tree_result.returncode != 0 or tree_result.stdout.strip() != expected_tree:
            return result("failed", "index tree changed after validation", tree_result)
        unstaged = _run_git_command(repo_path, "diff", "--quiet")
        untracked = _run_git_command(repo_path, "ls-files", "--others", "--exclude-standard")
        if unstaged.returncode != 0 or untracked.returncode != 0 or untracked.stdout:
            return result("failed", "unstaged or untracked files differ from the validated index tree", unstaged, untracked_files=untracked.stdout)

        if merge_head:
            commit = _run_git_command(repo_path, "commit", "-m", f"同步主线 {merge_ref}（{merge_head[:12]}）")
            if commit.returncode != 0:
                return result("failed", "merge commit failed; preserve hook output and merge state", commit)
        else:
            staged = _run_git_command(repo_path, "diff", "--cached", "--quiet")
            if staged.returncode != 0:
                return result("failed", "staged changes have no pending sync merge", staged)
            synced = _run_git_command(repo_path, "merge-base", "--is-ancestor", merge_ref, "HEAD")
            if synced.returncode != 0:
                return result("failed", "task branch has not incorporated the recorded origin default branch", synced)

        final_head_result = _run_git_command(repo_path, "rev-parse", "HEAD")
        if final_head_result.returncode != 0:
            return result("failed", "cannot read committed HEAD", final_head_result)
        final_head = final_head_result.stdout.strip()
        final_tree = _run_git_command(repo_path, "rev-parse", f"{final_head}^{{tree}}")
        if final_tree.returncode != 0 or final_tree.stdout.strip() != expected_tree:
            return result("failed", "commit tree differs from the validated tree; verify hook changes before pushing", final_tree)
        for ancestor in (expected_head, sync_target):
            ancestry = _run_git_command(repo_path, "merge-base", "--is-ancestor", ancestor, final_head)
            if ancestry.returncode != 0:
                return result("failed", "validated task HEAD or sync source is no longer an ancestor of the final commit", ancestry)
        if read_current_branch(repo_path) != expected_branch or read_status_short(repo_path) or _read_merge_head(repo_path):
            return result("failed", "branch or workspace changed during commit; verify before pushing")
        push = _run_git_command(repo_path, "push", "origin", f"{final_head}:refs/heads/{expected_branch}")
        if push.returncode != 0:
            return result("failed", "git push failed; retain the local commit for continuation", push, head=final_head)
        remote = _run_git_command(repo_path, "ls-remote", "--exit-code", "origin", f"refs/heads/{expected_branch}")
        if remote.returncode != 0 or len(remote.stdout.splitlines()) != 1:
            return result("uncertain", "push completed but remote revision could not be verified", remote, head=final_head)
        remote_head = remote.stdout.split()[0]
        if remote_head != final_head:
            return result("uncertain", "remote branch changed after push; inspect before retrying", remote, head=final_head, remote_head=remote_head)
        current_head = _run_git_command(repo_path, "rev-parse", "HEAD")
        if (
            current_head.returncode != 0
            or current_head.stdout.strip() != final_head
            or read_current_branch(repo_path) != expected_branch
            or read_status_short(repo_path)
        ):
            return result("uncertain", "remote commit verified but local workspace changed after push", head=final_head, remote_head=remote_head)
        upstream = _run_git_command(repo_path, "branch", "--set-upstream-to", f"origin/{expected_branch}", expected_branch)
        if upstream.returncode != 0:
            return result("uncertain", "remote commit verified but task upstream setup failed", upstream, head=final_head, remote_head=remote_head)
        return result("pushed", "sync commit saved and remote revision verified", push, head=final_head, remote_head=remote_head)

    if not merge_head:
        target_result = _run_git_command(repo_path, "rev-parse", "--verify", merge_ref)
        if target_result.returncode != 0:
            return result("failed", "cannot resolve origin default-branch revision", target_result)
        merge_target = target_result.stdout.strip()
        merge_result = _run_git_command(repo_path, "merge", "--no-commit", merge_target)
        merge_head = _read_merge_head(repo_path)
        if merge_result.returncode != 0 and not merge_head:
            return result("failed", f"git merge failed against {merge_ref}", merge_result)
    else:
        merge_target = merge_head

    unmerged = _run_git_command(repo_path, "diff", "--name-only", "--diff-filter=U", "-z")
    if unmerged.returncode != 0:
        return result("failed", "cannot inspect unmerged files", unmerged)
    paths = [path for path in unmerged.stdout.split("\0") if path]
    facts = {"merge_ref": merge_ref, "merge_target": merge_target, "merge_head": merge_head, "unmerged_files": paths}
    if paths:
        return result("conflict", "AI must inspect and resolve sync conflicts before validation", **facts)
    if merge_head:
        return result("merge_pending", "merge result awaits AI review, validation, commit and push", **facts)
    return result("ready", "fast-forward or up-to-date result awaits validation and push", **facts)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync task repos with remote default branch in parallel.")
    parser.add_argument("task_id", help="Task id such as 2026-06-03-部门转货")
    parser.add_argument("targets", nargs="*", help="Optional targets such as 后端 / 前端 / 手机前端 / PC前端")
    parser.add_argument("--config-root", type=Path, default=DEFAULT_CONFIG_ROOT)
    parser.add_argument("--finish", action="store_true", help="Finish one repo after AI validation, then push and verify origin.")
    parser.add_argument("--expected-head", help="HEAD captured for this repo's validation.")
    parser.add_argument("--expected-tree", help="Index tree captured for this repo's validation.")
    args = parser.parse_args()
    if args.finish and (not args.expected_head or not args.expected_tree):
        parser.error("--finish requires --expected-head and --expected-tree")

    workspace_cfg = load_yaml(args.config_root / "workspace.yaml")
    repositories_cfg = load_yaml(args.config_root / "repositories.yaml")
    docs_root = Path(workspace_cfg["docs_root"])
    tasks_root = Path(workspace_cfg["tasks_root"])

    _meta_path, task_meta = load_task_meta(docs_root, args.task_id)
    repo_rows = task_meta.get("repos", [])
    if not isinstance(repo_rows, list):
        raise ValueError("task meta repos is invalid")

    repo_meta_by_key: dict[str, dict[str, object]] = {}
    for row in repo_rows:
        if not isinstance(row, dict):
            continue
        repo_key = str(row.get("key") or "")
        if repo_key:
            repo_meta_by_key[repo_key] = row

    repo_cfg_by_key = {
        str(row.get("key") or ""): row
        for row in repositories_cfg.get("repositories", [])
        if isinstance(row, dict) and row.get("key")
    }
    bound_repo_keys = list(repo_meta_by_key.keys())
    selected_repo_keys = resolve_requested_repo_keys(args.targets, bound_repo_keys, repo_cfg_by_key)
    if args.finish and len(selected_repo_keys) != 1:
        parser.error("--finish must select exactly one repository")

    jobs: list[dict[str, object]] = []
    for repo_key in selected_repo_keys:
        repo_meta = repo_meta_by_key.get(repo_key)
        if repo_meta is None:
            raise ValueError(f"repo {repo_key} is not bound to task {args.task_id}")

        repo_path = resolve_repo_path(tasks_root, args.task_id, repo_meta)
        expected_branch = str(repo_meta.get("branch") or "")
        print(f"[PLAN] {repo_key}")
        print(f"  path: {repo_path}")
        print(f"  expected_branch: {expected_branch or '<none>'}")
        print("  action: finish verified merge, push and read back origin" if args.finish else "  action: prepare/resume merge; AI continues conflict resolution and validation")
        jobs.append(
            {
                "repo_key": repo_key,
                "repo_path": repo_path,
                "expected_branch": expected_branch,
                "finish": args.finish,
                "expected_head": args.expected_head,
                "expected_tree": args.expected_tree,
            }
        )

    if not jobs:
        print("no sync jobs resolved")
        return 0

    print(f"[RUN] parallel sync jobs: {len(jobs)}")
    results: list[dict[str, object]] = []
    with ThreadPoolExecutor(max_workers=len(jobs)) as executor:
        future_map = {executor.submit(run_sync_job, job): job for job in jobs}
        for future in as_completed(future_map):
            try:
                result = future.result()
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                result = {
                    "repo_key": str(future_map[future]["repo_key"]),
                    "status": "failed",
                    "reason": str(exc),
                    "stdout": "",
                    "stderr": "",
                }
            repo_key = str(result["repo_key"])
            status = str(result["status"])
            reason = str(result["reason"])
            stdout = str(result["stdout"] or "")
            stderr = str(result["stderr"] or "")
            print(f"[{status.upper()}] {repo_key} -> {reason}")
            for field in ("merge_target", "merge_head", "head", "remote_head", "unmerged_files"):
                if result.get(field):
                    print(f"  {field}: {result[field]}")
            if status in {"failed", "uncertain"}:
                if stdout.strip():
                    print("  stdout:")
                    print(stdout.rstrip())
                if stderr.strip():
                    print("  stderr:")
                    print(stderr.rstrip())
            results.append(result)

    pending = [item for item in results if str(item["status"]) in {"ready", "merge_pending", "conflict"}]
    failed = [item for item in results if str(item["status"]) in {"failed", "uncertain"}]
    print(f"[SUMMARY] pushed={len(results) - len(pending) - len(failed)} pending={len(pending)} failed={len(failed)}")
    if pending:
        print("AI must continue each repository through conflict review, validation and --finish; pending is not sync completion.")
    return 1 if failed or any(item["status"] == "conflict" for item in pending) else 0


if __name__ == "__main__":
    raise SystemExit(main())
