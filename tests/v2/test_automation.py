"""Isolated unit tests for t3_lfs_worktree.automation and CLI/watch/status/baseline hooks."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from t3_lfs_worktree import automation as auto_mod
from t3_lfs_worktree import baseline as bl_mod
from t3_lfs_worktree import cli as cli_mod
from t3_lfs_worktree import config as cfg_mod
from t3_lfs_worktree import lifecycle as lc
from t3_lfs_worktree import ops as ops_mod
from t3_lfs_worktree.errors import AppError
from t3_lfs_worktree.git_ops import resolve_commit, run_git
from t3_lfs_worktree.watch import watch_loop
from tests.v2.fakes import FakeLayerFS, TempStateEnv, make_temp_git_repo
from tests.v2.test_lifecycle import MountingFakeLayerFS, _fake_sync_runner


def _create_t3_db(
    path: Path,
    rows: list[tuple[str, str | None, str | None, str | None]],
    *,
    include_deleted: bool = True,
    include_archived: bool = True,
    include_workspace_root: bool = True,
    create_table: bool = True,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        if create_table:
            cols = ["id TEXT PRIMARY KEY"]
            if include_workspace_root:
                cols.append("workspace_root TEXT")
            if include_deleted:
                cols.append("deleted_at TEXT")
            if include_archived:
                cols.append("archived_at TEXT")
            cols.append("tracked_folders_json TEXT")
            conn.execute(f"CREATE TABLE projection_projects ({', '.join(cols)})")
            for idx, (ws, deleted, archived, tracked) in enumerate(rows):
                col_names = ["id"]
                vals: list[Any] = [f"p{idx}"]
                if include_workspace_root:
                    col_names.append("workspace_root")
                    vals.append(ws)
                if include_deleted:
                    col_names.append("deleted_at")
                    vals.append(deleted)
                if include_archived:
                    col_names.append("archived_at")
                    vals.append(archived)
                col_names.append("tracked_folders_json")
                vals.append(tracked)
                placeholders = ", ".join("?" for _ in vals)
                conn.execute(f"INSERT INTO projection_projects ({', '.join(col_names)}) VALUES ({placeholders})", vals)
        conn.commit()
    finally:
        conn.close()
    return path


def _make_apfs_baseline_record(
    env: TempStateEnv, cfg: dict[str, Any], commit: str, *, built_at: str, command: str = "cargo build --locked", command_source: str = "cli"
) -> Path:
    staging = env.external_dirs_root / cfg["repoKey"] / "baselines" / f"b-{commit[:12]}-seed"
    seed_target = staging / "target"
    seed_target.mkdir(parents=True, exist_ok=True)
    (seed_target / "marker.txt").write_text("seed\n", encoding="utf-8")
    rec: dict[str, Any] = {
        "version": 2,
        "kind": "apfs_dir",
        "repoRoot": cfg["repoRoot"],
        "repoKey": cfg["repoKey"],
        "lfsProject": cfg["lfsProject"],
        "home": "/tmp/fake-home",
        "gitCommit": commit,
        "baseRef": "main",
        "command": command,
        "commandSource": command_source,
        "builtAt": built_at,
        "stagingRoot": str(staging),
        "externalDirs": ["target"],
        "externalSeeds": {"target": str(seed_target)},
    }
    rec_path = bl_mod.baseline_record_file(cfg)
    cfg_mod.atomic_write_json(rec_path, rec)
    return seed_target


class _FakePopen:
    def __init__(self, rc: int = 0, *, pid: int = 424242, finish_after_polls: int = 0) -> None:
        self.pid = pid
        self._rc = rc
        self._polls_left = finish_after_polls
        self.terminated = False

    def poll(self) -> int | None:
        if self._polls_left > 0:
            self._polls_left -= 1
            return None
        return self._rc

    def wait(self, timeout: float | None = None) -> int:
        self._polls_left = 0
        return self._rc

    def terminate(self) -> None:
        self.terminated = True
        self._polls_left = 0

    def kill(self) -> None:
        self.terminated = True
        self._polls_left = 0


class TestAutomationV2(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_mod.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_auto_onboard_readonly_sqlite_discovery_v1_compat_and_degradation(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            # Absent config defaults to disabled and never touches SQLite
            res_default = auto_mod.auto_onboard_once(env.paths)
            self.assertEqual(res_default["status"], "disabled")
            self.assertFalse(res_default["enabled"])

            active_repo = make_temp_git_repo(env.root, name="active-app")
            deleted_repo = make_temp_git_repo(env.root, name="deleted-app")
            archived_repo = make_temp_git_repo(env.root, name="archived-app")
            tracked_sub = make_temp_git_repo(env.root, name="tracked-fixture")
            db_path = _create_t3_db(
                env.root / "t3" / "statev2.sqlite",
                [
                    (str(active_repo), None, None, json.dumps([str(tracked_sub)])),
                    (str(deleted_repo), "2026-01-01T00:00:00Z", None, None),
                    (str(archived_repo), None, "2026-01-02T00:00:00Z", None),
                ],
            )
            # Make SQLite strictly read-only to prove no write attempt occurs
            os.chmod(db_path, 0o444)
            stat_before = (db_path.stat().st_mtime_ns, db_path.stat().st_size)

            # Write v1-compatible auto-onboard.json
            cfg_mod.atomic_write_json(
                env.paths.root / auto_mod.AUTO_ONBOARD_CONFIG_FILE,
                {"version": 1, "enabled": True, "excluded": [], "store": "t3", "layerfsBin": "/fake/lfs", "layerfsRoot": "/fake/root"},
            )
            loaded = auto_mod.load_auto_onboard_config(env.paths)
            self.assertTrue(loaded["enabled"])
            self.assertEqual(loaded["store"], "t3")
            self.assertEqual(loaded["scanSeconds"], 2.0)
            self.assertEqual(loaded["retrySeconds"], 60.0)

            rt: dict[str, Any] = {}
            with mock.patch.dict(os.environ, {"T3_LFS_T3_STATE_DB": str(db_path)}), \
                 mock.patch.object(auto_mod, "_system_temp_roots", return_value=()), \
                 mock.patch.object(lc, "init_repo", side_effect=AssertionError("scan must not call init_repo")):
                scan1 = auto_mod.auto_onboard_once(env.paths, runtime_state=rt)
                self.assertEqual(scan1["status"], "ok")
                self.assertEqual([r["path"] for r in scan1["ready"]], [str(active_repo)])
                self.assertTrue((active_repo / "t3.json").is_file())
                self.assertFalse((deleted_repo / "t3.json").exists())
                self.assertFalse((archived_repo / "t3.json").exists())
                self.assertFalse((tracked_sub / "t3.json").exists())
                # Hidden in .git/info/exclude and NO config created in stateDir/configs
                excl_txt = (active_repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
                self.assertIn("/t3.json", excl_txt)
                self.assertEqual(list(env.paths.configs.glob("*.json")), [])

                # Fingerprint cache skips DB read when unchanged
                scan2 = auto_mod.auto_onboard_once(env.paths, runtime_state=rt)
                self.assertEqual(scan2["status"], "unchanged")
                self.assertTrue(scan2["skippedDbRead"])

                # force=True bypasses stat cache
                scan3 = auto_mod.auto_onboard_once(env.paths, force=True, runtime_state=rt)
                self.assertEqual(scan3["status"], "ok")
                self.assertFalse(scan3["skippedDbRead"])

            self.assertEqual((db_path.stat().st_mtime_ns, db_path.stat().st_size), stat_before)
            os.chmod(db_path, 0o644)

            # Test DB path resolution priority
            with mock.patch.dict(os.environ, {"T3_LFS_T3_STATE_DB": "/env1/db.sqlite", "T3CODE_STATE_DB": "/env2/db.sqlite", "T3CODE_HOME": "/env3"}, clear=False):
                self.assertEqual(auto_mod.t3_state_db_path({"t3StateDb": "/cfg/db.sqlite"}), "/env1/db.sqlite")
            with mock.patch.dict(os.environ, {"T3_LFS_T3_STATE_DB": "", "T3CODE_STATE_DB": "/env2/db.sqlite", "T3CODE_HOME": "/env3"}, clear=False):
                self.assertEqual(auto_mod.t3_state_db_path({"t3StateDb": "/cfg/db.sqlite"}), "/env2/db.sqlite")
            with mock.patch.dict(os.environ, {"T3_LFS_T3_STATE_DB": "", "T3CODE_STATE_DB": "", "T3CODE_HOME": "/env3"}, clear=False):
                self.assertEqual(auto_mod.t3_state_db_path({"t3StateDb": "/cfg/db.sqlite"}), "/cfg/db.sqlite")
                self.assertEqual(auto_mod.t3_state_db_path({}), "/env3/userdata/statev2.sqlite")

            # Graceful degradation on missing table, missing column, and corrupt DB
            bad_no_tbl = _create_t3_db(env.root / "bad1.sqlite", [], create_table=False)
            bad_no_col = _create_t3_db(env.root / "bad2.sqlite", [], include_workspace_root=False)
            bad_corrupt = env.root / "bad3.sqlite"
            bad_corrupt.write_bytes(b"not a sqlite db at all")
            for bad_db, expect_sub in (
                (bad_no_tbl, "table missing"),
                (bad_no_col, "workspace_root column missing"),
                (bad_corrupt, "failed to query"),
            ):
                with mock.patch.dict(os.environ, {"T3_LFS_T3_STATE_DB": str(bad_db)}):
                    err_res = auto_mod.auto_onboard_once(env.paths, force=True)
                    self.assertEqual(err_res["status"], "error")
                    self.assertIn(expect_sub, err_res["scanError"])

    def test_auto_onboard_all_skip_rules_and_empty_repo_backoff(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            # 1. System temp skip tested with REAL _system_temp_roots (no mock)
            temp_repo = make_temp_git_repo(env.root, name="in-system-temp")
            db_temp = _create_t3_db(env.root / "db_temp.sqlite", [(str(temp_repo), None, None, None)])
            auto_mod.configure_auto_onboard(env.paths, enabled=True, t3_db=str(db_temp))
            res_temp = auto_mod.auto_onboard_once(env.paths, force=True)
            self.assertEqual(res_temp["ready"], [])
            self.assertEqual(res_temp["skipped"][0]["reason"], "blocked_path")
            self.assertFalse((temp_repo / "t3.json").exists())

            # 2. All other skip rules with _system_temp_roots bypassed so env.root repos are eligible
            configured_repo = make_temp_git_repo(env.root, name="already-cfg")
            env.make_config(configured_repo, lfs_project="s/already")

            excl_parent = env.root / "excluded-parent"
            excluded_repo = make_temp_git_repo(excl_parent, name="child-excl")

            t3_home = env.root / "custom-t3-home"
            inside_t3 = make_temp_git_repo(t3_home / "worktrees", name="wt-inside-t3")

            sub_parent = make_temp_git_repo(env.root, name="parent-repo")
            git_subdir = sub_parent / "packages" / "sub"
            git_subdir.mkdir(parents=True)

            wt_host = make_temp_git_repo(env.root, name="wt-host")
            linked_wt = env.root / "linked-wt"
            run_git(str(wt_host), ["worktree", "add", "-b", "wt-br", str(linked_wt)])
            self.assertTrue((linked_wt / ".git").is_file())

            bare_repo = env.root / "bare.git"
            bare_repo.mkdir()
            run_git(str(bare_repo), ["init", "--bare"])

            empty_repo = env.root / "empty-repo"
            empty_repo.mkdir()
            run_git(str(empty_repo), ["init", "-b", "main"])
            run_git(str(empty_repo), ["config", "user.name", "Test"])
            run_git(str(empty_repo), ["config", "user.email", "t@e.com"])

            conflict_repo = make_temp_git_repo(env.root, name="conflict-t3")
            (conflict_repo / "t3.json").write_text(json.dumps({"worktreeLayout": {"create": "custom-create", "remove": "custom-rm"}}), encoding="utf-8")

            symlink_t3_repo = make_temp_git_repo(env.root, name="symlink-t3")
            (symlink_t3_repo / "other.json").write_text("{}", encoding="utf-8")
            os.symlink(str(symlink_t3_repo / "other.json"), str(symlink_t3_repo / "t3.json"))

            invalid_t3_repo = make_temp_git_repo(env.root, name="invalid-t3")
            (invalid_t3_repo / "t3.json").write_text("{broken json", encoding="utf-8")

            good_repo = make_temp_git_repo(env.root, name="good-repo")

            rows = [
                (str(p), None, None, None)
                for p in (
                    configured_repo, excluded_repo, inside_t3, git_subdir, linked_wt,
                    bare_repo, empty_repo, conflict_repo, symlink_t3_repo, invalid_t3_repo,
                    env.root / "nonexistent-dir", good_repo,
                )
            ]
            db_all = _create_t3_db(env.root / "db_all.sqlite", rows)
            auto_mod.configure_auto_onboard(env.paths, enabled=True, t3_db=str(db_all), excluded=[str(excl_parent)], retry_seconds=30.0)

            clock = [1000.0]
            with mock.patch.dict(os.environ, {"T3CODE_HOME": str(t3_home)}), \
                 mock.patch.object(auto_mod, "_system_temp_roots", return_value=()):
                scan = auto_mod.auto_onboard_once(env.paths, force=True, now_fn=lambda: clock[0])
                self.assertEqual([r["path"] for r in scan["ready"]], [str(good_repo)])
                skipped_by_path = {s["path"]: s["reason"] for s in scan["skipped"]}
                self.assertEqual(skipped_by_path[str(configured_repo)], "already_configured")
                self.assertEqual(skipped_by_path[str(excluded_repo)], "excluded")
                self.assertEqual(skipped_by_path[str(inside_t3)], "blocked_path")
                self.assertEqual(skipped_by_path[str(git_subdir)], "not_git_root")
                self.assertEqual(skipped_by_path[str(linked_wt)], "linked_worktree")
                self.assertEqual(skipped_by_path[str(bare_repo)], "bare_repo")
                self.assertEqual(skipped_by_path[str(conflict_repo)], "t3_json_conflict")
                self.assertEqual(skipped_by_path[str(symlink_t3_repo)], "t3_json_symlink")
                self.assertEqual(skipped_by_path[str(invalid_t3_repo)], "t3_json_invalid")
                # Empty repo enters retry backoff (30s, then 60s)
                self.assertEqual(len(scan["retrying"]), 1)
                self.assertEqual(scan["retrying"][0]["reason"], "empty_repo")
                self.assertEqual(scan["retrying"][0]["retryIn"], 30.0)

                # Before backoff expires, non-forced scan defers retry
                clock[0] += 10.0
                scan_mid = auto_mod.auto_onboard_once(env.paths, force=False, now_fn=lambda: clock[0])
                self.assertTrue(scan_mid["retrying"][0].get("deferred"))

                # After 30s, still empty -> doubles to 60s
                clock[0] += 25.0
                scan_r2 = auto_mod.auto_onboard_once(env.paths, force=False, now_fn=lambda: clock[0])
                self.assertEqual(scan_r2["retrying"][0]["attempts"], 2)
                self.assertEqual(scan_r2["retrying"][0]["retryIn"], 60.0)

                # Once first commit lands and backoff expires, empty_repo becomes ready
                (empty_repo / "README.md").write_text("hi\n", encoding="utf-8")
                run_git(str(empty_repo), ["add", "-A"])
                run_git(str(empty_repo), ["commit", "-m", "first"])
                clock[0] += 65.0
                scan_ok = auto_mod.auto_onboard_once(env.paths, force=False, now_fn=lambda: clock[0])
                ready_paths = {r["path"] for r in scan_ok["ready"]}
                self.assertIn(str(empty_repo), ready_paths)
                self.assertTrue((empty_repo / "t3.json").is_file())

    def test_lazy_init_for_create_dedup_cargo_external_dirs_and_disabled_refusal(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo1 = make_temp_git_repo(env.root / "dirA", name="My_App", cargo=True)
            repo2 = make_temp_git_repo(env.root / "dirB", name="My_App", cargo=False)
            fake_lfs = MountingFakeLayerFS(home=str(env.root / "lfs-home"))

            # Disabled -> resolve_layout_plan refuses auto-init
            plan_raw = {"taskRoot": str(env.root / "wt1"), "branch": "feat/a", "targets": [{"repositoryPath": str(repo1), "worktreePath": str(env.root / "wt1")}]}
            with mock.patch.object(auto_mod, "_system_temp_roots", return_value=()):
                with self.assertRaises(AppError):
                    lc.resolve_layout_plan(plan_raw, paths=env.paths, auto_init_fn=lambda rp, p: auto_mod.lazy_init_for_create(rp, p, lfs=fake_lfs))

            # Enable auto-onboard with store="t3" and executable fake bin fallback
            fake_bin = env.root / "bin" / "layerfs"
            fake_bin.parent.mkdir(parents=True)
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_bin, 0o755)
            auto_mod.configure_auto_onboard(env.paths, enabled=True, store="t3", layerfs_bin=str(fake_bin))

            def _init_cb(rp: str, p: cfg_mod.Paths) -> dict[str, Any] | None:
                return auto_mod.lazy_init_for_create(
                    rp, p,
                    init_repo_fn=lambda r, proj, **kw: lc.init_repo(r, proj, lfs=fake_lfs, mounts_provider=fake_lfs.mounts_provider, sync_runner=_fake_sync_runner, **kw),
                )

            with mock.patch.object(auto_mod, "_system_temp_roots", return_value=()), \
                 mock.patch("t3_lfs_worktree.external_dirs.is_macos", return_value=True):
                plan1 = lc.resolve_layout_plan(plan_raw, paths=env.paths, auto_init_fn=_init_cb)
                cfg1 = plan1["targets"][0]["config"]
                self.assertEqual(cfg1["lfsProject"], "t3/my-app")
                self.assertEqual(cfg1["externalDirs"], ["target"])

                # Second repo with same basename gets deterministic -{path_id[:6]} dedup suffix
                plan2_raw = {"taskRoot": str(env.root / "wt2"), "branch": "feat/b", "targets": [{"repositoryPath": str(repo2), "worktreePath": str(env.root / "wt2")}]}
                plan2 = lc.resolve_layout_plan(plan2_raw, paths=env.paths, auto_init_fn=_init_cb)
                cfg2 = plan2["targets"][0]["config"]
                expected_suffix = cfg_mod.path_id(cfg_mod.real(str(repo2)))[:6]
                self.assertEqual(cfg2["lfsProject"], f"t3/my-app-{expected_suffix}")
                self.assertEqual(cfg2["externalDirs"], [])

                # layerfsBin fallback picks most common executable across existing configs when settings.layerfsBin is unset
                auto_mod.configure_auto_onboard(env.paths, enabled=True, store="t3", layerfs_bin="")
                configs_now, _ = cfg_mod.all_configs(paths=env.paths)
                self.assertEqual(auto_mod._resolve_layerfs_bin(auto_mod.load_auto_onboard_config(env.paths), configs_now), str(fake_bin))

    def test_auto_baseline_triggers_platform_defaults_optout_and_command_priority(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            # Platform defaults: Mac enabled, Linux disabled
            self.assertTrue(auto_mod.load_auto_baseline_config(env.paths, macos=True)["enabled"])
            self.assertFalse(auto_mod.load_auto_baseline_config(env.paths, macos=False)["enabled"])
            self.assertEqual(auto_mod.auto_baseline_tick(env.paths, dry_run=True, macos=False)["status"], "disabled")

            # Repo A: Cargo + Cargo.lock, no baseline yet -> initial_warmup with `cargo build --locked`
            repo_a = make_temp_git_repo(env.root, name="cargo-a", cargo=True, files={"Cargo.lock": "# lock\n"})
            cfg_a = env.make_config(repo_a, lfs_project="t3/cargo-a", external_dirs=["target"])

            # Repo B: Cargo without Cargo.lock, local baselineCommand wins over default
            repo_b = make_temp_git_repo(env.root, name="cargo-b", cargo=True)
            cfg_b = env.make_config(repo_b, lfs_project="t3/cargo-b", external_dirs=["target"], baselineCommand="cargo check --workspace")

            # Repo B2: Cargo without Cargo.lock and no config -> falls back to `cargo build`
            repo_b2 = make_temp_git_repo(env.root, name="cargo-b2", cargo=True)
            cfg_b2 = env.make_config(repo_b2, lfs_project="t3/cargo-b2", external_dirs=["target"])
            self.assertEqual(auto_mod.resolve_auto_baseline_command(cfg_b2, str(repo_b2), resolve_commit(str(repo_b2), "main")), ("cargo build", "auto-cargo", True))
            # Remove cfg_b2 so remaining assertions check repo_a & repo_b cleanly
            cfg_mod.config_file_for_repo(env.paths, str(repo_b2)).unlink()

            # Repo B3: .t3-layerfs-baseline.json wins over Cargo fallback
            repo_b3 = make_temp_git_repo(env.root, name="cargo-b3", cargo=True, files={".t3-layerfs-baseline.json": json.dumps({"baselineCommand": "cargo test --no-run"})})
            cfg_b3 = env.make_config(repo_b3, lfs_project="t3/cargo-b3", external_dirs=["target"], save=False)
            self.assertEqual(auto_mod.resolve_auto_baseline_command(cfg_b3, str(repo_b3), resolve_commit(str(repo_b3), "main")), ("cargo test --no-run", ".t3-layerfs-baseline.json", False))

            # Repo C: per-repo opt-out autoBaseline=False
            repo_c = make_temp_git_repo(env.root, name="cargo-c", cargo=True)
            env.make_config(repo_c, lfs_project="t3/cargo-c", external_dirs=["target"], autoBaseline=False)

            # Repo D: non-Cargo or empty externalDirs -> ignored
            repo_d = make_temp_git_repo(env.root, name="non-cargo", cargo=False)
            env.make_config(repo_d, lfs_project="t3/non-cargo", external_dirs=["target"])

            # Verify manual effective_baseline_command still fails on unconfigured repo_a
            head_a = resolve_commit(str(repo_a), "main")
            with self.assertRaises(AppError):
                bl_mod.effective_baseline_command(cfg_a, str(repo_a), head_a)

            ok_probes = dict(disk_free_probe=lambda _p: 100 * 1024**3, load_avg_probe=lambda: 0.5, active_cargo_probe=lambda: False)
            now = 2_000_000_000.0
            res = auto_mod.auto_baseline_tick(env.paths, dry_run=True, macos=True, now_fn=lambda: now, **ok_probes)
            self.assertEqual(res["status"], "would_build")
            by_repo = {c["repoRoot"]: c for c in res["candidates"]}
            self.assertEqual(set(by_repo), {str(repo_a), str(repo_b)})
            self.assertEqual(by_repo[str(repo_a)]["trigger"], "initial_warmup")
            self.assertEqual(by_repo[str(repo_a)]["command"], "cargo build --locked")
            self.assertEqual(by_repo[str(repo_b)]["command"], "cargo check --workspace")
            self.assertEqual(by_repo[str(repo_b)]["commandSource"], "local-config")

            # Add valid baselines for both repos > 24h ago: unchanged commit skips, changed commit refreshes!
            old_ts = datetime.fromtimestamp(now - 90000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _make_apfs_baseline_record(env, cfg_a, head_a, built_at=old_ts, command="cargo build --locked", command_source="cli")
            head_b = resolve_commit(str(repo_b), "main")
            _make_apfs_baseline_record(env, cfg_b, head_b, built_at=old_ts, command="cargo check --workspace", command_source="local-config")

            res_unchanged = auto_mod.auto_baseline_tick(env.paths, dry_run=True, macos=True, now_fn=lambda: now, **ok_probes)
            self.assertEqual(res_unchanged["status"], "idle")

            # Advance repo_a main commit -> 24h elapsed + commit changed triggers refresh_stale
            (repo_a / "lib.rs").write_text("pub fn x() {}\n", encoding="utf-8")
            run_git(str(repo_a), ["add", "-A"])
            run_git(str(repo_a), ["commit", "-m", "advance"])
            res_refresh = auto_mod.auto_baseline_tick(env.paths, dry_run=True, macos=True, now_fn=lambda: now, **ok_probes)
            self.assertEqual(res_refresh["status"], "would_build")
            self.assertEqual(res_refresh["selected"]["repoRoot"], str(repo_a))
            self.assertEqual(res_refresh["selected"]["trigger"], "refresh_stale")

            # If built < 24h ago, even with new commit -> idle
            fresh_ts = datetime.fromtimestamp(now - 3600.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _make_apfs_baseline_record(env, cfg_a, head_a, built_at=fresh_ts, command="cargo build --locked", command_source="cli")
            res_fresh = auto_mod.auto_baseline_tick(env.paths, dry_run=True, macos=True, now_fn=lambda: now, **ok_probes)
            self.assertEqual(res_fresh["status"], "idle")

    def test_auto_baseline_three_gates_maintenance_lock_and_backoff_reset(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, name="gated-cargo", cargo=True)
            env.make_config(repo, lfs_project="t3/gated", external_dirs=["target"])

            # Gate 1: low disk space
            r_disk = auto_mod.auto_baseline_tick(
                env.paths, macos=True, disk_free_probe=lambda _p: 10 * 1024**3, load_avg_probe=lambda: 0.5, active_cargo_probe=lambda: False,
            )
            self.assertEqual(r_disk["status"], "deferred")
            self.assertEqual(r_disk["reason"], "low_disk_space")

            # Gate 2: high load
            r_load = auto_mod.auto_baseline_tick(
                env.paths, macos=True, disk_free_probe=lambda _p: 100 * 1024**3, load_avg_probe=lambda: 5.5, active_cargo_probe=lambda: False,
            )
            self.assertEqual(r_load["status"], "deferred")
            self.assertEqual(r_load["reason"], "high_load")

            # Gate 3: active cargo/rustc process
            r_cargo = auto_mod.auto_baseline_tick(
                env.paths, macos=True, disk_free_probe=lambda _p: 100 * 1024**3, load_avg_probe=lambda: 0.5, active_cargo_probe=lambda: True,
            )
            self.assertEqual(r_cargo["status"], "deferred")
            self.assertEqual(r_cargo["reason"], "active_cargo_process")

            # Exact basename check in _has_active_cargo_process
            with mock.patch.object(auto_mod, "is_macos", return_value=True):
                with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["ps"], 0, stdout="zsh\ncargo-watch\n", stderr="")):
                    self.assertFalse(auto_mod._has_active_cargo_process())
                with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["ps"], 0, stdout="zsh\n/Users/u/.cargo/bin/rustc\n", stderr="")):
                    self.assertTrue(auto_mod._has_active_cargo_process())

            # Maintenance active pauses auto-baseline
            cfg_mod.write_maintenance(env.paths, {"id": "m1", "planFile": "/tmp/p", "phase": "snapshotting", "status": "running", "operation": "upgrade"})
            r_maint = auto_mod.auto_baseline_tick(env.paths, macos=True, disk_free_probe=lambda _p: 100 * 1024**3, load_avg_probe=lambda: 0.5, active_cargo_probe=lambda: False)
            self.assertEqual(r_maint["status"], "deferred")
            self.assertEqual(r_maint["reason"], "maintenance_active")
            cfg_mod.clear_maintenance(env.paths, "m1")

            # Global single-concurrency lock prevents second concurrent tick
            fd = auto_mod._try_acquire_nb_lock(env.paths.locks / "auto-baseline.lock")
            self.assertIsNotNone(fd)
            try:
                r_busy = auto_mod.auto_baseline_tick(env.paths, macos=True, disk_free_probe=lambda _p: 100 * 1024**3, load_avg_probe=lambda: 0.5, active_cargo_probe=lambda: False)
                self.assertEqual(r_busy["status"], "busy")
                self.assertEqual(r_busy["reason"], "lock_held")
            finally:
                auto_mod._release_nb_lock(fd)

            # Failure exponential backoff & immediate reset on new commit
            clock = [5000.0]
            ok_probes = dict(disk_free_probe=lambda _p: 100 * 1024**3, load_avg_probe=lambda: 0.5, active_cargo_probe=lambda: False)
            r_fail1 = auto_mod.auto_baseline_tick(env.paths, macos=True, now_fn=lambda: clock[0], popen_factory=lambda *a, **kw: _FakePopen(rc=1), **ok_probes)
            self.assertEqual(r_fail1["status"], "failed")
            self.assertEqual(r_fail1["attempts"], 1)
            self.assertEqual(r_fail1["retryIn"], 1800.0)

            # During backoff window -> idle
            clock[0] += 600.0
            r_skip = auto_mod.auto_baseline_tick(env.paths, macos=True, now_fn=lambda: clock[0], popen_factory=lambda *a, **kw: _FakePopen(rc=0), **ok_probes)
            self.assertEqual(r_skip["status"], "idle")

            # After 1800s -> second failure doubles backoff to 3600s
            clock[0] += 1300.0
            r_fail2 = auto_mod.auto_baseline_tick(env.paths, macos=True, now_fn=lambda: clock[0], popen_factory=lambda *a, **kw: _FakePopen(rc=2), **ok_probes)
            self.assertEqual(r_fail2["attempts"], 2)
            self.assertEqual(r_fail2["retryIn"], 3600.0)

            # Advance baseRef commit -> clears old-commit backoff immediately!
            (repo / "src.rs").write_text("fn main() {}\n", encoding="utf-8")
            run_git(str(repo), ["add", "-A"])
            run_git(str(repo), ["commit", "-m", "fix build"])
            clock[0] += 10.0
            r_ok = auto_mod.auto_baseline_tick(env.paths, macos=True, now_fn=lambda: clock[0], popen_factory=lambda *a, **kw: _FakePopen(rc=0), **ok_probes)
            self.assertEqual(r_ok["status"], "built")
            self.assertEqual(r_ok["exitCode"], 0)

    def test_watch_loop_nonblocking_scheduler_and_process_group_cleanup(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, name="watch-cargo", cargo=True)
            env.make_config(repo, lfs_project="t3/watch-cargo", external_dirs=["target"])
            child_pid_file = env.root / "grandchild.pid"
            spawned_cmds: list[list[str]] = []
            spawned_procs: list[subprocess.Popen[Any]] = []

            def _spawn_sleeper(cmd: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
                spawned_cmds.append(list(cmd))
                self.assertTrue(kwargs.get("start_new_session"))
                script = (
                    "import os, subprocess, sys, time\n"
                    "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                    "open(sys.argv[1], 'w').write(str(gc.pid))\n"
                    "time.sleep(60)\n"
                )
                p = subprocess.Popen(
                    [sys.executable, "-c", script, str(child_pid_file)],
                    stdin=subprocess.DEVNULL, stdout=kwargs.get("stdout"), stderr=kwargs.get("stderr"), start_new_session=True,
                )
                spawned_procs.append(p)
                return p

            sched = auto_mod.AutomationScheduler(
                env.paths, macos=True,
                disk_free_probe=lambda _p: 100 * 1024**3, load_avg_probe=lambda: 0.4, active_cargo_probe=lambda: False,
                popen_factory=_spawn_sleeper,
            )
            # Run 3 fast watch_loop iterations (must NOT block on the 60s child!)
            t0 = time.monotonic()
            rc = watch_loop(interval=0.05, paths=env.paths, mounts_provider=lambda: {}, max_iterations=3, automation_scheduler=sched)
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, 0)
            self.assertLess(elapsed, 8.0)
            self.assertEqual(len(spawned_cmds), 1)
            self.assertIn("baseline", spawned_cmds[0])
            self.assertIn("--repo", spawned_cmds[0])
            self.assertIn("--json", spawned_cmds[0])
            # Shutdown must have terminated both the child and its grandchild process group and released the lock
            self.assertIsNotNone(spawned_procs[0].poll())
            self.assertFalse(auto_mod._lock_is_held(env.paths.locks / "auto-baseline.lock"))
            if child_pid_file.exists():
                gc_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
                deadline = time.monotonic() + 2.0
                alive = True
                while time.monotonic() < deadline:
                    try:
                        os.kill(gc_pid, 0)
                    except ProcessLookupError:
                        alive = False
                        break
                    time.sleep(0.05)
                self.assertFalse(alive, f"grandchild pid {gc_pid} survived watch_loop shutdown")

            # enable_automation=False skips AutomationScheduler entirely
            with mock.patch.object(auto_mod, "AutomationScheduler", side_effect=AssertionError("should not construct scheduler")):
                self.assertEqual(watch_loop(interval=0.05, paths=env.paths, mounts_provider=lambda: {}, max_iterations=1, enable_automation=False), 0)

    def test_watch_loop_sigterm_terminates_active_auto_baseline_process_group(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, name="sigterm-cargo", cargo=True)
            env.make_config(repo, lfs_project="t3/sigterm-cargo", external_dirs=["target"])
            child_pid_file = env.root / "sigterm-child.pid"
            watch_script = (
                "import os, subprocess, sys\n"
                "from pathlib import Path\n"
                "from t3_lfs_worktree.config import Paths\n"
                "from t3_lfs_worktree.automation import AutomationScheduler\n"
                "from t3_lfs_worktree.watch import watch_loop\n"
                "paths = Paths(Path(sys.argv[1]))\n"
                "pid_file = sys.argv[2]\n"
                "def _spawn(cmd, **kw):\n"
                "    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=subprocess.DEVNULL, stdout=kw.get('stdout'), stderr=kw.get('stderr'), start_new_session=True)\n"
                "    open(pid_file, 'w').write(str(p.pid))\n"
                "    return p\n"
                "sched = AutomationScheduler(paths, macos=True, disk_free_probe=lambda _: 100*1024**3, load_avg_probe=lambda: 0.2, active_cargo_probe=lambda: False, popen_factory=_spawn)\n"
                "sys.exit(watch_loop(interval=0.05, paths=paths, mounts_provider=lambda: {}, automation_scheduler=sched))\n"
            )
            env_vars = {**os.environ, "T3_LFS_STATE_DIR": str(env.state_root), "T3_LFS_EXTERNAL_DIRS_ROOT": str(env.external_dirs_root)}
            wp = subprocess.Popen([sys.executable, "-c", watch_script, str(env.state_root), str(child_pid_file)], env=env_vars, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5.0
                while not child_pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(child_pid_file.exists(), "watch_loop did not start auto-baseline child")
                child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
                # Lock is held while child runs
                self.assertTrue(auto_mod._lock_is_held(env.paths.locks / "auto-baseline.lock"))
                wp.send_signal(signal.SIGTERM)
                self.assertEqual(wp.wait(timeout=8.0), 0)
                # Child process group terminated and lock released
                alive = True
                end = time.monotonic() + 2.0
                while time.monotonic() < end:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        alive = False
                        break
                    time.sleep(0.05)
                self.assertFalse(alive, f"auto-baseline child pid {child_pid} survived watch_loop SIGTERM")
                self.assertFalse(auto_mod._lock_is_held(env.paths.locks / "auto-baseline.lock"))
            finally:
                if wp.poll() is None:
                    wp.kill()
                    wp.wait(timeout=2.0)
                if wp.stdout:
                    wp.stdout.close()
                if wp.stderr:
                    wp.stderr.close()

    def test_cli_automation_subcommands_status_summary_and_create_vs_remove_wiring(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            db_path = _create_t3_db(env.root / "cli_t3.sqlite", [])
            rc, out, _ = self._run_cli([
                "auto-onboard", "enable", "--t3-db", str(db_path), "--store", "t3",
                "--exclude", "/a/one", "--exclude", "/b/two", "--scan-seconds", "5", "--retry-seconds", "45", "--json",
            ])
            self.assertEqual(rc, 0)
            d = json.loads(out)
            self.assertTrue(d["enabled"])
            self.assertEqual(d["store"], "t3")
            self.assertEqual(len(d["excluded"]), 2)
            self.assertEqual(d["scanSeconds"], 5.0)
            self.assertEqual(d["retrySeconds"], 45.0)

            rc, out, _ = self._run_cli(["auto-onboard", "scan", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["status"], "ok")

            rc, out, _ = self._run_cli(["auto-onboard", "disable", "--json"])
            self.assertEqual(rc, 0)
            self.assertFalse(json.loads(out)["enabled"])

            rc, out, _ = self._run_cli(["auto-baseline", "enable", "--min-free-gb", "55", "--max-load", "2.5", "--refresh-hours", "12", "--json"])
            self.assertEqual(rc, 0)
            bd = json.loads(out)
            self.assertTrue(bd["enabled"])
            self.assertEqual(bd["minFreeGb"], 55.0)
            self.assertEqual(bd["maxLoadAvg"], 2.5)
            self.assertEqual(bd["refreshIntervalSeconds"], 43200.0)

            rc, out, _ = self._run_cli(["auto-baseline", "tick", "--dry-run", "--json"])
            self.assertEqual(rc, 0)
            self.assertIn(json.loads(out)["status"], ("idle", "disabled"))

            rc, out, _ = self._run_cli(["auto-baseline", "disable", "--json"])
            self.assertEqual(rc, 0)
            self.assertFalse(json.loads(out)["enabled"])

            # ops.status_report includes read-only autoOnboard & autoBaseline blocks
            rep = ops_mod.status_report(env.paths, mounts_provider=lambda: {})
            self.assertIn("autoOnboard", rep)
            self.assertIn("autoBaseline", rep)
            self.assertFalse(rep["autoOnboard"]["enabled"])
            self.assertFalse(rep["autoBaseline"]["enabled"])

            # Verify CLI create passes lazy_init_for_create while remove does NOT
            fake_plan = {"taskRoot": "/tmp/t", "taskProjectPath": "/tmp/t", "branch": "feat/x", "targets": []}
            with mock.patch.object(cli_mod, "resolve_layout_plan", return_value=fake_plan) as m_res, \
                 mock.patch.object(cli_mod, "create_layout_plan", return_value={"status": "mounted"}), \
                 mock.patch.object(cli_mod, "remove_layout_plan", return_value={"status": "removed"}):
                self.assertEqual(self._run_cli(["create", "--json"])[0], 0)
                self.assertIs(m_res.call_args.kwargs.get("auto_init_fn"), auto_mod.lazy_init_for_create)
                self.assertEqual(self._run_cli(["remove", "--json"])[0], 0)
                self.assertIsNone(m_res.call_args.kwargs.get("auto_init_fn"))

    def test_build_baseline_appends_cargo_bin_to_path_when_present(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, name="cargo-path", cargo=True)
            cfg = env.make_config(repo, lfs_project="t3/cargo-path", external_dirs=["target"], baselineCommand="echo ok")
            lfs = FakeLayerFS(home=str(env.root / "lfs-home"), materialize_mounts=True)
            lfs.store_create("t3")
            clean_src = env.root / "clean-src"
            lc.export_clean_tree(str(repo), resolve_commit(str(repo), "main"), str(clean_src))
            lfs.project_init("t3/cargo-path", str(clean_src))

            fake_home = env.root / "fake-home"
            cargo_bin = fake_home / ".cargo" / "bin"
            cargo_bin.mkdir(parents=True)
            captured_paths: list[str] = []

            def _runner(_cmd: str, _cwd: str, run_env: dict[str, str], _log: Path, _timeout: float) -> tuple[int, str]:
                captured_paths.append(run_env.get("PATH", ""))
                return 0, "ok"

            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "PATH": "/usr/bin:/bin"}):
                res = bl_mod.build_baseline(cfg, lfs, macos=True, command_runner=_runner)
                self.assertEqual(res["status"], "built")
                self.assertIn(str(cargo_bin), captured_paths[-1].split(os.pathsep))

    def test_r1_b1_watch_loop_nonblocking_onboard_lock_and_fast_sigterm(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            db_path = _create_t3_db(env.root / "b1.sqlite", [])
            auto_mod.configure_auto_onboard(env.paths, enabled=True, t3_db=str(db_path), scan_seconds=0.1, retry_seconds=1.0)
            lock_path = env.paths.locks / "auto-onboard.lock"
            lock_flag = env.root / "b1-locked.flag"
            holder = subprocess.Popen([
                sys.executable, "-c",
                "import fcntl, os, sys, time\n"
                "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o644)\n"
                "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                "open(sys.argv[2], 'w').write('1')\n"
                "time.sleep(30)\n",
                str(lock_path), str(lock_flag),
            ])
            try:
                deadline = time.monotonic() + 5.0
                while not lock_flag.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(lock_flag.exists())

                # Direct nonblocking call returns busy immediately without waiting
                t_nb = time.monotonic()
                nb_res = auto_mod.auto_onboard_once(env.paths, nonblocking_lock=True)
                self.assertLess(time.monotonic() - t_nb, 1.0)
                self.assertEqual(nb_res["status"], "busy")
                self.assertEqual(nb_res["reason"], "lock_held")

                # Scheduler tick_onboard returns busy and throttles subsequent ticks
                mono_clock = [100.0]
                sched = auto_mod.AutomationScheduler(env.paths, macos=False, mono_fn=lambda: mono_clock[0])
                self.assertEqual(sched.tick_onboard()["status"], "busy")
                mono_clock[0] += 0.02
                self.assertEqual(sched.tick_onboard()["status"], "throttled")

                # Real watch_loop continues patrolling mounts and exits fast on SIGTERM
                beats_file = env.root / "b1-beats.log"
                watch_code = (
                    "import sys\n"
                    "from pathlib import Path\n"
                    "from t3_lfs_worktree.config import Paths\n"
                    "from t3_lfs_worktree.watch import watch_loop\n"
                    "beats = sys.argv[2]\n"
                    "def prov():\n"
                    "    with open(beats, 'a') as f: f.write('x\\n')\n"
                    "    return {}\n"
                    "sys.exit(watch_loop(interval=0.05, paths=Paths(Path(sys.argv[1])), mounts_provider=prov))\n"
                )
                env_vars = {**os.environ, "T3_LFS_STATE_DIR": str(env.state_root), "T3_LFS_EXTERNAL_DIRS_ROOT": str(env.external_dirs_root)}
                wp = subprocess.Popen([sys.executable, "-c", watch_code, str(env.state_root), str(beats_file)], env=env_vars, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    time.sleep(0.3)
                    b0 = len(beats_file.read_text().splitlines()) if beats_file.exists() else 0
                    time.sleep(0.8)
                    b1 = len(beats_file.read_text().splitlines()) if beats_file.exists() else 0
                    self.assertGreaterEqual(b1 - b0, 6)
                    t_sig = time.monotonic()
                    wp.send_signal(signal.SIGTERM)
                    self.assertEqual(wp.wait(timeout=5.0), 0)
                    self.assertLess(time.monotonic() - t_sig, 2.5)
                finally:
                    if wp.poll() is None:
                        wp.kill()
                        wp.wait(timeout=2.0)
                    if wp.stdout:
                        wp.stdout.close()
                    if wp.stderr:
                        wp.stderr.close()
            finally:
                if holder.poll() is None:
                    holder.terminate()
                    try:
                        holder.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        holder.kill()
                        holder.wait(timeout=2.0)

    def test_r1_b2_db_error_does_not_cache_fingerprint_and_recovers_after_unlock(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, name="b2-repo")
            db_path = _create_t3_db(env.root / "t3 db?%#state.sqlite", [(str(repo), None, None, None)])
            auto_mod.configure_auto_onboard(env.paths, enabled=True, t3_db=str(db_path))

            writer = sqlite3.connect(str(db_path), isolation_level=None, timeout=0.2)
            try:
                writer.execute("BEGIN EXCLUSIVE")
                fp_locked = auto_mod._db_fingerprint(str(db_path))
                rt: dict[str, Any] = {}
                with mock.patch.object(auto_mod, "_system_temp_roots", return_value=()):
                    res_err = auto_mod.auto_onboard_once(env.paths, runtime_state=rt)
                    self.assertEqual(res_err["status"], "error")
                    self.assertNotIn("dbFingerprint", rt)
                    writer.execute("ROLLBACK")
                    self.assertEqual(auto_mod._db_fingerprint(str(db_path)), fp_locked)
                    res_ok = auto_mod.auto_onboard_once(env.paths, runtime_state=rt)
                    self.assertEqual(res_ok["status"], "ok")
                    self.assertEqual([r["path"] for r in res_ok["ready"]], [str(repo)])
                    self.assertTrue((repo / "t3.json").is_file())
                    self.assertEqual(rt.get("dbFingerprint"), fp_locked)
            finally:
                with contextlib.suppress(sqlite3.Error):
                    writer.close()

    def test_r1_b3_single_candidate_git_timeout_or_error_does_not_abort_scan(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            slow_repo = make_temp_git_repo(env.root, name="b3-slow")
            boom_repo = make_temp_git_repo(env.root, name="b3-boom")
            good_repo = make_temp_git_repo(env.root, name="b3-good")
            db_path = _create_t3_db(
                env.root / "b3.sqlite",
                [(str(slow_repo), None, None, None), (str(boom_repo), None, None, None), (str(good_repo), None, None, None)],
            )
            auto_mod.configure_auto_onboard(env.paths, enabled=True, t3_db=str(db_path), retry_seconds=30.0)

            real_run_git = auto_mod.run_git
            def _flaky_git(cwd: str, args: list[str], **kw: Any) -> Any:
                if cfg_mod.real(cwd) == cfg_mod.real(str(slow_repo)):
                    raise AppError("git rev-parse --is-bare-repository timed out after 15.0s")
                return real_run_git(cwd, args, **kw)

            real_ensure = auto_mod.ensure_local_t3_json
            def _flaky_ensure(rp: str) -> dict[str, Any]:
                if cfg_mod.real(rp) == cfg_mod.real(str(boom_repo)):
                    raise RuntimeError("unexpected disk glitch")
                return real_ensure(rp)

            with mock.patch.object(auto_mod, "_system_temp_roots", return_value=()), \
                 mock.patch.object(auto_mod, "run_git", side_effect=_flaky_git), \
                 mock.patch.object(auto_mod, "ensure_local_t3_json", side_effect=_flaky_ensure):
                res = auto_mod.auto_onboard_once(env.paths, force=True)
            self.assertEqual(res["status"], "ok")
            self.assertEqual([r["path"] for r in res["ready"]], [str(good_repo)])
            self.assertTrue((good_repo / "t3.json").is_file())
            retry_by_path = {r["path"]: r["reason"] for r in res["retrying"]}
            self.assertIn("git_probe_failed", str(retry_by_path[str(slow_repo)]))
            self.assertIn("unexpected disk glitch", str(retry_by_path[str(boom_repo)]))
            state_file = env.paths.meta / auto_mod.AUTO_ONBOARD_STATE_FILE
            self.assertTrue(state_file.is_file())
            persisted = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(persisted["projects"][str(good_repo)]["status"], "ready")
            self.assertEqual(persisted["projects"][str(slow_repo)]["status"], "retry")

    def test_r1_b4_state_write_failure_after_popen_terminates_child_and_releases_lock(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, name="b4-cargo", cargo=True)
            env.make_config(repo, lfs_project="t3/b4-cargo", external_dirs=["target"])
            spawned: list[subprocess.Popen[Any]] = []

            def _spawn(cmd: list[str], **kw: Any) -> subprocess.Popen[Any]:
                p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw)
                spawned.append(p)
                return p

            probes = dict(disk_free_probe=lambda _p: 100 * 1024**3, load_avg_probe=lambda: 0.3, active_cargo_probe=lambda: False)
            sched = auto_mod.AutomationScheduler(env.paths, macos=True, popen_factory=_spawn, **probes)
            env.paths.meta.mkdir(parents=True, exist_ok=True)
            os.chmod(env.paths.meta, 0o555)
            try:
                with self.assertRaises(PermissionError):
                    sched.tick_baseline(force=True)
            finally:
                os.chmod(env.paths.meta, 0o755)
            try:
                self.assertEqual(len(spawned), 1)
                self.assertIsNotNone(spawned[0].poll(), "child process was not terminated and reaped on state write failure")
                self.assertIsNone(sched.active_proc)
                self.assertFalse(auto_mod._lock_is_held(env.paths.locks / "auto-baseline.lock"))
            finally:
                for p in spawned:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=2.0)

    def test_r1_nb1_invalid_explicit_baseline_command_raises_and_skips_only_bad_repo(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            bad_json_repo = make_temp_git_repo(env.root, name="nb1-bad-json", cargo=True, files={"Cargo.lock": "# lock\n", ".t3-layerfs-baseline.json": "{broken json\n"})
            cfg_bad_json = env.make_config(bad_json_repo, lfs_project="t3/nb1-bad-json", external_dirs=["target"])
            head_bad_json = resolve_commit(str(bad_json_repo), "main")
            with self.assertRaises(AppError):
                auto_mod.resolve_auto_baseline_command(cfg_bad_json, str(bad_json_repo), head_bad_json)

            blank_cmd_repo = make_temp_git_repo(env.root, name="nb1-blank-cmd", cargo=True, files={"Cargo.lock": "# lock\n"})
            cfg_blank = env.make_config(blank_cmd_repo, lfs_project="t3/nb1-blank-cmd", external_dirs=["target"], baselineCommand="   ")
            head_blank = resolve_commit(str(blank_cmd_repo), "main")
            with self.assertRaises(AppError):
                auto_mod.resolve_auto_baseline_command(cfg_blank, str(blank_cmd_repo), head_blank)

            good_repo = make_temp_git_repo(env.root, name="nb1-good", cargo=True, files={"Cargo.lock": "# lock\n"})
            env.make_config(good_repo, lfs_project="t3/nb1-good", external_dirs=["target"])

            warns: list[str] = []
            probes = dict(disk_free_probe=lambda _p: 100 * 1024**3, load_avg_probe=lambda: 0.3, active_cargo_probe=lambda: False)
            with mock.patch.object(auto_mod, "log", side_effect=lambda lvl, msg: warns.append(msg) if lvl == "warn" else None):
                res = auto_mod.auto_baseline_tick(env.paths, dry_run=True, macos=True, **probes)
            self.assertEqual(res["status"], "would_build")
            self.assertEqual([c["repoRoot"] for c in res["candidates"]], [str(good_repo)])
            self.assertEqual(res["selected"]["command"], "cargo build --locked")
            self.assertEqual(len(warns), 2)

    def test_r1_nb2_defer_warnings_rate_limited_by_reason_across_fluctuating_metrics(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, name="nb2-cargo", cargo=True)
            env.make_config(repo, lfs_project="t3/nb2-cargo", external_dirs=["target"])
            warns: list[str] = []
            clock = [1000.0]
            sched = auto_mod.AutomationScheduler(
                env.paths, macos=True, now_fn=lambda: clock[0],
                disk_free_probe=lambda _p: 10 * 1024**3, load_avg_probe=lambda: 0.5, active_cargo_probe=lambda: False,
            )
            with mock.patch.object(auto_mod, "log", side_effect=lambda lvl, msg: warns.append(msg) if lvl == "warn" else None):
                for i in range(4):
                    clock[0] = 1000.0 + i * 61.0
                    sched._disk_probe = (lambda gb: (lambda _p: int(gb * 1024**3)))(10.0 + i * 0.2)
                    self.assertEqual(sched.tick_baseline(force=True)["reason"], "low_disk_space")
                self.assertEqual(len(warns), 1)
                # Switching reason emits one warn for the new reason
                sched._disk_probe = lambda _p: 100 * 1024**3
                sched._load_probe = lambda: 4.1
                self.assertEqual(sched.tick_baseline(force=True)["reason"], "high_load")
                clock[0] += 61.0
                sched._load_probe = lambda: 4.9
                self.assertEqual(sched.tick_baseline(force=True)["reason"], "high_load")
                self.assertEqual(len(warns), 2)
                # After 300s cooldown expires, same reason logs again once
                clock[0] += 305.0
                sched._load_probe = lambda: 5.2
                self.assertEqual(sched.tick_baseline(force=True)["reason"], "high_load")
                self.assertEqual(len(warns), 3)

    def test_r1_nb3_poll_active_baseline_reaps_success_and_failure_and_releases_lock(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            repo = make_temp_git_repo(env.root, name="nb3-poll", cargo=True)
            env.make_config(repo, lfs_project="t3/nb3-poll", external_dirs=["target"])
            probes = dict(disk_free_probe=lambda _p: 100 * 1024**3, load_avg_probe=lambda: 0.3, active_cargo_probe=lambda: False)
            clock = [10_000.0]

            # 1. Natural failure child -> reaped, backoff persisted, lock released
            def _spawn_fail(cmd: list[str], **kw: Any) -> subprocess.Popen[Any]:
                return subprocess.Popen([sys.executable, "-c", "import sys, time; time.sleep(0.05); print('compile err'); sys.exit(3)"], **kw)

            sched_fail = auto_mod.AutomationScheduler(env.paths, macos=True, now_fn=lambda: clock[0], popen_factory=_spawn_fail, **probes)
            r_start = sched_fail.tick_baseline(force=True)
            self.assertEqual(r_start["status"], "started")
            self.assertTrue(auto_mod._lock_is_held(env.paths.locks / "auto-baseline.lock"))
            deadline = time.monotonic() + 5.0
            polled: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                polled = sched_fail._poll_active_baseline()
                if polled and polled["status"] != "running":
                    break
                time.sleep(0.02)
            assert polled is not None
            self.assertEqual(polled["status"], "failed")
            self.assertEqual(polled["exitCode"], 3)
            self.assertEqual(polled["attempts"], 1)
            self.assertEqual(polled["retryIn"], 1800.0)
            self.assertIsNone(sched_fail.active_proc)
            self.assertFalse(auto_mod._lock_is_held(env.paths.locks / "auto-baseline.lock"))
            st_fail = json.loads((env.paths.meta / auto_mod.AUTO_BASELINE_STATE_FILE).read_text(encoding="utf-8"))
            self.assertIsNone(st_fail["running"])
            self.assertEqual(st_fail["repos"][str(repo)]["status"], "failed")
            self.assertIn("compile err", st_fail["repos"][str(repo)]["lastError"])

            # 2. Advance commit to clear backoff and run natural success child -> reaped, status=built, lock released
            (repo / "ok.rs").write_text("fn ok() {}\n", encoding="utf-8")
            run_git(str(repo), ["add", "-A"])
            run_git(str(repo), ["commit", "-m", "ok"])
            clock[0] += 10.0

            def _spawn_ok(cmd: list[str], **kw: Any) -> subprocess.Popen[Any]:
                return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.05)"], **kw)

            sched_ok = auto_mod.AutomationScheduler(env.paths, macos=True, now_fn=lambda: clock[0], popen_factory=_spawn_ok, **probes)
            self.assertEqual(sched_ok.tick_baseline(force=True)["status"], "started")
            deadline = time.monotonic() + 5.0
            polled_ok: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                polled_ok = sched_ok._poll_active_baseline()
                if polled_ok and polled_ok["status"] != "running":
                    break
                time.sleep(0.02)
            assert polled_ok is not None
            self.assertEqual(polled_ok["status"], "built")
            self.assertEqual(polled_ok["exitCode"], 0)
            self.assertIsNone(sched_ok.active_proc)
            self.assertFalse(auto_mod._lock_is_held(env.paths.locks / "auto-baseline.lock"))
            st_ok = json.loads((env.paths.meta / auto_mod.AUTO_BASELINE_STATE_FILE).read_text(encoding="utf-8"))
            self.assertIsNone(st_ok["running"])
            self.assertEqual(st_ok["repos"][str(repo)]["status"], "ok")
            self.assertEqual(st_ok["repos"][str(repo)]["attempts"], 0)

    def test_r1_nb3_symlink_candidate_root_and_dot_git_symlink_skipped(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            real_repo = make_temp_git_repo(env.root, name="real-target")
            sym_root = env.root / "symlink-repo"
            os.symlink(str(real_repo), str(sym_root))

            dot_git_sym_repo = env.root / "dotgit-symlink-repo"
            dot_git_sym_repo.mkdir()
            os.symlink(str(real_repo / ".git"), str(dot_git_sym_repo / ".git"))

            db_path = _create_t3_db(env.root / "sym.sqlite", [(str(sym_root), None, None, None), (str(dot_git_sym_repo), None, None, None)])
            auto_mod.configure_auto_onboard(env.paths, enabled=True, t3_db=str(db_path))
            with mock.patch.object(auto_mod, "_system_temp_roots", return_value=()):
                res = auto_mod.auto_onboard_once(env.paths, force=True)
            self.assertEqual(res["ready"], [])
            skipped = {s["path"]: s["reason"] for s in res["skipped"]}
            self.assertEqual(skipped[str(real_repo)], "not_a_directory")
            self.assertEqual(skipped[str(dot_git_sym_repo)], "linked_worktree")
            self.assertFalse((real_repo / "t3.json").exists())
            self.assertFalse((dot_git_sym_repo / "t3.json").exists())

    def test_r1_nb3_cli_subprocess_status_json_subcommands(self) -> None:
        with TempStateEnv() as env:
            assert env.paths is not None
            cli_bin = Path(__file__).resolve().parents[2] / "bin" / "t3-lfs-worktree"
            env_vars = {
                **os.environ,
                "T3_LFS_STATE_DIR": str(env.state_root),
                "T3_LFS_EXTERNAL_DIRS_ROOT": str(env.external_dirs_root),
                "T3_LFS_T3_STATE_DB": str(env.root / "cli-status-t3.sqlite"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            for argv, keys in (
                (["auto-onboard", "status", "--json"], ("enabled", "t3StateDb", "summary", "projects")),
                (["auto-baseline", "status", "--json"], ("enabled", "backend", "lockHeld", "repos")),
                (["status", "--json"], ("autoOnboard", "autoBaseline", "repositories", "receipts")),
            ):
                proc = subprocess.run([sys.executable, str(cli_bin), *argv], env=env_vars, capture_output=True, text=True, timeout=15.0)
                self.assertEqual(proc.returncode, 0, msg=f"argv={argv} stderr={proc.stderr}")
                payload = json.loads(proc.stdout)
                for k in keys:
                    self.assertIn(k, payload, msg=f"missing key {k!r} for argv={argv}")


if __name__ == "__main__":
    unittest.main()
