"""Unit tests for t3_lfs_worktree.layerfs and FakeLayerFS."""

from __future__ import annotations

import inspect
import json
import os
import resource
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from t3_lfs_worktree.contracts import LayerFSProtocol
from t3_lfs_worktree.errors import AppError, Refusal
from t3_lfs_worktree.layerfs import (
    Inventory,
    LayerFS,
    daemon_stopped_evidence,
    host_workspace_capacity,
    raise_nofile_limit,
    receipt_is_healthy,
    systemd_scope_available,
    wrap_systemd_scope,
)
from tests.v2.fakes import FakeLayerFS, TempStateEnv, make_temp_git_repo


class TestLayerFSPlatformAndClient(unittest.TestCase):
    def test_raise_nofile_limit_handles_rlim_infinity_and_macos_cap(self) -> None:
        inf = resource.RLIM_INFINITY
        calls: list[tuple[int, int]] = []

        def fake_set(res: int, limits: tuple[int, int]) -> None:
            calls.append(limits)

        with mock.patch("resource.getrlimit", return_value=(256, inf)), mock.patch("resource.setrlimit", side_effect=fake_set):
            result = raise_nofile_limit(65536, macos=True, maxfilesperproc=61440)
            self.assertEqual(result, (61440, inf))
            self.assertEqual(calls, [(61440, inf)])

        # When passing RLIM_INFINITY directly raises ValueError, fall back to (desired, desired).
        calls.clear()

        def fail_on_inf(res: int, limits: tuple[int, int]) -> None:
            calls.append(limits)
            if limits[1] == inf:
                raise ValueError("not allowed to raise maximum limit")

        with mock.patch("resource.getrlimit", return_value=(256, inf)), mock.patch("resource.setrlimit", side_effect=fail_on_inf):
            result = raise_nofile_limit(65536, macos=True, maxfilesperproc=10240)
            self.assertEqual(result, (10240, 10240))
            self.assertEqual(calls, [(10240, inf), (10240, 10240)])

        # Already higher soft limit is never lowered.
        with mock.patch("resource.getrlimit", return_value=(1048575, inf)), mock.patch("resource.setrlimit") as set_mock:
            result = raise_nofile_limit(65536, macos=True, maxfilesperproc=61440)
            self.assertEqual(result, (1048575, inf))
            set_mock.assert_not_called()

        # Permission error is logged and does not crash.
        with mock.patch("resource.getrlimit", return_value=(256, 4096)), mock.patch("resource.setrlimit", side_effect=OSError("EPERM")):
            result = raise_nofile_limit(65536, macos=False)
            self.assertEqual(result, (256, 4096))

    def test_wrap_systemd_scope_enabled_disabled_and_unavailable(self) -> None:
        base_cmd = ["/opt/layerfs/bin/layerfs", "workspace", "mount", "s/p", "b", "--json", "--detail"]

        # 1. Enabled on Linux with systemd-run and user systemd socket present.
        env_on = {"XDG_RUNTIME_DIR": "/run/user/1000"}
        self.assertTrue(
            systemd_scope_available(
                linux=True, env=env_on, which=lambda _: "/usr/bin/systemd-run", path_exists=lambda p: p == "/run/user/1000/systemd/private"
            )
        )
        wrapped = wrap_systemd_scope(
            base_cmd, store="my store/1", linux=True, env=env_on,
            which=lambda _: "/usr/bin/systemd-run",
            path_exists=lambda p: p == "/run/user/1000/systemd/private",
        )
        self.assertEqual(wrapped[:5], ["systemd-run", "--user", "--scope", "--quiet", "--collect"])
        self.assertTrue(wrapped[5].startswith("--unit=t3-lfs-daemon-my-store-1-"))
        self.assertEqual(wrapped[6], "--")
        self.assertEqual(wrapped[7:], base_cmd)

        # 2. Explicitly disabled via T3_LFS_SYSTEMD_SCOPE=0.
        env_off = {"XDG_RUNTIME_DIR": "/run/user/1000", "T3_LFS_SYSTEMD_SCOPE": "0"}
        self.assertFalse(
            systemd_scope_available(
                linux=True, env=env_off, which=lambda _: "/usr/bin/systemd-run", path_exists=lambda _: True
            )
        )
        self.assertEqual(
            wrap_systemd_scope(base_cmd, store="demo", linux=True, env=env_off, which=lambda _: "/usr/bin/systemd-run", path_exists=lambda _: True),
            base_cmd,
        )

        # 3. Unavailable (missing systemd-run or missing user socket) -> direct fallback.
        self.assertEqual(
            wrap_systemd_scope(base_cmd, store="demo", linux=True, env=env_on, which=lambda _: None, path_exists=lambda _: True),
            base_cmd,
        )
        self.assertEqual(
            wrap_systemd_scope(base_cmd, store="demo", linux=True, env=env_on, which=lambda _: "/usr/bin/systemd-run", path_exists=lambda _: False),
            base_cmd,
        )

        # 4. macOS never wraps.
        self.assertEqual(
            wrap_systemd_scope(base_cmd, store="demo", linux=False, env=env_on, which=lambda _: "/usr/bin/systemd-run", path_exists=lambda _: True),
            base_cmd,
        )

    def test_machine_update_workspaces_args_and_env(self) -> None:
        lfs = LayerFS({"layerfsBin": "/opt/lfs/bin/layerfs", "layerfsRoot": "/tmp/lfs-root", "caller": "test-caller"})
        recorded: list[tuple[list[str], dict[str, str]]] = []

        def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
            recorded.append((cmd, kwargs["env"]))
            if cmd[1:3] == ["machine", "list"]:
                out = json.dumps({"items": [{"machine": "macos-host", "platform": "macos-host", "workspaces": 16}]})
            else:
                out = json.dumps({"ok": True, "machine": "macos-host", "workspaces": 64})
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        with mock.patch.dict(os.environ, {"LAYERFS_BUILD": "debug-dirty"}, clear=False), mock.patch("subprocess.run", side_effect=fake_run):
            host = lfs.host_machine_name(macos=True)
            self.assertEqual(host, "macos-host")
            res = lfs.machine_update_workspaces(host, 64)
            self.assertTrue(res["ok"])

        self.assertEqual(recorded[0][0], ["/opt/lfs/bin/layerfs", "machine", "list", "--json", "--detail"])
        self.assertEqual(recorded[1][0], ["/opt/lfs/bin/layerfs", "machine", "update", "macos-host", "--workspaces", "64", "--json", "--detail"])
        self.assertEqual(recorded[1][1]["LAYERFS_CALLER"], "test-caller")
        self.assertEqual(recorded[1][1]["LAYERFS_ROOT"], "/tmp/lfs-root")
        self.assertNotIn("LAYERFS_BUILD", recorded[1][1])

        with self.assertRaises(AppError):
            lfs.machine_update_workspaces("macos-host", 999)

    def test_workspace_mount_uses_systemd_scope_on_linux_and_refuses_writeback_on_macos(self) -> None:
        lfs = LayerFS({"layerfsBin": "/opt/lfs/bin/layerfs", "caller": "test-caller"})
        seen_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"workspace": "host:w1", "id": "id1"}), stderr=""
            )

        with (
            mock.patch("t3_lfs_worktree.layerfs.is_linux", return_value=True),
            mock.patch("t3_lfs_worktree.layerfs.writeback_supported", return_value=True),
            mock.patch("t3_lfs_worktree.layerfs.shutil.which", return_value="/usr/bin/systemd-run"),
            mock.patch("t3_lfs_worktree.layerfs.os.path.exists", return_value=True),
            mock.patch("subprocess.run", side_effect=fake_run),
        ):
            lfs.workspace_mount("mystore/repo", "t3-abc", "/tmp/wt", "t3-abc", writeback=True)

        self.assertEqual(seen_cmds[0][:5], ["systemd-run", "--user", "--scope", "--quiet", "--collect"])
        self.assertTrue(seen_cmds[0][5].startswith("--unit=t3-lfs-daemon-mystore-"))
        self.assertIn("--writeback", seen_cmds[0])

        with mock.patch("t3_lfs_worktree.layerfs.writeback_supported", return_value=False):
            with self.assertRaises(AppError):
                lfs.workspace_mount("mystore/repo", "t3-abc", "/tmp/wt", "t3-abc", writeback=True)

    def test_invoke_refusal_parsing(self) -> None:
        lfs = LayerFS({"layerfsBin": "/opt/lfs/bin/layerfs"})
        refusal_json = json.dumps({
            "error": "Conflict",
            "message": "branch exists",
            "detail": {"phase": "fork", "code": "BranchTombstone"},
        })
        proc = subprocess.CompletedProcess(["layerfs"], 125, stdout="", stderr=refusal_json)
        with mock.patch("subprocess.run", return_value=proc):
            with self.assertRaises(Refusal) as ctx:
                lfs.invoke(["branch", "fork", "s/p", "b", "main"])
        self.assertEqual(ctx.exception.code, "Conflict")
        self.assertEqual(ctx.exception.phase, "fork")
        self.assertEqual(ctx.exception.detail_code, "BranchTombstone")
        self.assertTrue(ctx.exception.retryable())
        self.assertFalse(ctx.exception.busy())

    def test_inventory_consistency_conflicts_and_daemon_stopped_evidence(self) -> None:
        # Path mismatch between workspace list row and sandbox instance raises AppError.
        rows = [{"workspace": "host:w1", "project": "s/p", "branch": "t3-1", "path": "/a"}]
        sandbox_conflict = {"workspaces": [{"workspace": "host:w1", "id": "id1", "branch": "t3-1", "path": "/b"}]}
        with self.assertRaises(AppError):
            Inventory(rows, sandbox_conflict)

        # Missing instance id raises AppError.
        sandbox_no_id = {"workspaces": [{"workspace": "host:w1", "branch": "t3-1", "path": "/a"}]}
        with self.assertRaises(AppError):
            Inventory(rows, sandbox_no_id)

        # Daemon stopped evidence checks.
        ok, _ = daemon_stopped_evidence({"daemons": [{"store": "s", "ended": True}]}, "s")
        self.assertTrue(ok)
        ok2, _ = daemon_stopped_evidence({"state": "broken", "reason": "lost", "stores": ["s"], "daemons": [{"store": "s", "ended": False}]}, "s")
        self.assertTrue(ok2)
        ok3, _ = daemon_stopped_evidence({"state": "ready", "daemons": [{"store": "s", "ended": False}]}, "s")
        self.assertFalse(ok3)

    def test_fake_layerfs_protocol_tombstones_capacity_and_failure_injection(self) -> None:
        fake = FakeLayerFS(initial_workspaces_capacity=1)
        self.assertIsInstance(fake, LayerFSProtocol)
        fake.store_create("s1")
        fake.project_init("s1/repo", "/nonexistent")
        fake.branch_fork("s1/repo", "t3-0000000000000001", "main")
        ws = fake.workspace_mount("s1/repo", "t3-0000000000000001", "/tmp/wt1", "t3-0000000000000001")
        self.assertEqual(ws["workspace"], "host:t3-0000000000000001")

        # Capacity limit enforced.
        fake.branch_fork("s1/repo", "t3-0000000000000002", "main")
        with self.assertRaises(Refusal) as ctx:
            fake.workspace_mount("s1/repo", "t3-0000000000000002", "/tmp/wt2", "t3-0000000000000002")
        self.assertEqual(ctx.exception.code, "LimitExceeded")

        # Dirty unmount refused unless discard=True.
        fake.set_workspace_dirty(ws["workspace"], "/a.txt", "hello")
        with self.assertRaises(Refusal) as ctx_dirty:
            fake.workspace_unmount(ws["workspace"], discard=False)
        self.assertEqual(ctx_dirty.exception.code, "Dirty")
        fake.workspace_unmount(ws["workspace"], discard=True)

        # Tombstone blocks reusing removed branch name until store_compact.
        fake.branch_remove("s1/repo", "t3-0000000000000001")
        with self.assertRaises(Refusal) as ctx_tomb:
            fake.branch_fork("s1/repo", "t3-0000000000000001", "main")
        self.assertEqual(ctx_tomb.exception.detail_code, "BranchTombstone")
        fake.store_compact("s1")
        fake.branch_fork("s1/repo", "t3-0000000000000001", "main")

        # Controllable failure injection.
        fake.fail_next("workspace_commit", Refusal(["workspace", "commit"], "Busy", "busy"))
        with self.assertRaises(Refusal) as ctx_busy:
            fake.workspace_commit(ws["workspace"], "msg")
        self.assertTrue(ctx_busy.exception.busy())

    def test_fake_layerfs_host_machine_name_helpers_and_file_stat_isolation(self) -> None:
        self.assertTrue(hasattr(LayerFSProtocol, "host_machine_name"))
        fake = FakeLayerFS(host_machine="macos-host", initial_workspaces_capacity=16)
        self.assertIsInstance(fake, LayerFSProtocol)
        self.assertIsInstance(LayerFS({"layerfsBin": "/bin/true"}), LayerFSProtocol)

        host = fake.host_machine_name(macos=True)
        self.assertEqual(host, "macos-host")
        fake.machine_update_workspaces(host, 64)
        self.assertEqual(fake.machines[host]["workspaces"], 64)

        fake.machines.clear()
        with self.assertRaises(AppError):
            fake.host_machine_name()

        # Static helper parity with LayerFS.
        no_sandbox = Refusal(["sandbox", "get"], "NotFound", "no Sandbox named host", {"code": "NoSuchSandbox"})
        no_branch = Refusal(["branch", "get"], "NotFound", "no branch", {"code": "NoSuchBranch"})
        self.assertTrue(fake.is_no_such_sandbox(no_sandbox))
        self.assertFalse(fake.is_no_such_sandbox(no_branch))
        self.assertTrue(fake.is_missing(no_branch))
        self.assertFalse(fake.is_missing(no_sandbox))

        # file_stat reads internal storage directly without calling file_read or consuming its fail_next.
        fake.project_init("s1/repo", "/nonexistent")
        fake.file_write("s1/repo", "main", "/hello.txt", "world", "add hello")
        fake.calls.clear()
        fake.fail_next("file_read", Refusal(["file", "read"], "Busy", "busy"))
        stat_info = fake.file_stat("s1/repo", "main", "/hello.txt")
        self.assertEqual(stat_info, {"path": "/hello.txt", "size": 5, "type": "file"})
        self.assertEqual([c[0] for c in fake.calls], ["file_stat"])
        with self.assertRaises(Refusal) as ctx_read:
            fake.file_read("s1/repo", "main", "/hello.txt")
        self.assertEqual(ctx_read.exception.code, "Busy")

    def test_receipt_is_healthy_respects_explicit_empty_mounts_dict(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="empty-mnt")
            wt = env.root / "wt-empty-mnt"
            wt.mkdir()
            fake = FakeLayerFS(home=str(env.root / "lfs-home"))
            fake.store_create("s1")
            fake.project_init("s1/repo", str(repo))
            cfg = env.make_config(repo, lfs_project="s1/repo", external_dirs=[])
            rec = env.make_receipt(cfg, wt, home=fake.home_path, phase="mounted")
            fake.branch_fork("s1/repo", rec["lfsBranch"], "main")
            ws_out = fake.workspace_mount("s1/repo", rec["lfsBranch"], rec["root"], f"wt-{rec['id']}")
            rec["workspace"] = ws_out["workspace"]
            rec["workspaceId"] = ws_out["id"]
            with mock.patch("t3_lfs_worktree.layerfs.parse_mountinfo", side_effect=AssertionError("must not probe host mounts")) as probe:
                self.assertFalse(receipt_is_healthy(cfg, fake, rec, mounts={}, require_fs=False))
                probe.assert_not_called()

    def test_store_repair_mount_holders_cli_args_and_never_force(self) -> None:
        self.assertTrue(hasattr(LayerFSProtocol, "store_repair_mount_holders"))
        self.assertNotIn("force", inspect.signature(LayerFS.store_repair_mount_holders).parameters)
        self.assertNotIn("force", inspect.signature(FakeLayerFS.store_repair_mount_holders).parameters)
        lfs = LayerFS({"layerfsBin": "/opt/lfs/bin/layerfs", "caller": "t3-layerfs-worktree"})
        seen_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"action": cmd[4], "settled": True}), stderr="")

        op_hex = "31ecac81415e1beea05e85f32d2cff1c"
        with mock.patch("subprocess.run", side_effect=fake_run):
            lfs.store_repair_mount_holders("v2mac/demo", "t3-abc", "settle", op=op_hex, expect_dead=True)
            lfs.store_repair_mount_holders(
                "v2mac/demo", "t3-abc", "release", op=op_hex, expect_dead=True, operator="t3-layerfs-worktree"
            )

        self.assertEqual(
            seen_cmds[0],
            ["/opt/lfs/bin/layerfs", "store", "repair-mount-holders", "v2mac/demo", "t3-abc", "settle", "--op", op_hex, "--expect-dead", "--json", "--detail"],
        )
        self.assertEqual(
            seen_cmds[1],
            ["/opt/lfs/bin/layerfs", "store", "repair-mount-holders", "v2mac/demo", "t3-abc", "release", "--op", op_hex, "--expect-dead", "--operator", "t3-layerfs-worktree", "--json", "--detail"],
        )
        for cmd in seen_cmds:
            self.assertNotIn("--force", cmd)

    def test_host_workspace_capacity_three_layer_fallback_and_path_safety(self) -> None:
        with TempStateEnv() as env:
            lfs_home = env.root / "lfs-home"
            rec_file = lfs_home / "machine" / "macos-host" / "record.json"
            rec_file.parent.mkdir(parents=True, exist_ok=True)
            rec_file.write_text(json.dumps({"machine": "macos-host", "workspaces": 64}), encoding="utf-8")

            fake = FakeLayerFS(home=str(lfs_home), host_machine="macos-host", initial_workspaces_capacity=16)
            # Layer 1: machines item carries workspaces
            self.assertEqual(host_workspace_capacity(fake, "macos-host", store="v2mac"), 16)

            # Layer 2a: machine_list omits workspaces -> sandbox_get daemons matching store wins over top-level
            fake.machines["macos-host"].pop("workspaces", None)
            sb = {
                "machine": "macos-host",
                "workspace_capacity": 48,
                "daemons": [{"store": "v2mac", "workspaces": 32, "ended": False}],
            }
            self.assertEqual(host_workspace_capacity(fake, "macos-host", store="v2mac", sandbox=sb), 32)
            # Layer 2a-live: live sandbox/host/daemon/<store>/record.json overrides stale sandbox/host/record.json cache
            live_daemon_rec = lfs_home / "sandbox" / "host" / "daemon" / "v2mac" / "record.json"
            live_daemon_rec.parent.mkdir(parents=True, exist_ok=True)
            live_daemon_rec.write_text(json.dumps({"store": "v2mac", "workspaces": 64}), encoding="utf-8")
            sb_stale = {
                "machine": "macos-host",
                "workspace_capacity": 64,
                "daemons": [{"store": "v2mac", "workspaces": 16, "started": True, "ended": False}],
            }
            self.assertEqual(host_workspace_capacity(fake, "macos-host", store="v2mac", sandbox=sb_stale), 64)
            # Layer 2a-ended: ended daemon entry is skipped so top-level workspace_capacity wins
            live_daemon_rec.write_text(json.dumps({"store": "v2mac", "workspaces": 16}), encoding="utf-8")
            sb_ended = {
                "machine": "macos-host",
                "workspace_capacity": 64,
                "daemons": [{"store": "v2mac", "workspaces": 16, "started": True, "ended": True}],
            }
            self.assertEqual(host_workspace_capacity(fake, "macos-host", store="v2mac", sandbox=sb_ended), 64)
            # Symlinked daemon record escaping <home>/sandbox/host/daemon is ignored safely
            escape_daemon_rec = env.root / "escape-daemon-record.json"
            escape_daemon_rec.write_text(json.dumps({"workspaces": 128}), encoding="utf-8")
            live_daemon_rec.unlink()
            os.symlink(str(escape_daemon_rec), str(live_daemon_rec))
            self.assertEqual(host_workspace_capacity(fake, "macos-host", store="v2mac", sandbox=sb_stale), 16)
            live_daemon_rec.unlink()
            # Layer 2b: non-matching store falls back to top-level workspace_capacity
            self.assertEqual(host_workspace_capacity(fake, "macos-host", store="other", sandbox=sb), 48)
            # Layer 2c: sandbox for different machine is ignored -> falls back to record.json (64)
            sb_other = {"machine": "linux-host", "workspace_capacity": 12, "daemons": [{"store": "v2mac", "workspaces": 12}]}
            self.assertEqual(host_workspace_capacity(fake, "macos-host", store="v2mac", sandbox=sb_other), 64)
            # Layer 2d: sandbox with empty/None machine accepts top-level workspace_capacity
            self.assertEqual(host_workspace_capacity(fake, "macos-host", sandbox={"workspace_capacity": 50}), 50)

            # Layer 3: sandbox_get returns None -> reads <home>/machine/<name>/record.json
            fake.sandbox_present = False
            self.assertEqual(host_workspace_capacity(fake, "macos-host", store="v2mac"), 64)

            # Reject illegal machine names (path traversal / dot segments / empty / slash)
            outside_rec = lfs_home / "record.json"
            outside_rec.write_text(json.dumps({"workspaces": 99}), encoding="utf-8")
            for bad_name in ("../escape", "..", ".", "a/b", "", "macos host", "macos-host/.."):
                self.assertIsNone(host_workspace_capacity(fake, bad_name, machines=[], sandbox=None))

            # Reject symlinked record.json escaping <home>/machine
            escape_file = env.root / "escape-record.json"
            escape_file.write_text(json.dumps({"workspaces": 77}), encoding="utf-8")
            rec_file.unlink()
            os.symlink(str(escape_file), str(rec_file))
            self.assertIsNone(host_workspace_capacity(fake, "macos-host", machines=[], sandbox=None))


if __name__ == "__main__":
    unittest.main()
