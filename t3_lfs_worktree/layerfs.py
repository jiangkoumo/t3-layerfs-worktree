"""LayerFS CLI client, platform RLIMIT_NOFILE / systemd cgroup isolation, and inventory checks."""

from __future__ import annotations

import json
import os
import platform
import re
import resource
import shutil
import subprocess
from typing import Any, Callable, Iterable, Mapping

from .config import (
    clean_env, is_linux, is_macos, log, merge_path_env, nfc_path, nonce,
    normalize_workspace_capacity, path_is_within, real, validate_receipt, writeback_supported,
)
from .errors import AppError, Refusal
from .mounts import mount_fs_error, mount_is_layerfs, parse_mountinfo

_MACOS_MAXFILESPERPROC_FALLBACK = 10240
_SCOPE_UNIT_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MACHINE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _bundle_arch_name() -> str:
    m = platform.machine().lower()
    return "x86_64" if m in ("x86_64", "amd64") else ("aarch64" if m in ("aarch64", "arm64") else m)


def _macos_maxfilesperproc() -> int:
    try:
        proc = subprocess.run(["sysctl", "-n", "kern.maxfilesperproc"], capture_output=True, text=True, env=clean_env(), timeout=5.0)
        if proc.returncode == 0 and (parsed := int(proc.stdout.strip())) > 0:
            return parsed
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return _MACOS_MAXFILESPERPROC_FALLBACK


def raise_nofile_limit(target: int = 65536, *, macos: bool | None = None, maxfilesperproc: int | None = None) -> tuple[int, int] | None:
    """Safely raise RLIMIT_NOFILE soft limit without crashing on RLIM_INFINITY or OS caps."""
    if target <= 0:
        return None
    use_macos = is_macos() if macos is None else macos
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError) as exc:
        log("warn", f"cannot read RLIMIT_NOFILE: {exc}")
        return None
    inf = resource.RLIM_INFINITY
    if soft == inf or (soft >= 0 and soft >= target):
        return (soft, hard)
    desired = target
    if hard != inf and hard >= 0:
        desired = min(desired, hard)
    if use_macos:
        desired = min(desired, max(1, maxfilesperproc if maxfilesperproc is not None else _macos_maxfilesperproc()))
    if desired <= soft:
        return (soft, hard)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (desired, hard))
        return (desired, hard)
    except (OSError, ValueError) as first_exc:
        if hard == inf:
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (desired, desired))
                return (desired, desired)
            except (OSError, ValueError) as second_exc:
                log("warn", f"unable to raise RLIMIT_NOFILE from {soft} to {desired}: {second_exc}")
                return (soft, hard)
        log("warn", f"unable to raise RLIMIT_NOFILE from {soft} to {desired}: {first_exc}")
        return (soft, hard)


def _systemd_scope_disabled(env: Mapping[str, str]) -> bool:
    return str(env.get("T3_LFS_SYSTEMD_SCOPE") or "").strip().lower() in ("0", "false", "off", "no")


def systemd_scope_available(
    *, linux: bool | None = None, env: Mapping[str, str] | None = None, which: Callable[[str], str | None] | None = None, path_exists: Callable[[str], bool] | None = None
) -> bool:
    """Whether Linux user systemd scope wrapping is enabled and available."""
    if not (is_linux() if linux is None else linux):
        return False
    effective_env = os.environ if env is None else env
    if _systemd_scope_disabled(effective_env) or not (shutil.which if which is None else which)("systemd-run"):
        return False
    runtime_dir = effective_env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return bool((os.path.exists if path_exists is None else path_exists)(os.path.join(runtime_dir, "systemd", "private")))


def _sanitize_unit_store(store: str) -> str:
    return (_SCOPE_UNIT_SAFE_RE.sub("-", store.strip()).strip("-") or "default")[:40]


def wrap_systemd_scope(
    cmd: list[str], *, store: str, linux: bool | None = None, env: Mapping[str, str] | None = None, which: Callable[[str], str | None] | None = None, path_exists: Callable[[str], bool] | None = None
) -> list[str]:
    """Wrap a command in `systemd-run --user --scope` on Linux so daemons escape caller cgroups."""
    if not (is_linux() if linux is None else linux):
        return list(cmd)
    effective_env = os.environ if env is None else env
    if _systemd_scope_disabled(effective_env):
        log("info", "T3_LFS_SYSTEMD_SCOPE disabled; invoking layerfs directly")
        return list(cmd)
    if not systemd_scope_available(linux=True, env=effective_env, which=which, path_exists=path_exists):
        log("warn", "systemd-run user scope unavailable; invoking layerfs directly")
        return list(cmd)
    unit = f"t3-lfs-daemon-{_sanitize_unit_store(store)}-{nonce(4)}"
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}", "--", *cmd]


def parse_last_json(text: str) -> Any:
    text = text.strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
        raise


class LayerFS:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.bin = config.get("layerfsBin") or os.environ.get("LAYERFS_BIN") or "layerfs"
        self.caller = config.get("caller") or "t3-layerfs-worktree"
        self.layerfs_root = config.get("layerfsRoot")

    def env(self) -> dict[str, str]:
        env = clean_env()
        env["LAYERFS_CALLER"] = self.caller
        if self.layerfs_root:
            env["LAYERFS_ROOT"] = self.layerfs_root
        env.pop("LAYERFS_BUILD", None)
        bundle = self.config.get("layerfsBundle")
        if not bundle and not is_macos() and self.config.get("layerfsRuntime"):
            candidate = os.path.join(str(self.config["layerfsRuntime"]), "bundle", f"linux-{_bundle_arch_name()}")
            if os.path.isdir(candidate):
                bundle = candidate
        if bundle:
            env["LAYERFS_BUNDLE"] = bundle
        else:
            env.pop("LAYERFS_BUNDLE", None)
        env["PATH"] = merge_path_env(str(self.config.get("pathEnv") or ""), env.get("PATH", ""))
        return env

    def invoke(
        self, args: list[str], *, input_text: str | None = None, timeout: float = 180.0, use_systemd_scope: bool = False, scope_store: str | None = None
    ) -> Any:
        env = self.env()
        cmd = [self.bin, *args, "--json", "--detail"]
        if use_systemd_scope:
            cmd = wrap_systemd_scope(cmd, store=scope_store or "default", env=env)
        try:
            proc = subprocess.run(cmd, input=input_text, text=True, capture_output=True, env=env, timeout=timeout)
        except FileNotFoundError as exc:
            raise AppError(f"LayerFS binary not found: {cmd[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise AppError(f"layerfs {' '.join(args)} timed out after {timeout}s") from exc
        if proc.returncode == 0:
            return parse_last_json(proc.stdout)
        stderr = proc.stderr.strip()
        payload: Any = None
        for line in reversed(stderr.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    payload = json.loads(line)
                    break
                except json.JSONDecodeError:
                    pass
        if isinstance(payload, dict) and (proc.returncode == 125 or payload.get("error")):
            raise Refusal(args, str(payload.get("error") or "Unknown"), str(payload.get("message") or stderr), payload.get("detail"))
        raise AppError(f"layerfs {' '.join(args)} exited {proc.returncode}: {stderr}")

    @staticmethod
    def is_no_such_sandbox(exc: Refusal) -> bool:
        code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
        return exc.code == "NotFound" and (code == "NoSuchSandbox" or "no Sandbox named host" in exc.message)

    @staticmethod
    def is_missing(exc: Refusal) -> bool:
        code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
        return exc.code == "NotFound" and (code in ("NoSuchBranch", "NoSuchProject", "NotFound") or code is None)

    def _get_or_none(self, args: list[str]) -> dict[str, Any] | None:
        try:
            return self.invoke(args)
        except Refusal as exc:
            if exc.code == "NotFound":
                return None
            raise

    def home_init(self) -> Any: return self.invoke(["home", "init"])
    def home_get(self) -> dict[str, Any]: return self.invoke(["home", "get"])
    def store_get(self, store: str) -> dict[str, Any] | None: return self._get_or_none(["store", "get", store])
    def store_create(self, store: str) -> Any: return self.invoke(["store", "create", store])
    def store_compact(self, store: str) -> dict[str, Any]: return self.invoke(["store", "compact", store], timeout=300.0)
    def store_get_format(self, store: str) -> dict[str, Any]: return self.invoke(["store", "get", store, "--with", "format"])
    def store_upgrade(self, store: str) -> dict[str, Any]: return self.invoke(["store", "upgrade", store], timeout=3600.0)

    def store_repair_mount_holders(
        self, project: str, branch: str, action: str, *, op: str | None = None, expect_dead: bool = False, operator: str | None = None
    ) -> dict[str, Any]:
        args = ["store", "repair-mount-holders", project, branch, action]
        if op: args += ["--op", op]
        if expect_dead: args.append("--expect-dead")
        if operator: args += ["--operator", operator]
        return self.invoke(args)
    def project_get(self, project: str) -> dict[str, Any] | None: return self._get_or_none(["project", "get", project])
    def project_init(self, project: str, folder: str, timeout: float = 3600.0) -> Any:
        return self.invoke(["project", "init", project, folder], timeout=timeout)

    def project_export(self, project: str, destination: str, *, branch: str, at: str | None = None) -> dict[str, Any]:
        args = ["project", "export", project, destination, "--branch", branch] + (["--at", at] if at else [])
        out = self.invoke(args, timeout=3600.0)
        if not isinstance(out, dict):
            raise AppError(f"invalid LayerFS project export response for {project}/{branch}: {out}")
        return out

    def branch_get(self, project: str, branch: str) -> dict[str, Any] | None: return self._get_or_none(["branch", "get", project, branch])

    def branch_fork(self, project: str, name: str, from_branch: str = "main", *, at: str | None = None) -> dict[str, Any]:
        args = ["branch", "fork", project, name, from_branch] + (["--at", at] if at else [])
        out = self.invoke(args)
        br = self.branch_get(project, name)
        if br is None or out.get("branch") != name or out.get("commit") != br.get("commit"):
            raise AppError(f"unexpected branch fork response for {project}/{name}: {out}")
        return br

    def branch_publish(self, project: str, name: str, expected: str | None = None) -> dict[str, Any]:
        return self.invoke(["branch", "publish", project, name] + (["--expected", expected] if expected else []))

    def branch_remove(self, project: str, name: str) -> Any: return self.invoke(["branch", "remove", project, name])

    def _paginate(
        self, base_args: list[str], *, label: str, key_field: str | None = None, key_prefix: str | None = None, allow_lost_host_sandbox: bool = False
    ) -> list[dict[str, Any]]:
        rows, seen_keys, seen_cursors, cursor = [], set(), set(), None
        while True:
            page = self.invoke([*base_args, "--limit", "1000", *(["--cursor", cursor] if cursor else [])])
            not_listed, next_cursor = page.get("not_listed") or [], page.get("next_cursor")
            if not_listed:
                if allow_lost_host_sandbox and not rows and next_cursor is None and all(
                    isinstance(e, dict) and e.get("sandbox") == "host" and isinstance(e.get("blocked_by"), dict)
                    and e["blocked_by"].get("sandbox") == "host" and e["blocked_by"].get("reason") == "lost"
                    for e in not_listed
                ):
                    return rows
                raise AppError(f"incomplete LayerFS {label} inventory: not_listed={not_listed}")
            items = page.get("items")
            if not isinstance(items, list):
                raise AppError(f"invalid LayerFS {label} response: {page}")
            for row in items:
                if not isinstance(row, dict):
                    raise AppError(f"invalid LayerFS {label} row: {row}")
                if key_field is not None:
                    val = row.get(key_field)
                    if not isinstance(val, str) or not val or (key_prefix and not val.startswith(key_prefix)) or val in seen_keys:
                        raise AppError(f"invalid or duplicate LayerFS {label} row: {row}")
                    seen_keys.add(val)
                rows.append(row)
            if next_cursor is None:
                return rows
            if not isinstance(next_cursor, str) or not next_cursor.strip() or next_cursor in seen_cursors or (key_field is not None and not rows):
                raise AppError(f"invalid or repeated LayerFS {label} cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    def branch_list_all(self, project: str, prefix: str | None = None) -> list[dict[str, Any]]:
        args = ["branch", "list", project] + (["--prefix", prefix] if prefix else [])
        return self._paginate(args, label="branch", key_field="branch")

    def commit_list(
        self, project: str, branch: str, *, at: str | None = None, limit: int = 100, cursor: str | None = None
    ) -> dict[str, Any]:
        args = ["commit", "list", project, branch, "--limit", str(limit)]
        if at:
            args += ["--at", at]
        if cursor:
            args += ["--cursor", cursor]
        out = self.invoke(args)
        if not isinstance(out, dict) or not isinstance(out.get("items"), list):
            raise AppError(f"invalid LayerFS commit list response for {project}/{branch}: {out}")
        return out

    def commit_get(self, project: str, commit: str, *, branch: str | None = None) -> dict[str, Any]:
        return self.invoke(["commit", "get", project, commit] + (["--branch", branch] if branch else []))

    def file_read(self, project: str, branch: str, path: str) -> dict[str, Any] | None:
        return self._get_or_none(["file", "read", project, branch, path])

    def file_write(self, project: str, branch: str, path: str, content: str, message: str) -> dict[str, Any]:
        return self.invoke(["file", "write", project, branch, path, "-m", message], input_text=content)

    def file_stat(self, project: str, branch: str, path: str) -> dict[str, Any] | None:
        return self._get_or_none(["file", "stat", project, branch, path])

    def file_mv(self, project: str, branch: str, from_path: str, to_path: str, message: str) -> dict[str, Any]:
        return self.invoke(["file", "mv", project, branch, from_path, to_path, "-m", message])

    def workspace_list_all(self, *, allow_lost_host_sandbox: bool = False) -> list[dict[str, Any]]:
        return self._paginate(["workspace", "list", "--sandbox", "host"], label="workspace", key_field="workspace", key_prefix="host:", allow_lost_host_sandbox=allow_lost_host_sandbox)

    def sandbox_get(self) -> dict[str, Any] | None:
        try:
            return self.invoke(["sandbox", "get", "host"])
        except Refusal as exc:
            if self.is_no_such_sandbox(exc):
                return None
            raise

    def workspace_mount(
        self, project: str, branch: str, path: str, name: str, *, writeback: bool = False
    ) -> dict[str, Any]:
        args = ["workspace", "mount", project, branch, "--host", "--path", path, "--name", name]
        if writeback:
            if not writeback_supported():
                raise AppError("LayerFS --writeback is not supported on macOS NFS host mounts")
            args.append("--writeback")
        store = project.split("/", 1)[0] if "/" in project else project
        return self.invoke(args, use_systemd_scope=True, scope_store=store)

    def workspace_status(self, workspace: str) -> dict[str, Any]: return self.invoke(["workspace", "status", workspace])
    def workspace_changes(self, workspace: str) -> list[dict[str, Any]]:
        return self._paginate(["workspace", "changes", workspace], label=f"workspace changes ({workspace})")
    def workspace_commit(self, workspace: str, message: str) -> dict[str, Any]:
        return self.invoke(["workspace", "commit", workspace, "-m", message], timeout=300.0)
    def workspace_unmount(self, workspace: str, *, discard: bool = False) -> dict[str, Any]:
        return self.invoke(["workspace", "unmount", workspace] + (["--discard"] if discard else []))

    def workspace_drain(self, workspace: str) -> dict[str, Any]:
        status = self.workspace_status(workspace)
        if status.get("drain"):
            raise AppError(f"LayerFS workspace {workspace} writeback drain refused: {status['drain']}")
        return status

    def machine_list(self) -> list[dict[str, Any]]:
        out = self.invoke(["machine", "list"])
        items = out.get("items") if isinstance(out, dict) else None
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise AppError(f"invalid LayerFS machine list response: {out}")
        return items

    def machine_update_workspaces(self, machine: str, capacity: int) -> dict[str, Any]:
        name = str(machine).strip()
        if not name:
            raise AppError("machine name cannot be empty")
        cap = normalize_workspace_capacity(capacity)
        return self.invoke(["machine", "update", name, "--workspaces", str(cap)])

    def host_machine_name(self, *, macos: bool | None = None) -> str:
        """Resolve the host machine name from `layerfs machine list`."""
        preferred = "macos-host" if (is_macos() if macos is None else macos) else "linux-host"
        machines = self.machine_list()
        for item in machines:
            if item.get("machine") == preferred or item.get("platform") == preferred:
                if isinstance(item.get("machine"), str) and item["machine"]:
                    return item["machine"]
        for item in machines:
            name, plat = item.get("machine"), item.get("platform")
            if isinstance(name, str) and (name.endswith("-host") or (isinstance(plat, str) and plat.endswith("-host"))):
                return name
        raise AppError(f"no host machine found in layerfs machine list (expected {preferred})")


class Inventory:
    @staticmethod
    def _normalize_paths(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                item = {**item, "path": nfc_path(item["path"])}
            out.append(item)
        return out

    def __init__(self, rows: list[dict[str, Any]], sandbox: dict[str, Any] | None) -> None:
        self.rows = self._normalize_paths(rows)
        self.sandbox = sandbox
        self.instances = self._normalize_paths(sandbox.get("workspaces") or []) if sandbox else []
        self._by_row_name = {r.get("workspace"): r for r in self.rows}
        self._by_inst_name = {i.get("workspace"): i for i in self.instances}
        for name, inst in self._by_inst_name.items():
            row = self._by_row_name.get(name)
            if row is not None:
                if row.get("path") != inst.get("path") or row.get("branch") != inst.get("branch"):
                    raise AppError(f"inconsistent LayerFS inventory for {name}")
                if inst.get("id") is None:
                    raise AppError(f"LayerFS workspace list lacks instance id for {name}")

    @staticmethod
    def _filter(items: list[dict[str, Any]], **criteria: Any) -> list[dict[str, Any]]:
        return [item for item in items if all(v is None or item.get(k) == v for k, v in criteria.items())]

    def rows_for(self, *, workspace: str | None = None, path: str | None = None, branch: str | None = None, project: str | None = None) -> list[dict[str, Any]]:
        return self._filter(self.rows, workspace=workspace, path=path, branch=branch, project=project)

    def instances_for(self, *, workspace: str | None = None, path: str | None = None, branch: str | None = None, workspace_id: str | None = None) -> list[dict[str, Any]]:
        return self._filter(self.instances, workspace=workspace, path=path, branch=branch, id=workspace_id)

    def row_for(self, workspace: str) -> dict[str, Any] | None: return self._by_row_name.get(workspace)
    def instance_for(self, workspace: str) -> dict[str, Any] | None: return self._by_inst_name.get(workspace)

    def daemon_ended(self, store: str) -> bool | None:
        if not self.sandbox:
            return None
        for daemon in self.sandbox.get("daemons") or []:
            if daemon.get("store") == store:
                return bool(daemon.get("ended"))
        return None


def daemon_stopped_evidence(sandbox: dict[str, Any] | None, store: str) -> tuple[bool, str]:
    """Whether `sandbox get host --detail` positively proves the Store daemon is stopped."""
    if not isinstance(sandbox, dict) or not store:
        return False, "LayerFS sandbox status is unavailable"
    daemons = [d for d in (sandbox.get("daemons") or []) if isinstance(d, dict)]
    mine = [d for d in daemons if d.get("store") == store]
    if mine and all(bool(d.get("ended")) for d in mine):
        return True, f"LayerFS daemon for store {store} ended"
    state, reason, stores = sandbox.get("state"), sandbox.get("reason"), sandbox.get("stores")
    sole_ours = isinstance(stores, list) and stores == [store] and len(daemons) == 1 and daemons[0].get("store") == store
    if state == "broken" and reason == "lost" and sole_ours:
        return True, f"LayerFS reports host sandbox lost for sole store {store}"
    return False, f"LayerFS sandbox state is {state!r} (reason {reason!r}); cannot confirm the daemon for store {store} is stopped"


def live_daemon_stopped(lfs: Any, store: str) -> tuple[bool, str]:
    try:
        return daemon_stopped_evidence(lfs.sandbox_get(), store)
    except (Refusal, AppError) as exc:
        return False, f"cannot confirm LayerFS daemon status: {exc}"


def get_inventory(lfs: Any) -> Inventory:
    sandbox = lfs.sandbox_get()
    sandbox_lost = isinstance(sandbox, dict) and sandbox.get("state") == "broken" and sandbox.get("reason") == "lost"
    try:
        rows = lfs.workspace_list_all(allow_lost_host_sandbox=sandbox_lost)
    except Refusal as exc:
        if LayerFS.is_no_such_sandbox(exc):
            rows = []
        else:
            raise
    return Inventory(rows, sandbox)


def layerfs_home(lfs: Any) -> str:
    value = lfs.home_get().get("home")
    if not value:
        raise AppError("LayerFS home get returned no home")
    return real(value)


def _pos_int(val: Any) -> int | None:
    return val if isinstance(val, int) and not isinstance(val, bool) and val > 0 else None


def _live_daemon_workspaces(lfs: Any, store: str) -> int | None:
    """Read live per-store daemon capacity from <home>/sandbox/host/daemon/<store>/record.json."""
    if not isinstance(store, str) or store in (".", "..") or not _MACHINE_NAME_RE.fullmatch(store):
        return None
    try:
        daemons_root = os.path.join(layerfs_home(lfs), "sandbox", "host", "daemon")
        rec_path = os.path.join(daemons_root, store, "record.json")
        if not path_is_within(daemons_root, rec_path) or not path_is_within(daemons_root, real(rec_path)):
            return None
        with open(rec_path, "r", encoding="utf-8") as fh:
            rec = json.load(fh)
        return _pos_int(rec.get("workspaces")) if isinstance(rec, dict) else None
    except (AppError, Refusal, OSError, ValueError):
        return None


def host_workspace_capacity(
    lfs: Any, machine_name: str, *, store: str | None = None, machines: list[dict[str, Any]] | None = None, sandbox: dict[str, Any] | None = None
) -> int | None:
    """Resolve host machine workspace capacity via machine_list -> live daemon / sandbox_get -> record.json."""
    if not isinstance(machine_name, str) or machine_name in (".", "..") or not _MACHINE_NAME_RE.fullmatch(machine_name):
        return None
    try: m_list = lfs.machine_list() if machines is None else machines
    except Exception: m_list = []
    for item in m_list or ():
        if isinstance(item, dict) and item.get("machine") == machine_name and (cap := _pos_int(item.get("workspaces"))) is not None:
            return cap
    try: sb = lfs.sandbox_get() if sandbox is None else sandbox
    except Exception: sb = None
    if isinstance(sb, dict) and (not sb.get("machine") or sb.get("machine") == machine_name):
        if store:
            for d in sb.get("daemons") or ():
                if isinstance(d, dict) and d.get("store") == store:
                    if d.get("ended") is True:
                        break
                    if (live_cap := _live_daemon_workspaces(lfs, store)) is not None:
                        return live_cap
                    if (cap := _pos_int(d.get("workspaces"))) is not None:
                        return cap
        if (cap := _pos_int(sb.get("workspace_capacity"))) is not None:
            return cap
    try:
        machine_root = os.path.join(layerfs_home(lfs), "machine")
        rec_path = os.path.join(machine_root, machine_name, "record.json")
        if not path_is_within(machine_root, rec_path) or not path_is_within(machine_root, real(rec_path)):
            return None
        with open(rec_path, "r", encoding="utf-8") as fh:
            rec = json.load(fh)
        return _pos_int(rec.get("workspaces")) if isinstance(rec, dict) else None
    except (AppError, Refusal, OSError, ValueError):
        return None


def validate_workspace_identity(
    inv: Inventory, *, workspace: str, workspace_id: str | None, path: str, branch: str, project: str, require_live: bool
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    rows, insts = inv.rows_for(workspace=workspace), inv.instances_for(workspace=workspace)
    row, inst = (rows[0] if rows else None), (insts[0] if insts else None)
    if len(rows) > 1 or len(insts) > 1: raise AppError(f"duplicate workspace identity for {workspace}")
    for other in inv.rows:
        if other is row: continue
        if other.get("path") == path: raise AppError(f"another workspace uses path {path}: {other.get('workspace')}")
        if other.get("project") == project and other.get("branch") == branch: raise AppError(f"another workspace uses branch {project}/{branch}: {other.get('workspace')}")
    if row is not None and (row.get("project") != project or row.get("branch") != branch or row.get("path") != path):
        raise AppError(f"workspace row identity mismatch for {workspace}: {row}")
    if inst is not None:
        if inst.get("branch") != branch or inst.get("path") != path: raise AppError(f"workspace instance identity mismatch for {workspace}: {inst}")
        if workspace_id is not None and inst.get("id") != workspace_id: raise AppError(f"workspace instance id mismatch for {workspace}: expected {workspace_id}, found {inst.get('id')}")
    if require_live:
        if row is None: raise AppError(f"workspace row missing from host inventory: {workspace}")
        if inst is None: raise AppError(f"live workspace instance missing from host sandbox: {workspace}")
        if not workspace_id or inst.get("id") != workspace_id: raise AppError(f"cannot verify live workspace instance for {workspace}")
    return row, inst


def receipt_is_healthy(
    config: dict[str, Any], lfs: Any, receipt: dict[str, Any], inv: Inventory | None = None, mounts: dict[str, dict[str, str]] | None = None, *, require_fs: bool = True
) -> bool:
    if receipt.get("phase") != "mounted": return False
    root, workspace, workspace_id = receipt["root"], receipt.get("workspace"), receipt.get("workspaceId")
    if not workspace or not workspace_id: return False
    try:
        validate_receipt(receipt, config, layerfs_home(lfs))
        inv = inv or get_inventory(lfs)
        mounts = parse_mountinfo() if mounts is None else mounts
        row, _ = validate_workspace_identity(inv, workspace=workspace, workspace_id=workspace_id, path=root, branch=receipt["lfsBranch"], project=receipt["lfsProject"], require_live=True)
        mount = mounts.get(root)
        if mount is None or not mount_is_layerfs(mount): return False
        if receipt.get("mountSource") and mount != receipt["mountSource"]: return False
        if row is not None and receipt.get("listedAt") and row.get("mounted_at") != receipt["listedAt"]: return False
        if require_fs and mount_fs_error(root) is not None: return False
        return True
    except (AppError, OSError):
        return False
