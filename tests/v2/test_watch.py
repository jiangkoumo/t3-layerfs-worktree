"""Unit tests for t3_lfs_worktree.watch (minimal v2 watch daemon)."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from t3_lfs_worktree.config import (
    Paths,
    is_macos,
    load_receipt,
    norm_abs,
    real,
    save_receipt,
    write_maintenance,
    clear_maintenance,
)
from t3_lfs_worktree.errors import AppError
from t3_lfs_worktree.external_dirs import external_target_path, external_worktree_dir
from t3_lfs_worktree.git_ops import (
    ensure_git_admin,
    git_stdout,
    lock_admin,
    read_admin_lock_reason,
    run_git,
    unlock_admin,
)
from t3_lfs_worktree.watch import (
    WatchState,
    remount_lost_workspace,
    watch_loop,
    watch_once,
    watch_process_info,
)
from tests.v2.fakes import FakeLayerFS, TempStateEnv, make_temp_git_repo


def _fake_mount_entry(label: str) -> dict[str, str]:
    if is_macos():
        return {"kind": "nfs", "source": f"127.0.0.1:/{label}"}
    return {"kind": "fuse", "source": "layerfs", "instance": f"1 0:1 /{label}"}


class MountingFakeLayerFS(FakeLayerFS):
    """FakeLayerFS that tracks synthetic OS mounts and supports post-mount snapshot hooks."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("materialize_mounts", True)
        super().__init__(*args, **kwargs)
        self.os_mounts: dict[str, dict[str, str]] = {}
        self.register_os_mount: bool = True
        self.post_mount_hook: Callable[[str], None] | None = None
        self.branch_ids: dict[tuple[str, str], str] = {}
        self._materialized_mounts: set[str] = set()

    def branch_get(self, project: str, branch: str) -> dict[str, Any] | None:
        out = super().branch_get(project, branch)
        if out is not None and (project, branch) in self.branch_ids:
            out["id"] = self.branch_ids[(project, branch)]
        return out

    def workspace_mount(
        self, project: str, branch: str, path: str, name: str, *, writeback: bool = False
    ) -> dict[str, Any]:
        out = super().workspace_mount(project, branch, path, name, writeback=writeback)
        norm_path = norm_abs(path)
        if self.materialize_mounts:
            self._materialized_mounts.add(norm_path)
        if self.register_os_mount:
            self.os_mounts[norm_path] = _fake_mount_entry(name)
        if self.post_mount_hook is not None:
            self.post_mount_hook(norm_path)
        return out

    def workspace_unmount(self, workspace: str, *, discard: bool = False) -> dict[str, Any]:
        ws = self.workspaces.get(workspace)
        out = super().workspace_unmount(workspace, discard=discard)
        if ws is not None:
            norm_path = norm_abs(ws["path"])
            self.os_mounts.pop(norm_path, None)
            if norm_path in self._materialized_mounts and os.path.isdir(norm_path):
                self._materialized_mounts.discard(norm_path)
                for entry in os.scandir(norm_path):
                    p = Path(entry.path)
                    if entry.is_symlink() or not entry.is_dir():
                        p.unlink(missing_ok=True)
                    else:
                        shutil.rmtree(p)
        return out

    def mounts_provider(self) -> dict[str, dict[str, str]]:
        return dict(self.os_mounts)


def _setup_worktree(
    env: TempStateEnv,
    lfs: MountingFakeLayerFS,
    repo: Path,
    *,
    wt_name: str = "wt-1",
    git_branch: str = "feat/wt-1",
    external_dirs: list[str] | None = None,
    snapshot_files: dict[str, str] | None = None,
    include_snapshot_head: bool = True,
    save: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], Path, str, str]:
    """Create config, linked git admin, LayerFS branch snapshot, empty mountpoint, and receipt."""
    config = env.make_config(repo, external_dirs=external_dirs or [])
    wt_root = env.root / "worktrees" / wt_name
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_norm = norm_abs(str(wt_root))
    head_sha = git_stdout(str(repo), ["rev-parse", "HEAD"])

    admin, _ = ensure_git_admin(config, wt_norm, git_branch, "main")
    if lfs.project_get(config["lfsProject"]) is None:
        stage = env.root / "lfs-init-stage"
        stage.mkdir(parents=True, exist_ok=True)
        for src in repo.rglob("*"):
            rel = src.relative_to(repo)
            if rel.parts and rel.parts[0] == ".git":
                continue
            dst = stage / rel
            if src.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(src.read_bytes())
        lfs.project_init(config["lfsProject"], str(stage))

    receipt = env.make_receipt(
        config,
        wt_root,
        home=lfs.home_path,
        phase="mounted",
        workspace=None,
        workspaceName=None,
        workspaceId=None,
        gitBranch=git_branch,
        gitAdmin=admin,
        externalDirs=list(external_dirs) if external_dirs is not None else [],
        mountedAt="2026-12-25T10:00:00Z",
        lastSnapshotAt="2026-12-25T10:05:00Z",
        lastSnapshotCommit="snap-commit-0001",
    )
    if include_snapshot_head:
        receipt["lastSnapshotGitHead"] = head_sha
    lfs.branch_fork(config["lfsProject"], receipt["lfsBranch"], "main")
    lfs.file_write(config["lfsProject"], receipt["lfsBranch"], "/.git", f"gitdir: {admin}\n", "init pointer")
    if snapshot_files:
        for rel, content in snapshot_files.items():
            lfs.file_write(config["lfsProject"], receipt["lfsBranch"], rel, content, f"seed {rel}")
    if save:
        save_receipt(config, receipt)
    return config, receipt, wt_root, admin, head_sha


def _commit_in_admin(repo: Path, admin: str, scratch_tree: Path, files: dict[str, str], msg: str) -> str:
    """Advance a linked worktree's git HEAD and index using a separate scratch tree."""
    scratch_tree.mkdir(parents=True, exist_ok=True)
    env = {"GIT_DIR": admin, "GIT_WORK_TREE": str(scratch_tree)}
    run_git(str(scratch_tree), ["checkout", "--", "."], env=env)
    for rel, content in files.items():
        p = scratch_tree / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    run_git(str(scratch_tree), ["add", "-A"], env=env)
    run_git(str(scratch_tree), ["commit", "-m", msg], env=env)
    return git_stdout(str(scratch_tree), ["rev-parse", "HEAD"], env=env)


class TestWatchV2(unittest.TestCase):
    def test_remount_head_matches_snapshot_refreshes_index_without_reset(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, files={"README.md": "v1\n", "app.py": "print(1)\n"})
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, admin, head_sha = _setup_worktree(
                env, lfs, repo, snapshot_files={"/app.py": "print(1)  # unsnapshotted edit in snapshot\n"}
            )
            with mock.patch("t3_lfs_worktree.watch.sync_worktree_to_head_if_clean_index") as mock_sync:
                res = remount_lost_workspace(
                    config, lfs, receipt, reason="test lost mount",
                    mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None,
                )
            mock_sync.assert_not_called()
            self.assertEqual(res["status"], "remounted")
            saved = load_receipt(config, str(wt_root))
            assert saved is not None
            self.assertEqual(saved["phase"], "mounted")
            self.assertFalse(saved["adminLocked"])
            self.assertFalse(Path(admin, "locked").exists())
            rec = saved["lastRecovery"]
            self.assertEqual(rec["headComparison"], "matched")
            self.assertTrue(rec["headConsistent"])
            self.assertFalse(rec["syncedToHead"])
            self.assertFalse(rec["headConflict"])
            self.assertEqual(rec["currentHead"], head_sha)
            # Snapshot file content was NOT reset by git reset --hard.
            self.assertEqual((wt_root / "app.py").read_text(encoding="utf-8"), "print(1)  # unsnapshotted edit in snapshot\n")

    def test_remount_head_diverged_clean_index_syncs_to_head_and_records_residuals(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, files={"app.py": "v1\n"})
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, admin, old_sha = _setup_worktree(
                env, lfs, repo,
                snapshot_files={"/app.py": "v1\n", "/old_untracked.txt": "leftover from old snapshot\n"},
            )
            new_sha = _commit_in_admin(repo, admin, env.root / "scratch", {"app.py": "v2-committed\n"}, "commit v2")
            self.assertNotEqual(old_sha, new_sha)

            res = remount_lost_workspace(
                config, lfs, receipt, reason="crash recovery",
                mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None,
            )
            self.assertEqual(res["status"], "remounted")
            # Tracked file synced to HEAD v2 while untracked file from snapshot is reported truthfully.
            self.assertEqual((wt_root / "app.py").read_text(encoding="utf-8"), "v2-committed\n")
            self.assertTrue((wt_root / "old_untracked.txt").exists())

            saved = load_receipt(config, str(wt_root))
            assert saved is not None
            rec = saved["lastRecovery"]
            self.assertTrue(rec["syncedToHead"])
            self.assertFalse(rec["headConflict"])
            self.assertEqual(rec["previousSnapshotHead"], old_sha)
            self.assertEqual(rec["restoredHead"], new_sha)
            self.assertEqual(rec["residualStatus"], ["?? old_untracked.txt"])
            self.assertIn("unsnapshotted", rec["message"])

    def test_remount_head_diverged_dirty_index_refuses_reset_and_warns(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, files={"app.py": "v1\n"})
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, admin, old_sha = _setup_worktree(env, lfs, repo)
            scratch = env.root / "scratch"
            new_sha = _commit_in_admin(repo, admin, scratch, {"app.py": "v2\n"}, "commit v2")
            # Stage an uncommitted change in index so index is dirty vs HEAD.
            (scratch / "staged.txt").write_text("staged-only\n", encoding="utf-8")
            run_git(str(scratch), ["add", "staged.txt"], env={"GIT_DIR": admin, "GIT_WORK_TREE": str(scratch)})

            remount_lost_workspace(
                config, lfs, receipt, reason="crash recovery",
                mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None,
            )
            # Refused to reset: working tree keeps snapshot's v1 content.
            self.assertEqual((wt_root / "app.py").read_text(encoding="utf-8"), "v1\n")
            saved = load_receipt(config, str(wt_root))
            assert saved is not None
            rec = saved["lastRecovery"]
            self.assertFalse(rec["syncedToHead"])
            self.assertTrue(rec["headConflict"])
            self.assertEqual(rec["conflictReason"], "dirty_index")
            self.assertEqual(rec["previousSnapshotHead"], old_sha)
            self.assertEqual(rec["currentHead"], new_sha)
            self.assertIn("HEAD conflict (dirty_index)", env.paths.log_file.read_text(encoding="utf-8"))

    def test_remount_head_diverged_in_progress_rebase_and_merge_refuse_reset(self) -> None:
        for marker, expected_reason in (("rebase-merge", "in_progress_rebase"), ("MERGE_HEAD", "in_progress_merge")):
            with self.subTest(marker=marker), TempStateEnv() as env:
                repo = make_temp_git_repo(env.root, files={"app.py": "v1\n"})
                lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
                config, receipt, wt_root, admin, _old_sha = _setup_worktree(env, lfs, repo)
                _commit_in_admin(repo, admin, env.root / "scratch", {"app.py": "v2\n"}, "commit v2")
                marker_path = Path(admin) / marker
                if marker == "rebase-merge":
                    marker_path.mkdir()
                else:
                    marker_path.write_text("0" * 40 + "\n", encoding="utf-8")

                remount_lost_workspace(
                    config, lfs, receipt, reason="crash recovery",
                    mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None,
                )
                self.assertEqual((wt_root / "app.py").read_text(encoding="utf-8"), "v1\n")
                saved = load_receipt(config, str(wt_root))
                assert saved is not None
                rec = saved["lastRecovery"]
                self.assertFalse(rec["syncedToHead"])
                self.assertTrue(rec["headConflict"])
                self.assertEqual(rec["conflictReason"], expected_reason)

    def test_remount_legacy_v1_receipt_without_snapshot_head_does_not_reset(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, files={"app.py": "v1\n"})
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, admin, _ = _setup_worktree(
                env, lfs, repo, include_snapshot_head=False, snapshot_files={"/app.py": "v1-from-snapshot\n"},
            )
            new_sha = _commit_in_admin(repo, admin, env.root / "scratch", {"app.py": "v2\n"}, "commit v2")
            self.assertNotIn("lastSnapshotGitHead", receipt)

            remount_lost_workspace(
                config, lfs, receipt, reason="legacy recovery",
                mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None,
            )
            self.assertEqual((wt_root / "app.py").read_text(encoding="utf-8"), "v1-from-snapshot\n")
            saved = load_receipt(config, str(wt_root))
            assert saved is not None
            rec = saved["lastRecovery"]
            self.assertEqual(rec["headComparison"], "unknown_legacy")
            self.assertEqual(rec["currentHead"], new_sha)
            self.assertFalse(rec["syncedToHead"])
            self.assertFalse(rec["headConflict"])

    def test_remount_repoints_stale_external_symlink_and_warns_without_deleting_real_dir(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, cargo=True)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _sha = _setup_worktree(
                env, lfs, repo, external_dirs=["target", "web/dist"],
            )
            foreign_target = env.root / "other-wt-target"
            foreign_target.mkdir()

            def _simulate_snapshot_artifacts(mounted_root: str) -> None:
                os.symlink(str(foreign_target), os.path.join(mounted_root, "target"))
                real_dist = Path(mounted_root) / "web" / "dist"
                real_dist.mkdir(parents=True, exist_ok=True)
                (real_dist / "keep.js").write_text("user-artifact\n", encoding="utf-8")

            lfs.post_mount_hook = _simulate_snapshot_artifacts
            res = remount_lost_workspace(
                config, lfs, receipt, reason="crash recovery",
                mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None,
            )
            expected_target = external_target_path(config, receipt, "target")
            self.assertTrue(os.path.islink(wt_root / "target"))
            self.assertEqual(os.readlink(wt_root / "target"), expected_target)
            self.assertTrue(os.path.isdir(expected_target))
            # Real directory conflict at web/dist MUST NOT be deleted.
            self.assertTrue((wt_root / "web" / "dist" / "keep.js").is_file())
            self.assertFalse(os.path.islink(wt_root / "web" / "dist"))
            rec = res["lastRecovery"]
            self.assertEqual(len(rec["externalLinkConflicts"]), 1)
            self.assertEqual(rec["externalLinkConflicts"][0]["relPath"], "web/dist")
            self.assertEqual(rec["externalLinkConflicts"][0]["status"], "real_dir_conflict")

    def test_remount_stale_mount_unmount_and_fail_closed_when_live(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _sha = _setup_worktree(env, lfs, repo)
            wt_norm = norm_abs(str(wt_root))
            stale_mount = _fake_mount_entry("old-dead")
            receipt["mountSource"] = stale_mount
            lfs.os_mounts[wt_norm] = stale_mount
            # Case 1: daemon ended -> stale mount safely unmounted then remounted.
            lfs.sandbox_present = True
            lfs.daemons["demo"] = {"store": "demo", "ended": True, "workspace_capacity": 64}
            unmounted: list[str] = []

            def _fake_unmount(p: str) -> None:
                unmounted.append(p)
                lfs.os_mounts.pop(norm_abs(p), None)

            with mock.patch("t3_lfs_worktree.watch.unmount_stale_mount", side_effect=_fake_unmount):
                res = remount_lost_workspace(
                    config, lfs, receipt, reason="stale mount",
                    mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: "Transport endpoint is not connected",
                )
            self.assertEqual(unmounted, [wt_norm])
            self.assertEqual(res["status"], "remounted")

            # Case 2: daemon alive & workspace live in inventory -> refuse to unmount!
            with mock.patch("t3_lfs_worktree.watch.unmount_stale_mount") as mock_umount:
                with self.assertRaises(AppError):
                    remount_lost_workspace(
                        config, lfs, receipt, reason="should refuse",
                        mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: "EIO",
                    )
                mock_umount.assert_not_called()

    def test_remount_rejects_nonempty_and_symlink_mountpoints_and_branch_id_mismatch(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _sha = _setup_worktree(env, lfs, repo)

            # Non-empty mountpoint rejected.
            (wt_root / "stray.txt").write_text("keep\n", encoding="utf-8")
            with self.assertRaises(AppError):
                remount_lost_workspace(config, lfs, receipt, reason="test", mounts_provider=lfs.mounts_provider)
            (wt_root / "stray.txt").unlink()

            # Symlink mountpoint rejected.
            real_dir = env.root / "other-empty"
            real_dir.mkdir()
            wt_root.rmdir()
            os.symlink(str(real_dir), str(wt_root))
            with self.assertRaises(AppError):
                remount_lost_workspace(config, lfs, receipt, reason="test", mounts_provider=lfs.mounts_provider)
            wt_root.unlink()
            wt_root.mkdir()

            # Branch ID mismatch rejected.
            receipt["lfsBranchId"] = "expected-branch-id"
            lfs.branch_ids[(config["lfsProject"], receipt["lfsBranch"])] = "different-branch-id"
            with self.assertRaises(AppError):
                remount_lost_workspace(config, lfs, receipt, reason="test", mounts_provider=lfs.mounts_provider)

    def test_remount_clears_stale_inventory_record_and_rebuilds_missing_admin_and_rolls_back_on_error(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, admin, _sha = _setup_worktree(env, lfs, repo)

            # Seed stale inventory record while OS mount is absent (simulating daemon crash cleanup).
            lfs.register_os_mount = False
            lfs.materialize_mounts = False
            stale_out = lfs.workspace_mount(config["lfsProject"], receipt["lfsBranch"], str(wt_root), "wt-stale")
            receipt["workspace"] = stale_out["workspace"]
            receipt["workspaceId"] = stale_out["id"]
            save_receipt(config, receipt)

            # Delete git admin dir to verify rebuild + /.git pointer repair.
            for child in sorted(Path(admin).rglob("*"), reverse=True):
                child.unlink() if child.is_file() or child.is_symlink() else child.rmdir()
            Path(admin).rmdir()
            run_git(str(repo), ["worktree", "prune"])

            # First attempt: fail workspace bind (no OS mount appears) -> verify clean rollback.
            with mock.patch("t3_lfs_worktree.watch._BIND_ATTEMPTS", 2), mock.patch("t3_lfs_worktree.watch._BIND_DELAY_STEP", 0.001):
                with self.assertRaises(AppError):
                    remount_lost_workspace(config, lfs, receipt, reason="bind fail", mounts_provider=lfs.mounts_provider)
            # Stale workspace was unmounted with discard=False, rollback unmounted new ws with discard=True.
            unmount_calls = [c for c in lfs.calls if c[0] == "workspace_unmount"]
            self.assertTrue(any(c[1][0] == "host:wt-stale" and not c[2].get("discard") for c in unmount_calls))
            self.assertTrue(any(c[2].get("discard") is True for c in unmount_calls))
            rolled_back = load_receipt(config, str(wt_root))
            assert rolled_back is not None
            self.assertEqual(rolled_back["phase"], "mounted")
            self.assertIsNone(rolled_back["workspace"])
            self.assertTrue(rolled_back["lastError"])
            self.assertEqual(lfs.workspaces, {})

            # Second attempt with OS mount enabled -> succeeds and repairs /.git pointer.
            lfs.register_os_mount = True
            lfs.materialize_mounts = True
            res = remount_lost_workspace(config, lfs, rolled_back, reason="retry ok", mounts_provider=lfs.mounts_provider)
            self.assertEqual(res["status"], "remounted")
            repaired = load_receipt(config, str(wt_root))
            assert repaired is not None
            self.assertTrue(os.path.isdir(repaired["gitAdmin"]))
            ptr = lfs.file_read(config["lfsProject"], repaired["lfsBranch"], "/.git")
            self.assertEqual(ptr["content"], f"gitdir: {repaired['gitAdmin']}\n")

    def test_watch_once_healthy_patrol_repairs_missing_links_and_rate_limits_real_dir_conflict(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, cargo=True)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _sha = _setup_worktree(
                env, lfs, repo, external_dirs=["target", "web/dist"],
            )
            # Mount first so it's healthy.
            remount_lost_workspace(config, lfs, receipt, reason="initial", mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            # Delete `target` symlink and replace `web/dist` symlink with a real directory.
            (wt_root / "target").unlink()
            (wt_root / "web" / "dist").unlink()
            (wt_root / "web" / "dist").mkdir(parents=True)
            (wt_root / "web" / "dist" / "bundle.js").write_text("important\n", encoding="utf-8")

            state = WatchState()
            s1 = watch_once(env.paths, interval=1.0, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            self.assertEqual(len(s1["linksRepaired"]), 1)
            self.assertEqual(s1["linksRepaired"][0]["relPath"], "target")
            self.assertTrue(os.path.islink(wt_root / "target"))
            self.assertEqual(len(s1["linkConflicts"]), 1)
            self.assertTrue(s1["linkConflicts"][0]["warned"])
            # Real directory is untouched!
            self.assertTrue((wt_root / "web" / "dist" / "bundle.js").is_file())

            # Second immediate patrol: conflict is rate-limited (warned=False), no log spam.
            log_before = env.paths.log_file.read_text(encoding="utf-8")
            s2 = watch_once(env.paths, interval=1.0, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            self.assertEqual(s2["linksRepaired"], [])
            self.assertEqual(len(s2["linkConflicts"]), 1)
            self.assertFalse(s2["linkConflicts"][0]["warned"])
            self.assertEqual(env.paths.log_file.read_text(encoding="utf-8"), log_before)

    def test_watch_once_maintenance_pause_and_resume_and_orphan_receipts(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _sha = _setup_worktree(env, lfs, repo)
            # Also drop an orphan receipt whose repo has no config, plus a corrupt JSON receipt.
            orphan = env.paths.receipts / "orphan.json"
            orphan.write_text('{"id": "0123456789abcdef", "root": "/tmp/does-not-exist", "repoRoot": "/tmp/no-config-repo", "phase": "mounted"}\n', encoding="utf-8")
            corrupt = env.paths.receipts / "corrupt.json"
            corrupt.write_text("{not valid json", encoding="utf-8")

            write_maintenance(env.paths, {"id": "plan-1", "planFile": "/tmp/p.json", "phase": "upgrade", "status": "running", "operation": "upgrade"})
            state = WatchState()
            s1 = watch_once(env.paths, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            self.assertTrue(s1["paused"])
            self.assertEqual(s1["remounted"], [])
            self.assertTrue(state.maintenance_paused)
            # Second tick while paused does not duplicate pause log.
            log_after_first = env.paths.log_file.read_text(encoding="utf-8")
            s2 = watch_once(env.paths, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            self.assertTrue(s2["paused"])
            self.assertEqual(env.paths.log_file.read_text(encoding="utf-8"), log_after_first)

            # Clear maintenance -> resumes, skips orphan & corrupt safely, and remounts lost workspace.
            clear_maintenance(env.paths, "plan-1")
            s3 = watch_once(env.paths, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            self.assertFalse(s3["paused"])
            self.assertFalse(state.maintenance_paused)
            self.assertEqual(len(s3["remounted"]), 1)
            self.assertIn(norm_abs("/tmp/does-not-exist"), s3["skipped"])
            self.assertIn(str(corrupt), s3["skipped"])
            self.assertIn("resumed after LayerFS maintenance", env.paths.log_file.read_text(encoding="utf-8"))

    def test_watch_once_skips_link_repair_if_mount_vanishes_before_lock(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, cargo=True)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _sha = _setup_worktree(env, lfs, repo, external_dirs=["target"])
            remount_lost_workspace(config, lfs, receipt, reason="initial", mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            # Remove symlink to trigger link repair, then simulate mount disappearing on 2nd mounts_provider call.
            (wt_root / "target").unlink()
            calls = [0]

            def _flaky_mounts() -> dict[str, dict[str, str]]:
                calls[0] += 1
                return dict(lfs.os_mounts) if calls[0] == 1 else {}

            s = watch_once(env.paths, state=WatchState(), lfs_factory=lambda _c: lfs, mounts_provider=_flaky_mounts, fs_probe=lambda _p: None)
            self.assertEqual(s["linksRepaired"], [])
            self.assertFalse(os.path.lexists(wt_root / "target"))

    def test_watch_once_exponential_backoff_capped_at_30s_and_cleared_on_success(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _sha = _setup_worktree(env, lfs, repo)
            wt_norm = norm_abs(str(wt_root))
            lfs.fail_always("workspace_mount", AppError("boom"))

            state = WatchState()
            observed_delays: list[float] = []
            fake_clock = [100.0]

            with mock.patch("t3_lfs_worktree.watch.time.monotonic", side_effect=lambda: fake_clock[0]):
                for expected_delay in (2.0, 4.0, 8.0, 16.0, 30.0, 30.0):
                    s = watch_once(env.paths, interval=1.0, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
                    self.assertEqual(len(s["errors"]), 1)
                    observed_delays.append(s["errors"][0]["retryIn"])
                    self.assertEqual(s["errors"][0]["retryIn"], expected_delay)
                    # Calling before backoff expires skips retry.
                    fake_clock[0] += expected_delay - 0.5
                    s_skip = watch_once(env.paths, interval=1.0, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
                    self.assertEqual(s_skip["errors"], [])
                    # Advance past backoff window.
                    fake_clock[0] += 0.6

                # Clear failure -> next attempt succeeds and clears backoff & attempts.
                lfs.clear_failures("workspace_mount")
                s_ok = watch_once(env.paths, interval=1.0, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
                self.assertEqual(len(s_ok["remounted"]), 1)
                self.assertNotIn(wt_norm, state.remount_backoff)
                self.assertNotIn(wt_norm, state.remount_attempts)
            self.assertEqual(observed_delays, [2.0, 4.0, 8.0, 16.0, 30.0, 30.0])

    def test_watch_once_finalizes_interrupted_removing_root_and_cleans_external_dirs(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, cargo=True)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _sha = _setup_worktree(env, lfs, repo, external_dirs=["target"])
            wt_norm = norm_abs(str(wt_root))
            ext_dir = Path(external_worktree_dir(config, receipt))
            (ext_dir / "target").mkdir(parents=True, exist_ok=True)
            (ext_dir / "target" / "artifact.o").write_text("obj\n", encoding="utf-8")
            receipt["phase"] = "removing_root"
            save_receipt(config, receipt)

            # While OS mount is still reported present -> refuses and sets removal_backoff.
            lfs.os_mounts[wt_norm] = _fake_mount_entry("still-mounted")
            state = WatchState()
            s1 = watch_once(env.paths, interval=1.0, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertEqual(s1["removed"], [])
            self.assertEqual(len(s1["errors"]), 1)
            self.assertTrue(wt_root.exists())
            self.assertTrue(ext_dir.exists())

            # Once mount disappears and backoff elapses -> rmdir + cleanup_external_dirs + forget_receipt.
            lfs.os_mounts.pop(wt_norm, None)
            state.removal_backoff[wt_norm] = 0.0
            s2 = watch_once(env.paths, interval=1.0, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertEqual(s2["removed"], [wt_norm])
            self.assertFalse(wt_root.exists())
            self.assertFalse(ext_dir.exists())
            self.assertIsNone(load_receipt(config, wt_norm))

    def test_watch_lock_mutual_exclusion_sigterm_exit_and_process_info(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            # 1. No running watch -> watch_process_info returns None.
            self.assertIsNone(watch_process_info(env.paths))

            # 2. Spawn a real watch_loop subprocess holding watch.lock + watch.pid.
            repo_root = str(Path(__file__).resolve().parents[2])
            child_code = (
                "import sys; from pathlib import Path; "
                "from t3_lfs_worktree.config import Paths; "
                "from t3_lfs_worktree.watch import watch_loop; "
                "sys.exit(watch_loop(interval=0.1, paths=Paths(Path(sys.argv[1])), mounts_provider=lambda: {}))"
            )
            with subprocess.Popen(
                [sys.executable, "-c", child_code, str(env.state_root), "--interval", "0.25"],
                cwd=repo_root,
                env={**os.environ, "T3_LFS_STATE_DIR": str(env.state_root), "PYTHONPATH": repo_root},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc:
                try:
                    pid_file = env.paths.root / "watch.pid"
                    lock_file = env.paths.root / "watch.lock"
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not pid_file.exists():
                        time.sleep(0.05)
                    self.assertTrue(pid_file.exists(), "child watch did not write watch.pid")
                    self.assertTrue(lock_file.exists(), "child watch did not create watch.lock")

                    # watch_process_info detects the live child and parses --interval.
                    info = watch_process_info(env.paths)
                    assert info is not None
                    self.assertEqual(info["pid"], proc.pid)
                    self.assertTrue(info["running"])
                    self.assertAlmostEqual(info["interval"], 0.25)

                    # A second watch_loop instance immediately exits 0 without overwriting watch.pid.
                    rc = watch_loop(interval=0.1, paths=env.paths, mounts_provider=lambda: {}, max_iterations=1)
                    self.assertEqual(rc, 0)
                    self.assertEqual(pid_file.read_text(encoding="utf-8").strip(), str(proc.pid))

                    # SIGTERM triggers graceful exit and cleans up watch.pid and releases watch.lock.
                    proc.send_signal(signal.SIGTERM)
                    self.assertEqual(proc.wait(timeout=5.0), 0)
                    self.assertFalse(pid_file.exists())
                    self.assertIsNone(watch_process_info(env.paths))

                    # Lock is now free for a fresh watch_loop run.
                    rc2 = watch_loop(interval=0.05, paths=env.paths, mounts_provider=lambda: {}, max_iterations=1)
                    self.assertEqual(rc2, 0)
                    self.assertFalse(pid_file.exists())
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5.0)

    def test_watch_process_info_rejects_stale_pid_without_lock(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            # Write our own live PID into watch.pid WITHOUT holding watch.lock -> must return None.
            (env.paths.root / "watch.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
            self.assertIsNone(watch_process_info(env.paths))

            # Holding watch.lock with a dead PID -> must return None.
            lock_fd = os.open(str(env.paths.root / "watch.lock"), os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                (env.paths.root / "watch.pid").write_text("99999999\n", encoding="utf-8")
                self.assertIsNone(watch_process_info(env.paths))
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

    def test_remount_rollback_unmount_failure_retains_workspace_and_self_heals(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, cargo=True)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _sha = _setup_worktree(env, lfs, repo, external_dirs=["target"])
            wt_norm = norm_abs(str(wt_root))
            orig_unmount = lfs.workspace_unmount

            def _failing_rollback_unmount(ws: str, *, discard: bool = False) -> dict[str, Any]:
                if discard:
                    raise AppError("transient unmount rpc timeout")
                return orig_unmount(ws, discard=discard)

            lfs.workspace_unmount = _failing_rollback_unmount  # type: ignore[method-assign]
            with mock.patch("t3_lfs_worktree.watch.ensure_external_links", side_effect=AppError("post-mount failure")):
                with self.assertRaises(AppError):
                    remount_lost_workspace(
                        config, lfs, receipt, reason="rollback fail",
                        mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None,
                    )
            lfs.workspace_unmount = orig_unmount  # type: ignore[method-assign]

            saved = load_receipt(config, str(wt_root))
            assert saved is not None
            leaked_ws = saved["workspace"]
            self.assertIsNotNone(leaked_ws)
            self.assertIsNotNone(saved["workspaceId"])
            self.assertTrue(saved.get("rollbackPending"))
            self.assertIsNone(saved.get("mountSource"))
            self.assertFalse(saved.get("adminLocked"))
            self.assertEqual(saved.get("lastError"), "post-mount failure")
            self.assertEqual(list(lfs.workspaces.keys()), [leaked_ws])
            self.assertIn(wt_norm, lfs.os_mounts)

            # Next watch_once round cleans up the leftover workspace and remounts cleanly.
            state = WatchState()
            s1 = watch_once(env.paths, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            self.assertEqual(s1["errors"], [])
            self.assertEqual(len(s1["remounted"]), 1)
            healed = load_receipt(config, str(wt_root))
            assert healed is not None
            self.assertFalse(healed.get("rollbackPending", False))
            self.assertIsNone(healed.get("lastError"))
            self.assertNotEqual(healed["workspace"], leaked_ws)
            self.assertEqual(list(lfs.workspaces.keys()), [healed["workspace"]])
            self.assertTrue(os.path.islink(wt_root / "target"))

            # Subsequent patrol sees healthy worktree with zero errors or remounts.
            s2 = watch_once(env.paths, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            self.assertEqual(s2["remounted"], [])
            self.assertEqual(s2["errors"], [])

    def test_remount_rollback_retains_workspace_when_os_mount_remains_after_unmount(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _sha = _setup_worktree(env, lfs, repo)
            wt_norm = norm_abs(str(wt_root))
            orig_unmount = lfs.workspace_unmount

            def _unmount_leaving_os_mount(ws: str, *, discard: bool = False) -> dict[str, Any]:
                saved_mount = lfs.os_mounts.get(wt_norm)
                out = orig_unmount(ws, discard=discard)
                if discard and saved_mount is not None:
                    lfs.os_mounts[wt_norm] = saved_mount
                return out

            lfs.workspace_unmount = _unmount_leaving_os_mount  # type: ignore[method-assign]
            with mock.patch("t3_lfs_worktree.watch.ensure_external_links", side_effect=AppError("post-mount failure")):
                with self.assertRaises(AppError):
                    remount_lost_workspace(config, lfs, receipt, reason="os mount stuck", mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            lfs.workspace_unmount = orig_unmount  # type: ignore[method-assign]

            saved = load_receipt(config, str(wt_root))
            assert saved is not None
            self.assertIsNotNone(saved["workspace"])
            self.assertTrue(saved.get("rollbackPending"))
            self.assertFalse(saved.get("adminLocked"))
            self.assertIn(wt_norm, lfs.os_mounts)

            # Next round with stale OS mount probe unmounts stale mount and recovers cleanly.
            def _fake_unmount_stale(p: str) -> None:
                lfs.os_mounts.pop(norm_abs(p), None)

            with mock.patch("t3_lfs_worktree.watch.unmount_stale_mount", side_effect=_fake_unmount_stale):
                s = watch_once(env.paths, state=WatchState(), lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: "EIO")
            self.assertEqual(s["errors"], [])
            self.assertEqual(len(s["remounted"]), 1)
            healed = load_receipt(config, str(wt_root))
            assert healed is not None
            self.assertFalse(healed.get("rollbackPending", False))

    def test_remount_rollback_unlocks_admin_and_resets_admin_locked(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))

            # Case A: pre-existing unlocked admin -> rollback keeps unlocked and sets adminLocked=False.
            config_a, receipt_a, wt_a, admin_a, _ = _setup_worktree(env, lfs, repo, wt_name="wt-a", git_branch="feat/wt-a")
            unlock_admin(admin_a)
            receipt_a["adminLocked"] = False
            save_receipt(config_a, receipt_a)
            with mock.patch("t3_lfs_worktree.watch.ensure_external_links", side_effect=AppError("external fail")):
                with self.assertRaises(AppError):
                    remount_lost_workspace(config_a, lfs, receipt_a, reason="F2-A", mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            saved_a = load_receipt(config_a, str(wt_a))
            assert saved_a is not None
            self.assertFalse(saved_a["adminLocked"])
            self.assertIsNone(saved_a["workspace"])
            self.assertIsNone(read_admin_lock_reason(admin_a))

            # Case B: newly rebuilt admin via ensure_git_admin -> rollback unlocks ADMIN_LOCK_CREATE and sets adminLocked=False.
            config_b, receipt_b, wt_b, admin_b, _ = _setup_worktree(env, lfs, repo, wt_name="wt-b", git_branch="feat/wt-b")
            shutil.rmtree(admin_b)
            run_git(str(repo), ["worktree", "prune"])
            receipt_b["gitAdmin"] = None
            save_receipt(config_b, receipt_b)
            lfs.register_os_mount = False
            lfs.materialize_mounts = False
            with mock.patch("t3_lfs_worktree.watch._BIND_ATTEMPTS", 1):
                with self.assertRaises(AppError):
                    remount_lost_workspace(config_b, lfs, receipt_b, reason="F2-B", mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            saved_b = load_receipt(config_b, str(wt_b))
            assert saved_b is not None
            self.assertFalse(saved_b["adminLocked"])
            self.assertTrue(saved_b["gitAdmin"] and os.path.isdir(saved_b["gitAdmin"]))
            self.assertIsNone(read_admin_lock_reason(saved_b["gitAdmin"]))

            # Case C: pre-existing custom user lock is preserved on rollback while adminLocked resets to False.
            lfs.register_os_mount = True
            lfs.materialize_mounts = True
            config_c, receipt_c, wt_c, admin_c, _ = _setup_worktree(env, lfs, repo, wt_name="wt-c", git_branch="feat/wt-c")
            lock_admin(admin_c, "user-manual-lock")
            with mock.patch("t3_lfs_worktree.watch.ensure_external_links", side_effect=AppError("external fail")):
                with self.assertRaises(AppError):
                    remount_lost_workspace(config_c, lfs, receipt_c, reason="F2-C", mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            saved_c = load_receipt(config_c, str(wt_c))
            assert saved_c is not None
            self.assertFalse(saved_c["adminLocked"])
            self.assertEqual(read_admin_lock_reason(admin_c), "user-manual-lock")

    def test_remount_pointer_write_failure_after_admin_rebuild_unlocks_and_records_error(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, admin, _ = _setup_worktree(env, lfs, repo)
            shutil.rmtree(admin)
            run_git(str(repo), ["worktree", "prune"])
            receipt["gitAdmin"] = None
            save_receipt(config, receipt)

            orig_fw = lfs.file_write

            def _fail_pointer(project: str, branch: str, path: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
                if path == "/.git":
                    raise AppError("daemon unreachable during pointer repair")
                return orig_fw(project, branch, path, *args, **kwargs)

            lfs.file_write = _fail_pointer  # type: ignore[method-assign]
            with self.assertRaises(AppError):
                remount_lost_workspace(config, lfs, receipt, reason="NB1", mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            lfs.file_write = orig_fw  # type: ignore[method-assign]

            saved = load_receipt(config, str(wt_root))
            assert saved is not None
            self.assertTrue(saved["gitAdmin"] and os.path.isdir(saved["gitAdmin"]))
            self.assertFalse(saved["adminLocked"])
            self.assertIsNone(saved["workspace"])
            self.assertEqual(saved["lastError"], "daemon unreachable during pointer repair")
            self.assertIsNone(read_admin_lock_reason(saved["gitAdmin"]))

            # Retrying after transient failure reuses the recorded admin and completes cleanly.
            res = remount_lost_workspace(config, lfs, saved, reason="NB1 retry", mounts_provider=lfs.mounts_provider, fs_probe=lambda _p: None)
            self.assertEqual(res["status"], "remounted")
            final = load_receipt(config, str(wt_root))
            assert final is not None
            self.assertEqual(final["gitAdmin"], saved["gitAdmin"])
            self.assertIsNone(final["lastError"])

    def test_watch_once_removing_root_exponential_backoff_and_error_log_rate_limit(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            config, receipt, wt_root, _admin, _ = _setup_worktree(env, lfs, repo)
            wt_norm = norm_abs(str(wt_root))
            (wt_root / "precious.txt").write_text("keep\n", encoding="utf-8")
            receipt["phase"] = "removing_root"
            save_receipt(config, receipt)

            state = WatchState()
            fake_clock = [100.0]
            observed_delays: list[float] = []
            logged_flags: list[bool] = []
            with mock.patch("t3_lfs_worktree.watch.time.monotonic", side_effect=lambda: fake_clock[0]):
                for expected_delay in (2.0, 4.0, 8.0, 16.0, 30.0, 30.0):
                    s = watch_once(env.paths, interval=1.0, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
                    self.assertEqual(s["removed"], [])
                    self.assertEqual(len(s["errors"]), 1)
                    observed_delays.append(s["errors"][0]["retryIn"])
                    logged_flags.append(s["errors"][0]["logged"])
                    self.assertTrue((wt_root / "precious.txt").exists())
                    fake_clock[0] += expected_delay + 0.1

                self.assertEqual(observed_delays, [2.0, 4.0, 8.0, 16.0, 30.0, 30.0])
                # Only first attempt (t=100) and after >=60s cooldown (t=160.5 -> 6th attempt) log errors.
                self.assertEqual(logged_flags, [True, False, False, False, False, True])

                # Once directory is emptied and backoff expires, removal finishes and clears state.
                (wt_root / "precious.txt").unlink()
                s_ok = watch_once(env.paths, interval=1.0, state=state, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
                self.assertEqual(s_ok["removed"], [wt_norm])
                self.assertNotIn(wt_norm, state.removal_backoff)
                self.assertNotIn(wt_norm, state.removal_attempts)
                self.assertNotIn(wt_norm, state.removal_error_logged)

    def test_watch_once_skips_invalid_or_mismatched_receipt_id_without_creating_lock(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root)
            config = env.make_config(repo)
            bad_cases = [
                ("bad-nonhex.json", {"id": "not-16-hex-id!!", "root": str(env.root / "w1"), "repoRoot": config["repoRoot"], "phase": "mounted"}),
                ("bad-upper.json", {"id": "0123456789ABCDEF", "root": str(env.root / "w2"), "repoRoot": config["repoRoot"], "phase": "mounted"}),
                ("bad-trav.json", {"id": "../evil", "root": str(env.root / "w3"), "repoRoot": config["repoRoot"], "phase": "mounted"}),
                ("fedcba9876543210.json", {"id": "0123456789abcdef", "root": str(env.root / "w4"), "repoRoot": config["repoRoot"], "phase": "removing_root"}),
            ]
            for fname, payload in bad_cases:
                (env.paths.receipts / fname).write_text(json.dumps(payload), encoding="utf-8")

            s = watch_once(env.paths, state=WatchState(), lfs_factory=lambda _c: None, mounts_provider=lambda: {})
            self.assertEqual(s["errors"], [])
            self.assertEqual(len(s["skipped"]), len(bad_cases))
            self.assertEqual(list(env.paths.locks.glob("worktree-*.lock")), [])


if __name__ == "__main__":
    unittest.main()
