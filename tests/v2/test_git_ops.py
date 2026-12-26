"""Unit tests for t3_lfs_worktree.git_ops."""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from t3_lfs_worktree.config import ADMIN_LOCK_CREATE, norm_abs, save_receipt
from t3_lfs_worktree.errors import AppError
from t3_lfs_worktree.git_ops import (
    EXCLUDE_BLOCK_END,
    EXCLUDE_BLOCK_START,
    cleanup_stale_layout_admins,
    ensure_git_admin,
    find_worktree_admin,
    git_common_dir,
    git_stdout,
    inspect_worktree_head_state,
    read_admin_head_branch,
    read_admin_lock_reason,
    refresh_worktree_index,
    run_git,
    sync_managed_excludes,
    sync_worktree_to_head_if_clean_index,
    unlock_admin,
    validate_admin,
)
from tests.v2.fakes import TempStateEnv, make_temp_git_repo


class TestGitOps(unittest.TestCase):
    def _create_linked_worktree(self, env: TempStateEnv, repo: Path, cfg: dict, name: str, branch: str) -> tuple[Path, str]:
        wt = env.root / name
        wt.mkdir()
        admin, created = ensure_git_admin(cfg, str(wt), branch, "main")
        self.assertTrue(created)
        validate_admin(str(repo), admin)
        self.assertEqual(read_admin_lock_reason(admin), ADMIN_LOCK_CREATE)
        self.assertEqual(find_worktree_admin(str(repo), str(wt)), admin)
        self.assertEqual(read_admin_head_branch(admin), branch)
        # Materialize .git pointer and tracked files at HEAD into wt.
        (wt / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
        run_git(str(wt), ["checkout", "-f", "HEAD"])
        return wt, admin

    def test_ensure_git_admin_reuse_and_stale_cleanup(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root)
            cfg = env.make_config(repo)
            wt, admin = self._create_linked_worktree(env, repo, cfg, "wt-a", "feat/a")
            # Second call reuses existing admin without recreating.
            admin2, created2 = ensure_git_admin(cfg, str(wt), "feat/a", "main")
            self.assertEqual(admin2, admin)
            self.assertFalse(created2)

            # Mounted receipt: cleanup_stale_layout_admins unlocks instead of deleting.
            receipt = env.make_receipt(cfg, wt, gitAdmin=admin, phase="mounted")
            save_receipt(cfg, receipt)
            cleaned = cleanup_stale_layout_admins(cfg, str(repo), env.paths)
            self.assertIn(admin, cleaned)
            self.assertIsNone(read_admin_lock_reason(admin))
            self.assertTrue(os.path.isdir(admin))

            # Unmounted stale create-locked admin is removed.
            wt_stale = env.root / "wt-stale"
            stale_admin, _ = ensure_git_admin(cfg, str(wt_stale), "feat/stale", "main")
            cleaned2 = cleanup_stale_layout_admins(cfg, str(repo), env.paths)
            self.assertIn(stale_admin, cleaned2)
            self.assertFalse(os.path.exists(stale_admin))

    def test_refresh_worktree_index_clean_dirty_and_error(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, files={"a.txt": "v1\n"})
            self.assertTrue(refresh_worktree_index(str(repo)))
            # Dirty tracked file -> exit code 1 -> returns False without raising.
            (repo / "a.txt").write_text("v2\n", encoding="utf-8")
            self.assertFalse(refresh_worktree_index(str(repo)))
            # Non-git directory -> real git error -> raises AppError.
            non_git = env.root / "not-a-repo"
            non_git.mkdir()
            with self.assertRaises(AppError):
                refresh_worktree_index(str(non_git))

    def test_sync_managed_excludes_hides_target_symlink_and_preserves_user_entries(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(
                env.root,
                files={"src/main.rs": "fn main() {}\n"},
                cargo=True,
                gitignore="target/\n",
            )
            cfg = env.make_config(repo, external_dirs=["target"])
            wt, admin = self._create_linked_worktree(env, repo, cfg, "wt-cargo", "feat/cargo")
            unlock_admin(admin)

            exclude_file = Path(git_common_dir(str(repo))) / "info" / "exclude"
            user_header = "# custom user exclude\n*.local\n"
            exclude_file.write_text(user_header, encoding="utf-8")

            # Create symlink `target` pointing to external APFS directory.
            ext_target = env.external_dirs_root / "fake-target"
            ext_target.mkdir(parents=True)
            os.symlink(str(ext_target), str(wt / "target"))

            # Before managed exclude, gitignore `target/` does NOT match a symlink!
            status_before = git_stdout(str(wt), ["status", "--porcelain"])
            self.assertIn("?? target", status_before)

            # Sync managed exclude -> root-anchored `/target` hides the symlink.
            returned_path = sync_managed_excludes(str(repo), ["target"])
            self.assertEqual(returned_path, exclude_file)
            status_after = git_stdout(str(wt), ["status", "--porcelain"])
            self.assertEqual(status_after, "")

            content = exclude_file.read_text(encoding="utf-8")
            self.assertTrue(content.startswith(user_header))
            self.assertIn(f"{EXCLUDE_BLOCK_START}\n/target\n{EXCLUDE_BLOCK_END}\n", content)
            # Tracked .gitignore is untouched.
            self.assertEqual((repo / ".gitignore").read_text(encoding="utf-8"), "target/\n")

            # Idempotent re-sync produces identical content.
            sync_managed_excludes(str(repo), ["target"])
            self.assertEqual(exclude_file.read_text(encoding="utf-8"), content)

            # Empty rel_paths removes only the managed block, leaving user entries intact.
            sync_managed_excludes(str(repo), [])
            self.assertEqual(exclude_file.read_text(encoding="utf-8"), user_header)

            # Malformed exclude block raises AppError instead of corrupting file.
            exclude_file.write_text(user_header + EXCLUDE_BLOCK_START + "\n/target\n", encoding="utf-8")
            with self.assertRaises(AppError):
                sync_managed_excludes(str(repo), ["target"])

    def test_sync_managed_excludes_byte_exact_idempotency_and_roundtrip(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(
                env.root,
                files={"src/main.rs": "fn main() {}\n"},
                cargo=True,
                gitignore="target/\n",
            )
            ext_target = env.external_dirs_root / "fake-target-rt"
            ext_target.mkdir(parents=True)
            os.symlink(str(ext_target), str(repo / "target"))

            exclude_file = Path(git_common_dir(str(repo))) / "info" / "exclude"
            for orig in ("", "*.log", "*.log\n", "*.log\n\n", "*.log\n\n\n", "a\r\nb\r\n", "a\r\nb"):
                exclude_file.write_bytes(orig.encode("utf-8"))
                sync_managed_excludes(str(repo), ["target"])
                once = exclude_file.read_bytes()
                self.assertEqual(git_stdout(str(repo), ["status", "--porcelain"]), "", f"orig={orig!r}")
                sync_managed_excludes(str(repo), ["target"])
                twice = exclude_file.read_bytes()
                self.assertEqual(twice, once, f"not idempotent for orig={orig!r}")
                sync_managed_excludes(str(repo), [])
                self.assertEqual(exclude_file.read_bytes(), orig.encode("utf-8"), f"mutated orig={orig!r}")

            # User lines below managed block are preserved in place across updates and removal.
            exclude_file.write_bytes(b"*.log\r\n")
            sync_managed_excludes(str(repo), ["target"])
            with_after = exclude_file.read_bytes() + b"*.tmp\r\n"
            exclude_file.write_bytes(with_after)
            sync_managed_excludes(str(repo), ["target", "dist"])
            updated = exclude_file.read_bytes()
            self.assertTrue(updated.startswith(b"*.log\r\n"))
            self.assertTrue(updated.endswith(b"*.tmp\r\n"))
            sync_managed_excludes(str(repo), [])
            self.assertEqual(exclude_file.read_bytes(), b"*.log\r\n*.tmp\r\n")

    def test_head_state_and_safe_recovery_clean_dirty_and_rebase(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, files={"app.txt": "v1\n"})
            cfg = env.make_config(repo)
            wt, admin = self._create_linked_worktree(env, repo, cfg, "wt-rec", "feat/rec")
            unlock_admin(admin)

            # Commit v2 on branch in wt.
            (wt / "app.txt").write_text("v2\n", encoding="utf-8")
            run_git(str(wt), ["add", "app.txt"])
            run_git(str(wt), ["commit", "-m", "commit v2"])
            head_v2 = git_stdout(str(wt), ["rev-parse", "HEAD"])

            # Simulate crash/remount restoring stale snapshot (working tree has v1 while HEAD/index have v2).
            (wt / "app.txt").write_text("v1\n", encoding="utf-8")
            state = inspect_worktree_head_state(str(wt), admin)
            self.assertEqual(state.head_sha, head_v2)
            self.assertEqual(state.branch, "feat/rec")
            self.assertFalse(state.detached)
            self.assertIsNone(state.in_progress_op)
            self.assertTrue(state.index_clean)

            # Clean index -> recovery restores tracked files to HEAD (v2).
            res = sync_worktree_to_head_if_clean_index(str(wt), admin)
            self.assertTrue(res.synced)
            self.assertEqual(res.reason, "synced_to_head")
            self.assertEqual((wt / "app.txt").read_text(encoding="utf-8"), "v2\n")

            # Dirty staged index -> refuse overwrite, preserve staged & working tree content.
            (wt / "app.txt").write_text("staged-v3\n", encoding="utf-8")
            run_git(str(wt), ["add", "app.txt"])
            (wt / "app.txt").write_text("wt-v4\n", encoding="utf-8")
            res_dirty = sync_worktree_to_head_if_clean_index(str(wt), admin)
            self.assertFalse(res_dirty.synced)
            self.assertEqual(res_dirty.reason, "dirty_index")
            self.assertFalse(res_dirty.head_state.index_clean)
            self.assertEqual((wt / "app.txt").read_text(encoding="utf-8"), "wt-v4\n")

            # Reset index cleanly, then simulate an in-progress rebase -> refuse overwrite.
            run_git(str(wt), ["reset", "--hard", "HEAD"])
            (wt / "app.txt").write_text("during-rebase\n", encoding="utf-8")
            (Path(admin) / "rebase-merge").mkdir()
            res_rebase = sync_worktree_to_head_if_clean_index(str(wt), admin)
            self.assertFalse(res_rebase.synced)
            self.assertEqual(res_rebase.reason, "in_progress_rebase")
            self.assertEqual(res_rebase.head_state.in_progress_op, "rebase")
            self.assertEqual((wt / "app.txt").read_text(encoding="utf-8"), "during-rebase\n")

            # Cleanup rebase-merge and test MERGE_HEAD detection.
            (Path(admin) / "rebase-merge").rmdir()
            (Path(admin) / "MERGE_HEAD").write_text(head_v2 + "\n", encoding="utf-8")
            res_merge = sync_worktree_to_head_if_clean_index(str(wt), admin)
            self.assertFalse(res_merge.synced)
            self.assertEqual(res_merge.reason, "in_progress_merge")
            (Path(admin) / "MERGE_HEAD").unlink()

            # Detached HEAD state is accurately reported and recoverable when index is clean.
            run_git(str(wt), ["checkout", "--detach", head_v2])
            (wt / "app.txt").write_text("detached-drift\n", encoding="utf-8")
            st_det = inspect_worktree_head_state(str(wt), admin)
            self.assertTrue(st_det.detached)
            self.assertIsNone(st_det.branch)
            self.assertEqual(st_det.head_sha, head_v2)
            res_det = sync_worktree_to_head_if_clean_index(str(wt), admin)
            self.assertTrue(res_det.synced)
            self.assertEqual((wt / "app.txt").read_text(encoding="utf-8"), "v2\n")


if __name__ == "__main__":
    unittest.main()
