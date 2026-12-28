"""Unit tests for t3_lfs_worktree.ops (status, doctor, gc, upgrade, install)."""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from t3_lfs_worktree import config as cfg_mod
from t3_lfs_worktree import external_dirs as ext_mod
from t3_lfs_worktree import git_ops as git_mod
from t3_lfs_worktree import lifecycle as lc
from t3_lfs_worktree import ops as ops_mod
from t3_lfs_worktree.errors import AppError, MaintenanceActiveError, Refusal
from tests.v2.fakes import TempStateEnv, make_temp_git_repo
from tests.v2.test_lifecycle import MountingFakeLayerFS, _fake_sync_runner

REPO_ROOT = Path(__file__).resolve().parents[2]


class _UpgradeFakeLayerFS(MountingFakeLayerFS):
    """MountingFakeLayerFS with real store dir under home and daemon auto-stop toggle."""

    def __init__(self, *, home: str, initial_workspaces_capacity: int = 16, auto_stop_daemon: bool = True, store_parent: str = "store") -> None:
        super().__init__(home=home, initial_workspaces_capacity=initial_workspaces_capacity)
        self.auto_stop_daemon = auto_stop_daemon
        self.store_parent = store_parent
        self.upgraded_stores: list[str] = []

    def store_create(self, store: str) -> Any:
        res = super().store_create(store)
        sdir = Path(self.home_path) / self.store_parent / store
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "store.sqlite").write_text("v1-store-data", encoding="utf-8")
        return res

    def project_init(self, project: str, folder: str, timeout: float = 3600.0) -> Any:
        store = self._store_for_project(project)
        sdir = Path(self.home_path) / self.store_parent / store
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "store.sqlite").write_text("v1-store-data", encoding="utf-8")
        return super().project_init(project, folder, timeout=timeout)

    def workspace_unmount(self, workspace: str, *, discard: bool = False) -> dict[str, Any]:
        ws_info = self.workspaces.get(workspace)
        res = super().workspace_unmount(workspace, discard=discard)
        if ws_info is not None:
            store = self._store_for_project(ws_info["project"])
            remaining = [w for w in self.workspaces.values() if self._store_for_project(w["project"]) == store]
            if not remaining and self.auto_stop_daemon and store in self.daemons:
                self.daemons[store]["ended"] = True
        return res

    def store_upgrade(self, store: str) -> dict[str, Any]:
        self.upgraded_stores.append(store)
        sdir = Path(self.home_path) / self.store_parent / store
        if sdir.is_dir():
            (sdir / "store.sqlite").write_text("v2-upgraded-store-data", encoding="utf-8")
        return super().store_upgrade(store)


def _make_runtime_dir(base: Path, name: str = "runtime-v2", *, executable: bool = True) -> Path:
    rdir = base / name
    bdir = rdir / "bin"
    bdir.mkdir(parents=True, exist_ok=True)
    bin_file = bdir / "layerfs"
    bin_file.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(bin_file, 0o755 if executable else 0o644)
    return rdir


class TestOpsV2(unittest.TestCase):
    def _setup_repo_and_wt(
        self,
        env: TempStateEnv,
        *,
        name: str = "demo",
        cargo: bool = True,
        external_dirs: list[str] | None = None,
        initial_cap: int = 16,
        auto_stop_daemon: bool = True,
    ) -> tuple[Path, dict[str, Any], _UpgradeFakeLayerFS, Path]:
        assert env.paths is not None
        repo = make_temp_git_repo(env.root, name=name, cargo=cargo)
        lfs = _UpgradeFakeLayerFS(
            home=str(env.root / f"lfs-home-{name}"),
            initial_workspaces_capacity=initial_cap,
            auto_stop_daemon=auto_stop_daemon,
        )
        lc.init_repo(
            str(repo),
            f"st{name}/{name}",
            layerfs_bin="/fake/bin/layerfs",
            external_dirs=external_dirs if external_dirs is not None else (["target"] if cargo else []),
            external_dirs_root=str(env.external_dirs_root),
            lfs=lfs,
            paths=env.paths,
            mounts_provider=lfs.mounts_provider,
            sync_runner=_fake_sync_runner,
        )
        cfg, _ = cfg_mod.load_config(str(repo), paths=env.paths)
        wt = env.root / f"wt-{name}"
        lc.create_layout(cfg, lfs, str(wt), f"feat/{name}", mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner)
        return repo, cfg, lfs, wt

    def test_status_report_aggregates_warnings_capacity_conflicts_and_recovery(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="st", cargo=True, external_dirs=["target"])
            # Simulate host capacity lower than configured 64
            host_name = lfs.host_machine_name()
            lfs.machines[host_name]["workspaces"] = 16
            # Simulate real_dir_conflict + unsynced lastRecovery + orphanBranches + lastError
            target_link = wt / "target"
            target_link.unlink()
            target_link.mkdir()
            (target_link / "artifact.o").write_text("obj", encoding="utf-8")
            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            rec["lastRecovery"] = {"synced": False, "headConflict": True, "conflictReason": "dirty_index", "message": "dirty index"}
            rec["orphanBranches"] = [{"branch": f"{rec['lfsBranch']}-2", "id": None}]
            rec["lastError"] = "previous warning"
            cfg_mod.save_receipt(cfg, rec)

            rep = ops_mod.status_report(env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertIsNone(rep["maintenance"])
            self.assertIsNone(rep["watch"])
            self.assertIn("nofile", rep["platform"])
            self.assertEqual(len(rep["repositories"]), 1)
            r0 = rep["repositories"][0]
            self.assertEqual(r0["hostWorkspacesActual"], 16)
            self.assertEqual(r0["workspaceCapacity"], 64)
            self.assertTrue(any("restart LayerFS daemon" in w for w in r0["warnings"]))
            self.assertIsNotNone(r0["storeFormat"])
            self.assertIsNotNone(r0["baseline"])

            self.assertEqual(len(rep["receipts"]), 1)
            w0 = rep["receipts"][0]
            self.assertTrue(w0["healthy"])
            self.assertTrue(w0["mounted"])
            self.assertTrue(any("real_dir_conflict" in w and "doctor --fix" in w for w in w0["warnings"]))
            self.assertTrue(any("HEAD recovery conflict" in w for w in w0["warnings"]))
            self.assertTrue(any("orphanBranches" in w for w in w0["warnings"]))
            self.assertTrue(any("lastError" in w for w in w0["warnings"]))

    def test_doctor_audit_and_fix_capacity_excludes_remount_and_real_dir_migration(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="doc", cargo=True, external_dirs=["target"])
            host_name = lfs.host_machine_name()
            lfs.machines[host_name]["workspaces"] = 16
            # Corrupt managed excludes by wiping info/exclude
            excl = Path(git_mod.git_common_dir(str(repo))) / "info" / "exclude"
            excl.write_text("# user exclude\n", encoding="utf-8")
            # Replace symlink with real dir inside mount containing files
            tlink = wt / "target"
            apfs_target = Path(os.readlink(tlink))
            tlink.unlink()
            tlink.mkdir()
            (tlink / "debug").mkdir()
            (tlink / "debug" / "app.bin").write_text("compiled-bytes", encoding="utf-8")

            # Audit (fix=False): reports issues & real_dir_conflict warning, leaves real dir untouched
            audit = ops_mod.doctor_report(fix=False, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertFalse(audit["ok"])
            codes = {i["code"] for i in audit["issues"]}
            self.assertIn("workspace_capacity_low", codes)
            self.assertIn("managed_excludes_out_of_sync", codes)
            self.assertTrue(any(w["code"] == "real_dir_conflict" for w in audit["warnings"]))
            self.assertTrue(tlink.is_dir() and not tlink.is_symlink())

            # Fix=True with empty APFS target -> safely migrates data to APFS, replaces with symlink
            fixed = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertTrue(fixed["ok"], fixed)
            fix_codes = {f["code"] for f in fixed["fixes"]}
            self.assertIn("workspace_capacity_updated", fix_codes)
            self.assertIn("managed_excludes_synced", fix_codes)
            self.assertIn("real_dir_conflict_migrated", fix_codes)
            self.assertEqual(lfs.machines[host_name]["workspaces"], 64)
            self.assertTrue(tlink.is_symlink())
            self.assertEqual(Path(os.readlink(tlink)), apfs_target)
            self.assertEqual((apfs_target / "debug" / "app.bin").read_text(encoding="utf-8"), "compiled-bytes")

            # Now test safety refusal: non-empty APFS target + new real dir conflict -> NEVER deletes real dir
            tlink.unlink()
            tlink.mkdir()
            (tlink / "precious.txt").write_text("do-not-lose", encoding="utf-8")
            refused = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertFalse(refused["ok"])
            self.assertTrue(any(i["code"] == "real_dir_conflict_refused" for i in refused["issues"]))
            self.assertTrue(tlink.is_dir() and not tlink.is_symlink())
            self.assertEqual((tlink / "precious.txt").read_text(encoding="utf-8"), "do-not-lose")

            # Restore symlink cleanly and test lost-mount remount via doctor --fix
            shutil.rmtree(tlink)
            os.symlink(str(apfs_target), str(tlink))
            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            lfs.workspace_unmount(rec["workspace"], discard=True)
            remounted = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertTrue(remounted["ok"], remounted)
            self.assertTrue(any(f["code"] == "remounted_lost_workspace" for f in remounted["fixes"]))
            self.assertIn(cfg_mod.norm_abs(str(wt)), lfs.active_mounts)

    def test_doctor_real_dir_migration_failure_preserves_nfs_dir(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="migfail", cargo=True, external_dirs=["target"])
            tlink = wt / "target"
            apfs_target = Path(os.readlink(tlink))
            shutil.rmtree(apfs_target)
            tlink.unlink()
            tlink.mkdir()
            (tlink / "keep.o").write_text("important", encoding="utf-8")

            with mock.patch("shutil.copytree", side_effect=OSError("disk full")):
                res = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertFalse(res["ok"])
            self.assertTrue(any(i["code"] == "real_dir_conflict_refused" for i in res["issues"]))
            self.assertTrue(tlink.is_dir() and not tlink.is_symlink())
            self.assertEqual((tlink / "keep.o").read_text(encoding="utf-8"), "important")

    def test_gc_state_cleans_orphans_spares_live_and_baselines_and_compacts_dedup(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo1, cfg1, lfs1, wt1 = self._setup_repo_and_wt(env, name="gc1", cargo=True, external_dirs=["target"])
            # Maintenance blocks gc
            cfg_mod.write_maintenance(env.paths, {"id": "m1", "planFile": str(env.paths.upgrades / "m1.json"), "phase": "running", "status": "running", "operation": "upgrade"})
            with self.assertRaises(MaintenanceActiveError):
                ops_mod.gc_state(paths=env.paths, lfs_factory=lambda _c: lfs1, mounts_provider=lfs1.mounts_provider)
            cfg_mod.clear_maintenance(env.paths, "m1")

            # Add second config sharing the same store to verify store_compact deduplication
            repo2 = make_temp_git_repo(env.root, name="gc2")
            cfg2 = env.make_config(repo2, lfs_project=f"{cfg1['store']}/gc2", external_dirs=[])
            cfg2["store"] = cfg1["store"]
            cfg_mod.save_config(cfg2, paths=env.paths)

            # Create orphan tmp dir + referenced tmp dir
            orphan_tmp = env.paths.tmp / "tsync-deadbeef"
            orphan_tmp.mkdir()
            (orphan_tmp / "junk").write_text("x", encoding="utf-8")
            live_tmp = env.paths.tmp / "tsync-livecafe"
            live_tmp.mkdir()
            cfg_mod.atomic_write_json(env.paths.journals / "sync-active.json", {"tempPath": str(live_tmp)})

            # Create dead create_failed receipt (branch missing, unmounted)
            dead_wt = env.root / "wt-dead"
            dead_wt.mkdir()
            dead_rec = env.make_receipt(cfg1, dead_wt, home=lfs1.home_path, phase="create_failed", workspace=None, workspaceId=None)
            cfg_mod.save_receipt(cfg1, dead_rec)

            # Create orphan APFS dir + baselines dir under <externalDirsRoot>/<repoKey>
            repo_ext = env.external_dirs_root / cfg1["repoKey"]
            orphan_apfs = repo_ext / "0123456789abcdef"
            orphan_apfs.mkdir(parents=True, exist_ok=True)
            (orphan_apfs / "old.o").write_text("z", encoding="utf-8")
            baselines_dir = repo_ext / "baselines" / "b-123"
            baselines_dir.mkdir(parents=True, exist_ok=True)
            (baselines_dir / "keep.o").write_text("keep", encoding="utf-8")

            res = ops_mod.gc_state(compact=True, paths=env.paths, lfs_factory=lambda _c: lfs1, mounts_provider=lfs1.mounts_provider)
            self.assertIn(cfg_mod.norm_abs(str(dead_wt)), res["removedReceipts"])
            self.assertIsNone(cfg_mod.load_receipt(cfg1, str(dead_wt)))
            self.assertIn(cfg_mod.norm_abs(str(orphan_tmp)), res["removedTmp"])
            self.assertTrue(live_tmp.exists())
            self.assertIn(cfg_mod.norm_abs(str(orphan_apfs)), res["removedExternalDirs"])
            self.assertTrue(baselines_dir.exists())
            # Live wt1 APFS dir must remain untouched
            live_rec = cfg_mod.load_receipt(cfg1, str(wt1))
            assert live_rec is not None
            self.assertTrue(Path(ext_mod.external_worktree_dir(cfg1, live_rec)).exists())
            # Compact called exactly once for shared store
            compact_calls = [c for c in lfs1.calls if c[0] == "store_compact"]
            self.assertEqual(len(compact_calls), 1)
            self.assertEqual(res["compactedStores"], [cfg1["store"]])

    def test_upgrade_runtime_happy_path_and_failure_rollbacks(self) -> None:
        # 1. Happy path
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="upok", cargo=True, external_dirs=["target"])
            rt = _make_runtime_dir(env.root, "rt-v2")
            res = ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=2.0)
            self.assertEqual(res["status"], "upgraded")
            self.assertFalse(cfg_mod.maintenance_active(env.paths))
            self.assertEqual(res["upgradedStores"], [cfg["store"]])
            self.assertTrue(Path(res["backupRoot"], cfg["store"], "store.sqlite").exists())
            reloaded, _ = cfg_mod.load_config(cfg["repoRoot"], paths=env.paths)
            self.assertEqual(reloaded["layerfsRuntime"], cfg_mod.real(str(rt)))
            self.assertEqual(reloaded["layerfsBin"], cfg_mod.real(str(rt / "bin" / "layerfs")))
            self.assertIn(cfg_mod.norm_abs(str(wt)), lfs.active_mounts)
            self.assertTrue((wt / "target").is_symlink())

        # 2. Invalid runtime path / non-executable binary rejected before maintenance
        with TempStateEnv() as env:
            assert env.paths is not None
            bad_rt = _make_runtime_dir(env.root, "rt-bad", executable=False)
            with self.assertRaisesRegex(AppError, "not executable"):
                ops_mod.upgrade_runtime(str(bad_rt), paths=env.paths)
            self.assertFalse(cfg_mod.maintenance_active(env.paths))

        # 3. Daemon stop timeout -> rolls back remount with old runtime and clears maintenance
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="upto", cargo=False, external_dirs=[], auto_stop_daemon=False)
            rt = _make_runtime_dir(env.root, "rt-v2")
            with self.assertRaisesRegex(AppError, "timed out waiting for daemon stop"):
                ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=0.05)
            self.assertFalse(cfg_mod.maintenance_active(env.paths))
            self.assertIn(cfg_mod.norm_abs(str(wt)), lfs.active_mounts)

        # 4. store_upgrade fails after mutating store -> restores backup store, restores config, remounts old, clears maintenance
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="upfail", cargo=False, external_dirs=[])
            orig_bin = cfg["layerfsBin"]
            rt = _make_runtime_dir(env.root, "rt-v2")
            store_file = Path(lfs.home_path) / "store" / cfg["store"] / "store.sqlite"

            def corrupt_and_fail(store: str) -> dict[str, Any]:
                store_file.write_text("CORRUPTED-HALF-UPGRADE", encoding="utf-8")
                raise AppError("store format migration failed")

            with mock.patch.object(lfs, "store_upgrade", side_effect=corrupt_and_fail):
                with self.assertRaisesRegex(AppError, "rolled back cleanly"):
                    ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=2.0)
            self.assertFalse(cfg_mod.maintenance_active(env.paths))
            self.assertEqual(store_file.read_text(encoding="utf-8"), "v1-store-data")
            reloaded, _ = cfg_mod.load_config(cfg["repoRoot"], paths=env.paths)
            self.assertEqual(reloaded["layerfsBin"], orig_bin)
            self.assertIn(cfg_mod.norm_abs(str(wt)), lfs.active_mounts)

        # 5. Phase 6 post-mount failure (refresh_worktree_index fails after workspace_mount) -> unmounts partial new, restores store/config, remounts old
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="upp6", cargo=False, external_dirs=[])
            orig_bin = cfg["layerfsBin"]
            rt = _make_runtime_dir(env.root, "rt-v2")
            store_file = Path(lfs.home_path) / "store" / cfg["store"] / "store.sqlite"
            calls = {"n": 0}
            orig_refresh = ops_mod.refresh_worktree_index

            def fail_first_refresh(root_arg: str, **kw: Any) -> bool:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise AppError("index refresh failed on new mount")
                return orig_refresh(root_arg, **kw)

            with mock.patch.object(ops_mod, "refresh_worktree_index", side_effect=fail_first_refresh):
                with self.assertRaisesRegex(AppError, "rolled back cleanly"):
                    ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=2.0)
            self.assertFalse(cfg_mod.maintenance_active(env.paths))
            self.assertEqual(store_file.read_text(encoding="utf-8"), "v1-store-data")
            reloaded, _ = cfg_mod.load_config(cfg["repoRoot"], paths=env.paths)
            self.assertEqual(reloaded["layerfsBin"], orig_bin)
            self.assertIn(cfg_mod.norm_abs(str(wt)), lfs.active_mounts)

        # 6. Double failure (store_upgrade fails AND rollback remount fails) -> preserves maintenance.json with backup details
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="updbl", cargo=False, external_dirs=[])
            rt = _make_runtime_dir(env.root, "rt-v2")
            with mock.patch.object(lfs, "store_upgrade", side_effect=AppError("upgrade boom")), \
                 mock.patch.object(lfs, "workspace_mount", side_effect=AppError("remount boom")):
                with self.assertRaisesRegex(AppError, "maintenance preserved, backups at"):
                    ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=2.0)
            self.assertTrue(cfg_mod.maintenance_active(env.paths))

    def test_install_tool_symlink_macos_and_copy_linux_isolated_home(self) -> None:
        with TempStateEnv() as env:
            # macOS symlink install
            mac_home = env.root / "mac-home"
            mac_home.mkdir()
            res_mac = ops_mod.install_tool(copy=False, home_dir=str(mac_home), macos=True, linux=False)
            bin_mac = Path(res_mac["binPath"])
            self.assertTrue(bin_mac.is_symlink())
            self.assertEqual(Path(os.readlink(bin_mac)), REPO_ROOT / "bin" / "t3-lfs-worktree")
            plist_path = Path(res_mac["serviceFile"])
            self.assertEqual(plist_path, mac_home / "Library" / "LaunchAgents" / cfg_mod.LAUNCH_AGENT_NAME)
            plist_text = plist_path.read_text(encoding="utf-8")
            self.assertEqual(plist_text, (REPO_ROOT / "examples" / "t3-layerfs-worktree.plist").read_text(encoding="utf-8"))
            parsed = plistlib.loads(plist_text.encode("utf-8"))
            self.assertEqual(parsed["SoftResourceLimits"]["NumberOfFiles"], 65536)
            self.assertIs(parsed["AbandonProcessGroup"], True)
            self.assertEqual(parsed["ProgramArguments"], ["/bin/sh", "-c", 'exec "$HOME/.local/bin/t3-lfs-worktree" watch --interval 1'])

            # Linux --copy install
            lin_home = env.root / "lin-home"
            lin_home.mkdir()
            res_lin = ops_mod.install_tool(copy=True, home_dir=str(lin_home), macos=False, linux=True)
            bin_lin = Path(res_lin["binPath"])
            self.assertTrue(bin_lin.is_file() and not bin_lin.is_symlink())
            self.assertTrue(bool(stat.S_IMODE(bin_lin.stat().st_mode) & 0o111))
            self.assertTrue(Path(res_lin["pkgDir"], "cli.py").is_file())
            unit_path = Path(res_lin["serviceFile"])
            self.assertEqual(unit_path, lin_home / ".config" / "systemd" / "user" / cfg_mod.SYSTEMD_UNIT_NAME)
            self.assertEqual(unit_path.read_text(encoding="utf-8"), (REPO_ROOT / "examples" / "t3-layerfs-worktree.service").read_text(encoding="utf-8"))

            # Smoke-run the installed --copy launcher in a real subprocess (isolated env)
            proc = subprocess.run(
                [str(bin_lin), "--help"],
                capture_output=True, text=True,
                env={**os.environ, "HOME": str(lin_home), "T3_LFS_STATE_DIR": str(env.state_root), "PYTHONPYCACHEPREFIX": str(env.root / "pyc")},
                timeout=15.0,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("t3-lfs-worktree", proc.stdout)

    def test_r1_f1_upgrade_partial_config_save_rolls_back_configs_and_preserves_maint_on_restore_error(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo1, cfg1, lfs1, wt1 = self._setup_repo_and_wt(env, name="f1a", cargo=False, external_dirs=[])
            repo2 = make_temp_git_repo(env.root, name="f1b", cargo=False)
            lc.init_repo(
                str(repo2), f"{cfg1['store']}/f1b", layerfs_bin="/fake/bin/layerfs",
                layerfs_root=str(lfs1.home_path), external_dirs=[], external_dirs_root=str(env.external_dirs_root),
                lfs=lfs1, paths=env.paths, mounts_provider=lfs1.mounts_provider, sync_runner=_fake_sync_runner,
            )
            cfg2, _ = cfg_mod.load_config(str(repo2), paths=env.paths)
            wt2 = env.root / "wt-f1b"
            lc.create_layout(cfg2, lfs1, str(wt2), "feat/f1b", mounts_provider=lfs1.mounts_provider, sync_runner=_fake_sync_runner)

            before = {
                r: json.loads(cfg_mod.config_file_for_repo(env.paths, r).read_text(encoding="utf-8"))
                for r in (cfg1["repoRoot"], cfg2["repoRoot"])
            }
            rt = _make_runtime_dir(env.root, "rt-f1")
            real_save = ops_mod.save_config
            calls = {"n": 0}

            def fail_second_save(config: dict[str, Any], *, paths: Any = None) -> Path:
                calls["n"] += 1
                if calls["n"] == 2:
                    raise AppError("injected ENOSPC on second config")
                return real_save(config, paths=paths)

            with mock.patch.object(ops_mod, "save_config", side_effect=fail_second_save):
                with self.assertRaisesRegex(AppError, "rolled back cleanly"):
                    ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs1, mounts_provider=lfs1.mounts_provider, stop_timeout=1.0)
            self.assertFalse(cfg_mod.maintenance_active(env.paths))
            for r, snap in before.items():
                self.assertEqual(json.loads(cfg_mod.config_file_for_repo(env.paths, r).read_text(encoding="utf-8")), snap)

            # If restoring config ALSO fails, maintenance must stay active with phase=rollback_failed.
            calls["n"] = 0

            def fail_from_second_onward(config: dict[str, Any], *, paths: Any = None) -> Path:
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise AppError("persistent ENOSPC")
                return real_save(config, paths=paths)

            with mock.patch.object(ops_mod, "save_config", side_effect=fail_from_second_onward):
                with self.assertRaisesRegex(AppError, "rollback failed"):
                    ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs1, mounts_provider=lfs1.mounts_provider, stop_timeout=1.0)
            maint = cfg_mod.read_maintenance(env.paths)
            self.assertIsNotNone(maint)
            assert maint is not None
            self.assertEqual(maint["phase"], "rollback_failed")

    def test_r1_f2_upgrade_rollback_refuses_store_restore_when_daemon_live_or_unmount_fails(self) -> None:
        # Case 1: Phase 6 fails on 1st remount after workspace_mount; daemon remains running -> never overwrite store.
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, _wt = self._setup_repo_and_wt(env, name="f2a", cargo=False, external_dirs=[])
            rt = _make_runtime_dir(env.root, "rt-f2a")
            in_remount = {"flag": False}
            orig_wm = ops_mod.write_maintenance
            real_mount = lfs.workspace_mount

            def flip_wm(p: Any, plan: dict[str, Any]) -> None:
                if plan.get("phase") == "remounting":
                    in_remount["flag"] = True
                    lfs.auto_stop_daemon = False
                return orig_wm(p, plan)

            def track_mount(project: str, branch: str, path: str, name: str, **kw: Any) -> dict[str, Any]:
                out = real_mount(project, branch, path, name, **kw)
                if in_remount["flag"]:
                    lfs.daemons[cfg["store"]]["ended"] = False
                return out

            restore_called: list[Any] = []
            with mock.patch.object(ops_mod, "write_maintenance", side_effect=flip_wm), \
                 mock.patch.object(lfs, "workspace_mount", side_effect=track_mount), \
                 mock.patch.object(ops_mod, "_restore_store_backups", side_effect=lambda b: restore_called.append(b)), \
                 mock.patch.object(ops_mod, "refresh_worktree_index", side_effect=AppError("post-mount boom")):
                with self.assertRaisesRegex(AppError, "refusing to restore store backups while daemon still running"):
                    ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=0.15)
            self.assertEqual(restore_called, [])
            maint = cfg_mod.read_maintenance(env.paths)
            self.assertIsNotNone(maint)
            assert maint is not None
            self.assertEqual(maint["phase"], "rollback_failed")

        # Case 2: Phase 6 new mount fails to unmount during rollback -> never overwrite store.
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, _wt = self._setup_repo_and_wt(env, name="f2b", cargo=False, external_dirs=[])
            rt = _make_runtime_dir(env.root, "rt-f2b")
            in_remount = {"flag": False}
            orig_wm = ops_mod.write_maintenance
            real_unmount = lfs.workspace_unmount

            def flip_wm2(p: Any, plan: dict[str, Any]) -> None:
                if plan.get("phase") == "remounting":
                    in_remount["flag"] = True
                return orig_wm(p, plan)

            def fail_new_unmount(ws: str, *, discard: bool = False) -> dict[str, Any]:
                if in_remount["flag"]:
                    raise Refusal(["workspace", "unmount", ws], "Busy", "cannot unmount new mount")
                return real_unmount(ws, discard=discard)

            restore_called2: list[Any] = []
            with mock.patch.object(ops_mod, "write_maintenance", side_effect=flip_wm2), \
                 mock.patch.object(lfs, "workspace_unmount", side_effect=fail_new_unmount), \
                 mock.patch.object(ops_mod, "_restore_store_backups", side_effect=lambda b: restore_called2.append(b)), \
                 mock.patch.object(ops_mod, "refresh_worktree_index", side_effect=AppError("post-mount boom")):
                with self.assertRaisesRegex(AppError, "rollback failed"):
                    ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=0.15)
            self.assertEqual(restore_called2, [])
            self.assertTrue(cfg_mod.maintenance_active(env.paths))

    def test_r1_f3_gc_spares_recent_staging_tmp_and_locked_tsync_but_cleans_stale_staging(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, _wt = self._setup_repo_and_wt(env, name="f3", cargo=False, external_dirs=[])
            fresh_export = env.paths.tmp / "lfs-export-active01"
            fresh_export.mkdir()
            (fresh_export / "file.txt").write_text("active", encoding="utf-8")

            stale_export = env.paths.tmp / "lfs-export-stale01"
            stale_export.mkdir()
            stale_file = stale_export / "old.txt"
            stale_file.write_text("old", encoding="utf-8")
            old_ts = time.time() - 7200.0
            os.utime(stale_file, (old_ts, old_ts))
            os.utime(stale_export, (old_ts, old_ts))

            tsync_dir = env.paths.tmp / "tsync-locked01"
            tsync_dir.mkdir()

            # Under active project lock: both fresh staging and unreferenced tsync are spared; stale staging is removed.
            with cfg_mod.file_lock(env.paths.locks / f"project-{cfg_mod.project_key(cfg)}.lock", timeout=5.0):
                res1 = ops_mod.gc_state(paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertTrue(fresh_export.exists())
            self.assertTrue(tsync_dir.exists())
            self.assertFalse(stale_export.exists())
            self.assertIn(cfg_mod.norm_abs(str(stale_export)), res1["removedTmp"])

            # Without project lock: unreferenced tsync is cleaned, fresh staging still spared.
            res2 = ops_mod.gc_state(paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertTrue(fresh_export.exists())
            self.assertFalse(tsync_dir.exists())
            self.assertIn(cfg_mod.norm_abs(str(tsync_dir)), res2["removedTmp"])

    def test_r1_f4_f5_doctor_migration_symlink_step_failure_and_parent_chain_symlink_refusal(self) -> None:
        # F4: os.symlink failure restores source real dir 100% intact.
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="f4", cargo=True, external_dirs=["target"])
            tlink = wt / "target"
            apfs_target = Path(os.readlink(tlink))
            tlink.unlink()
            shutil.rmtree(apfs_target)
            tlink.mkdir()
            (tlink / "sub").mkdir()
            (tlink / "sub" / "a.o").write_text("AAA", encoding="utf-8")
            real_symlink = os.symlink

            def fail_link(src: str, dst: str, *a: Any, **kw: Any) -> None:
                if os.path.normpath(str(dst)) == os.path.normpath(str(tlink)):
                    raise OSError(28, "ENOSPC")
                return real_symlink(src, dst, *a, **kw)

            with mock.patch("os.symlink", side_effect=fail_link):
                res = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertFalse(res["ok"])
            self.assertTrue(any(i["code"] == "real_dir_conflict_refused" for i in res["issues"]))
            self.assertTrue(tlink.is_dir() and not tlink.is_symlink())
            self.assertEqual((tlink / "sub" / "a.o").read_text(encoding="utf-8"), "AAA")

        # F5: intermediate symlink in APFS parent chain refused before os.makedirs.
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="f5", cargo=True, external_dirs=["target"])
            tlink = wt / "target"
            real_repo_ext = env.external_dirs_root / cfg["repoKey"]
            alt_repo_ext = env.external_dirs_root / "alt-inside"
            os.rename(real_repo_ext, alt_repo_ext)
            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            shutil.rmtree(alt_repo_ext / rec["id"], ignore_errors=True)
            tlink.unlink()
            tlink.mkdir()
            (tlink / "keep.o").write_text("keep", encoding="utf-8")
            os.symlink(str(alt_repo_ext), str(real_repo_ext))

            res = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertFalse(res["ok"])
            self.assertFalse(any(f["code"] == "real_dir_conflict_migrated" for f in res["fixes"]))
            self.assertTrue(any(i["code"] == "real_dir_conflict_refused" for i in res["issues"]))
            self.assertTrue(tlink.is_dir() and not tlink.is_symlink())
            self.assertEqual((tlink / "keep.o").read_text(encoding="utf-8"), "keep")
            self.assertFalse((alt_repo_ext / rec["id"]).exists())

    def test_r1_f6_nb2_doctor_catches_external_link_and_exclude_errors_without_crashing(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="f6a", cargo=True, external_dirs=["target"])
            # Escape symlink in APFS parent -> inspect_external_links raises AppError; doctor returns structured issue.
            outside = env.root / "outside-f6"
            outside.mkdir()
            real_repo_ext = env.external_dirs_root / cfg["repoKey"]
            shutil.rmtree(real_repo_ext)
            os.symlink(str(outside), str(real_repo_ext))
            for fix_mode in (False, True):
                rep = ops_mod.doctor_report(fix=fix_mode, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
                self.assertFalse(rep["ok"])
                self.assertTrue(any(i["code"] == "external_link_inspect_failed" for i in rep["issues"]))

        # ensure_external_links raising AppError (file blocker at APFS target) -> external_link_fix_failed.
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="f6b", cargo=True, external_dirs=["target"])
            tlink = wt / "target"
            apfs_target = Path(os.readlink(tlink))
            tlink.unlink()
            shutil.rmtree(apfs_target)
            apfs_target.parent.mkdir(parents=True, exist_ok=True)
            apfs_target.write_text("blocker", encoding="utf-8")
            rep = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertFalse(rep["ok"])
            self.assertTrue(any(i["code"] == "external_link_fix_failed" for i in rep["issues"]))

        # NB2: unreadable info/exclude raises OSError -> reported as issue, does not crash.
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, _wt = self._setup_repo_and_wt(env, name="nb2", cargo=False, external_dirs=[])
            with mock.patch.object(Path, "read_bytes", side_effect=PermissionError(13, "Permission denied")):
                rep = ops_mod.doctor_report(fix=False, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertFalse(rep["ok"])
            self.assertTrue(any(i["code"] == "managed_excludes_out_of_sync" for i in rep["issues"]))

    def test_r1_f7_f8_f9_gc_orphan_branch_corrupt_receipt_and_compact_physical_store_dedup(self) -> None:
        # F7: dead receipt with live orphanBranches is skipped until orphan branch is removed.
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="f7", cargo=False, external_dirs=[])
            rec = cfg_mod.load_receipt(cfg, str(wt))
            assert rec is not None
            orphan_name = rec["lfsBranch"] + "-2"
            forked = lfs.branch_fork(rec["lfsProject"], orphan_name, "main")
            rec["orphanBranches"] = [{"branch": orphan_name, "id": forked.get("id")}]
            cfg_mod.save_receipt(cfg, rec)
            lfs.workspace_unmount(rec["workspace"], discard=True)
            lfs.branch_remove(rec["lfsProject"], rec["lfsBranch"])
            shutil.rmtree(wt)
            rec["phase"] = "removing_root"
            rec["workspace"] = None
            rec["workspaceId"] = None
            cfg_mod.save_receipt(cfg, rec)

            res1 = ops_mod.gc_state(paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertIsNotNone(cfg_mod.load_receipt(cfg, str(wt)))
            self.assertEqual(res1["removedReceipts"], [])
            self.assertTrue(any(orphan_name in s["reason"] for s in res1["skipped"]))

            lfs.branch_remove(rec["lfsProject"], orphan_name)
            res2 = ops_mod.gc_state(paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertIsNone(cfg_mod.load_receipt(cfg, str(wt)))
            self.assertIn(cfg_mod.norm_abs(str(wt)), res2["removedReceipts"])

        # F8: corrupt receipt file on disk still protects its <receiptId> APFS dir.
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, wt = self._setup_repo_and_wt(env, name="f8", cargo=True, external_dirs=["target"])
            wt_ext_dir = Path(os.readlink(wt / "target")).parent
            rfile = cfg_mod.receipt_file_for_root(env.paths, str(wt))
            rfile.write_text("{corrupt", encoding="utf-8")
            res = ops_mod.gc_state(paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertTrue(wt_ext_dir.exists())
            self.assertEqual(res["removedExternalDirs"], [])

        # F9: --compact deduplicates by (layerfs_home(lfs), store) across symlinked layerfsRoot aliases.
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo1, cfg1, lfs, _wt1 = self._setup_repo_and_wt(env, name="f9a", cargo=False, external_dirs=[])
            real_root = env.root / "lfs-real"
            real_root.mkdir()
            link_root = env.root / "lfs-link"
            os.symlink(str(real_root), str(link_root))
            lfs.home_path = str(real_root)
            cfg1["layerfsRoot"] = str(link_root)
            cfg_mod.save_config(cfg1, paths=env.paths)

            repo2 = make_temp_git_repo(env.root, name="f9b", cargo=False)
            cfg2 = env.make_config(repo2, lfs_project=f"{cfg1['store']}/f9b", external_dirs=[])
            cfg2["store"] = cfg1["store"]
            cfg2["layerfsRoot"] = str(real_root)
            cfg_mod.save_config(cfg2, paths=env.paths)

            lfs.calls.clear()
            res = ops_mod.gc_state(compact=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertEqual([c for c in lfs.calls if c[0] == "store_compact"], [("store_compact", (cfg1["store"],), {})])
            self.assertEqual(res["compactedStores"], [cfg1["store"]])

    def test_r1_f10_nb1_t3_json_icons_and_upgrade_remount_transient_bind_retry(self) -> None:
        # F10: examples/t3.json and README embedded template match and use only valid T3 schema icons.
        allowed_icons = {"play", "test", "lint", "configure", "build", "debug"}
        ex_doc = json.loads((REPO_ROOT / "examples" / "t3.json").read_text(encoding="utf-8"))
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        m = re.search(r"```json\s*\n(.*?)\n```", readme_text, re.S)
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(json.loads(m.group(1)), ex_doc)
        for script in ex_doc["scripts"]:
            self.assertIn(script["icon"], allowed_icons)

        # NB1: transient validate_workspace_identity failure during upgrade remount succeeds on retry.
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, _wt = self._setup_repo_and_wt(env, name="nb1", cargo=False, external_dirs=[])
            rt = _make_runtime_dir(env.root, "rt-nb1")
            real_vwi = ops_mod.validate_workspace_identity
            attempts = {"n": 0}

            def laggy_vwi(inv: Any, **kw: Any) -> Any:
                if kw.get("require_live") and attempts["n"] == 0:
                    attempts["n"] += 1
                    raise AppError("transient bind lag")
                return real_vwi(inv, **kw)

            with mock.patch.object(ops_mod, "validate_workspace_identity", side_effect=laggy_vwi):
                res = ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=2.0)
            self.assertEqual(res["status"], "upgraded")
            self.assertEqual(attempts["n"], 1)

    def test_e2e2_status_and_doctor_capacity_fallback_when_machine_list_omits_workspaces(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, _wt = self._setup_repo_and_wt(env, name="e2e2", cargo=False, external_dirs=[])
            host = lfs.host_machine_name()
            # LayerFS 2.0.0 machine list omits workspaces field
            lfs.machines[host].pop("workspaces", None)

            # Fallback to <home>/machine/<host>/record.json when sandbox_get carries no workspaces field
            rec_file = Path(lfs.home_path) / "machine" / host / "record.json"
            rec_file.parent.mkdir(parents=True, exist_ok=True)
            rec_file.write_text(json.dumps({"machine": host, "workspaces": 16}), encoding="utf-8")

            st = ops_mod.status_report(env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertEqual(st["repositories"][0]["hostWorkspacesActual"], 16)
            self.assertTrue(any("workspaces capacity is 16" in w for w in st["repositories"][0]["warnings"]))

            audit = ops_mod.doctor_report(fix=False, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertFalse(audit["ok"])
            self.assertTrue(any(i["code"] == "workspace_capacity_low" and i["actual"] == 16 for i in audit["issues"]))

            fixed = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertTrue(fixed["ok"], fixed)
            self.assertTrue(any(f["code"] == "workspace_capacity_updated" and f["from"] == 16 and f["to"] == 64 for f in fixed["fixes"]))
            self.assertEqual(lfs.machines[host]["workspaces"], 64)

            # Also verify sandbox_get daemon workspaces fallback when machine_list omits workspaces
            lfs.machines[host].pop("workspaces", None)
            sb_with_daemon = {
                "sandbox": "host", "state": "ready", "machine": host, "workspace_capacity": 64,
                "daemons": [{"store": cfg["store"], "workspaces": 32, "ended": False}], "workspaces": [],
            }
            with mock.patch.object(lfs, "sandbox_get", return_value=sb_with_daemon):
                st2 = ops_mod.status_report(env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertEqual(st2["repositories"][0]["hostWorkspacesActual"], 32)

    def test_nb_r1_1_doctor_fix_survives_backup_cleanup_oserror(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, _cfg, lfs, wt = self._setup_repo_and_wt(env, name="nbr11", cargo=True, external_dirs=["target"])
            tlink = wt / "target"
            apfs_target = Path(os.readlink(tlink))
            tlink.unlink()
            shutil.rmtree(apfs_target)
            tlink.mkdir()
            (tlink / "marker.txt").write_text("nb-r1-1-data", encoding="utf-8")

            with mock.patch.object(ops_mod, "rmtree_readonly", side_effect=OSError("simulated EIO cleaning staging backup")):
                rep = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertTrue(rep["ok"], rep)
            self.assertTrue(any(f["code"] == "real_dir_conflict_migrated" for f in rep["fixes"]))
            self.assertTrue(any(w["code"] == "migration_backup_leftover" for w in rep["warnings"]))
            self.assertTrue(tlink.is_symlink())
            self.assertEqual(Path(os.readlink(tlink)), apfs_target)
            self.assertEqual((apfs_target / "marker.txt").read_text(encoding="utf-8"), "nb-r1-1-data")

    def test_doctor_fix_defers_workspace_capacity_on_inuse_and_keeps_other_refusals_fatal(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, _cfg, lfs, _wt = self._setup_repo_and_wt(env, name="docinuse", cargo=False, external_dirs=[])
            host = lfs.host_machine_name()
            lfs.machines[host]["workspaces"] = 16
            inuse_err = Refusal(["machine", "update", host, "--workspaces", "64"], "InUse", f"Sandbox host runs on machine {host}")
            with mock.patch.object(lfs, "machine_update_workspaces", side_effect=inuse_err):
                rep = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertTrue(rep["ok"], rep)
            self.assertFalse(any(i["code"] == "machine_check_failed" for i in rep["issues"]))
            self.assertFalse(any(f["code"] == "workspace_capacity_updated" for f in rep["fixes"]))
            deferred = [w for w in rep["warnings"] if w["code"] == "workspace_capacity_deferred"]
            self.assertEqual(len(deferred), 1)
            self.assertIn("doctor --fix", deferred[0]["message"])
            self.assertEqual(deferred[0]["from"], 16)
            self.assertEqual(deferred[0]["to"], 64)
            self.assertIn("[warn]", env.paths.log_file.read_text(encoding="utf-8"))

            other_err = Refusal(["machine", "update", host, "--workspaces", "64"], "PermissionDenied", "denied")
            with mock.patch.object(lfs, "machine_update_workspaces", side_effect=other_err):
                rep_err = ops_mod.doctor_report(fix=True, paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider)
            self.assertFalse(rep_err["ok"])
            self.assertTrue(any(i["code"] == "machine_check_failed" for i in rep_err["issues"]))


    def test_upgrade_default_timeout_singular_and_legacy_store_dir_and_auto_onboard_sync(self) -> None:
        self.assertGreaterEqual(ops_mod.DEFAULT_UPGRADE_STOP_TIMEOUT, 90.0)
        # 1. Real LayerFS singular <home>/store/<store> backup + auto-onboard.json layerfsBin sync
        with TempStateEnv() as env:
            assert env.paths is not None
            _repo, cfg, lfs, _wt = self._setup_repo_and_wt(env, name="upao", cargo=False, external_dirs=[])
            ao_path = env.paths.root / "auto-onboard.json"
            ao_path.write_text(json.dumps({"version": 2, "enabled": True, "layerfsBin": cfg["layerfsBin"]}), encoding="utf-8")
            rt = _make_runtime_dir(env.root, "rt-v201")
            res = ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=2.0)
            self.assertEqual(res["status"], "upgraded")
            self.assertEqual(Path(res["backups"][0]["storeDir"]), Path(lfs.home_path) / "store" / cfg["store"])
            ao_after = json.loads(ao_path.read_text(encoding="utf-8"))
            self.assertEqual(ao_after["layerfsBin"], res["layerfsBin"])

            # Custom unrelated auto-onboard layerfsBin is left untouched on subsequent upgrade
            ao_path.write_text(json.dumps({"version": 2, "enabled": True, "layerfsBin": "/custom/other/layerfs"}), encoding="utf-8")
            rt2 = _make_runtime_dir(env.root, "rt-v202")
            ops_mod.upgrade_runtime(str(rt2), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=2.0)
            self.assertEqual(json.loads(ao_path.read_text(encoding="utf-8"))["layerfsBin"], "/custom/other/layerfs")

        # 2. Legacy <home>/stores/<store> fallback still works
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, name="uplegacy", cargo=False)
            lfs = _UpgradeFakeLayerFS(home=str(env.root / "lfs-home"), store_parent="stores")
            lc.init_repo(
                str(repo), "legstore/uplegacy", layerfs_bin="/fake/bin/layerfs",
                layerfs_root=str(lfs.home_path), external_dirs=[], external_dirs_root=str(env.external_dirs_root),
                lfs=lfs, paths=env.paths, mounts_provider=lfs.mounts_provider, sync_runner=_fake_sync_runner,
            )
            rt = _make_runtime_dir(env.root, "rt-leg")
            res = ops_mod.upgrade_runtime(str(rt), paths=env.paths, lfs_factory=lambda _c: lfs, mounts_provider=lfs.mounts_provider, stop_timeout=2.0)
            self.assertEqual(Path(res["backups"][0]["storeDir"]), Path(lfs.home_path) / "stores" / "legstore")

    def test_doctor_checks_linux_fuse_device_permissions_and_type(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            # 1. Missing device
            missing = str(env.root / "no-such-fuse")
            rep_missing = ops_mod.doctor_report(paths=env.paths, fuse_device_path=missing)
            self.assertFalse(rep_missing["ok"])
            self.assertTrue(any(i["code"] == "fuse_device_missing" for i in rep_missing["issues"]))

            # 2. Regular file instead of char device
            reg = env.root / "fake-fuse-file"
            reg.write_text("", encoding="utf-8")
            rep_invalid = ops_mod.doctor_report(paths=env.paths, fuse_device_path=str(reg))
            self.assertFalse(rep_invalid["ok"])
            self.assertTrue(any(i["code"] == "fuse_device_invalid" for i in rep_invalid["issues"]))

            # 3. Char device with 0600 root:root (inaccessible to current user)
            fake_stat = os.stat_result((stat.S_IFCHR | 0o600, 88, 5, 1, 0, 0, 0, 0, 0, 0))
            with mock.patch.object(ops_mod.os, "stat", return_value=fake_stat), \
                 mock.patch.object(ops_mod.os, "access", return_value=False):
                rep_denied = ops_mod.doctor_report(paths=env.paths, fuse_device_path="/dev/fuse")
            self.assertFalse(rep_denied["ok"])
            fuse_issues = [i for i in rep_denied["issues"] if i["code"] == "fuse_device_inaccessible"]
            self.assertEqual(len(fuse_issues), 1)
            self.assertEqual(fuse_issues[0]["mode"], "0600")
            self.assertIn("sudo chmod 0666 /dev/fuse", fuse_issues[0]["message"])

            # 4. Char device with 0666 accessible -> healthy
            fake_ok_stat = os.stat_result((stat.S_IFCHR | 0o666, 88, 5, 1, 0, 0, 0, 0, 0, 0))
            with mock.patch.object(ops_mod.os, "stat", return_value=fake_ok_stat), \
                 mock.patch.object(ops_mod.os, "access", return_value=True):
                rep_ok = ops_mod.doctor_report(paths=env.paths, fuse_device_path="/dev/fuse")
            self.assertTrue(rep_ok["ok"], rep_ok)


if __name__ == "__main__":
    unittest.main()
