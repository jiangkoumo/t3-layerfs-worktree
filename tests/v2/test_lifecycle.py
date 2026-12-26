"""Unit tests for t3_lfs_worktree.lifecycle using FakeLayerFS and isolated temp git/state envs."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from t3_lfs_worktree import config as cfg_mod
from t3_lfs_worktree import external_dirs as ext_mod
from t3_lfs_worktree import git_ops as git_mod
from t3_lfs_worktree import layerfs as lfs_mod
from t3_lfs_worktree import lifecycle as lc
from t3_lfs_worktree.contracts import BaselineSeed
from t3_lfs_worktree.errors import AppError, Refusal
from tests.v2.fakes import FakeLayerFS, TempStateEnv, make_temp_git_repo

_SYMLINK_PREFIX = "__SYMLINK__:"


class MountingFakeLayerFS(FakeLayerFS):
    """FakeLayerFS that tracks active OS mounts and simulates mount/commit/unmount on temp dirs."""

    def __init__(self, *, home: str, initial_workspaces_capacity: int = 16) -> None:
        super().__init__(
            home=home,
            initial_workspaces_capacity=initial_workspaces_capacity,
            materialize_mounts=False,
        )
        self.active_mounts: dict[str, dict[str, str]] = {}
        self.pre_branch_fork_hook: Any = None
        self.branch_ids: dict[tuple[str, str], str] = {}

    def mounts_provider(self) -> dict[str, dict[str, str]]:
        return dict(self.active_mounts)

    def _mount_entry(self, ws_name: str) -> dict[str, str]:
        if cfg_mod.is_macos():
            return {"kind": "nfs", "source": f"127.0.0.1:/{ws_name}"}
        return {"kind": "fuse", "source": "layerfs"}

    def _populate_mount(self, path: str, files: dict[str, str]) -> None:
        os.makedirs(path, exist_ok=True)
        for rel, content in files.items():
            dest = Path(path) / rel.lstrip("/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(dest):
                if dest.is_dir() and not dest.is_symlink():
                    shutil.rmtree(dest)
                else:
                    dest.unlink()
            if isinstance(content, str) and content.startswith(_SYMLINK_PREFIX):
                os.symlink(content[len(_SYMLINK_PREFIX):], dest)
            else:
                dest.write_text(content, encoding="utf-8")

    def _clear_mount_contents(self, path: str) -> None:
        if not os.path.isdir(path) or os.path.islink(path):
            return
        with os.scandir(path) as entries:
            for entry in list(entries):
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path)
                else:
                    os.unlink(entry.path)

    def _scan_mount_to_files(self, path: str) -> dict[str, str]:
        out: dict[str, str] = {}
        if not os.path.isdir(path):
            return out
        for cur_root, dirnames, filenames in os.walk(path, followlinks=False):
            # Preserve symlinked directories as symlink entries and don't descend into them
            keep_dirs = []
            for d in dirnames:
                full = os.path.join(cur_root, d)
                rel = "/" + os.path.relpath(full, path).replace(os.sep, "/")
                if os.path.islink(full):
                    out[rel] = _SYMLINK_PREFIX + os.readlink(full)
                else:
                    keep_dirs.append(d)
            dirnames[:] = keep_dirs
            for f in filenames:
                full = os.path.join(cur_root, f)
                rel = "/" + os.path.relpath(full, path).replace(os.sep, "/")
                if os.path.islink(full):
                    out[rel] = _SYMLINK_PREFIX + os.readlink(full)
                else:
                    out[rel] = Path(full).read_text(encoding="utf-8", errors="replace")
        return out

    def branch_get(self, project: str, branch: str) -> dict[str, Any] | None:
        res = super().branch_get(project, branch)
        if res is not None:
            bid = self.branch_ids.setdefault((project, branch), self._next_id(f"bid-{branch}")[:16])
            res["id"] = bid
        return res

    def branch_fork(self, project: str, name: str, from_branch: str = "main", *, at: str | None = None) -> dict[str, Any]:
        if self.pre_branch_fork_hook is not None:
            self.pre_branch_fork_hook(project, name, from_branch, at)
        res = super().branch_fork(project, name, from_branch, at=at)
        bid = self._next_id(f"bid-{name}")[:16]
        self.branch_ids[(project, name)] = bid
        res["id"] = bid
        return res

    def workspace_mount(self, project: str, branch: str, path: str, name: str, *, writeback: bool = False) -> dict[str, Any]:
        res = super().workspace_mount(project, branch, path, name, writeback=writeback)
        norm_path = cfg_mod.norm_abs(path)
        self._populate_mount(norm_path, self.projects[project]["branches"][branch]["files"])
        self.active_mounts[norm_path] = self._mount_entry(res["workspace"])
        return res

    def workspace_commit(self, workspace: str, message: str) -> dict[str, Any]:
        ws = self.workspaces.get(workspace)
        if ws is not None:
            br = self.projects[ws["project"]]["branches"][ws["branch"]]
            disk_files = self._scan_mount_to_files(ws["path"])
            if disk_files != br["files"]:
                # Replace branch files snapshot via dirty_files + deletions
                for removed in set(br["files"]) - set(disk_files):
                    br["files"].pop(removed, None)
                    ws["dirty_files"]["/__deleted_marker__"] = ""
                for k, v in disk_files.items():
                    if br["files"].get(k) != v:
                        ws["dirty_files"][k] = v
                ws["dirty_files"].pop("/__deleted_marker__", None)
                if not ws["dirty_files"] and disk_files != br["files"]:
                    # Pure deletion case
                    proj = self.projects[ws["project"]]
                    self._record("workspace_commit", workspace, message)
                    cid = self._new_commit(proj, ws["branch"], br["commit"], message, disk_files, via="workspace")
                    br["commit"] = cid
                    return {"commit": cid, "branch": ws["branch"], "message": message}
        return super().workspace_commit(workspace, message)

    def workspace_unmount(self, workspace: str, *, discard: bool = False) -> dict[str, Any]:
        ws = self.workspaces.get(workspace)
        path = ws["path"] if ws is not None else None
        res = super().workspace_unmount(workspace, discard=discard)
        if path is not None:
            self.active_mounts.pop(cfg_mod.norm_abs(path), None)
            self._clear_mount_contents(path)
        return res


def _fake_sync_runner(export_dir: str, mount_dir: str) -> list[dict[str, str]]:
    """Pure-Python clean tree mirror for FakeLayerFS tests (preserves .git if absent)."""
    for entry in list(os.scandir(mount_dir)):
        if entry.name == ".git":
            continue
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)
    for cur_root, dirs, files in os.walk(export_dir):
        rel_dir = os.path.relpath(cur_root, export_dir)
        dst_dir = mount_dir if rel_dir == "." else os.path.join(mount_dir, rel_dir)
        os.makedirs(dst_dir, exist_ok=True)
        for d in dirs:
            os.makedirs(os.path.join(dst_dir, d), exist_ok=True)
        for f in files:
            src = os.path.join(cur_root, f)
            dst = os.path.join(dst_dir, f)
            if os.path.islink(src):
                os.symlink(os.readlink(src), dst)
            else:
                shutil.copy2(src, dst)
    return []


class StaticBaselineProvider:
    def __init__(self, seed: BaselineSeed | None = None, *, raise_exc: Exception | None = None) -> None:
        self.seed = seed
        self.raise_exc = raise_exc
        self.calls: list[str] = []

    def resolve_for_create(self, config: dict[str, Any], base_commit: str) -> BaselineSeed | None:
        self.calls.append(base_commit)
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.seed


class TestLifecycleInitAndSync(unittest.TestCase):
    def test_init_repo_capacity_mac_defaults_reinit_preservation_and_t3_json(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="cargo-app", cargo=True)
            exclude_file = Path(git_mod.git_common_dir(str(repo))) / "info" / "exclude"
            exclude_file.parent.mkdir(parents=True, exist_ok=True)
            exclude_file.write_text("# user rule\n*.local\n", encoding="utf-8")

            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            with mock.patch("t3_lfs_worktree.external_dirs.is_macos", return_value=True):
                res = lc.init_repo(
                    str(repo), "dev/cargo-app", lfs=lfs, paths=env.paths,
                    mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
                )

            self.assertEqual(res["status"], "initialized")
            self.assertEqual(res["workspaceCapacity"], 64)
            self.assertEqual(res["externalDirs"], ["target"])
            self.assertFalse(res["keepBranchOnRemove"])
            self.assertEqual(lfs.machines[res["hostMachine"]]["workspaces"], 64)
            self.assertEqual(res["t3Json"]["state"], "written")

            t3_data = json.loads((repo / "t3.json").read_text(encoding="utf-8"))
            self.assertEqual(t3_data["worktreeLayout"]["create"], "t3-lfs-worktree create")
            self.assertEqual(t3_data["worktreeLayout"]["remove"], "t3-lfs-worktree remove")
            self.assertEqual(t3_data["scripts"][0]["command"], "t3-lfs-worktree settle")
            self.assertTrue(t3_data["scripts"][0]["runOnSettle"])

            exclude_text = exclude_file.read_text(encoding="utf-8")
            self.assertIn("*.local", exclude_text)
            self.assertIn("/target", exclude_text)
            self.assertIn("/t3.json", exclude_text)

            # Meta file written with gitCommit
            cfg, _ = cfg_mod.load_config(str(repo), paths=env.paths)
            meta = lc.load_meta(cfg)
            head_sha = git_mod.resolve_commit(str(repo), "main")
            self.assertEqual(meta["gitCommit"], head_sha)

            # Simulate user setting baselineCommand + keepBranchOnRemove + custom capacity before re-running init
            cfg["baselineCommand"] = "cargo build"
            cfg["workspaceCapacity"] = 96
            cfg["keepBranchOnRemove"] = True
            cfg["externalDirs"] = ["target", "web/dist"]
            cfg_mod.save_config(cfg, paths=env.paths)

            res2 = lc.init_repo(
                str(repo), "dev/cargo-app", lfs=lfs, paths=env.paths,
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            cfg_after, _ = cfg_mod.load_config(str(repo), paths=env.paths)
            self.assertEqual(cfg_after["baselineCommand"], "cargo build")
            self.assertEqual(cfg_after["workspaceCapacity"], 96)
            self.assertTrue(cfg_after["keepBranchOnRemove"])
            self.assertEqual(cfg_after["externalDirs"], ["target", "web/dist"])
            self.assertEqual(res2["t3Json"]["state"], "unchanged")
            self.assertEqual(lfs.machines[res2["hostMachine"]]["workspaces"], 96)
            # /t3.json not duplicated in exclude
            self.assertEqual(exclude_file.read_text(encoding="utf-8").count("/t3.json"), 1)

            # Explicit override on re-init updates only specified fields while preserving baselineCommand
            lc.init_repo(
                str(repo), "dev/cargo-app", external_dirs=["build"], workspace_capacity=128,
                keep_branch_on_remove=False, lfs=lfs, paths=env.paths,
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            cfg_override, _ = cfg_mod.load_config(str(repo), paths=env.paths)
            self.assertEqual(cfg_override["baselineCommand"], "cargo build")
            self.assertEqual(cfg_override["externalDirs"], ["build"])
            self.assertEqual(cfg_override["workspaceCapacity"], 128)
            self.assertFalse(cfg_override["keepBranchOnRemove"])

    def test_init_repo_protects_tracked_and_symlink_t3_json(self) -> None:
        with TempStateEnv() as env:
            # Tracked t3.json with custom content must never be modified
            repo_tracked = make_temp_git_repo(
                env.root, name="tracked-t3",
                files={"README.md": "hi\n", "t3.json": '{"custom": true}\n'},
            )
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            res = lc.init_repo(
                str(repo_tracked), "dev/tracked", lfs=lfs, paths=env.paths,
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            self.assertEqual(res["t3Json"]["state"], "skipped")
            self.assertEqual((repo_tracked / "t3.json").read_text(encoding="utf-8"), '{"custom": true}\n')

            # Symlink t3.json must never be modified
            repo_link = make_temp_git_repo(env.root, name="link-t3")
            target_json = env.root / "external-t3.json"
            target_json.write_text('{"linked": true}\n', encoding="utf-8")
            os.symlink(str(target_json), str(repo_link / "t3.json"))
            res_link = lc.init_repo(
                str(repo_link), "dev/linked", lfs=lfs, paths=env.paths,
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            self.assertEqual(res_link["t3Json"]["state"], "skipped")
            self.assertTrue(os.path.islink(repo_link / "t3.json"))
            self.assertEqual(target_json.read_text(encoding="utf-8"), '{"linked": true}\n')

    def test_sync_main_locked_publishes_cleans_temp_branch_and_mirror_enforces_rsync_timeouts(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="sync-repo", files={"a.txt": "v1\n"})
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            lc.init_repo(
                str(repo), "dev/sync", lfs=lfs, paths=env.paths,
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            cfg, _ = cfg_mod.load_config(str(repo), paths=env.paths)

            # Advance git main
            (repo / "a.txt").write_text("v2\n", encoding="utf-8")
            git_mod.run_git(str(repo), ["add", "a.txt"])
            git_mod.run_git(str(repo), ["commit", "-m", "v2"])
            new_sha = git_mod.resolve_commit(str(repo), "main")

            out = lc.sync_main_locked(cfg, lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual(out["status"], "synced")
            self.assertEqual(out["gitCommit"], new_sha)
            self.assertEqual(lfs.file_read("dev/sync", "main", "/a.txt")["content"], "v2\n")
            # Temp sync branch & journal cleaned up
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/sync")], ["main"])
            self.assertFalse(cfg_mod.journal_file(cfg).exists())

            # Re-sync is unchanged
            out2 = lc.sync_main_locked(cfg, lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual(out2["status"], "unchanged")

            # Verify mirror_clean_tree passes --timeout=120 and subprocess timeout=600.0
            exp_dir = env.root / "exp"
            mnt_dir = env.root / "mnt"
            exp_dir.mkdir(); mnt_dir.mkdir()
            (exp_dir / "f.txt").write_text("hello\n", encoding="utf-8")
            captured: dict[str, Any] = {}

            def fake_subproc_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                captured["cmd"] = cmd
                captured["timeout"] = kwargs.get("timeout")
                shutil.copyfile(exp_dir / "f.txt", mnt_dir / "f.txt")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with mock.patch("t3_lfs_worktree.lifecycle.gnu_rsync_command", return_value="/usr/local/bin/rsync"), \
                 mock.patch("t3_lfs_worktree.lifecycle.subprocess.run", side_effect=fake_subproc_run):
                lc.mirror_clean_tree(str(exp_dir), str(mnt_dir))
            self.assertIn("--timeout=120", captured["cmd"])
            self.assertIn("--exclude=/.git", captured["cmd"])
            self.assertEqual(captured["timeout"], 600.0)

            with mock.patch("t3_lfs_worktree.lifecycle.gnu_rsync_command", return_value="/usr/local/bin/rsync"), \
                 mock.patch("t3_lfs_worktree.lifecycle.subprocess.run", side_effect=subprocess.TimeoutExpired(["rsync"], 600.0)):
                with self.assertRaisesRegex(AppError, "timed out"):
                    lc.mirror_clean_tree(str(exp_dir), str(mnt_dir))

    def test_init_repo_merges_existing_t3_json_detects_conflict_and_non_cargo_defaults_empty(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="plain-repo", cargo=False)
            (repo / "t3.json").write_text(
                json.dumps({"scripts": [{"name": "Test", "command": "pytest"}]}, indent=2) + "\n",
                encoding="utf-8",
            )
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            with mock.patch("t3_lfs_worktree.external_dirs.is_macos", return_value=True):
                res = lc.init_repo(
                    str(repo), "dev/plain", lfs=lfs, paths=env.paths,
                    mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
                )
            self.assertEqual(res["externalDirs"], [])
            self.assertEqual(res["t3Json"]["state"], "merged")
            merged = json.loads((repo / "t3.json").read_text(encoding="utf-8"))
            self.assertEqual(len(merged["scripts"]), 2)
            self.assertEqual(merged["scripts"][0]["command"], "pytest")
            self.assertEqual(merged["scripts"][1]["command"], "t3-lfs-worktree settle")

            # Conflict in existing untracked worktreeLayout is never overwritten
            repo_bad = make_temp_git_repo(env.root, name="conflict-t3", cargo=False)
            (repo_bad / "t3.json").write_text('{"worktreeLayout": {"create": "other-tool"}}\n', encoding="utf-8")
            res_bad = lc.init_repo(
                str(repo_bad), "dev/conflict", lfs=lfs, paths=env.paths,
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            self.assertEqual(res_bad["t3Json"]["state"], "skipped")
            self.assertEqual((repo_bad / "t3.json").read_text(encoding="utf-8"), '{"worktreeLayout": {"create": "other-tool"}}\n')

    def test_sync_main_failure_cleans_temp_branch_and_recovers_interrupted_publish_journal(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="sync-fail", files={"a.txt": "v1\n"})
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            lc.init_repo(
                str(repo), "dev/sfail", lfs=lfs, paths=env.paths,
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            cfg, _ = cfg_mod.load_config(str(repo), paths=env.paths)

            (repo / "a.txt").write_text("v2\n", encoding="utf-8")
            git_mod.run_git(str(repo), ["add", "a.txt"])
            git_mod.run_git(str(repo), ["commit", "-m", "v2"])

            def failing_runner(_exp: str, _mnt: str) -> list[dict[str, str]]:
                raise AppError("injected sync failure")

            with self.assertRaisesRegex(AppError, "injected sync failure"):
                lc.sync_main_locked(cfg, lfs, mounts_provider=lfs.mounts_provider, sync_runner=failing_runner)

            # Temp branch, mount, and journal all cleaned on failure
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/sfail")], ["main"])
            self.assertEqual(lfs.workspaces, {})
            self.assertFalse(cfg_mod.journal_file(cfg).exists())

            # Simulate an interrupted journal at phase="publishing" (post-publish crash: server committed publish
            # before journal moved to "published" / meta updated) -> next sync verifies via commit_get and finalizes.
            temp_br = "sync-recover-test"
            main_head = lfs.branch_get("dev/sfail", "main")["commit"]
            lfs.branch_fork("dev/sfail", temp_br, "main")
            lfs.file_write("dev/sfail", temp_br, "/a.txt", "v2\n", "staged sync")
            lfs.branch_publish("dev/sfail", temp_br, expected=main_head)
            tmp_dir = env.paths.tmp / "tsync-rec"
            tmp_dir.mkdir()
            cfg_mod.atomic_write_json(cfg_mod.journal_file(cfg), {
                "version": 2, "repoRoot": cfg["repoRoot"], "lfsProject": "dev/sfail",
                "baseRef": "main", "oldMainCommit": main_head,
                "targetGitCommit": git_mod.resolve_commit(str(repo), "main"),
                "tempBranch": temp_br, "tempPath": str(tmp_dir),
                "directory": {"dev": os.lstat(tmp_dir).st_dev, "ino": os.lstat(tmp_dir).st_ino},
                "tempWorkspaceName": "sync-rec", "phase": "publishing",
            })
            rec_out = lc.sync_main_locked(cfg, lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual(rec_out["status"], "unchanged")
            self.assertEqual(rec_out["recovered"]["status"], "synced")
            self.assertEqual(lfs.file_read("dev/sfail", "main", "/a.txt")["content"], "v2\n")
            self.assertFalse(cfg_mod.journal_file(cfg).exists())
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/sfail")], ["main"])


class TestLifecycleCreateSettleRemoveAndActions(unittest.TestCase):
    def _init_repo(self, env: TempStateEnv, name: str = "app", *, cargo: bool = True, external_dirs: list[str] | None = None, lfs: MountingFakeLayerFS | None = None) -> tuple[Path, dict[str, Any], MountingFakeLayerFS]:
        repo = make_temp_git_repo(env.root, name=name, cargo=cargo, files={"README.md": "v1\n", "src/lib.rs": "pub fn f() -> i32 { 1 }\n"})
        client = lfs or MountingFakeLayerFS(home=str(env.root / "lfs-home"))
        ext = external_dirs if external_dirs is not None else (["target"] if cargo else [])
        lc.init_repo(
            str(repo), f"dev/{name}", external_dirs=ext, lfs=client, paths=env.paths,
            mounts_provider=client.mounts_provider, sync_runner=_fake_sync_runner,
        )
        cfg, _ = cfg_mod.load_config(str(repo), paths=env.paths)
        return repo, cfg, client

    def test_create_persists_preparing_before_fork_tombstone_retry_and_idempotency(self) -> None:
        with TempStateEnv() as env:
            repo, cfg, lfs = self._init_repo(env)
            wt_root = env.root / "wt-1"
            root_id = cfg_mod.path_id(cfg_mod.norm_abs(str(wt_root)))

            # Verify preparing receipt is written BEFORE branch_fork runs
            seen_preparing: list[tuple[str, str | None, str | None]] = []

            def check_before_fork(project: str, name: str, from_branch: str, at: str | None) -> None:
                rec = cfg_mod.load_receipt(cfg, str(wt_root))
                seen_preparing.append((name, rec.get("phase") if rec else None, rec.get("lfsBranch") if rec else None))

            lfs.pre_branch_fork_hook = check_before_fork
            res = lc.create_layout(
                cfg, lfs, str(wt_root), "feat/one",
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            self.assertEqual(res["status"], "mounted")
            self.assertEqual(res["lfsBranch"], f"t3-{root_id}")
            self.assertEqual(seen_preparing, [(f"t3-{root_id}", "preparing", f"t3-{root_id}")])

            # Post-mount checks: git status clean (index refreshed), external link created, admin unlocked, HEAD recorded
            status_out = git_mod.git_stdout(str(wt_root), ["status", "--porcelain"])
            self.assertEqual(status_out, "")
            self.assertTrue(os.path.islink(wt_root / "target"))
            rec = cfg_mod.load_receipt(cfg, str(wt_root))
            assert rec is not None
            self.assertEqual(rec["lastSnapshotGitHead"], git_mod.resolve_commit(str(repo), "main"))
            self.assertFalse(rec["adminLocked"])
            self.assertIsNone(git_mod.read_admin_lock_reason(rec["gitAdmin"]))

            # Idempotent retry returns already-mounted without forking a second branch
            lfs.pre_branch_fork_hook = None
            res_again = lc.create_layout(
                cfg, lfs, str(wt_root), "feat/one",
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            self.assertEqual(res_again["status"], "already-mounted")
            self.assertFalse(res_again["branchCreated"])

            # Remove default (discard + branch_remove -> creates tombstone for t3-<id>)
            rm = lc.remove_layout_root(cfg, lfs, str(wt_root), mounts_provider=lfs.mounts_provider)
            self.assertEqual(rm["status"], "removed")
            self.assertTrue(rm["branchRemoved"])
            self.assertTrue(rm["externalDirsRemoved"])
            self.assertIn(f"t3-{root_id}", lfs.projects["dev/app"]["tombstones"])

            # Re-create at SAME path hits tombstone and automatically retries t3-<id>-2, updating preparing receipt first!
            seen_preparing.clear()
            lfs.pre_branch_fork_hook = check_before_fork
            res2 = lc.create_layout(
                cfg, lfs, str(wt_root), "feat/two",
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            self.assertEqual(res2["status"], "mounted")
            self.assertEqual(res2["lfsBranch"], f"t3-{root_id}-2")
            self.assertEqual(seen_preparing, [
                (f"t3-{root_id}", "preparing", f"t3-{root_id}"),
                (f"t3-{root_id}-2", "preparing", f"t3-{root_id}-2"),
            ])

    def test_create_with_linux_layerfs_baseline_and_diff_overlay(self) -> None:
        with TempStateEnv() as env:
            repo, cfg, lfs = self._init_repo(env, cargo=False, external_dirs=[])
            base_sha = git_mod.resolve_commit(str(repo), "main")

            # Prepare a Linux LayerFS baseline branch with precompiled target/artifact.rlib
            base_br = lfs.branch_fork("dev/app", "baseline-linux", "main")
            lfs.file_write("dev/app", "baseline-linux", "/target/artifact.rlib", "PREBUILT", "baseline build")
            base_br_info = lfs.branch_get("dev/app", "baseline-linux")
            assert base_br_info is not None

            # Advance git main with a modified file and a deleted file
            (repo / "src" / "lib.rs").write_text("pub fn f() -> i32 { 2 }\n", encoding="utf-8")
            (repo / "README.md").unlink()
            git_mod.run_git(str(repo), ["add", "-A"])
            git_mod.run_git(str(repo), ["commit", "-m", "update source"])

            provider = StaticBaselineProvider(
                BaselineSeed(kind="layerfs_branch", git_commit=base_sha, branch="baseline-linux", branch_id=base_br_info["id"])
            )
            wt_root = env.root / "wt-linux-base"
            res = lc.create_layout(
                cfg, lfs, str(wt_root), "feat/linux-base",
                baseline_provider=provider, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            self.assertEqual(res["status"], "mounted")
            # Prebuilt artifact preserved, tracked source updated, removed file deleted!
            self.assertEqual((wt_root / "target" / "artifact.rlib").read_text(encoding="utf-8"), "PREBUILT")
            self.assertEqual((wt_root / "src" / "lib.rs").read_text(encoding="utf-8"), "pub fn f() -> i32 { 2 }\n")
            self.assertFalse((wt_root / "README.md").exists())

            # Mismatched branch_id falls back cleanly to main without blocking create
            bad_provider = StaticBaselineProvider(
                BaselineSeed(kind="layerfs_branch", git_commit=base_sha, branch="baseline-linux", branch_id="wrong-id")
            )
            wt_fallback = env.root / "wt-fallback"
            res_fb = lc.create_layout(
                cfg, lfs, str(wt_fallback), "feat/fallback",
                baseline_provider=bad_provider, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            self.assertEqual(res_fb["status"], "mounted")
            self.assertFalse((wt_fallback / "target" / "artifact.rlib").exists())

    def test_create_with_mac_apfs_dir_cow_seed(self) -> None:
        with TempStateEnv() as env:
            repo, cfg, lfs = self._init_repo(env, cargo=True, external_dirs=["target"])
            seed_target = env.root / "apfs-baseline-target"
            (seed_target / "debug").mkdir(parents=True)
            (seed_target / "debug" / "demo.o").write_text("OBJECT-BYTES", encoding="utf-8")

            provider = StaticBaselineProvider(
                BaselineSeed(
                    kind="apfs_dir",
                    git_commit=git_mod.resolve_commit(str(repo), "main"),
                    external_seeds={"target": str(seed_target)},
                )
            )
            wt_root = env.root / "wt-mac-cow"
            res = lc.create_layout(
                cfg, lfs, str(wt_root), "feat/mac-cow",
                baseline_provider=provider, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            self.assertEqual(res["status"], "mounted")
            self.assertTrue(os.path.islink(wt_root / "target"))
            self.assertEqual((wt_root / "target" / "debug" / "demo.o").read_text(encoding="utf-8"), "OBJECT-BYTES")
            # Editing worktree's target does NOT mutate the baseline seed dir
            (wt_root / "target" / "debug" / "demo.o").write_text("MODIFIED", encoding="utf-8")
            self.assertEqual((seed_target / "debug" / "demo.o").read_text(encoding="utf-8"), "OBJECT-BYTES")

    def test_create_failure_rolls_back_branch_git_admin_and_external_dirs(self) -> None:
        with TempStateEnv() as env:
            repo, cfg, lfs = self._init_repo(env, cargo=True, external_dirs=["target"])
            wt_root = env.root / "wt-fail"
            lfs.fail_next("workspace_mount", Refusal(["workspace", "mount"], "LimitExceeded", "full"))

            with self.assertRaises(Refusal):
                lc.create_layout(
                    cfg, lfs, str(wt_root), "feat/fail-clean",
                    mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
                )

            self.assertIsNone(cfg_mod.load_receipt(cfg, str(wt_root)))
            self.assertFalse(wt_root.exists())
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/app")], ["main"])
            self.assertIsNone(git_mod.find_worktree_admin(str(repo), str(wt_root)))
            self.assertNotEqual(
                git_mod.run_git(str(repo), ["show-ref", "--verify", "--quiet", "refs/heads/feat/fail-clean"], check=False).returncode,
                0,
            )

    def test_settle_and_snapshot_commit_only_never_unmount_and_preserve_real_dir_conflict(self) -> None:
        with TempStateEnv() as env:
            repo, cfg, lfs = self._init_repo(env, cargo=True, external_dirs=["target"])
            wt_root = env.root / "wt-settle"
            lc.create_layout(
                cfg, lfs, str(wt_root), "feat/settle",
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )

            # Make a git commit inside the worktree
            (wt_root / "src" / "lib.rs").write_text("pub fn f() -> i32 { 42 }\n", encoding="utf-8")
            git_mod.run_git(str(wt_root), ["add", "src/lib.rs"])
            git_mod.run_git(str(wt_root), ["commit", "-m", "answer"])
            new_head = git_mod.git_stdout(str(wt_root), ["rev-parse", "HEAD"])

            # Delete external symlink to verify settle repairs it automatically
            os.unlink(wt_root / "target")
            self.assertFalse(os.path.lexists(wt_root / "target"))

            settle_res = lc.settle_layout(cfg, lfs, str(wt_root), mounts_provider=lfs.mounts_provider)
            self.assertEqual(settle_res["status"], "snapshotted")
            self.assertEqual(settle_res["gitHead"], new_head)
            self.assertTrue(os.path.islink(wt_root / "target"))
            # Never unmounted, never wrote releasePending
            self.assertIn(cfg_mod.norm_abs(str(wt_root)), lfs.active_mounts)
            self.assertFalse(any(call[0] == "workspace_unmount" for call in lfs.calls))
            rec = cfg_mod.load_receipt(cfg, str(wt_root))
            assert rec is not None
            self.assertEqual(rec["lastSnapshotGitHead"], new_head)
            self.assertNotIn("releasePending", rec)
            # Commit message contains gitHead=<sha>
            commits = lfs.commit_list("dev/app", rec["lfsBranch"])["items"]
            self.assertIn(f"gitHead={new_head}", commits[0]["message"])
            self.assertIn("T3 settle snapshot", commits[0]["message"])

            # Replace symlink with a real directory -> snapshot warns and NEVER deletes it
            os.unlink(wt_root / "target")
            (wt_root / "target").mkdir()
            (wt_root / "target" / "keep.txt").write_text("DO-NOT-DELETE", encoding="utf-8")
            snap_res = lc.snapshot_layout(cfg, lfs, str(wt_root), mounts_provider=lfs.mounts_provider)
            self.assertEqual(snap_res["status"], "snapshotted")
            self.assertEqual(snap_res["externalLinks"][0]["status"], "real_dir_conflict")
            self.assertEqual((wt_root / "target" / "keep.txt").read_text(encoding="utf-8"), "DO-NOT-DELETE")

            # Unmanaged path returns skipped
            unmanaged = env.root / "not-managed"
            unmanaged.mkdir()
            self.assertEqual(lc.settle_layout(cfg, lfs, str(unmanaged), mounts_provider=lfs.mounts_provider)["status"], "skipped")

    def test_remove_keep_branch_vs_default_and_multi_repo_plan_and_nested_rejection(self) -> None:
        with TempStateEnv() as env:
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            repo_a, cfg_a, _ = self._init_repo(env, name="repo-a", cargo=True, external_dirs=["target"], lfs=lfs)
            repo_b, cfg_b, _ = self._init_repo(env, name="repo-b", cargo=False, external_dirs=[], lfs=lfs)

            # Reject nested layout plan
            nested_plan = {
                "taskRoot": str(env.root / "task-nested"),
                "branch": "feat/nested",
                "targets": [
                    {"config": cfg_a, "worktreePath": str(env.root / "task-nested" / "a")},
                    {"config": cfg_b, "worktreePath": str(env.root / "task-nested" / "a" / "b")},
                ],
            }
            with self.assertRaisesRegex(AppError, "nested multi-repository layout"):
                lc.create_layout_plan(nested_plan, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)

            # Multi-repo plan create + settle_layouts + remove_layout_plan
            task_root = env.root / "task-multi"
            plan = lc.resolve_layout_plan(
                {
                    "taskRoot": str(task_root),
                    "taskProjectPath": str(task_root / "repo-a"),
                    "branch": "feat/multi",
                    "targets": [
                        {"repositoryPath": str(repo_a), "worktreePath": str(task_root / "repo-a")},
                        {"repositoryPath": str(repo_b), "worktreePath": str(task_root / "sub" / "repo-b")},
                    ],
                },
                paths=env.paths,
            )
            created = lc.create_layout_plan(plan, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual(created["status"], "mounted")
            self.assertEqual(len(created["repositories"]), 2)

            settled = lc.settle_layouts(str(task_root), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertEqual(settled["status"], "snapshotted")
            self.assertEqual(len(settled["results"]), 2)

            removed = lc.remove_layout_plan(plan, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertEqual(removed["status"], "removed")
            self.assertFalse(task_root.exists())

            # keepBranchOnRemove=True commits first, unmounts without discard, keeps branch
            cfg_a["keepBranchOnRemove"] = True
            cfg_mod.save_config(cfg_a, paths=env.paths)
            wt_keep = env.root / "wt-keep"
            lc.create_layout(cfg_a, lfs, str(wt_keep), "feat/keep", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            (wt_keep / "notes.txt").write_text("preserve me\n", encoding="utf-8")
            rec_before = cfg_mod.load_receipt(cfg_a, str(wt_keep))
            assert rec_before is not None
            ext_dir_path = Path(ext_mod.external_worktree_dir(cfg_a, rec_before))
            self.assertTrue(ext_dir_path.is_dir())

            rm_keep = lc.remove_layout_root(cfg_a, lfs, str(wt_keep), mounts_provider=lfs.mounts_provider)
            self.assertEqual(rm_keep["status"], "removed")
            self.assertFalse(rm_keep["branchRemoved"])
            self.assertTrue(rm_keep["branchKept"])
            self.assertTrue(rm_keep["externalDirsRemoved"])
            self.assertFalse(ext_dir_path.exists())
            # Branch still exists and has the committed notes.txt!
            self.assertIsNotNone(lfs.branch_get("dev/repo-a", rec_before["lfsBranch"]))
            self.assertEqual(lfs.file_read("dev/repo-a", rec_before["lfsBranch"], "/notes.txt")["content"], "preserve me\n")

            # Absent remove cleans up stale locked git admin
            absent_res = lc.remove_layout_root(cfg_a, lfs, str(wt_keep), mounts_provider=lfs.mounts_provider)
            self.assertEqual(absent_res["status"], "absent")

    def test_history_restore_rewrites_external_symlink_and_fork_snapshot_isolates_apfs_dir(self) -> None:
        with TempStateEnv() as env:
            repo, cfg, lfs = self._init_repo(env, cargo=True, external_dirs=["target"])
            wt_src = env.root / "wt-src"
            lc.create_layout(cfg, lfs, str(wt_src), "feat/actions", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            src_rec = cfg_mod.load_receipt(cfg, str(wt_src))
            assert src_rec is not None
            src_target_dir = ext_mod.external_target_path(cfg, src_rec, "target")
            (Path(src_target_dir) / "src.o").write_text("SRC-BUILD", encoding="utf-8")

            # Commit v1 snapshot (captures target symlink pointing to src_target_dir)
            (wt_src / "README.md").write_text("state-v1\n", encoding="utf-8")
            snap1 = lc.snapshot_layout(cfg, lfs, str(wt_src), mounts_provider=lfs.mounts_provider)
            cid_v1 = snap1["commit"]

            # Commit v2 snapshot
            (wt_src / "README.md").write_text("state-v2\n", encoding="utf-8")
            snap2 = lc.snapshot_layout(cfg, lfs, str(wt_src), mounts_provider=lfs.mounts_provider)
            cid_v2 = snap2["commit"]
            self.assertNotEqual(cid_v1, cid_v2)

            # history_layout lists newest commits
            hist = lc.history_layout(cfg, lfs, str(wt_src), limit=10)
            self.assertEqual(hist["status"], "ok")
            commit_ids = [c["commit"] for c in hist["commits"]]
            self.assertIn(cid_v1, commit_ids)
            self.assertIn(cid_v2, commit_ids)
            self.assertLess(commit_ids.index(cid_v2), commit_ids.index(cid_v1))

            # Simulate a poisoned symlink in cid_v1 snapshot pointing at some alien dir
            lfs.projects["dev/app"]["commits"][cid_v1]["files"]["/target"] = _SYMLINK_PREFIX + "/tmp/alien-other-wt/target"

            # restore_layout back to cid_v1: takes safety snapshot, forks -2 branch, rewrites symlink back to own APFS dir!
            (wt_src / "README.md").write_text("unsaved-v3\n", encoding="utf-8")
            restored = lc.restore_layout(cfg, lfs, cid_v1, str(wt_src), mounts_provider=lfs.mounts_provider)
            self.assertEqual(restored["status"], "restored")
            self.assertEqual(restored["restoredCommit"], cid_v1)
            self.assertIsNotNone(restored["safetyCommit"])
            self.assertEqual(restored["lfsBranch"], f"{src_rec['lfsBranch']}-2")
            self.assertEqual((wt_src / "README.md").read_text(encoding="utf-8"), "state-v1\n")
            self.assertEqual(os.readlink(wt_src / "target"), src_target_dir)
            self.assertEqual(restored["externalLinks"][0]["status"], "relinked")

            # fork_snapshot_layout creates independent worktree with its OWN isolated APFS target directory!
            wt_fork = env.root / "wt-fork"
            forked = lc.fork_snapshot_layout(
                cfg, lfs, cid_v1, str(wt_fork), source_path=str(wt_src), git_branch="feat/forked",
                mounts_provider=lfs.mounts_provider,
            )
            self.assertEqual(forked["status"], "forked")
            self.assertEqual((wt_fork / "README.md").read_text(encoding="utf-8"), "state-v1\n")
            fork_rec = cfg_mod.load_receipt(cfg, str(wt_fork))
            assert fork_rec is not None
            fork_target_dir = ext_mod.external_target_path(cfg, fork_rec, "target")
            self.assertNotEqual(fork_target_dir, src_target_dir)
            self.assertEqual(os.readlink(wt_fork / "target"), fork_target_dir)
            # Writing into forked worktree's target does NOT pollute source worktree's target!
            (wt_fork / "target" / "fork.o").write_text("FORK-ONLY", encoding="utf-8")
            self.assertFalse((Path(src_target_dir) / "fork.o").exists())
            self.assertFalse((Path(fork_target_dir) / "src.o").exists())

            # restore(..., discard=True) skips safety commit and works from a subdirectory
            (wt_src / "README.md").write_text("throw-away\n", encoding="utf-8")
            src_sub = wt_src / "src"
            disc_res = lc.restore_layout(cfg, lfs, cid_v1, str(src_sub), discard=True, mounts_provider=lfs.mounts_provider)
            self.assertEqual(disc_res["status"], "restored")
            self.assertIsNone(disc_res["safetyCommit"])
            self.assertEqual((wt_src / "README.md").read_text(encoding="utf-8"), "state-v1\n")

    def test_env_multi_repo_plan_partial_rollback_non_main_start_ref_and_maintenance_guard(self) -> None:
        with TempStateEnv() as env:
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))
            ws_dir = env.root / "workspace"
            ws_dir.mkdir()
            repo_a = make_temp_git_repo(ws_dir, name="svc-a", cargo=False, files={"a.txt": "main-a\n"})
            repo_b = make_temp_git_repo(ws_dir, name="svc-b", cargo=False, files={"b.txt": "main-b\n"})
            lc.init_repo(str(repo_a), "dev/svc-a", external_dirs=[], lfs=lfs, paths=env.paths, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            lc.init_repo(str(repo_b), "dev/svc-b", external_dirs=[], lfs=lfs, paths=env.paths, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            cfg_a, _ = cfg_mod.load_config(str(repo_a), paths=env.paths)

            # Resolve multi-repo layout plan from T3_WORKTREE_* env vars
            task_root = env.root / "t3-task-env"
            env_vars = {
                "T3_WORKTREE_ROOT": str(task_root),
                "T3_WORKTREE_PROJECT_PATH": str(task_root / "svc-a"),
                "T3_PROJECT_ROOT": str(repo_a),
                "T3_WORKTREE_REPOSITORIES": f"{repo_a}\n{repo_b}\n",
                "T3_WORKTREE_BRANCH": "feat/env-multi",
            }
            with mock.patch.dict(os.environ, env_vars, clear=False):
                plan = lc.resolve_layout_plan(paths=env.paths)
            self.assertEqual(len(plan["targets"]), 2)
            self.assertEqual({t["worktreePath"] for t in plan["targets"]}, {cfg_mod.norm_abs(str(task_root / "svc-a")), cfg_mod.norm_abs(str(task_root / "svc-b"))})

            # Partial rollback: 1st repo mounts, 2nd repo fails mount -> 1st repo rolled back cleanly
            orig_mount = lfs.workspace_mount
            mount_calls = {"n": 0}

            def fail_second_mount(project: str, branch: str, path: str, name: str, *, writeback: bool = False) -> dict[str, Any]:
                mount_calls["n"] += 1
                if mount_calls["n"] == 2:
                    raise Refusal(["workspace", "mount"], "LimitExceeded", "second repo full")
                return orig_mount(project, branch, path, name, writeback=writeback)

            with mock.patch.object(lfs, "workspace_mount", side_effect=fail_second_mount):
                with self.assertRaises(Refusal):
                    lc.create_layout_plan(plan, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertIsNone(cfg_mod.load_receipt(cfg_a, str(task_root / "svc-a")))
            self.assertEqual(lfs.workspaces, {})

            # Non-main start_ref syncs branch tree + raising baseline provider falls back to main
            git_mod.run_git(str(repo_a), ["checkout", "-b", "release-v2"])
            (repo_a / "a.txt").write_text("release-a\n", encoding="utf-8")
            git_mod.run_git(str(repo_a), ["add", "a.txt"])
            git_mod.run_git(str(repo_a), ["commit", "-m", "release v2"])
            git_mod.run_git(str(repo_a), ["checkout", "main"])

            wt_rel = env.root / "wt-release"
            res_rel = lc.create_layout(
                cfg_a, lfs, str(wt_rel), "feat/from-rel", "release-v2",
                baseline_provider=StaticBaselineProvider(raise_exc=RuntimeError("boom")),
                mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            self.assertEqual(res_rel["status"], "mounted")
            self.assertEqual((wt_rel / "a.txt").read_text(encoding="utf-8"), "release-a\n")

            # Maintenance active blocks settle / remove / restore / create
            assert env.paths is not None
            cfg_mod.write_maintenance(env.paths, {"id": "upg-1", "planFile": str(env.root / "plan.json"), "phase": "backup", "status": "running", "operation": "upgrade"})
            try:
                from t3_lfs_worktree.errors import MaintenanceActiveError
                with self.assertRaises(MaintenanceActiveError):
                    lc.settle_layout(cfg_a, lfs, str(wt_rel), mounts_provider=lfs.mounts_provider)
                with self.assertRaises(MaintenanceActiveError):
                    lc.remove_layout_root(cfg_a, lfs, str(wt_rel), mounts_provider=lfs.mounts_provider)
            finally:
                cfg_mod.clear_maintenance(env.paths, "upg-1")

            # Absent remove cleans up a stale ADMIN_LOCK_CREATE git admin
            orphan_wt = env.root / "wt-orphan-admin"
            admin_dir, _ = git_mod.ensure_git_admin(cfg_a, str(orphan_wt), "feat/orphan", "main")
            self.assertEqual(git_mod.read_admin_lock_reason(admin_dir), cfg_mod.ADMIN_LOCK_CREATE)
            abs_out = lc.remove_layout_root(cfg_a, lfs, str(orphan_wt), mounts_provider=lfs.mounts_provider)
            self.assertEqual(abs_out["status"], "absent")
            self.assertTrue(abs_out.get("cleanedAdmin"))
            self.assertFalse(os.path.exists(admin_dir))

    def test_l1_restore_rollback_remounts_old_branch_and_handles_double_failure(self) -> None:
        # Scenario A: new branch mount fails after old unmount -> old branch remounted, symlink rewritten, orphan cleaned
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="l1a", cargo=True, external_dirs=["target"])
            wt = env.root / "wt-l1a"
            lc.create_layout(cfg, lfs, str(wt), "feat/l1a", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            rec0 = cfg_mod.load_receipt(cfg, str(wt))
            assert rec0 is not None
            old_branch = rec0["lfsBranch"]
            own_target = ext_mod.external_target_path(cfg, rec0, "target")
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]
            (wt / "README.md").write_text("unsaved-change\n", encoding="utf-8")

            orig_mount = lfs.workspace_mount

            def fail_new_mount(project: str, branch: str, path: str, name: str, *, writeback: bool = False) -> dict[str, Any]:
                if cfg_mod.norm_abs(path) == cfg_mod.norm_abs(str(wt)) and branch != old_branch:
                    raise Refusal(["workspace", "mount"], "Busy", "new branch busy")
                return orig_mount(project, branch, path, name, writeback=writeback)

            with mock.patch.object(lfs, "workspace_mount", side_effect=fail_new_mount):
                with self.assertRaises(Refusal):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec_a = cfg_mod.load_receipt(cfg, str(wt))
            assert rec_a is not None
            self.assertEqual(rec_a["phase"], "mounted")
            self.assertEqual(rec_a["lfsBranch"], old_branch)
            self.assertIn(rec_a["workspace"], lfs.workspaces)
            self.assertEqual((wt / "README.md").read_text(encoding="utf-8"), "unsaved-change\n")
            self.assertEqual(os.readlink(wt / "target"), own_target)
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/l1a")), ["main", old_branch])

        # Scenario B: unmount succeeds then raises -> actual inventory check triggers rollback remount
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="l1b", cargo=False, external_dirs=[])
            wt = env.root / "wt-l1b"
            lc.create_layout(cfg, lfs, str(wt), "feat/l1b", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_branch = cfg_mod.load_receipt(cfg, str(wt))["lfsBranch"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]
            orig_unmount = lc._workspace_unmount_with_retry

            def unmount_then_raise(config: dict[str, Any], lfs_client: Any, **kw: Any) -> None:
                orig_unmount(config, lfs_client, **kw)
                raise AppError("post-unmount visibility timeout")

            with mock.patch.object(lc, "_workspace_unmount_with_retry", side_effect=unmount_then_raise):
                with self.assertRaisesRegex(AppError, "post-unmount visibility timeout"):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec_b = cfg_mod.load_receipt(cfg, str(wt))
            assert rec_b is not None
            self.assertEqual(rec_b["phase"], "mounted")
            self.assertIn(rec_b["workspace"], lfs.workspaces)
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/l1b")), ["main", old_branch])

        # Scenario C: both new mount AND rollback remount fail -> orphan branch cleaned, receipt honestly unmounted
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="l1c", cargo=False, external_dirs=[])
            wt = env.root / "wt-l1c"
            lc.create_layout(cfg, lfs, str(wt), "feat/l1c", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_branch = cfg_mod.load_receipt(cfg, str(wt))["lfsBranch"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]

            def fail_all_mounts(*_a: Any, **_kw: Any) -> dict[str, Any]:
                raise Refusal(["workspace", "mount"], "Busy", "all mounts busy")

            with mock.patch.object(lfs, "workspace_mount", side_effect=fail_all_mounts):
                with self.assertRaises(Refusal):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec_c = cfg_mod.load_receipt(cfg, str(wt))
            assert rec_c is not None
            self.assertEqual(rec_c["phase"], "failed")
            self.assertIsNone(rec_c["workspace"])
            self.assertIsNone(rec_c["workspaceId"])
            self.assertIsNone(rec_c["mountSource"])
            self.assertIn("rollback remount failed", rec_c["lastError"] or "")
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/l1c")), ["main", old_branch])

    def test_l2_cleanup_create_failure_retries_and_keeps_receipt_when_branch_remove_fails(self) -> None:
        # Transient single Busy on branch_remove -> retried and cleaned, receipt forgotten cleanly
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="l2a", cargo=False, external_dirs=[])
            wt = env.root / "wt-l2a"
            lfs.fail_next("workspace_mount", Refusal(["workspace", "mount"], "Busy", "mount busy"))
            lfs.fail_next("branch_remove", Refusal(["branch", "remove"], "Busy", "transient busy"))
            with self.assertRaises(Refusal):
                lc.create_layout(cfg, lfs, str(wt), "feat/l2a", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertIsNone(cfg_mod.load_receipt(cfg, str(wt)))
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/l2a")], ["main"])

        # Persistent branch_remove failure -> receipt retained as create_failed so remove AND retry create both recover
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="l2b", cargo=False, external_dirs=[])
            for mode in ("remove", "retry_create"):
                wt = env.root / f"wt-l2b-{mode}"
                lfs.fail_next("workspace_mount", Refusal(["workspace", "mount"], "Busy", "mount busy"))
                with mock.patch.object(lfs, "branch_remove", side_effect=Refusal(["branch", "remove"], "Busy", "stuck")):
                    with self.assertRaises(Refusal):
                        lc.create_layout(cfg, lfs, str(wt), f"feat/{mode}", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
                rec = cfg_mod.load_receipt(cfg, str(wt))
                assert rec is not None
                self.assertEqual(rec["phase"], "create_failed")
                self.assertTrue(rec.get("cleanupPendingBranch"))
                self.assertIn("branch remove failed", rec.get("lastError") or "")
                leaked_br = rec["lfsBranch"]
                self.assertIsNotNone(lfs.branch_get("dev/l2b", leaked_br))

                if mode == "remove":
                    rm = lc.remove_layout_root(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)
                    self.assertEqual(rm["status"], "removed")
                    self.assertTrue(rm["branchRemoved"])
                    self.assertIsNone(lfs.branch_get("dev/l2b", leaked_br))
                    self.assertIsNone(cfg_mod.load_receipt(cfg, str(wt)))
                else:
                    res = lc.create_layout(cfg, lfs, str(wt), f"feat/{mode}", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
                    self.assertEqual(res["status"], "mounted")
                    self.assertIsNone(lfs.branch_get("dev/l2b", leaked_br))
                    self.assertEqual(res["lfsBranch"], f"{leaked_br}-2")
                    rec_ok = cfg_mod.load_receipt(cfg, str(wt))
                    assert rec_ok is not None
                    self.assertNotIn("cleanupPendingBranch", rec_ok)

    def test_l3_nonempty_mountpoint_precheck_and_race_rollback_decoupling(self) -> None:
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="l3", cargo=True, external_dirs=["target"])
            # 1. Pre-check rejects non-empty create_layout with zero side effects; clearing dir allows plain retry
            wt = env.root / "wt-nonempty"
            wt.mkdir()
            (wt / "keep.txt").write_text("user-data", encoding="utf-8")
            with self.assertRaisesRegex(AppError, "not an empty real directory"):
                lc.create_layout(cfg, lfs, str(wt), "feat/l3", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual((wt / "keep.txt").read_text(encoding="utf-8"), "user-data")
            self.assertIsNone(cfg_mod.load_receipt(cfg, str(wt)))
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/l3")], ["main"])

            (wt / "keep.txt").unlink()
            res = lc.create_layout(cfg, lfs, str(wt), "feat/l3", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual(res["status"], "mounted")

            # 2. Pre-check rejects non-empty fork_snapshot_layout with zero side effects
            cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]
            src_br = cfg_mod.load_receipt(cfg, str(wt))["lfsBranch"]
            dst = env.root / "dst-nonempty"
            dst.mkdir()
            (dst / "precious.txt").write_text("precious", encoding="utf-8")
            with self.assertRaisesRegex(AppError, "not an empty real directory"):
                lc.fork_snapshot_layout(cfg, lfs, cid, str(dst), source_path=str(wt), mounts_provider=lfs.mounts_provider)
            self.assertEqual((dst / "precious.txt").read_text(encoding="utf-8"), "precious")
            self.assertIsNone(cfg_mod.load_receipt(cfg, str(dst)))
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/l3")), sorted(["main", src_br]))

            # 3. Race: directory becomes non-empty AFTER branch_fork -> rollback preserves user file AND deletes LFS branch
            wt_race = env.root / "wt-race"

            def drop_file_on_fork(_proj: str, _name: str, _from: str, _at: str | None) -> None:
                wt_race.mkdir(exist_ok=True)
                (wt_race / "raced.txt").write_text("keep-raced", encoding="utf-8")

            lfs.pre_branch_fork_hook = drop_file_on_fork
            try:
                with self.assertRaisesRegex(AppError, "not an empty real directory"):
                    lc.create_layout(cfg, lfs, str(wt_race), "feat/race", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            finally:
                lfs.pre_branch_fork_hook = None
            self.assertEqual((wt_race / "raced.txt").read_text(encoding="utf-8"), "keep-raced")
            self.assertIsNone(cfg_mod.load_receipt(cfg, str(wt_race)))
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/l3")), sorted(["main", src_br]))

    def test_l4_sync_publish_failure_aborts_cleanly_and_never_republishes_abandoned(self) -> None:
        with TempStateEnv() as env:
            repo, cfg, lfs = self._init_repo(env, name="l4", cargo=False, external_dirs=[])
            v1_sha = git_mod.resolve_commit(str(repo), "main")
            (repo / "README.md").write_text("v2-abandoned\n", encoding="utf-8")
            git_mod.run_git(str(repo), ["add", "README.md"])
            git_mod.run_git(str(repo), ["commit", "-m", "v2"])

            # 1. Persistent publish refusal -> no blind retry, temp branch/mount/journal all cleaned
            attempts = {"n": 0}

            def fail_pub(project: str, name: str, expected: str | None = None) -> dict[str, Any]:
                attempts["n"] += 1
                raise Refusal(["branch", "publish", project, name], "Busy", "publish lane busy")

            with mock.patch.object(lfs, "branch_publish", side_effect=fail_pub):
                with self.assertRaises(Refusal):
                    lc.sync_main_locked(cfg, lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual(attempts["n"], 1)
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/l4")], ["main"])
            self.assertEqual(lfs.workspaces, {})
            self.assertFalse(cfg_mod.journal_file(cfg).exists())

            # Reset git back to v1 -> next sync must NOT publish abandoned v2
            git_mod.run_git(str(repo), ["reset", "--hard", v1_sha])
            out = lc.sync_main_locked(cfg, lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual(out["status"], "unchanged")
            self.assertEqual(lfs.file_read("dev/l4", "main", "/README.md")["content"], "v1\n")

            # 2. Cross-process leftover phase="publishing" journal where main did NOT move -> recovered_abort, never published
            main_head = lfs.branch_get("dev/l4", "main")["commit"]
            lfs.branch_fork("dev/l4", "sync-abandoned-crash", "main")
            lfs.file_write("dev/l4", "sync-abandoned-crash", "/README.md", "stale-crash\n", "staged")
            tmp_dir = env.paths.tmp / "tsync-crash"
            tmp_dir.mkdir()
            cfg_mod.atomic_write_json(cfg_mod.journal_file(cfg), {
                "version": 2, "repoRoot": cfg["repoRoot"], "lfsProject": "dev/l4", "baseRef": "main",
                "oldMainCommit": main_head, "targetGitCommit": v1_sha, "tempBranch": "sync-abandoned-crash",
                "tempPath": str(tmp_dir), "directory": {"dev": os.lstat(tmp_dir).st_dev, "ino": os.lstat(tmp_dir).st_ino},
                "tempWorkspaceName": "sync-crash", "phase": "publishing",
            })
            out2 = lc.sync_main_locked(cfg, lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual(out2["recovered"]["status"], "recovered_abort")
            self.assertEqual(lfs.file_read("dev/l4", "main", "/README.md")["content"], "v1\n")
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/l4")], ["main"])
            self.assertFalse(cfg_mod.journal_file(cfg).exists())

            # 3. Ambiguous error AFTER server actually committed publish -> read-only verify finalizes cleanly
            (repo / "README.md").write_text("v3-published\n", encoding="utf-8")
            git_mod.run_git(str(repo), ["add", "README.md"])
            git_mod.run_git(str(repo), ["commit", "-m", "v3"])
            orig_pub = lfs.branch_publish

            def pub_then_reply_lost(project: str, name: str, expected: str | None = None) -> dict[str, Any]:
                orig_pub(project, name, expected=expected)
                raise Refusal(["branch", "publish", project, name], "Unknown", "reply lost after commit")

            with mock.patch.object(lfs, "branch_publish", side_effect=pub_then_reply_lost):
                out3 = lc.sync_main_locked(cfg, lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual(out3["status"], "synced")
            self.assertEqual(lfs.file_read("dev/l4", "main", "/README.md")["content"], "v3-published\n")
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/l4")], ["main"])
            self.assertFalse(cfg_mod.journal_file(cfg).exists())

    def test_l5_fork_snapshot_rejects_existing_git_branch_and_inherits_snapshot_head(self) -> None:
        with TempStateEnv() as env:
            repo, cfg, lfs = self._init_repo(env, name="l5", cargo=False, external_dirs=[])
            src = env.root / "wt-src"
            lc.create_layout(cfg, lfs, str(src), "feat/l5", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            src_br = cfg_mod.load_receipt(cfg, str(src))["lfsBranch"]

            # Commit v1 in worktree and take snapshot cid_v1
            (src / "README.md").write_text("commit-1\n", encoding="utf-8")
            git_mod.run_git(str(src), ["add", "README.md"])
            git_mod.run_git(str(src), ["commit", "-m", "c1"])
            sha_v1 = git_mod.git_stdout(str(src), ["rev-parse", "HEAD"])
            cid_v1 = lc.snapshot_layout(cfg, lfs, str(src), mounts_provider=lfs.mounts_provider)["commit"]

            # Advance worktree to commit v2 and take snapshot cid_v2
            (src / "README.md").write_text("commit-2\n", encoding="utf-8")
            git_mod.run_git(str(src), ["add", "README.md"])
            git_mod.run_git(str(src), ["commit", "-m", "c2"])
            lc.snapshot_layout(cfg, lfs, str(src), mounts_provider=lfs.mounts_provider)

            # 1. Explicit existing git branch rejected with zero side effects
            git_mod.run_git(str(repo), ["branch", "already-exists", "main"])
            dst_bad = env.root / "wt-bad"
            with self.assertRaisesRegex(AppError, "already exists"):
                lc.fork_snapshot_layout(cfg, lfs, cid_v1, str(dst_bad), source_path=str(src), git_branch="already-exists", mounts_provider=lfs.mounts_provider)
            self.assertIsNone(cfg_mod.load_receipt(cfg, str(dst_bad)))
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/l5")), sorted(["main", src_br]))

            # 2. Default generated branch name collision also rejected with zero side effects
            dst_coll = env.root / "wt-coll"
            default_br = f"fork-{cfg_mod.path_id(cfg_mod.norm_abs(str(dst_coll)))[:8]}-{cid_v1[:8]}"
            git_mod.run_git(str(repo), ["branch", default_br, "main"])
            with self.assertRaisesRegex(AppError, "already exists"):
                lc.fork_snapshot_layout(cfg, lfs, cid_v1, str(dst_coll), source_path=str(src), mounts_provider=lfs.mounts_provider)
            self.assertIsNone(cfg_mod.load_receipt(cfg, str(dst_coll)))
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/l5")), sorted(["main", src_br]))

            # 3. Valid fork of cid_v1 inherits sha_v1 from snapshot commit (not later sha_v2 or unrelated branch)
            dst_ok = env.root / "wt-ok"
            forked = lc.fork_snapshot_layout(cfg, lfs, cid_v1, str(dst_ok), source_path=str(src), git_branch="feat/from-c1", mounts_provider=lfs.mounts_provider)
            self.assertEqual(forked["status"], "forked")
            dst_rec = cfg_mod.load_receipt(cfg, str(dst_ok))
            assert dst_rec is not None
            self.assertEqual(dst_rec["lastSnapshotGitHead"], sha_v1)
            self.assertEqual(git_mod.resolve_commit(str(repo), "refs/heads/feat/from-c1"), sha_v1)

    def test_nb1_nb2_nb5_name_validation_rollback_empty_dir_and_nested_repo_error(self) -> None:
        # NB1: invalid <store>/<project> rejected before store_create / project_init
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="nb1")
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home-nb1"))
            for bad in ("nbstore/BadName", "store / proj", "store/proj/extra", "dev/con", "dev/-lead", "dev/" + "a" * 64, "noproject"):
                with self.assertRaises(AppError, msg=f"expected rejection for {bad!r}"):
                    lc.init_repo(str(repo), bad, lfs=lfs, paths=env.paths, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertEqual(lfs.stores, {})
            self.assertEqual(lfs.projects, {})

        # NB2 & NB5: create_layout_plan cleans newly created empty task_root on rollback & reports real repo path on nesting
        with TempStateEnv() as env:
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home-nb25"))
            repo_a, cfg_a, _ = self._init_repo(env, name="nba", cargo=False, external_dirs=[], lfs=lfs)
            repo_b, cfg_b, _ = self._init_repo(env, name="nbb", cargo=False, external_dirs=[], lfs=lfs)

            # NB5: plan target dict with only `config` (no top-level repositoryPath/repoRoot) must not say <unknown repository>
            nested = {
                "taskRoot": str(env.root / "tnb"),
                "branch": "feat/nested",
                "targets": [
                    {"config": cfg_a, "worktreePath": str(env.root / "tnb" / "a")},
                    {"config": cfg_b, "worktreePath": str(env.root / "tnb" / "a" / "b")},
                ],
            }
            with self.assertRaises(AppError) as ctx:
                lc.create_layout_plan(nested, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertNotIn("<unknown repository>", str(ctx.exception))
            self.assertIn(cfg_a["repoRoot"], str(ctx.exception))
            self.assertIn(cfg_b["repoRoot"], str(ctx.exception))

            # NB2: partial rollback removes newly created empty task_root
            task_root = env.root / "task-nb2-new"
            plan = {
                "taskRoot": str(task_root),
                "branch": "feat/nb2",
                "targets": [
                    {"config": cfg_a, "worktreePath": str(task_root / "a")},
                    {"config": cfg_b, "worktreePath": str(task_root / "sub" / "b")},
                ],
            }
            orig_mount = lfs.workspace_mount
            n_mounts = {"n": 0}

            def fail_2nd(project: str, branch: str, path: str, name: str, *, writeback: bool = False) -> dict[str, Any]:
                n_mounts["n"] += 1
                if n_mounts["n"] == 2:
                    raise Refusal(["workspace", "mount"], "Busy", "2nd busy")
                return orig_mount(project, branch, path, name, writeback=writeback)

            with mock.patch.object(lfs, "workspace_mount", side_effect=fail_2nd):
                with self.assertRaises(Refusal):
                    lc.create_layout_plan(plan, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            self.assertFalse(task_root.exists())

    def test_r1_f1_inventory_probe_transient_and_persistent_failure_preserves_live_receipt(self) -> None:
        # 1. Transient single get_inventory failure in rollback -> retried, live old_ws receipt intact
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="r1f1a", cargo=False, external_dirs=[])
            wt = env.root / "wt-a"
            lc.create_layout(cfg, lfs, str(wt), "feat/a", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_rec = cfg_mod.load_receipt(cfg, str(wt))
            assert old_rec is not None
            old_ws, old_ws_id, old_branch = old_rec["workspace"], old_rec["workspaceId"], old_rec["lfsBranch"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]

            orig_get_inv, orig_unm = lfs_mod.get_inventory, lc._workspace_unmount_with_retry
            st = {"rb": False, "failed": 0}

            def fail_old_unm(config: Any, lfs_c: Any, **kw: Any) -> None:
                if kw.get("branch") == old_branch and not st["rb"]:
                    st["rb"] = True
                    raise AppError("injected old unmount failure before unmount")
                orig_unm(config, lfs_c, **kw)

            def transient_inv(lfs_c: Any) -> Any:
                if st["rb"] and st["failed"] == 0:
                    st["failed"] += 1
                    raise AppError("transient inventory error")
                return orig_get_inv(lfs_c)

            with mock.patch.object(lc, "_workspace_unmount_with_retry", side_effect=fail_old_unm), \
                 mock.patch.object(lfs_mod, "get_inventory", side_effect=transient_inv):
                with self.assertRaises(AppError):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            self.assertEqual(rec["phase"], "mounted")
            self.assertEqual(rec["workspace"], old_ws)
            self.assertEqual(rec["workspaceId"], old_ws_id)
            self.assertEqual(rec["lfsBranch"], old_branch)
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/r1f1a")), ["main", old_branch])

        # 2. Persistent get_inventory failure while old_ws still mounted (and when mount probe also raises) -> never clobbers
        for fail_mount_probe in (False, True):
            with TempStateEnv() as env:
                _repo, cfg, lfs = self._init_repo(env, name="r1f1b", cargo=False, external_dirs=[])
                wt = env.root / "wt-b"
                lc.create_layout(cfg, lfs, str(wt), "feat/b", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
                old_rec = cfg_mod.load_receipt(cfg, str(wt))
                assert old_rec is not None
                old_ws, old_ws_id, old_branch = old_rec["workspace"], old_rec["workspaceId"], old_rec["lfsBranch"]
                snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]

                orig_get_inv, orig_is_mnt = lfs_mod.get_inventory, lc._is_mounted
                st = {"rb": False, "inv_calls": 0}

                def fail_old_unm2(*_a: Any, **_kw: Any) -> None:
                    st["rb"] = True
                    raise AppError("injected old unmount failure")

                def persistent_inv(lfs_c: Any) -> Any:
                    if st["rb"]:
                        st["inv_calls"] += 1
                        raise AppError("persistent inventory error")
                    return orig_get_inv(lfs_c)

                def maybe_fail_mnt(path: str, mp: Any) -> bool:
                    if st["rb"] and fail_mount_probe:
                        raise OSError("mountinfo unavailable")
                    return orig_is_mnt(path, mp)

                with mock.patch.object(lc, "_workspace_unmount_with_retry", side_effect=fail_old_unm2), \
                     mock.patch.object(lfs_mod, "get_inventory", side_effect=persistent_inv), \
                     mock.patch.object(lc, "_is_mounted", side_effect=maybe_fail_mnt):
                    with self.assertRaises(AppError):
                        lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

                self.assertGreaterEqual(st["inv_calls"], 3)
                rec = cfg_mod.load_receipt(cfg, str(wt))
                assert rec is not None
                self.assertEqual(rec["phase"], "mounted")
                self.assertEqual(rec["workspace"], old_ws)
                self.assertEqual(rec["workspaceId"], old_ws_id)
                self.assertEqual(rec["lfsBranch"], old_branch)
                self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/r1f1b")), ["main", old_branch])

        # 3. Persistent get_inventory failure when OS explicitly confirms unmounted -> writes honest failed/workspace=None
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="r1f1c", cargo=False, external_dirs=[])
            wt = env.root / "wt-c"
            lc.create_layout(cfg, lfs, str(wt), "feat/c", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_branch = cfg_mod.load_receipt(cfg, str(wt))["lfsBranch"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]

            orig_get_inv, orig_unm = lfs_mod.get_inventory, lc._workspace_unmount_with_retry
            st = {"rb": False}

            def unm_then_raise(config: Any, lfs_c: Any, **kw: Any) -> None:
                orig_unm(config, lfs_c, **kw)
                st["rb"] = True
                raise AppError("post-unmount error")

            def persistent_inv_after(lfs_c: Any) -> Any:
                if st["rb"]:
                    raise AppError("inventory down")
                return orig_get_inv(lfs_c)

            with mock.patch.object(lc, "_workspace_unmount_with_retry", side_effect=unm_then_raise), \
                 mock.patch.object(lfs_mod, "get_inventory", side_effect=persistent_inv_after):
                with self.assertRaises(AppError):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            self.assertEqual(rec["phase"], "failed")
            self.assertIsNone(rec["workspace"])
            self.assertEqual(rec["lfsBranch"], old_branch)

    def test_r1_f2_partial_new_mount_rollback_e1_and_remove_orphan_branches(self) -> None:
        # 1. Partial new mount + persistent unmount failure -> receipt tracks live new ws + orphan old_branch -> remove cleans all
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="r1f2a", cargo=False, external_dirs=[])
            wt = env.root / "wt-a"
            lc.create_layout(cfg, lfs, str(wt), "feat/a", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_rec = cfg_mod.load_receipt(cfg, str(wt))
            assert old_rec is not None
            old_branch, old_branch_id = old_rec["lfsBranch"], old_rec["lfsBranchId"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]

            orig_unm, orig_ms = lc._workspace_unmount_with_retry, lc._mount_source
            st = {"old_unmounted": False}

            def fail_bind(path: str, mp: Any) -> dict[str, str]:
                if cfg_mod.norm_abs(path) == cfg_mod.norm_abs(str(wt)) and st["old_unmounted"] and path in lfs.active_mounts:
                    raise AppError("injected post-mount bind failure")
                return orig_ms(path, mp)

            def fail_new_unm(config: Any, lfs_c: Any, **kw: Any) -> None:
                if kw.get("branch") == old_branch:
                    st["old_unmounted"] = True
                    orig_unm(config, lfs_c, **kw)
                    return
                raise AppError("persistent unmount failure on new ws")

            with mock.patch.object(lc, "_mount_source", side_effect=fail_bind), \
                 mock.patch.object(lc, "_workspace_unmount_with_retry", side_effect=fail_new_unm):
                with self.assertRaises(AppError):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            live_ws, live_info = next(iter(lfs.workspaces.items()))
            self.assertEqual(rec["phase"], "failed")
            self.assertEqual(rec["lfsBranch"], live_info["branch"])
            self.assertNotEqual(rec["lfsBranch"], old_branch)
            self.assertEqual(rec["workspace"], live_ws)
            self.assertEqual(rec["workspaceName"], live_ws.removeprefix("host:"))
            self.assertEqual(rec["workspaceId"], live_info["id"])
            self.assertIsNotNone(rec["mountSource"])
            self.assertIsNotNone(rec["listedAt"])
            self.assertEqual(rec.get("orphanBranches"), [{"branch": old_branch, "id": old_branch_id}])

            rm = lc.remove_layout_root(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)
            self.assertEqual(rm["status"], "removed")
            self.assertEqual(lfs.workspaces, {})
            self.assertEqual(lfs.active_mounts, {})
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/r1f2a")], ["main"])
            self.assertIsNone(cfg_mod.load_receipt(cfg, str(wt)))

        # 2. E1: server mounts new ws but returns malformed response (no id -> on_mounted never fires) -> rollback discovers & recovers
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="r1f2e1", cargo=False, external_dirs=[])
            wt = env.root / "wt-e1"
            lc.create_layout(cfg, lfs, str(wt), "feat/e1", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_branch = cfg_mod.load_receipt(cfg, str(wt))["lfsBranch"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]
            orig_mount = lfs.workspace_mount

            def malformed_mount(project: str, branch: str, path: str, name: str, *, writeback: bool = False) -> dict[str, Any]:
                out = orig_mount(project, branch, path, name, writeback=writeback)
                if branch != old_branch:
                    out = dict(out)
                    out.pop("id", None)
                return out

            with mock.patch.object(lfs, "workspace_mount", side_effect=malformed_mount):
                with self.assertRaisesRegex(AppError, "unexpected LayerFS mount response"):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            self.assertEqual(rec["phase"], "mounted")
            self.assertEqual(rec["lfsBranch"], old_branch)
            self.assertIn(rec["workspace"], lfs.workspaces)
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/r1f2e1")), ["main", old_branch])
            lc.remove_layout_root(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/r1f2e1")], ["main"])

        # 3. Double fault: inv is None during rollback while old_unmount_done=True, new_ws_info recorded, mounted_now=True
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="r1f2inv", cargo=False, external_dirs=[])
            wt = env.root / "wt-inv"
            lc.create_layout(cfg, lfs, str(wt), "feat/inv", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_rec = cfg_mod.load_receipt(cfg, str(wt))
            assert old_rec is not None
            old_branch, old_branch_id = old_rec["lfsBranch"], old_rec["lfsBranchId"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]

            orig_ms, orig_inv = lc._mount_source, lfs_mod.get_inventory
            st = {"mounted_new": False}

            def fail_bind_and_arm_inv(path: str, mp: Any) -> dict[str, str]:
                if cfg_mod.norm_abs(path) == cfg_mod.norm_abs(str(wt)) and any(i["branch"] != old_branch for i in lfs.workspaces.values()):
                    st["mounted_new"] = True
                    raise AppError("bind failed")
                return orig_ms(path, mp)

            def fail_inv_in_rb(lfs_c: Any) -> Any:
                if st["mounted_new"]:
                    raise AppError("inventory down during rollback")
                return orig_inv(lfs_c)

            with mock.patch.object(lc, "_mount_source", side_effect=fail_bind_and_arm_inv), \
                 mock.patch.object(lfs_mod, "get_inventory", side_effect=fail_inv_in_rb):
                with self.assertRaises(AppError):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            live_ws, live_info = next(iter(lfs.workspaces.items()))
            self.assertEqual(rec["phase"], "failed")
            self.assertEqual(rec["lfsBranch"], live_info["branch"])
            self.assertEqual(rec["workspace"], live_ws)
            self.assertEqual(rec["workspaceId"], live_info["id"])
            self.assertEqual(rec.get("orphanBranches"), [{"branch": old_branch, "id": old_branch_id}])
            lc.remove_layout_root(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/r1f2inv")], ["main"])

    def test_r1_nb_a_partial_new_unmount_post_error_refreshes_and_remounts_old_branch(self) -> None:
        # 1. Partial new workspace actually unmounted then raises visibility error -> finally refreshes -> remounts old_branch
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="r1nba", cargo=False, external_dirs=[])
            wt = env.root / "wt-nba"
            lc.create_layout(cfg, lfs, str(wt), "feat/nba", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_branch = cfg_mod.load_receipt(cfg, str(wt))["lfsBranch"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]

            orig_unm, orig_ms = lc._workspace_unmount_with_retry, lc._mount_source

            def fail_only_new_bind(path: str, mp: Any) -> dict[str, str]:
                if cfg_mod.norm_abs(path) == cfg_mod.norm_abs(str(wt)) and any(i["branch"] != old_branch for i in lfs.workspaces.values()):
                    raise AppError("injected post-mount bind failure on new branch")
                return orig_ms(path, mp)

            def unm_new_then_raise(config: Any, lfs_c: Any, **kw: Any) -> None:
                orig_unm(config, lfs_c, **kw)
                if kw.get("branch") != old_branch:
                    raise AppError("injected post-unmount visibility error")

            with mock.patch.object(lc, "_mount_source", side_effect=fail_only_new_bind), \
                 mock.patch.object(lc, "_workspace_unmount_with_retry", side_effect=unm_new_then_raise):
                with self.assertRaises(AppError):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            self.assertEqual(rec["phase"], "mounted")
            self.assertEqual(rec["lfsBranch"], old_branch)
            self.assertIn(rec["workspace"], lfs.workspaces)
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/r1nba")), ["main", old_branch])

        # 2. If bind check ALSO fails during rollback remount of old_branch -> receipt still tracks live remounted ws honestly
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="r1nba2", cargo=False, external_dirs=[])
            wt = env.root / "wt-nba2"
            lc.create_layout(cfg, lfs, str(wt), "feat/nba2", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_branch = cfg_mod.load_receipt(cfg, str(wt))["lfsBranch"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]
            orig_unm, orig_ms = lc._workspace_unmount_with_retry, lc._mount_source
            st = {"old_unmounted": False}

            def fail_all_binds_after(path: str, mp: Any) -> dict[str, str]:
                if cfg_mod.norm_abs(path) == cfg_mod.norm_abs(str(wt)) and st["old_unmounted"] and path in lfs.active_mounts:
                    raise AppError("persistent bind check failure")
                return orig_ms(path, mp)

            def unm_wrap(config: Any, lfs_c: Any, **kw: Any) -> None:
                if kw.get("branch") == old_branch:
                    st["old_unmounted"] = True
                    orig_unm(config, lfs_c, **kw)
                    return
                orig_unm(config, lfs_c, **kw)
                raise AppError("post-unmount visibility error")

            with mock.patch.object(lc, "_mount_source", side_effect=fail_all_binds_after), \
                 mock.patch.object(lc, "_workspace_unmount_with_retry", side_effect=unm_wrap):
                with self.assertRaises(AppError):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            live_ws, live_info = next(iter(lfs.workspaces.items()))
            self.assertEqual(rec["phase"], "failed")
            self.assertEqual(rec["lfsBranch"], old_branch)
            self.assertEqual(rec["workspace"], live_ws)
            self.assertEqual(live_info["branch"], old_branch)
            lc.remove_layout_root(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)
            self.assertEqual([b["branch"] for b in lfs.branch_list_all("dev/r1nba2")], ["main"])

    def test_r1_nb_b_orphan_branch_tracking_safety_guards_and_keep_branch(self) -> None:
        # 1. E4: rollback branch_remove(new_branch) persistently Busy -> tracked in orphanBranches -> remove cleans (or retries on failure)
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="r1nbb", cargo=False, external_dirs=[])
            wt = env.root / "wt-nbb"
            lc.create_layout(cfg, lfs, str(wt), "feat/nbb", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_branch = cfg_mod.load_receipt(cfg, str(wt))["lfsBranch"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]

            orig_mount, orig_rm = lfs.workspace_mount, lfs.branch_remove
            leaked: dict[str, str] = {}

            def fail_new_mount(project: str, branch: str, path: str, name: str, *, writeback: bool = False) -> dict[str, Any]:
                if branch != old_branch:
                    raise Refusal(["workspace", "mount"], "Busy", "new branch busy")
                return orig_mount(project, branch, path, name, writeback=writeback)

            def fail_rm_orphan(project: str, branch: str) -> Any:
                if branch not in ("main", old_branch):
                    leaked["branch"] = branch
                    raise Refusal(["branch", "remove"], "Busy", "branch remove busy")
                return orig_rm(project, branch)

            with mock.patch.object(lfs, "workspace_mount", side_effect=fail_new_mount), \
                 mock.patch.object(lfs, "branch_remove", side_effect=fail_rm_orphan):
                with self.assertRaises(Refusal):
                    lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)

            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            orphan_br = leaked["branch"]
            self.assertEqual(rec["phase"], "mounted")
            self.assertEqual(rec["lfsBranch"], old_branch)
            self.assertEqual([o["branch"] for o in rec.get("orphanBranches") or []], [orphan_br])

            # Inject unmanaged entries (main + foreign worktree branch) and already-deleted managed branch to verify safety guards
            lfs.branch_fork("dev/r1nbb", "t3-0000000000000000", "main")
            rec["orphanBranches"] = [
                {"branch": "main", "id": None},
                {"branch": "t3-0000000000000000", "id": None},
                {"branch": f"{old_branch}-99", "id": None},
                *rec["orphanBranches"],
            ]
            cfg_mod.save_receipt(cfg, rec)

            # While orphan branch_remove still fails: remove_layout_root raises and retains receipt with remaining orphan
            with mock.patch.object(lfs, "branch_remove", side_effect=fail_rm_orphan):
                with self.assertRaisesRegex(AppError, "could not remove orphan LayerFS branches"):
                    lc.remove_layout_root(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)
            rec_retry = cfg_mod.load_receipt(cfg, str(wt))
            assert rec_retry is not None
            self.assertEqual(rec_retry["phase"], "removing_root")
            self.assertEqual([o["branch"] for o in rec_retry.get("orphanBranches") or []], [orphan_br])

            # Once healthy: retry remove_layout_root cleans remaining orphan, ignores NotFound, never deletes main/foreign
            rm = lc.remove_layout_root(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)
            self.assertEqual(rm["status"], "removed")
            self.assertIsNone(cfg_mod.load_receipt(cfg, str(wt)))
            self.assertEqual(sorted(b["branch"] for b in lfs.branch_list_all("dev/r1nbb")), ["main", "t3-0000000000000000"])

        # 2. keep_branch=True preserves orphanBranches, and normal successful restore never puts previousBranch in orphanBranches
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="r1nbb2", cargo=False, external_dirs=[])
            wt = env.root / "wt-nbb2"
            lc.create_layout(cfg, lfs, str(wt), "feat/nbb2", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            old_branch = cfg_mod.load_receipt(cfg, str(wt))["lfsBranch"]
            snap_cid = lc.snapshot_layout(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)["commit"]
            res = lc.restore_layout(cfg, lfs, snap_cid, str(wt), discard=False, mounts_provider=lfs.mounts_provider)
            rec_ok = cfg_mod.load_receipt(cfg, str(wt))
            assert rec_ok is not None
            self.assertEqual(res["previousBranch"], old_branch)
            self.assertNotIn("orphanBranches", rec_ok)

            # Manually attach a managed orphan branch and verify keep_branch=True leaves both active & orphan intact
            orphan_keep = f"{old_branch}-7"
            ob_rec = lfs.branch_fork("dev/r1nbb2", orphan_keep, "main")
            rec_ok["orphanBranches"] = [{"branch": orphan_keep, "id": ob_rec.get("id")}]
            cfg_mod.save_receipt(cfg, rec_ok)
            lc.remove_layout_root(cfg, lfs, str(wt), keep_branch=True, mounts_provider=lfs.mounts_provider)
            branches_kept = {b["branch"] for b in lfs.branch_list_all("dev/r1nbb2")}
            self.assertIn(res["lfsBranch"], branches_kept)
            self.assertIn(orphan_keep, branches_kept)

    def test_nb3_linux_baseline_max_mtime_ns_propagates_to_sync_branch_tree(self) -> None:
        from t3_lfs_worktree.baseline import BaselineManager, baseline_record_file

        with TempStateEnv() as env:
            repo, cfg, lfs = self._init_repo(env, name="nb3", cargo=False, external_dirs=[])
            base_commit = git_mod.resolve_commit(str(repo), "main")
            bbr = lfs.branch_fork("dev/nb3", "t3-baseline-deadbeef", "main")
            future_ns = 9_999_000_000_000_000_000
            cfg_mod.atomic_write_json(
                baseline_record_file(cfg),
                {
                    "version": 2,
                    "kind": "layerfs_branch",
                    "repoRoot": cfg["repoRoot"],
                    "repoKey": cfg["repoKey"],
                    "lfsProject": cfg["lfsProject"],
                    "home": lfs.home_path,
                    "gitCommit": base_commit,
                    "baseRef": "main",
                    "command": "cargo check",
                    "commandSource": "cli",
                    "builtAt": cfg_mod.utc_now(),
                    "branch": "t3-baseline-deadbeef",
                    "branchId": bbr.get("id"),
                    "branchCommit": bbr.get("commit"),
                    "maxMtimeNs": future_ns,
                },
            )
            # Advance main so create_layout enters sync_branch_tree with baseline overlay
            (repo / "src.txt").write_text("updated\n", encoding="utf-8")
            git_mod.run_git(str(repo), ["add", "src.txt"])
            git_mod.run_git(str(repo), ["commit", "-m", "advance"])

            mgr = BaselineManager(lfs=lfs, macos=False)
            seed = mgr.resolve_for_create(cfg, base_commit)
            assert seed is not None
            self.assertEqual(seed.max_mtime_ns, future_ns)

            captured: dict[str, Any] = {}
            orig_sync = lc.sync_branch_tree

            def spy_sync(*args: Any, **kwargs: Any) -> dict[str, Any]:
                captured["baseline"] = kwargs.get("baseline")
                return orig_sync(*args, **kwargs)

            wt = env.root / "wt-nb3"
            with mock.patch.object(lc, "sync_branch_tree", side_effect=spy_sync):
                lc.create_layout(
                    cfg, lfs, str(wt), "feat/nb3",
                    baseline_provider=mgr,
                    mounts_provider=lfs.mounts_provider,
                    sync_runner=_fake_sync_runner,
                )
            self.assertEqual(captured["baseline"]["maxMtimeNs"], future_ns)

    def test_e2e1_remove_clears_dead_mount_holders_two_step_and_guards_live_or_conflict(self) -> None:
        op_hex = "31ecac81415e1beea05e85f32d2cff1c"

        # 1. Dead mount holder after daemon crash + remount: default remove runs settle -> release (--expect-dead) and succeeds
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="e2e1ok", cargo=True, external_dirs=["target"])
            wt = env.root / "wt-e2e1-ok"
            lc.create_layout(cfg, lfs, str(wt), "feat/e2e1-ok", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            lfs_branch = rec["lfsBranch"]
            lfs.dead_mount_holders[(rec["lfsProject"], lfs_branch)] = [{
                "kind": "mount", "entity": lfs_branch, "workspace": "c9d18cff" * 8,
                "sandbox": "host", "machine": "macos-host", "op": op_hex, "_dead": True,
            }]
            lfs.calls.clear()

            rm = lc.remove_layout_root(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)
            self.assertEqual(rm["status"], "removed")
            self.assertTrue(rm["branchRemoved"])
            self.assertTrue(rm["externalDirsRemoved"])
            self.assertIsNone(lfs.branch_get(rec["lfsProject"], lfs_branch))
            self.assertIsNone(cfg_mod.load_receipt(cfg, str(wt)))
            repair_calls = [(args, kwargs) for name, args, kwargs in lfs.calls if name == "store_repair_mount_holders"]
            self.assertEqual(repair_calls, [
                ((rec["lfsProject"], lfs_branch, "settle"), {"op": op_hex, "expect_dead": True, "operator": None}),
                ((rec["lfsProject"], lfs_branch, "release"), {"op": op_hex, "expect_dead": True, "operator": cfg["caller"]}),
            ])

        # 2. Live workspace present in inventory: NEVER cleans holders and preserves original error
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="e2e1live", cargo=False, external_dirs=[])
            wt = env.root / "wt-e2e1-live"
            lc.create_layout(cfg, lfs, str(wt), "feat/e2e1-live", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            lfs_branch = rec["lfsBranch"]
            mounts_active_err = Refusal(
                ["branch", "remove", rec["lfsProject"], lfs_branch],
                "InUse",
                "mounts active: 1 holder(s)",
                {"code": "MountsActive", "holders": [{"kind": "mount", "entity": lfs_branch, "sandbox": "host", "op": op_hex}]},
            )
            lfs.calls.clear()
            with mock.patch.object(lfs, "branch_remove", side_effect=mounts_active_err):
                ok, err = lc._branch_remove_with_retry(lfs, rec["lfsProject"], lfs_branch, expected_id=rec.get("lfsBranchId"))
            self.assertFalse(ok)
            self.assertIn("mounts active", err or "")
            self.assertFalse(any(name == "store_repair_mount_holders" for name, _, _ in lfs.calls))

        # 3. Conflict on settle (--expect-dead proves holder may still be alive): stops immediately, NEVER calls release
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="e2e1conf", cargo=False, external_dirs=[])
            wt = env.root / "wt-e2e1-conf"
            lc.create_layout(cfg, lfs, str(wt), "feat/e2e1-conf", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            lfs_branch = rec["lfsBranch"]
            lfs.dead_mount_holders[(rec["lfsProject"], lfs_branch)] = [{
                "kind": "mount", "entity": lfs_branch, "workspace": "a" * 64,
                "sandbox": "host", "machine": "macos-host", "op": op_hex, "_dead": False,
            }]
            lfs.calls.clear()
            with self.assertRaisesRegex(AppError, "mounts active"):
                lc.remove_layout_root(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)
            repair_actions = [args[2] for name, args, _ in lfs.calls if name == "store_repair_mount_holders"]
            self.assertEqual(repair_actions, ["settle"])
            self.assertIsNotNone(lfs.branch_get(rec["lfsProject"], lfs_branch))

        # 4. Non-host / invalid-op holders ignored; settle NotFound skips release & retries; at most 1 repair round
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="e2e1edge", cargo=False, external_dirs=[])
            wt = env.root / "wt-e2e1-edge"
            lc.create_layout(cfg, lfs, str(wt), "feat/e2e1-edge", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            lfs_branch = rec["lfsBranch"]
            lfs.workspace_unmount(rec["workspace"], discard=True)

            # 4a. Non-host and non-32-hex op are skipped
            bad_holders_err = Refusal(
                ["branch", "remove"], "InUse", "mounts active: 2 holder(s)",
                {"code": "MountsActive", "holders": [
                    {"kind": "mount", "entity": lfs_branch, "sandbox": "remote", "op": op_hex},
                    {"kind": "mount", "entity": lfs_branch, "sandbox": "host", "op": "not-32-hex"},
                ]},
            )
            lfs.calls.clear()
            with mock.patch.object(lfs, "branch_remove", side_effect=bad_holders_err):
                ok, _err = lc._branch_remove_with_retry(lfs, rec["lfsProject"], lfs_branch)
            self.assertFalse(ok)
            self.assertFalse(any(name == "store_repair_mount_holders" for name, _, _ in lfs.calls))

            # 4b. Repeated MountsActive after 1 repair round stops without infinite loop
            loop_err = Refusal(
                ["branch", "remove"], "InUse", "mounts active: persistent",
                {"code": "MountsActive", "holders": [{"kind": "mount", "entity": lfs_branch, "sandbox": "host", "op": op_hex}]},
            )
            lfs.calls.clear()
            with mock.patch.object(lfs, "branch_remove", side_effect=loop_err) as m_rm:
                ok_loop, err_loop = lc._branch_remove_with_retry(lfs, rec["lfsProject"], lfs_branch)
            self.assertFalse(ok_loop)
            self.assertIn("persistent", err_loop or "")
            # 1st attempt gets MountsActive -> settle gets NotFound (counted as released) -> 2nd attempt gets MountsActive -> stops
            self.assertEqual(m_rm.call_count, 2)
            self.assertEqual([args[2] for name, args, _ in lfs.calls if name == "store_repair_mount_holders"], ["settle"])

    def test_init_repo_skips_capacity_update_when_sufficient_and_defers_on_inuse(self) -> None:
        # 1. cur_cap >= r_cap skips machine_update_workspaces completely
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="cap-ok", cargo=True)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"), initial_workspaces_capacity=64)
            with mock.patch.object(lfs, "machine_update_workspaces", side_effect=Refusal(["machine", "update"], "InUse", "Sandbox host runs on machine macos-host")) as m_upd:
                res = lc.init_repo(
                    str(repo), "dev/cap-ok", workspace_capacity=64, lfs=lfs, paths=env.paths,
                    mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
                )
            self.assertEqual(res["status"], "initialized")
            self.assertNotIn("workspaceCapacityDeferred", res)
            self.assertNotIn("warnings", res)
            m_upd.assert_not_called()

        # 2. cur_cap < r_cap and InUse defers capacity update, writes config/externalDirs/t3.json, logs warn
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="cap-inuse", cargo=True)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"), initial_workspaces_capacity=16)
            inuse_err = Refusal(["machine", "update", "macos-host", "--workspaces", "64"], "InUse", "Sandbox host runs on machine macos-host")
            with mock.patch.object(lfs, "machine_update_workspaces", side_effect=inuse_err) as m_upd:
                res = lc.init_repo(
                    str(repo), "dev/cap-inuse", workspace_capacity=64, external_dirs=["target"], lfs=lfs, paths=env.paths,
                    mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
                )
            m_upd.assert_called_once()
            self.assertEqual(res["status"], "initialized")
            self.assertIs(res.get("workspaceCapacityDeferred"), True)
            self.assertTrue(res.get("warnings"))
            self.assertIn("doctor --fix", res["warnings"][0])
            cfg_saved, _ = cfg_mod.load_config(str(repo), paths=env.paths)
            self.assertEqual(cfg_saved["externalDirs"], ["target"])
            self.assertEqual(cfg_saved["workspaceCapacity"], 64)
            self.assertTrue((repo / "t3.json").is_file())
            log_text = env.paths.log_file.read_text(encoding="utf-8")
            self.assertIn("[warn]", log_text)
            self.assertIn("deferred updating", log_text)

        # 3. Non-InUse Refusal from machine_update_workspaces still raises
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="cap-err", cargo=False)
            lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"), initial_workspaces_capacity=16)
            with mock.patch.object(lfs, "machine_update_workspaces", side_effect=Refusal(["machine", "update"], "PermissionDenied", "denied")):
                with self.assertRaises(Refusal) as ctx:
                    lc.init_repo(
                        str(repo), "dev/cap-err", workspace_capacity=64, lfs=lfs, paths=env.paths,
                        mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
                    )
            self.assertEqual(ctx.exception.code, "PermissionDenied")

    def test_remove_layout_root_initializes_logging_before_lock(self) -> None:
        with TempStateEnv() as env:
            _repo, cfg, lfs = self._init_repo(env, name="rmlog", cargo=False, external_dirs=[])
            wt = env.root / "wt-rmlog"
            lc.create_layout(cfg, lfs, str(wt), "feat/rmlog", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
            if env.paths.log_file.exists():
                env.paths.log_file.unlink()
            with mock.patch.object(cfg_mod, "_log_paths", None), \
                 mock.patch.object(cfg_mod, "init_logging", wraps=cfg_mod.init_logging) as m_init:
                rm = lc.remove_layout_root(cfg, lfs, str(wt), mounts_provider=lfs.mounts_provider)
            self.assertEqual(rm["status"], "removed")
            m_init.assert_called_once()
            self.assertEqual(m_init.call_args.args[0].log_file, env.paths.log_file)
            self.assertTrue(env.paths.log_file.is_file())
            self.assertIn("[remove]", env.paths.log_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
