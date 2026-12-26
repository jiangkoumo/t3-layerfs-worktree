"""Unit tests for t3_lfs_worktree.config (v1/v2 compatibility, validation, locks)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unicodedata
import unittest
from pathlib import Path

from t3_lfs_worktree.config import (
    DEFAULT_WORKSPACE_CAPACITY,
    MAX_WORKSPACE_CAPACITY,
    MIN_WORKSPACE_CAPACITY,
    Paths,
    atomic_write_json,
    clear_maintenance,
    config_file_for_repo,
    file_lock,
    forget_receipt,
    is_macos,
    load_config,
    load_config_for_repo_path,
    load_receipt,
    maintenance_active,
    norm_abs,
    normalize_external_dirs,
    normalize_workspace_capacity,
    path_id,
    real,
    require_no_maintenance,
    save_config,
    save_receipt,
    valid_receipt_lfs_branch,
    validate_receipt,
    write_maintenance,
)
from t3_lfs_worktree.errors import AppError, MaintenanceActiveError
from tests.v2.fakes import TempStateEnv, make_temp_git_repo


class TestConfigV1CompatAndValidation(unittest.TestCase):
    def test_v1_config_with_deprecated_fields_loads_with_v2_defaults(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="v1repo")
            repo_real = real(str(repo))
            rk = path_id(repo_real)
            raw_v1 = {
                "version": 1,
                "repoRoot": repo_real,
                "repoKey": rk,
                "lfsProject": "store1/v1repo",
                "adopt": {"enabled": True},
                "releasePending": True,
                "releaseKeepGitAdmin": False,
                "t3TaskFolderVisibility": "hidden",
                "autoSnapshot": True,
                "autoSnapshotSeconds": 300.0,
            }
            cfg_path = config_file_for_repo(env.paths, repo_real)
            atomic_write_json(cfg_path, raw_v1)

            cfg, paths = load_config(repo_real, paths=env.paths)
            self.assertEqual(paths.root, env.paths.root)
            self.assertEqual(cfg["version"], 1)
            self.assertEqual(cfg["workspaceCapacity"], DEFAULT_WORKSPACE_CAPACITY)
            self.assertFalse(cfg["keepBranchOnRemove"])
            self.assertEqual(cfg["externalDirs"], [])
            self.assertEqual(cfg["externalDirsRoot"], norm_abs(str(env.external_dirs_root)))

            # Write-back preserves version: 1 and does not corrupt existing structure.
            save_config(cfg, paths=env.paths)
            persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["version"], 1)
            self.assertEqual(persisted["workspaceCapacity"], 64)
            self.assertNotIn("stateDir", persisted)
            self.assertNotIn("configFile", persisted)

    def test_workspace_capacity_bounds_and_types(self) -> None:
        self.assertEqual(normalize_workspace_capacity(None), 64)
        self.assertEqual(normalize_workspace_capacity(MIN_WORKSPACE_CAPACITY), 1)
        self.assertEqual(normalize_workspace_capacity(MAX_WORKSPACE_CAPACITY), 256)
        for bad in (0, -1, 257, True, False, "64", 64.5):
            with self.assertRaises(AppError, msg=f"should reject {bad!r}"):
                normalize_workspace_capacity(bad)

    def test_external_dirs_normalization_and_rejections(self) -> None:
        self.assertEqual(normalize_external_dirs(None), [])
        self.assertEqual(normalize_external_dirs(["target/", "web/dist", "target"]), ["target", "web/dist"])
        for bad in (
            "target",
            [""],
            ["/abs/path"],
            ["~/home/path"],
            ["../escape"],
            ["a/../b"],
            ["."],
            ["a//b"],
            [".git"],
            [".git/hooks"],
            ["sub/.git"],
            [".GIT"],
            [".GIT/hooks"],
            [".Git/info/exclude"],
            ["sub/.Git/objects"],
            ["a\\b"],
            ["target", "target/debug"],
            ["a/b/c", "a/b"],
            [123],
        ):
            with self.assertRaises(AppError, msg=f"should reject {bad!r}"):
                normalize_external_dirs(bad)

        # Exact duplicates deduplicate, while case-variant conflicts fail on macOS.
        self.assertEqual(normalize_external_dirs(["target", "target"]), ["target"])
        if is_macos():
            for conflicting in (["Target", "target"], ["target", "Target"], ["a/Target", "a/target"]):
                with self.assertRaises(AppError, msg=f"should reject case conflict {conflicting!r}"):
                    normalize_external_dirs(conflicting)

    def test_norm_abs_keeps_final_symlink_literal_and_nfc_on_macos(self) -> None:
        with TempStateEnv() as env:
            real_dir = env.root / "real-parent"
            real_dir.mkdir()
            link_parent = env.root / "link-parent"
            os.symlink(real_dir, link_parent)
            target = env.root / "somewhere"
            target.mkdir()
            final_link = real_dir / "wt-link"
            os.symlink(target, final_link)

            resolved = norm_abs(str(link_parent / "wt-link"))
            self.assertEqual(resolved, os.path.join(real(str(real_dir)), "wt-link"))
            if is_macos():
                nfd = unicodedata.normalize("NFD", "cafe\u0301")
                nfc = unicodedata.normalize("NFC", nfd)
                self.assertTrue(norm_abs(str(real_dir / nfd)).endswith("/" + nfc))

    def test_v1_receipt_compat_and_new_fields_validation(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root)
            cfg = env.make_config(repo)
            wt_root = env.root / "wt-1"
            wt_root.mkdir()
            # Legacy v1 receipt without lastSnapshotGitHead and with deprecated fields.
            v1_receipt = env.make_receipt(
                cfg,
                wt_root,
                releasePending=True,
                adopt={"phase": "done"},
                autoSnapshotAt="2026-01-01T00:00:00Z",
            )
            save_receipt(cfg, v1_receipt)
            loaded = load_receipt(cfg, str(wt_root))
            assert loaded is not None
            validate_receipt(loaded, cfg, home=v1_receipt["home"])
            self.assertIsNone(loaded.get("lastSnapshotGitHead"))

            # Adding valid lastSnapshotGitHead & externalDirs succeeds.
            loaded["lastSnapshotGitHead"] = "a" * 40
            loaded["externalDirs"] = ["target"]
            save_receipt(cfg, loaded)
            reloaded = load_receipt(cfg, str(wt_root))
            assert reloaded is not None
            validate_receipt(reloaded, cfg, home=v1_receipt["home"])
            self.assertEqual(reloaded["lastSnapshotGitHead"], "a" * 40)

            # Tombstone suffix branch name is valid; invalid SHA or wrong branch is rejected.
            self.assertTrue(valid_receipt_lfs_branch(f"t3-{loaded['id']}-2", loaded["id"]))
            self.assertFalse(valid_receipt_lfs_branch(f"t3-{loaded['id']}-abc", loaded["id"]))

            bad_sha = dict(loaded, lastSnapshotGitHead="not-a-sha")
            with self.assertRaises(AppError):
                validate_receipt(bad_sha, cfg)
            with self.assertRaises(AppError):
                save_receipt(cfg, bad_sha)

            bad_ext = dict(loaded, externalDirs=["../evil"])
            with self.assertRaises(AppError):
                validate_receipt(bad_ext, cfg)

            forget_receipt(cfg, loaded)
            self.assertIsNone(load_receipt(cfg, str(wt_root)))

    def test_load_config_for_repo_path_resolves_symlink_and_subdir(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root)
            cfg = env.make_config(repo)
            sub = repo / "src" / "pkg"
            sub.mkdir(parents=True)
            link = env.root / "repo-symlink"
            os.symlink(repo, link)

            c1, _ = load_config_for_repo_path(str(sub), paths=env.paths)
            c2, _ = load_config_for_repo_path(str(link), paths=env.paths)
            self.assertEqual(c1["repoKey"], cfg["repoKey"])
            self.assertEqual(c2["repoKey"], cfg["repoKey"])

    def test_maintenance_marker_lifecycle(self) -> None:
        with TempStateEnv() as env:
            self.assertFalse(maintenance_active(env.paths))
            require_no_maintenance(env.paths, "create")
            write_maintenance(env.paths, {"id": "plan-1", "planFile": "/tmp/p.json", "phase": "backup"})
            self.assertTrue(maintenance_active(env.paths))
            with self.assertRaises(MaintenanceActiveError):
                require_no_maintenance(env.paths, "create")
            clear_maintenance(env.paths, plan_id="other")
            self.assertTrue(maintenance_active(env.paths))
            clear_maintenance(env.paths, plan_id="plan-1")
            self.assertFalse(maintenance_active(env.paths))

    def test_file_lock_reentrant_same_process_and_exclusive_cross_process(self) -> None:
        with TempStateEnv() as env:
            lock_path = env.paths.locks / "test.lock"
            with file_lock(lock_path, timeout=2.0):
                # Same-process reentrancy must succeed immediately.
                with file_lock(lock_path, timeout=0.5):
                    # A separate process must time out trying to acquire the same lock.
                    code = (
                        "from pathlib import Path; "
                        "from t3_lfs_worktree.config import file_lock; "
                        "from t3_lfs_worktree.errors import AppError\n"
                        f"p = Path({str(lock_path)!r})\n"
                        "try:\n"
                        "    with file_lock(p, timeout=0.15):\n"
                        "        raise SystemExit(2)\n"
                        "except AppError:\n"
                        "    raise SystemExit(0)\n"
                    )
                    proc = subprocess.run(
                        [sys.executable, "-c", code],
                        capture_output=True,
                        text=True,
                        timeout=10.0,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
            # After releasing outer lock, another process can acquire it.
            code_ok = (
                "from pathlib import Path; "
                "from t3_lfs_worktree.config import file_lock\n"
                f"with file_lock(Path({str(lock_path)!r}), timeout=1.0):\n"
                "    pass\n"
            )
            proc2 = subprocess.run([sys.executable, "-c", code_ok], capture_output=True, text=True, timeout=10.0)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)


if __name__ == "__main__":
    unittest.main()
