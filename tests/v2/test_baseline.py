"""Unit tests for t3_lfs_worktree.baseline (Linux LayerFS branch + macOS APFS cp -cR)."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path
from typing import Any

from t3_lfs_worktree.baseline import (
    BaselineManager,
    REPO_BASELINE_CONFIG_FILE,
    baseline_record_file,
    baseline_status,
    build_baseline,
    clear_baseline,
    configure_baseline,
    effective_baseline_command,
    load_baseline_record,
    resolve_baseline_repo,
)
from t3_lfs_worktree.config import (
    atomic_write_json,
    load_config,
    write_maintenance,
)
from t3_lfs_worktree.contracts import BaselineProvider, BaselineSeed
from t3_lfs_worktree.errors import AppError, MaintenanceActiveError, Refusal
from t3_lfs_worktree.external_dirs import ensure_external_links, inspect_external_links
from t3_lfs_worktree.git_ops import git_stdout, run_git
from tests.v2.fakes import FakeLayerFS, TempStateEnv, make_temp_git_repo


class FakeLayerFSWithBranchIds(FakeLayerFS):
    """FakeLayerFS subclass that assigns stable branch IDs like real LayerFS."""

    def branch_fork(self, project: str, name: str, from_branch: str = "main", *, at: str | None = None) -> dict[str, Any]:
        out = super().branch_fork(project, name, from_branch, at=at)
        bid = self._next_id(f"branch-id-{name}")[:24]
        self.projects[project]["branches"][name]["id"] = bid
        out["id"] = bid
        return out

    def branch_get(self, project: str, branch: str) -> dict[str, Any] | None:
        out = super().branch_get(project, branch)
        if out is None:
            return None
        bid = self.projects[project]["branches"][branch].get("id")
        if bid is not None:
            out["id"] = bid
        return out


class TestBaseline(unittest.TestCase):
    def _init_project(self, env: TempStateEnv, fake: FakeLayerFS, repo: Path, project: str = "demo/app") -> str:
        fake.store_create(project.split("/", 1)[0])
        clean_src = env.root / f"clean-{repo.name}"
        clean_src.mkdir(parents=True, exist_ok=True)
        for item in repo.iterdir():
            if item.name == ".git":
                continue
            dst = clean_src / item.name
            if item.is_file():
                dst.write_bytes(item.read_bytes())
        fake.project_init(project, str(clean_src))
        return git_stdout(str(repo), ["rev-parse", "HEAD"])

    def test_resolve_baseline_repo_and_configure_baseline(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="cfg-repo", cargo=True)
            cfg = env.make_config(repo, external_dirs=["target"], workspaceCapacity=96)

            # Parent/sub --repo inheritance.
            self.assertIsNone(resolve_baseline_repo(None, None))
            self.assertEqual(resolve_baseline_repo(str(repo), None), str(repo))
            self.assertEqual(resolve_baseline_repo(None, str(repo)), str(repo))
            self.assertEqual(resolve_baseline_repo(f"  {repo} ", str(repo)), str(repo))
            with self.assertRaises(AppError):
                resolve_baseline_repo(str(repo), str(env.root / "other-repo"))

            # Configure local baselineCommand and verify persistence + preservation of other fields.
            res_set = configure_baseline(cfg, command="  cargo build --tests  ")
            self.assertEqual(res_set["status"], "configured")
            self.assertEqual(res_set["baselineCommand"], "cargo build --tests")
            self.assertEqual(res_set["effectiveSource"], "local-config")
            reloaded, _ = load_config(str(repo), paths=env.paths)
            self.assertEqual(reloaded["baselineCommand"], "cargo build --tests")
            self.assertEqual(reloaded["externalDirs"], ["target"])
            self.assertEqual(reloaded["workspaceCapacity"], 96)

            # Invalid combinations rejected.
            with self.assertRaises(AppError):
                configure_baseline(cfg, command="echo hi", clear=True)
            with self.assertRaises(AppError):
                configure_baseline(cfg, command="   ")

            # Clear removes local baselineCommand while preserving other fields.
            res_clr = configure_baseline(cfg, clear=True)
            self.assertEqual(res_clr["status"], "cleared")
            self.assertIsNone(res_clr["baselineCommand"])
            self.assertNotIn("baselineCommand", cfg)
            reloaded2, _ = load_config(str(repo), paths=env.paths)
            self.assertNotIn("baselineCommand", reloaded2)
            self.assertEqual(reloaded2["externalDirs"], ["target"])

            # Maintenance active blocks configure.
            assert env.paths is not None
            write_maintenance(env.paths, {"id": "m1", "planFile": "/tmp/p", "phase": "upgrade", "status": "running", "operation": "upgrade"})
            with self.assertRaises(MaintenanceActiveError):
                configure_baseline(cfg, command="echo blocked")

    def test_effective_baseline_command_priority_and_repo_config(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="cmd-repo")
            cfg = env.make_config(repo)
            c0 = git_stdout(str(repo), ["rev-parse", "HEAD"])

            # Neither local config nor repo file -> AppError.
            with self.assertRaises(AppError):
                effective_baseline_command(cfg, str(repo), c0)

            # Commit .t3-layerfs-baseline.json -> picked up automatically.
            (repo / REPO_BASELINE_CONFIG_FILE).write_text(
                json.dumps({"baselineCommand": "cargo check --workspace"}) + "\n", encoding="utf-8"
            )
            run_git(str(repo), ["add", REPO_BASELINE_CONFIG_FILE])
            run_git(str(repo), ["commit", "-m", "add repo baseline config"])
            c1 = git_stdout(str(repo), ["rev-parse", "HEAD"])
            self.assertEqual(effective_baseline_command(cfg, str(repo), c1), ("cargo check --workspace", REPO_BASELINE_CONFIG_FILE))

            # Local config overrides repo commit file.
            configure_baseline(cfg, command="cargo build --bin app")
            self.assertEqual(effective_baseline_command(cfg, str(repo), c1), ("cargo build --bin app", "local-config"))

            # Malformed repo JSON raises AppError when local config is cleared.
            configure_baseline(cfg, clear=True)
            (repo / REPO_BASELINE_CONFIG_FILE).write_text("{broken json", encoding="utf-8")
            run_git(str(repo), ["add", REPO_BASELINE_CONFIG_FILE])
            run_git(str(repo), ["commit", "-m", "break json"])
            c2 = git_stdout(str(repo), ["rev-parse", "HEAD"])
            with self.assertRaises(AppError):
                effective_baseline_command(cfg, str(repo), c2)

    def test_linux_layerfs_branch_full_lifecycle_rebuild_invalidation_and_rollback(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="linux-repo", cargo=True)
            cfg = env.make_config(repo, version=2)
            configure_baseline(cfg, command="mkdir -p out && echo built > out/a.o")
            fake = FakeLayerFSWithBranchIds(home=str(env.root / "lfs-home"), host_machine="linux-host", materialize_mounts=True)
            head = self._init_project(env, fake, repo)
            sync_called: list[str] = []

            def fake_sync(c: dict[str, Any], lfs: Any) -> dict[str, Any]:
                sync_called.append(c["lfsProject"])
                return {"gitCommit": head}

            # Inject a Conflict refusal on first branch_fork to prove tombstone-safe retry.
            fake.fail_next("branch_fork", Refusal(["branch", "fork"], "Conflict", "tombstoned", {"code": "BranchTombstone"}))

            # Build 1 using default subprocess.run execution (verifies real shell + log file + writeback=True).
            b1 = build_baseline(cfg, fake, macos=False, sync_main_fn=fake_sync)
            self.assertEqual(b1["status"], "built")
            self.assertEqual(b1["kind"], "layerfs_branch")
            self.assertTrue(b1["branch"].startswith("t3-baseline-"))
            self.assertTrue(b1["branchId"])
            self.assertEqual(b1["gitCommit"], head)
            self.assertGreater(b1["maxMtimeNs"], 0)
            self.assertEqual(sync_called, [cfg["lfsProject"]])
            self.assertTrue(Path(b1["buildLog"]).is_file())
            # Verify writeback=True was requested and normal unmount (discard=False) was used.
            mount_calls = [kw for name, _a, kw in fake.calls if name == "workspace_mount"]
            unmount_calls = [kw for name, _a, kw in fake.calls if name == "workspace_unmount"]
            self.assertEqual(mount_calls[-1]["writeback"], True)
            self.assertEqual(unmount_calls[-1]["discard"], False)
            self.assertEqual(fake.workspaces, {})

            # BaselineManager satisfies BaselineProvider and resolves valid seed.
            mgr = BaselineManager(fake, macos=False)
            self.assertIsInstance(mgr, BaselineProvider)
            seed1 = mgr.resolve_for_create(cfg, head)
            self.assertEqual(
                seed1,
                BaselineSeed(kind="layerfs_branch", git_commit=head, branch=b1["branch"], branch_id=b1["branchId"]),
            )
            st1 = baseline_status(cfg, fake, macos=False)
            self.assertTrue(st1["exists"] and st1["valid"])
            self.assertEqual(st1["backend"], "layerfs_branch")

            # Platform mismatch (macos=True) rejects Linux baseline record with warn log.
            self.assertIsNone(BaselineManager(fake, macos=True).resolve_for_create(cfg, head))
            self.assertFalse(baseline_status(cfg, fake, macos=True)["valid"])

            # Failed build 2 (command error) MUST rollback temp branch/workspace and preserve baseline 1!
            with self.assertRaises(AppError):
                build_baseline(cfg, fake, macos=False, command_runner=lambda *a: (2, "compile error"))
            self.assertEqual(fake.workspaces, {})
            self.assertEqual(load_baseline_record(cfg)["branch"], b1["branch"])
            self.assertIsNotNone(fake.branch_get(cfg["lfsProject"], b1["branch"]))
            self.assertEqual(len([b for b in fake.branch_list_all(cfg["lfsProject"]) if b["branch"] != "main"]), 1)

            # Timeout failure also rolls back cleanly and preserves baseline 1.
            def timeout_runner(*_args: Any) -> int:
                raise subprocess.TimeoutExpired(cmd="build", timeout=1.0)

            with self.assertRaises(AppError):
                build_baseline(cfg, fake, macos=False, timeout=1.0, command_runner=timeout_runner)
            self.assertEqual(load_baseline_record(cfg)["branch"], b1["branch"])
            self.assertEqual(len([b for b in fake.branch_list_all(cfg["lfsProject"]) if b["branch"] != "main"]), 1)

            # Commit failure also rolls back cleanly and preserves baseline 1.
            fake.fail_next("workspace_commit", Refusal(["workspace", "commit"], "Busy", "store busy"))
            with self.assertRaises(Refusal):
                build_baseline(cfg, fake, macos=False, command_runner=lambda *a: 0)
            self.assertEqual(fake.workspaces, {})
            self.assertEqual(load_baseline_record(cfg)["branch"], b1["branch"])
            self.assertEqual(len([b for b in fake.branch_list_all(cfg["lfsProject"]) if b["branch"] != "main"]), 1)

            # Successful rebuild 2 replaces record and removes old baseline branch b1!
            b2 = build_baseline(
                cfg, fake, macos=False,
                command_runner=lambda cmd, cwd, env_m, log_p, to: (Path(cwd, "art.bin").write_text("v2", encoding="utf-8"), 0)[1],
            )
            self.assertNotEqual(b2["branch"], b1["branch"])
            self.assertIsNone(fake.branch_get(cfg["lfsProject"], b1["branch"]))
            self.assertIsNotNone(fake.branch_get(cfg["lfsProject"], b2["branch"]))

            # Branch ID tampering invalidates seed and logs warning.
            fake.projects[cfg["lfsProject"]]["branches"][b2["branch"]]["id"] = "tampered-branch-id"
            self.assertIsNone(mgr.resolve_for_create(cfg, head))
            self.assertEqual(baseline_status(cfg, fake, macos=False)["reason"], "branch_id_mismatch")
            assert env.paths is not None
            self.assertIn("branch_id_mismatch", env.paths.log_file.read_text(encoding="utf-8"))

            # Restore id, then remove branch -> branch_missing invalidation.
            fake.projects[cfg["lfsProject"]]["branches"][b2["branch"]]["id"] = b2["branchId"]
            self.assertIsNotNone(mgr.resolve_for_create(cfg, head))
            fake.branch_remove(cfg["lfsProject"], b2["branch"])
            self.assertIsNone(mgr.resolve_for_create(cfg, head))
            self.assertEqual(baseline_status(cfg, fake, macos=False)["reason"], "branch_missing")

            # clear_baseline removes record even when branch is already gone.
            clr = clear_baseline(cfg, fake)
            self.assertEqual(clr["status"], "cleared")
            self.assertTrue(clr["removedRecord"])
            self.assertIsNone(clr["removedBranch"])
            self.assertFalse(baseline_record_file(cfg).exists())
            self.assertEqual(clear_baseline(cfg, fake)["status"], "absent")

    def test_macos_apfs_dir_backend_zero_store_growth_rollback_and_security(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="mac-repo", cargo=True)
            cfg_empty = env.make_config(repo, external_dirs=[])
            fake = FakeLayerFS(home=str(env.root / "lfs-home"), host_machine="macos-host", materialize_mounts=True)
            head = self._init_project(env, fake, repo)

            # Empty externalDirs MUST be refused immediately on macOS.
            fake.calls.clear()
            with self.assertRaises(AppError):
                build_baseline(cfg_empty, fake, command="echo hi", macos=True)
            self.assertEqual(fake.calls, [])

            cfg = env.make_config(repo, external_dirs=["target", "web/dist"])
            configure_baseline(cfg, command="build-mac")

            def runner_v1(cmd: str, cwd: str, env_m: dict[str, str], log_p: Path, to: float) -> tuple[int, str]:
                # Verify .git pointer exists during build and external dirs are symlinks into APFS.
                self.assertTrue((Path(cwd) / ".git").is_file())
                self.assertTrue((Path(cwd) / "target").is_symlink())
                self.assertTrue((Path(cwd) / "web" / "dist").is_symlink())
                (Path(cwd) / "target" / "debug").mkdir(parents=True, exist_ok=True)
                (Path(cwd) / "target" / "debug" / "app.bin").write_text("mac-v1", encoding="utf-8")
                (Path(cwd) / "web" / "dist" / "bundle.js").write_text("js-v1", encoding="utf-8")
                return 0, "ok"

            b1 = build_baseline(cfg, fake, macos=True, command_runner=runner_v1)
            self.assertEqual(b1["kind"], "apfs_dir")
            self.assertEqual(sorted(b1["externalSeeds"].keys()), ["target", "web/dist"])
            staging1 = Path(b1["stagingRoot"])
            self.assertTrue((staging1 / "target" / "debug" / "app.bin").read_text(encoding="utf-8") == "mac-v1")
            self.assertTrue((staging1 / "web" / "dist" / "bundle.js").read_text(encoding="utf-8") == "js-v1")

            # Store zero growth: workspace_unmount(discard=True) + branch_remove left ONLY `main`!
            self.assertEqual([b["branch"] for b in fake.branch_list_all(cfg["lfsProject"])], ["main"])
            self.assertEqual(fake.workspaces, {})
            unmount_calls = [kw for name, _a, kw in fake.calls if name == "workspace_unmount"]
            self.assertEqual(unmount_calls[-1]["discard"], True)
            commit_calls = [name for name, _a, _kw in fake.calls if name == "workspace_commit"]
            self.assertEqual(commit_calls, [])

            # Failed build MUST rollback temp branch, temp mount, AND newly created staging dir while preserving staging1!
            baselines_parent = staging1.parent
            with self.assertRaises(AppError):
                build_baseline(cfg, fake, macos=True, command_runner=lambda *a: (1, "boom"))
            self.assertEqual([b["branch"] for b in fake.branch_list_all(cfg["lfsProject"])], ["main"])
            self.assertEqual(list(baselines_parent.iterdir()), [staging1])
            self.assertEqual(load_baseline_record(cfg)["stagingRoot"], str(staging1))

            # Build that replaces target symlink with a real dir in mount MUST fail and preserve staging1!
            def bad_symlink_runner(cmd: str, cwd: str, env_m: dict[str, str], log_p: Path, to: float) -> int:
                os.unlink(os.path.join(cwd, "target"))
                os.mkdir(os.path.join(cwd, "target"))
                return 0

            with self.assertRaises(AppError):
                build_baseline(cfg, fake, macos=True, command_runner=bad_symlink_runner)
            self.assertEqual(list(baselines_parent.iterdir()), [staging1])

            # Rebuild 2 succeeds -> atomically updates record AND safely deletes old staging1!
            b2 = build_baseline(
                cfg, fake, macos=True,
                command_runner=lambda cmd, cwd, env_m, log_p, to: (
                    Path(cwd, "target", "v2.o").write_text("mac-v2", encoding="utf-8"),
                    0,
                )[1],
            )
            staging2 = Path(b2["stagingRoot"])
            self.assertNotEqual(staging2, staging1)
            self.assertFalse(staging1.exists())
            self.assertTrue((staging2 / "target" / "v2.o").is_file())
            self.assertEqual([b["branch"] for b in fake.branch_list_all(cfg["lfsProject"])], ["main"])

            # Partial overlap in config["externalDirs"] returns intersection; disjoint returns None.
            mgr = BaselineManager(fake, macos=True)
            cfg_partial = {**cfg, "externalDirs": ["target", "extra"]}
            seed_partial = mgr.resolve_for_create(cfg_partial, head)
            self.assertIsNotNone(seed_partial)
            assert seed_partial is not None
            self.assertEqual(seed_partial.external_seeds, {"target": b2["externalSeeds"]["target"]})
            self.assertIsNone(mgr.resolve_for_create({**cfg, "externalDirs": ["unmatched"]}, head))

            # Security: out-of-bounds record path rejected by load, resolve, AND clear (never deleted!).
            precious = env.root / "precious-outside"
            precious.mkdir()
            (precious / "keep.txt").write_text("safe", encoding="utf-8")
            tampered = dict(b2, stagingRoot=str(precious), externalSeeds={"target": str(precious / "target")})
            atomic_write_json(baseline_record_file(cfg), tampered)
            self.assertIsNone(load_baseline_record(cfg))
            self.assertIsNone(mgr.resolve_for_create(cfg, head))
            with self.assertRaises(AppError):
                clear_baseline(cfg, fake)
            self.assertTrue((precious / "keep.txt").is_file())

            # Corrupt non-JSON record file is cleared safely without touching any dirs.
            baseline_record_file(cfg).write_text("{broken-json", encoding="utf-8")
            clr_corrupt = clear_baseline(cfg, fake)
            self.assertTrue(clr_corrupt.get("corruptRecord"))
            self.assertFalse(baseline_record_file(cfg).exists())
            self.assertTrue((precious / "keep.txt").is_file())

            # Security: planted symlink under baselines/ pointing outside MUST be refused by resolve AND clear!
            atomic_write_json(baseline_record_file(cfg), b2)
            os.rename(staging2, env.root / "moved-staging2")
            os.symlink(str(precious), str(staging2))
            self.assertIsNone(mgr.resolve_for_create(cfg, head))
            with self.assertRaises(AppError):
                clear_baseline(cfg, fake)
            self.assertTrue((precious / "keep.txt").is_file())

            # Restore real staging2 and verify clean status + clear_baseline.
            os.unlink(staging2)
            os.rename(env.root / "moved-staging2", staging2)
            st_mac = baseline_status(cfg, fake, macos=True)
            self.assertTrue(st_mac["exists"] and st_mac["valid"])
            self.assertEqual(st_mac["backend"], "apfs_dir")
            clr_ok = clear_baseline(cfg, fake)
            self.assertEqual(clr_ok["status"], "cleared")
            self.assertEqual(clr_ok["removedApfsDir"], str(staging2))
            self.assertFalse(staging2.exists())
            self.assertFalse(baseline_record_file(cfg).exists())

    def test_macos_apfs_real_cp_cr_cow_clone_preserves_ns_mtime_and_isolates_writes(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="apfs-e2e-repo", cargo=True)
            cfg = env.make_config(repo, external_dirs=["target"])
            fake = FakeLayerFS(home=str(env.root / "lfs-home"), host_machine="macos-host", materialize_mounts=True)
            head = self._init_project(env, fake, repo)
            expected_ns = 1700000000_123456789

            def build_artifacts(cmd: str, cwd: str, env_m: dict[str, str], log_p: Path, to: float) -> int:
                deps = Path(cwd) / "target" / "debug" / "deps"
                deps.mkdir(parents=True, exist_ok=True)
                rlib = deps / "libdemo.rlib"
                rlib.write_text("original-baseline-rlib", encoding="utf-8")
                os.utime(rlib, ns=(expected_ns, expected_ns))
                dot = Path(cwd) / "target" / ".rustc_info.json"
                dot.write_text('{"version":"1.85"}\n', encoding="utf-8")
                os.utime(dot, ns=(expected_ns, expected_ns))
                return 0

            built = build_baseline(cfg, fake, command="cargo build", macos=True, command_runner=build_artifacts)
            seed = BaselineManager(fake, macos=True).resolve_for_create(cfg, head)
            self.assertIsNotNone(seed)
            assert seed is not None
            self.assertEqual(seed.kind, "apfs_dir")
            self.assertEqual(seed.git_commit, head)

            # Pass BaselineSeed.external_seeds into ensure_external_links (triggers real `/bin/cp -cR` on macOS).
            wt = env.root / "wt-thread-1"
            wt.mkdir()
            receipt = env.make_receipt(cfg, wt, home=fake.home_path)
            checks = ensure_external_links(cfg, receipt, seed_sources=seed.external_seeds)
            self.assertEqual([c.status for c in checks], ["created"])
            self.assertEqual([c.status for c in inspect_external_links(cfg, receipt)], ["ok"])

            cloned_rlib = wt / "target" / "debug" / "deps" / "libdemo.rlib"
            cloned_dot = wt / "target" / ".rustc_info.json"
            self.assertEqual(cloned_rlib.read_text(encoding="utf-8"), "original-baseline-rlib")
            self.assertEqual(cloned_dot.read_text(encoding="utf-8"), '{"version":"1.85"}\n')
            # Verify nanosecond mtime preservation through real APFS clonefile.
            self.assertEqual(os.stat(cloned_rlib).st_mtime_ns, expected_ns)
            self.assertEqual(os.stat(cloned_dot).st_mtime_ns, expected_ns)

            # Mutating the new worktree artifact MUST NOT affect the baseline APFS directory (CoW isolation).
            cloned_rlib.write_text("modified-in-new-worktree", encoding="utf-8")
            baseline_rlib = Path(built["externalSeeds"]["target"]) / "debug" / "deps" / "libdemo.rlib"
            self.assertEqual(baseline_rlib.read_text(encoding="utf-8"), "original-baseline-rlib")
            self.assertEqual(os.stat(baseline_rlib).st_mtime_ns, expected_ns)

    def test_v1_baseline_record_compat_and_clear(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="v1-compat-repo")
            cfg = env.make_config(repo)
            fake = FakeLayerFSWithBranchIds(home=str(env.root / "lfs-home"), host_machine="linux-host")
            head = self._init_project(env, fake, repo)
            br = fake.branch_fork(cfg["lfsProject"], "baseline-legacy01", "main")
            v1_record = {
                "version": 1,
                "repoRoot": cfg["repoRoot"],
                "lfsProject": cfg["lfsProject"],
                "branch": "baseline-legacy01",
                "branchId": br["id"],
                "gitCommit": head,
                "buildCommand": "cargo build",
                "maxMtimeNs": 1700000000000000000,
                "createdAt": "2026-12-25T00:00:00Z",
            }
            atomic_write_json(baseline_record_file(cfg), v1_record)

            loaded = load_baseline_record(cfg)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["kind"], "layerfs_branch")
            self.assertEqual(loaded["command"], "cargo build")
            seed = BaselineManager(fake, macos=False).resolve_for_create(cfg, head)
            self.assertEqual(seed, BaselineSeed(kind="layerfs_branch", git_commit=head, branch="baseline-legacy01", branch_id=br["id"]))

            clr = clear_baseline(cfg, fake)
            self.assertEqual(clr["removedBranch"], "baseline-legacy01")
            self.assertIsNone(fake.branch_get(cfg["lfsProject"], "baseline-legacy01"))

    def test_m1_target_commit_source_tree_alignment_linux_and_macos(self) -> None:
        class CommittingFakeLayerFS(FakeLayerFSWithBranchIds):
            def workspace_commit(self, workspace: str, message: str) -> dict[str, Any]:
                ws = self.workspaces.get(workspace)
                if ws is not None and self.materialize_mounts and os.path.isdir(ws["path"]):
                    proj = self.projects[ws["project"]]
                    br = proj["branches"][ws["branch"]]
                    snap: dict[str, str] = {}
                    root = ws["path"]
                    for cur_dir, _dirs, filenames in os.walk(root):
                        for fname in filenames:
                            full = os.path.join(cur_dir, fname)
                            rel = "/" + os.path.relpath(full, root).replace(os.sep, "/")
                            if not os.path.islink(full):
                                snap[rel] = Path(full).read_text(encoding="utf-8", errors="replace")
                    br["files"] = snap
                    ws["dirty_files"]["/__committed__"] = "1"
                    out = super().workspace_commit(workspace, message)
                    br["files"].pop("/__committed__", None)
                    return out
                return super().workspace_commit(workspace, message)

        with TempStateEnv() as env:
            repo = make_temp_git_repo(
                env.root,
                name="m1-align-repo",
                files={"src.txt": "SOURCE_AT_C0\n", "stale.txt": "ONLY_AT_C0\n"},
            )
            os.symlink("src.txt", repo / "link.txt")
            script = repo / "run.sh"
            script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            os.chmod(script, 0o755)
            run_git(str(repo), ["add", "-A"])
            run_git(str(repo), ["commit", "-m", "c0 with link and exec"])
            c0 = git_stdout(str(repo), ["rev-parse", "HEAD"])
            run_git(str(repo), ["branch", "base-c0", c0])

            cfg = env.make_config(repo, external_dirs=["target", "web/cache"], baseRef="base-c0", version=2)
            configure_baseline(cfg, command="build")

            fake = CommittingFakeLayerFS(home=str(env.root / "lfs-home"), host_machine="linux-host", materialize_mounts=True)
            self._init_project(env, fake, repo)

            # Commit c1 updates src.txt, deletes stale.txt, adds sub/new.txt.
            (repo / "src.txt").write_text("SOURCE_AT_C1\n", encoding="utf-8")
            (repo / "stale.txt").unlink()
            (repo / "sub").mkdir()
            (repo / "sub" / "new.txt").write_text("NEW_C1\n", encoding="utf-8")
            run_git(str(repo), ["add", "-A"])
            run_git(str(repo), ["commit", "-m", "c1"])
            c1 = git_stdout(str(repo), ["rev-parse", "HEAD"])

            def sync_to_c0(c: dict[str, Any], _lfs: Any) -> dict[str, Any]:
                fake.projects[c["lfsProject"]]["branches"]["main"]["files"] = {
                    "/src.txt": "SOURCE_AT_C0\n",
                    "/stale.txt": "ONLY_AT_C0\n",
                }
                return {"gitCommit": c0}

            seen_linux: dict[str, Any] = {}

            def runner_linux(_cmd: str, cwd: str, *_a: Any) -> int:
                seen_linux["src"] = Path(cwd, "src.txt").read_text(encoding="utf-8").strip()
                seen_linux["stale"] = Path(cwd, "stale.txt").exists()
                seen_linux["new"] = Path(cwd, "sub", "new.txt").read_text(encoding="utf-8").strip()
                seen_linux["link"] = os.readlink(Path(cwd, "link.txt"))
                seen_linux["exec"] = bool(os.lstat(Path(cwd, "run.sh")).st_mode & 0o111)
                # Write untracked artifact and pollute tracked file; committed branch must restore tracked file.
                Path(cwd, "out").mkdir(exist_ok=True)
                Path(cwd, "out", "a.o").write_text("ARTIFACT_C1\n", encoding="utf-8")
                Path(cwd, "src.txt").write_text("POLLUTED\n", encoding="utf-8")
                return 0

            b_c1 = build_baseline(cfg, fake, macos=False, commit=c1, sync_main_fn=sync_to_c0, command_runner=runner_linux)
            self.assertEqual(b_c1["gitCommit"], c1)
            self.assertEqual(seen_linux, {"src": "SOURCE_AT_C1", "stale": False, "new": "NEW_C1", "link": "src.txt", "exec": True})
            br_c1 = fake.projects[cfg["lfsProject"]]["branches"][b_c1["branch"]]["files"]
            self.assertEqual(br_c1["/src.txt"].strip(), "SOURCE_AT_C1")
            self.assertEqual(br_c1["/out/a.o"].strip(), "ARTIFACT_C1")
            self.assertNotIn("/stale.txt", br_c1)
            self.assertNotIn("/.git", br_c1)

            # Default sync_main_fn=None when git main advances to c2 while LayerFS main stays at c0.
            (repo / "src.txt").write_text("SOURCE_AT_C2\n", encoding="utf-8")
            run_git(str(repo), ["add", "src.txt"])
            run_git(str(repo), ["commit", "-m", "c2"])
            c2 = git_stdout(str(repo), ["rev-parse", "HEAD"])
            seen_c2: list[str] = []
            cfg_main = {**cfg, "baseRef": "main"}
            b_c2 = build_baseline(
                cfg_main, fake, macos=False,
                command_runner=lambda _c, cwd, *_a: (seen_c2.append(Path(cwd, "src.txt").read_text(encoding="utf-8").strip()), 0)[1],
            )
            self.assertEqual(b_c2["gitCommit"], c2)
            self.assertEqual(seen_c2, ["SOURCE_AT_C2"])
            self.assertEqual(fake.projects[cfg["lfsProject"]]["branches"][b_c2["branch"]]["files"]["/src.txt"].strip(), "SOURCE_AT_C2")

            # macOS explicit commit=c1 aligns source tree and sets up external symlinks cleanly.
            seen_mac: dict[str, Any] = {}

            def runner_mac(_cmd: str, cwd: str, *_a: Any) -> int:
                seen_mac["src"] = Path(cwd, "src.txt").read_text(encoding="utf-8").strip()
                seen_mac["stale"] = Path(cwd, "stale.txt").exists()
                seen_mac["links"] = (Path(cwd, "target").is_symlink(), Path(cwd, "web", "cache").is_symlink())
                Path(cwd, "target", "app.o").write_text("MAC_C1", encoding="utf-8")
                return 0

            b_mac = build_baseline(cfg, fake, macos=True, commit=c1, sync_main_fn=sync_to_c0, command_runner=runner_mac)
            self.assertEqual(b_mac["gitCommit"], c1)
            self.assertEqual(seen_mac, {"src": "SOURCE_AT_C1", "stale": False, "links": (True, True)})
            self.assertEqual((Path(b_mac["stagingRoot"]) / "target" / "app.o").read_text(encoding="utf-8"), "MAC_C1")
            assert env.paths is not None
            self.assertEqual([p.name for p in env.paths.tmp.iterdir() if p.name.startswith("baseline-")], [])

    def test_m2_command_validation_cli_override_clear_and_repo_config_status(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="m2-cmd-repo")
            cfg = env.make_config(repo, external_dirs=["target"], version=2)
            fake = FakeLayerFS(home=str(env.root / "lfs-home"), host_machine="macos-host", materialize_mounts=True)
            head = self._init_project(env, fake, repo)
            mgr = BaselineManager(fake, macos=True)

            # 1) CLI override while local baselineCommand exists -> immediately valid!
            configure_baseline(cfg, command="echo local-cmd")
            b_cli = build_baseline(cfg, fake, macos=True, command="echo cli-override", command_runner=lambda *a: 0)
            self.assertEqual(b_cli["commandSource"], "cli")
            self.assertIsNotNone(mgr.resolve_for_create(cfg, head))
            st_cli = baseline_status(cfg, fake, macos=True)
            self.assertTrue(st_cli["valid"])
            self.assertIsNone(st_cli["reason"])

            # Subsequent conflicting local command change invalidates the CLI override baseline.
            configure_baseline(cfg, command="echo conflicting-cmd")
            self.assertIsNone(mgr.resolve_for_create(cfg, head))
            st_conflict = baseline_status(cfg, fake, macos=True)
            self.assertFalse(st_conflict["valid"])
            self.assertEqual(st_conflict["reason"], "command_changed")

            # 2) Built from local baselineCommand then cleared (no repo config) -> invalid!
            configure_baseline(cfg, command="echo local-cmd")
            build_baseline(cfg, fake, macos=True, command_runner=lambda *a: 0)
            self.assertIsNotNone(mgr.resolve_for_create(cfg, head))
            configure_baseline(cfg, clear=True)
            with self.assertRaises(AppError):
                effective_baseline_command(cfg, str(repo), head)
            self.assertIsNone(mgr.resolve_for_create(cfg, head))
            st_cleared = baseline_status(cfg, fake, macos=True)
            self.assertFalse(st_cleared["valid"])
            self.assertEqual(st_cleared["reason"], "command_missing")

            # 3) Repo .t3-layerfs-baseline.json changes cmd-v1 -> cmd-v2: resolve_for_create & baseline_status agree!
            (repo / REPO_BASELINE_CONFIG_FILE).write_text(json.dumps({"baselineCommand": "cmd-v1"}), encoding="utf-8")
            run_git(str(repo), ["add", REPO_BASELINE_CONFIG_FILE])
            run_git(str(repo), ["commit", "-m", "cmd-v1"])
            c1 = git_stdout(str(repo), ["rev-parse", "HEAD"])
            build_baseline(cfg, fake, macos=True, commit=c1, command_runner=lambda *a: 0)
            self.assertIsNotNone(mgr.resolve_for_create(cfg, c1))
            self.assertTrue(baseline_status(cfg, fake, macos=True)["valid"])

            (repo / REPO_BASELINE_CONFIG_FILE).write_text(json.dumps({"baselineCommand": "cmd-v2"}), encoding="utf-8")
            run_git(str(repo), ["add", REPO_BASELINE_CONFIG_FILE])
            run_git(str(repo), ["commit", "-m", "cmd-v2"])
            c2 = git_stdout(str(repo), ["rev-parse", "HEAD"])
            self.assertIsNone(mgr.resolve_for_create(cfg, c2))
            st_repo = baseline_status(cfg, fake, macos=True)
            self.assertFalse(st_repo["valid"])
            self.assertEqual(st_repo["reason"], "repo_command_changed")
            self.assertEqual(st_repo["effectiveCommand"], "cmd-v2")
            self.assertEqual(st_repo["record"]["command"], "cmd-v1")

    def test_nb1_oserror_wrapping_parent_file_and_dotgit_dir(self) -> None:
        # macOS: replacing parent dir of nested external dir with a regular file raises AppError + clean rollback.
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="nb1-mac-repo", files={"web/keep.txt": "keep\n"})
            cfg = env.make_config(repo, external_dirs=["target", "web/cache"], version=2)
            configure_baseline(cfg, command="echo a > target/a.o && echo b > web/cache/b.o")
            fake = FakeLayerFS(home=str(env.root / "lfs-home"), host_machine="macos-host", materialize_mounts=True)
            head = self._init_project(env, fake, repo)
            b1 = build_baseline(cfg, fake, macos=True)
            s1 = Path(b1["stagingRoot"])

            with self.assertRaises(AppError):
                build_baseline(cfg, fake, macos=True, command="rm -rf web/cache && rm -rf web && printf 'x' > web")
            self.assertEqual(list(s1.parent.iterdir()), [s1])
            self.assertEqual(load_baseline_record(cfg)["stagingRoot"], str(s1))
            self.assertIsNotNone(BaselineManager(fake, macos=True).resolve_for_create(cfg, head))
            self.assertEqual(fake.workspaces, {})
            self.assertEqual([b["branch"] for b in fake.branch_list_all(cfg["lfsProject"])], ["main"])

        # Linux: replacing temporary .git pointer with a directory raises AppError (both rc=0 and rc!=0) + clean rollback.
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="nb1-linux-repo", files={"src.txt": "hi\n"})
            cfg = env.make_config(repo, version=2)
            configure_baseline(cfg, command="build")
            fake = FakeLayerFSWithBranchIds(home=str(env.root / "lfs-home"), host_machine="linux-host", materialize_mounts=True)
            head = self._init_project(env, fake, repo)
            b1 = build_baseline(cfg, fake, macos=False, command_runner=lambda *a: 0)
            common_wt = Path(repo) / ".git" / "worktrees"

            for rc_val in (0, 3):
                def dotgit_dir_runner(_cmd: str, cwd: str, *_a: Any, rv: int = rc_val) -> int:
                    os.unlink(Path(cwd, ".git"))
                    Path(cwd, ".git").mkdir()
                    return rv

                with self.assertRaises(AppError):
                    build_baseline(cfg, fake, macos=False, command_runner=dotgit_dir_runner)
                admins = sorted(p.name for p in common_wt.iterdir()) if common_wt.exists() else []
                self.assertEqual(admins, [])
                self.assertEqual(fake.workspaces, {})
                self.assertEqual(load_baseline_record(cfg)["branch"], b1["branch"])
                self.assertIsNotNone(BaselineManager(fake, macos=False).resolve_for_create(cfg, head))
                self.assertEqual(len([b for b in fake.branch_list_all(cfg["lfsProject"]) if b["branch"] != "main"]), 1)


if __name__ == "__main__":
    unittest.main()
