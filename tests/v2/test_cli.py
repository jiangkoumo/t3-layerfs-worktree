"""Unit and subprocess smoke tests for t3_lfs_worktree.cli and thin bin/t3-lfs-worktree."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from t3_lfs_worktree import cli as cli_mod
from t3_lfs_worktree.baseline import BaselineManager
from t3_lfs_worktree.errors import AppError, MaintenanceActiveError, Refusal
from tests.v2.fakes import TempStateEnv, make_temp_git_repo

REPO_ROOT = Path(__file__).resolve().parents[2]
BIN_PATH = REPO_ROOT / "bin" / "t3-lfs-worktree"


class TestCliV2(unittest.TestCase):
    def _run_main(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_mod.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_main_raises_nofile_limit_and_rejects_removed_v1_subcommands(self) -> None:
        with mock.patch.object(cli_mod, "raise_nofile_limit") as m_nofile, \
             mock.patch.object(cli_mod, "status_report", return_value={"maintenance": None, "watch": None, "repositories": [], "receipts": [], "warnings": []}):
            rc, out, _err = self._run_main(["status", "--json"])
            self.assertEqual(rc, 0)
            m_nofile.assert_called_once_with(target=65536)
            self.assertEqual(json.loads(out)["repositories"], [])

        for removed in ("adopt", "adopt-recover", "onboard", "__release-worker", "__auto-snapshot-worker", "pre-upgrade", "rollback", "reclaim"):
            rc, _out, err = self._run_main([removed])
            self.assertEqual(rc, 2, f"expected removed command {removed!r} to exit 2")
            self.assertIn("invalid choice", err)

    def test_init_external_dirs_arg_parsing_and_flags(self) -> None:
        self.assertIsNone(cli_mod._parse_external_dirs_arg(None))
        self.assertEqual(cli_mod._parse_external_dirs_arg(""), [])
        self.assertEqual(cli_mod._parse_external_dirs_arg("target, web/dist"), ["target", "web/dist"])

        with mock.patch.object(cli_mod, "init_repo", return_value={"status": "initialized"}) as m_init:
            rc, out, _err = self._run_main([
                "init", "--project", "s/p", "--repo", "/tmp/r",
                "--workspaces", "128", "--keep-branch-on-remove", "--external-dirs", "", "--json",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["status"], "initialized")
            kwargs = m_init.call_args.kwargs
            self.assertEqual(kwargs["workspace_capacity"], 128)
            self.assertIs(kwargs["keep_branch_on_remove"], True)
            self.assertEqual(kwargs["external_dirs"], [])

            # Omitted --external-dirs passes None
            rc2, _out2, _err2 = self._run_main(["init", "--project", "s/p", "--discard-branch-on-remove"])
            self.assertEqual(rc2, 0)
            self.assertIsNone(m_init.call_args.kwargs["external_dirs"])
            self.assertIs(m_init.call_args.kwargs["keep_branch_on_remove"], False)

    def test_create_wires_baseline_manager_and_remove_forwards_keep_branch(self) -> None:
        fake_plan = {"taskRoot": "/tmp/t", "taskProjectPath": "/tmp/t", "branch": "feat/a", "targets": []}
        with mock.patch.object(cli_mod, "resolve_layout_plan", return_value=fake_plan), \
             mock.patch.object(cli_mod, "create_layout_plan", return_value={"status": "mounted"}) as m_create:
            rc, out, _err = self._run_main(["create", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["status"], "mounted")
            self.assertIsInstance(m_create.call_args.kwargs["baseline_provider"], BaselineManager)

        with mock.patch.object(cli_mod, "resolve_layout_plan", return_value=fake_plan), \
             mock.patch.object(cli_mod, "remove_layout_plan", return_value={"status": "removed"}) as m_rm_plan:
            rc, _out, _err = self._run_main(["remove", "--keep-branch"])
            self.assertEqual(rc, 0)
            self.assertIs(m_rm_plan.call_args.kwargs["keep_branch"], True)

        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="rmp")
            cfg = env.make_config(repo, lfs_project="s/rmp")
            with mock.patch.object(cli_mod, "_load_config_for_worktree", return_value=(cfg, env.paths)), \
                 mock.patch.object(cli_mod, "remove_layout_root", return_value={"status": "removed"}) as m_rm_root:
                rc, _out, _err = self._run_main(["remove", "--path", str(env.root / "wt"), "--discard-branch"])
                self.assertEqual(rc, 0)
                self.assertIs(m_rm_root.call_args.kwargs["keep_branch"], False)

    def test_baseline_parent_and_subcommand_repo_and_actions(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="blcli")
            cfg = env.make_config(repo, lfs_project="s/blcli")
            with mock.patch.object(cli_mod, "load_config_for_repo_path", return_value=(cfg, env.paths)) as m_load, \
                 mock.patch.object(cli_mod, "configure_baseline", return_value={"status": "configured"}) as m_cfg:
                # Form 1: baseline --repo X configure --command Y
                rc1, out1, _ = self._run_main(["baseline", "--repo", str(repo), "configure", "--command", "cargo check", "--json"])
                self.assertEqual(rc1, 0)
                self.assertEqual(json.loads(out1)["status"], "configured")
                m_load.assert_called_with(str(repo))
                self.assertEqual(m_cfg.call_args.kwargs["command"], "cargo check")

                # Form 2: baseline configure --repo X --clear
                rc2, _, _ = self._run_main(["baseline", "configure", "--repo", str(repo), "--clear"])
                self.assertEqual(rc2, 0)
                self.assertIs(m_cfg.call_args.kwargs["clear"], True)

            with mock.patch.object(cli_mod, "load_config_for_repo_path", return_value=(cfg, env.paths)), \
                 mock.patch.object(cli_mod, "baseline_status", return_value={"backend": "apfs_dir", "valid": False}) as m_st, \
                 mock.patch.object(cli_mod, "clear_baseline", return_value={"status": "cleared"}) as m_clr, \
                 mock.patch.object(cli_mod, "build_baseline", return_value={"status": "built"}) as m_bld:
                self.assertEqual(self._run_main(["baseline", "status", "--repo", str(repo), "--json"])[0], 0)
                m_st.assert_called_once()
                self.assertEqual(self._run_main(["baseline", "clear", "--repo", str(repo)])[0], 0)
                m_clr.assert_called_once()
                self.assertEqual(self._run_main(["baseline", "--repo", str(repo), "--command", "make"])[0], 0)
                self.assertEqual(m_bld.call_args.kwargs["command"], "make")

    def test_error_exit_codes_and_json_stderr(self) -> None:
        with mock.patch.object(cli_mod, "gc_state", side_effect=MaintenanceActiveError("maint active")):
            rc, _out, err = self._run_main(["gc", "--json"])
            self.assertEqual(rc, 2)
            payload = json.loads(err)
            self.assertEqual(payload["error"], "MaintenanceActiveError")
            self.assertEqual(payload["exitCode"], 2)

        with mock.patch.object(cli_mod, "gc_state", side_effect=Refusal(["store", "compact"], "Busy", "busy store")):
            rc, _out, err = self._run_main(["gc", "--json"])
            self.assertEqual(rc, 1)
            payload = json.loads(err)
            self.assertEqual(payload["refusalCode"], "Busy")

        with mock.patch.object(cli_mod, "status_report", side_effect=AppError("boom")):
            rc, _out, err = self._run_main(["status"])
            self.assertEqual(rc, 1)
            self.assertIn("error: boom", err)

        with mock.patch.object(cli_mod, "watch_loop", side_effect=KeyboardInterrupt()):
            rc, _out, _err = self._run_main(["watch", "--interval", "2"])
            self.assertEqual(rc, 130)

        with mock.patch.object(cli_mod, "doctor_report", return_value={"ok": False, "fix": False, "issues": [{"code": "x"}], "fixes": [], "warnings": []}):
            rc, _out, _err = self._run_main(["doctor"])
            self.assertEqual(rc, 1)

    def test_subprocess_smoke_thin_entrypoint_help_and_removed_commands(self) -> None:
        with TempStateEnv() as env:
            base_env = {
                **os.environ,
                "T3_LFS_STATE_DIR": str(env.state_root),
                "T3_LFS_EXTERNAL_DIRS_ROOT": str(env.external_dirs_root),
                "PYTHONPYCACHEPREFIX": str(env.root / "pyc"),
            }
            for args in (
                ["--help"],
                ["init", "--help"],
                ["create", "--help"],
                ["remove", "--help"],
                ["settle", "--help"],
                ["snapshot", "--help"],
                ["sync", "--help"],
                ["history", "--help"],
                ["restore", "--help"],
                ["fork-snapshot", "--help"],
                ["baseline", "--help"],
                ["watch", "--help"],
                ["status", "--help"],
                ["doctor", "--help"],
                ["gc", "--help"],
                ["upgrade", "--help"],
                ["install", "--help"],
            ):
                proc = subprocess.run([str(BIN_PATH), *args], capture_output=True, text=True, env=base_env, timeout=15.0)
                self.assertEqual(proc.returncode, 0, f"{args} failed: {proc.stderr}")

            for removed in ("adopt", "onboard", "pre-upgrade", "rollback", "__release-worker"):
                proc = subprocess.run([str(BIN_PATH), removed], capture_output=True, text=True, env=base_env, timeout=15.0)
                self.assertEqual(proc.returncode, 2, f"{removed} should exit 2, got {proc.returncode}")

    def test_create_failure_logged_once_to_layout_log(self) -> None:
        from t3_lfs_worktree import config as cfg_mod

        with TempStateEnv() as env:
            assert env.paths is not None
            # 1. Early create failure before create_layout logs to layout.log
            with mock.patch.object(cli_mod, "resolve_layout_plan", side_effect=Refusal(["workspace", "mount"], "Failed", "fusermount3: failed to open /dev/fuse: Permission denied")):
                rc, _out, err = self._run_main(["create"])
            self.assertEqual(rc, 1)
            self.assertIn("Permission denied", err)
            log_text = env.paths.log_file.read_text(encoding="utf-8")
            self.assertEqual(log_text.count("failed to open /dev/fuse: Permission denied"), 1)

            # 2. Error already marked _t3_lfs_logged by create_layout is not logged twice by CLI
            pre_logged = Refusal(["workspace", "mount"], "Failed", "already logged mount failure")
            setattr(pre_logged, "_t3_lfs_logged", True)
            cfg_mod.init_logging(env.paths)
            cfg_mod.log("error", f"create failed for /tmp/wt (branch feat/x): {pre_logged}")
            with mock.patch.object(cli_mod, "resolve_layout_plan", side_effect=pre_logged):
                rc2, _out2, _err2 = self._run_main(["create"])
            self.assertEqual(rc2, 1)
            log_text2 = env.paths.log_file.read_text(encoding="utf-8")
            self.assertEqual(log_text2.count("already logged mount failure"), 1)


if __name__ == "__main__":
    unittest.main()
