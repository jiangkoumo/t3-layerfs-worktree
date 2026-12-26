"""In-memory FakeLayerFS and temporary git/state fixtures for v2 unit tests."""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from t3_lfs_worktree.config import (
    Paths,
    init_logging,
    is_macos,
    norm_abs,
    normalize_workspace_capacity,
    path_id,
    real,
    save_config,
    utc_now,
)
from t3_lfs_worktree.errors import AppError, Refusal
from t3_lfs_worktree.git_ops import git_stdout, run_git


class FakeLayerFS:
    """In-memory LayerFS test double implementing LayerFSProtocol."""

    def __init__(
        self,
        *,
        home: str = "/tmp/fake-layerfs-home",
        host_machine: str | None = None,
        initial_workspaces_capacity: int = 16,
        materialize_mounts: bool = False,
    ) -> None:
        self.home_path = norm_abs(home)
        self.initialized = True
        self.materialize_mounts = materialize_mounts
        default_machine = host_machine or ("macos-host" if is_macos() else "linux-host")
        self.machines: dict[str, dict[str, Any]] = {
            default_machine: {
                "machine": default_machine,
                "platform": default_machine,
                "state": "ready",
                "loopback": "shared",
                "workspaces": initial_workspaces_capacity,
            }
        }
        self.stores: dict[str, dict[str, Any]] = {}
        self.projects: dict[str, dict[str, Any]] = {}
        self.workspaces: dict[str, dict[str, Any]] = {}
        self.daemons: dict[str, dict[str, Any]] = {}
        self.dead_mount_holders: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.sandbox_present: bool = False
        self.sandbox_state: str = "ready"
        self.sandbox_reason: str | None = None
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._fail_once: dict[str, list[Exception]] = {}
        self._fail_always: dict[str, Exception] = {}
        self._seq = 0

    @staticmethod
    def is_no_such_sandbox(exc: Refusal) -> bool:
        code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
        return exc.code == "NotFound" and (code == "NoSuchSandbox" or "no Sandbox named host" in exc.message)

    @staticmethod
    def is_missing(exc: Refusal) -> bool:
        code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
        return exc.code == "NotFound" and (code in ("NoSuchBranch", "NoSuchProject", "NotFound") or code is None)

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return hashlib.sha256(f"{prefix}-{self._seq}".encode()).hexdigest()

    def _record(self, method: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((method, args, dict(kwargs)))
        if method in self._fail_always:
            raise self._fail_always[method]
        queue = self._fail_once.get(method)
        if queue:
            raise queue.pop(0)

    def fail_next(self, method: str, exc: Exception) -> None:
        self._fail_once.setdefault(method, []).append(exc)

    def fail_always(self, method: str, exc: Exception) -> None:
        self._fail_always[method] = exc

    def clear_failures(self, method: str | None = None) -> None:
        if method is None:
            self._fail_once.clear()
            self._fail_always.clear()
        else:
            self._fail_once.pop(method, None)
            self._fail_always.pop(method, None)

    def _store_for_project(self, project: str) -> str:
        return project.split("/", 1)[0] if "/" in project else project

    def _require_project(self, project: str, cmd: list[str]) -> dict[str, Any]:
        proj = self.projects.get(project)
        if proj is None:
            raise Refusal(cmd, "NotFound", f"no project {project}", {"code": "NoSuchProject"})
        return proj

    def _require_branch(self, project: str, branch: str, cmd: list[str]) -> dict[str, Any]:
        proj = self._require_project(project, cmd)
        br = proj["branches"].get(branch)
        if br is None:
            raise Refusal(cmd, "NotFound", f"no branch {project}/{branch}", {"code": "NoSuchBranch"})
        return br

    def _new_commit(
        self,
        proj: dict[str, Any],
        branch: str,
        parent: str | None,
        message: str,
        files: dict[str, str],
        *,
        via: str = "workspace",
        source_branch: str | None = None,
    ) -> str:
        cid = self._next_id(f"commit-{branch}")
        rec: dict[str, Any] = {
            "commit": cid,
            "branch": branch,
            "parent": parent,
            "message": message,
            "via": via,
            "created_at": utc_now(),
            "caller": "t3-layerfs-worktree",
            "files": dict(files),
        }
        if source_branch:
            rec["source_branch"] = source_branch
        proj["commits"][cid] = rec
        proj["branch_history"].setdefault(branch, []).insert(0, cid)
        return cid

    def home_init(self) -> Any:
        self._record("home_init")
        self.initialized = True
        return {"ok": True, "home": self.home_path}

    def home_get(self) -> dict[str, Any]:
        self._record("home_get")
        return {"home": self.home_path, "state": "ready"}

    def store_get(self, store: str) -> dict[str, Any] | None:
        self._record("store_get", store)
        rec = self.stores.get(store)
        return dict(rec) if rec else None

    def store_create(self, store: str) -> Any:
        self._record("store_create", store)
        if store in self.stores:
            raise Refusal(["store", "create", store], "Conflict", f"store {store} exists")
        self.stores[store] = {"store": store, "state": "ready", "format": 2}
        return {"ok": True, "store": store}

    def store_compact(self, store: str) -> dict[str, Any]:
        self._record("store_compact", store)
        if store not in self.stores:
            raise Refusal(["store", "compact", store], "NotFound", f"no store {store}")
        cleared = 0
        for pname, proj in self.projects.items():
            if self._store_for_project(pname) == store:
                cleared += len(proj["tombstones"])
                proj["tombstones"].clear()
        return {"ok": True, "store": store, "cleared_tombstones": cleared}

    def store_get_format(self, store: str) -> dict[str, Any]:
        self._record("store_get_format", store)
        rec = self.stores.get(store)
        if rec is None:
            raise Refusal(["store", "get", store, "--with", "format"], "NotFound", f"no store {store}")
        return {"store": store, "format": {"sqlite": rec["format"]}}

    def store_upgrade(self, store: str) -> dict[str, Any]:
        self._record("store_upgrade", store)
        rec = self.stores.get(store)
        if rec is None:
            raise Refusal(["store", "upgrade", store], "NotFound", f"no store {store}")
        return {"ok": True, "store": store, "format": rec["format"]}

    def store_repair_mount_holders(
        self,
        project: str,
        branch: str,
        action: str,
        *,
        op: str | None = None,
        expect_dead: bool = False,
        operator: str | None = None,
    ) -> dict[str, Any]:
        self._record(
            "store_repair_mount_holders",
            project,
            branch,
            action,
            op=op,
            expect_dead=expect_dead,
            operator=operator,
        )
        cmd = ["store", "repair-mount-holders", project, branch, action]
        self._require_branch(project, branch, cmd)
        holders = self.dead_mount_holders.get((project, branch), [])
        if action in ("list", "preview", "audit"):
            return {"action": action, "items": [{k: v for k, v in h.items() if not k.startswith("_")} for h in holders]}
        match = next((h for h in holders if h.get("op") == op), None)
        if match is None:
            raise Refusal(cmd, "NotFound", f"no mount holder for op {op}")
        if expect_dead and not match.get("_dead", True):
            raise Refusal(cmd, "Conflict", f"mount holder {op} is not proven dead")
        if action == "settle":
            match["_settled"] = True
            return {"action": "settle", "operation": op, "settled": True}
        if action == "release":
            if not match.get("_settled"):
                raise Refusal(cmd, "Conflict", f"mount holder {op} must be settled before release")
            holders.remove(match)
            if not holders:
                self.dead_mount_holders.pop((project, branch), None)
            return {"action": "release", "operation": op, "status": "released", "operator": operator or "local"}
        raise Refusal(cmd, "InvalidInput", f"unsupported repair-mount-holders action: {action}")

    def project_get(self, project: str) -> dict[str, Any] | None:
        self._record("project_get", project)
        proj = self.projects.get(project)
        if proj is None:
            return None
        return {"project": project, "store": self._store_for_project(project), "head": proj["branches"]["main"]["commit"]}

    def project_init(self, project: str, folder: str, timeout: float = 3600.0) -> Any:
        self._record("project_init", project, folder, timeout=timeout)
        store = self._store_for_project(project)
        if store not in self.stores:
            self.stores[store] = {"store": store, "state": "ready", "format": 2}
        files: dict[str, str] = {}
        if os.path.isdir(folder):
            for root_dir, _dirs, filenames in os.walk(folder):
                for fname in filenames:
                    full = os.path.join(root_dir, fname)
                    rel = "/" + os.path.relpath(full, folder).replace(os.sep, "/")
                    try:
                        files[rel] = Path(full).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        pass
        proj: dict[str, Any] = {"branches": {}, "tombstones": set(), "commits": {}, "branch_history": {}}
        cid = self._new_commit(proj, "main", None, "init", files, via="init")
        proj["branches"]["main"] = {"branch": "main", "commit": cid, "files": dict(files)}
        self.projects[project] = proj
        return {"ok": True, "project": project, "commit": cid}

    def project_export(self, project: str, destination: str, *, branch: str, at: str | None = None) -> dict[str, Any]:
        self._record("project_export", project, destination, branch=branch, at=at)
        proj = self._require_project(project, ["project", "export", project, destination])
        br = self._require_branch(project, branch, ["project", "export", project, destination])
        cid = at or br["commit"]
        commit_rec = proj["commits"].get(cid)
        if commit_rec is None:
            raise Refusal(["project", "export"], "NotFound", f"no commit {cid}")
        os.makedirs(destination, exist_ok=True)
        for rel, content in commit_rec["files"].items():
            dest_file = Path(destination) / rel.lstrip("/")
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            dest_file.write_text(content, encoding="utf-8")
        return {"ok": True, "project": project, "branch": branch, "commit": cid}

    def branch_get(self, project: str, branch: str) -> dict[str, Any] | None:
        self._record("branch_get", project, branch)
        proj = self.projects.get(project)
        if proj is None or branch not in proj["branches"]:
            return None
        br = proj["branches"][branch]
        return {"branch": br["branch"], "commit": br["commit"], "project": project}

    def branch_fork(self, project: str, name: str, from_branch: str = "main", *, at: str | None = None) -> dict[str, Any]:
        self._record("branch_fork", project, name, from_branch, at=at)
        cmd = ["branch", "fork", project, name, from_branch]
        proj = self._require_project(project, cmd)
        if name in proj["branches"]:
            raise Refusal(cmd, "Conflict", f"branch {name} already exists", {"code": "BranchExists"})
        if name in proj["tombstones"]:
            raise Refusal(cmd, "Conflict", f"branch {name} is tombstoned until store compact", {"code": "BranchTombstone"})
        src = self._require_branch(project, from_branch, cmd)
        src_cid = at or src["commit"]
        commit_rec = proj["commits"].get(src_cid)
        if commit_rec is None:
            raise Refusal(cmd, "NotFound", f"commit {src_cid} not found")
        proj["branches"][name] = {"branch": name, "commit": src_cid, "files": dict(commit_rec["files"])}
        proj["branch_history"][name] = [src_cid]
        return {"branch": name, "commit": src_cid, "project": project}

    def branch_publish(self, project: str, name: str, expected: str | None = None) -> dict[str, Any]:
        self._record("branch_publish", project, name, expected=expected)
        cmd = ["branch", "publish", project, name]
        proj = self._require_project(project, cmd)
        br = self._require_branch(project, name, cmd)
        main = proj["branches"]["main"]
        if expected is not None and main["commit"] != expected:
            raise Refusal(cmd, "Conflict", f"main head {main['commit']} != expected {expected}")
        cid = self._new_commit(proj, "main", main["commit"], f"publish {name}", br["files"], via="publish", source_branch=name)
        main["commit"] = cid
        main["files"] = dict(br["files"])
        return {"ok": True, "branch": "main", "commit": cid, "source_branch": name}

    def branch_remove(self, project: str, name: str) -> Any:
        self._record("branch_remove", project, name)
        cmd = ["branch", "remove", project, name]
        proj = self._require_project(project, cmd)
        if name == "main":
            raise Refusal(cmd, "InvalidInput", "cannot remove main branch")
        if name not in proj["branches"]:
            raise Refusal(cmd, "NotFound", f"no branch {project}/{name}", {"code": "NoSuchBranch"})
        for ws in self.workspaces.values():
            if ws["project"] == project and ws["branch"] == name:
                raise Refusal(cmd, "InUse", f"branch {name} is mounted by {ws['workspace']}")
        dead_holders = self.dead_mount_holders.get((project, name))
        if dead_holders:
            raise Refusal(
                cmd,
                "InUse",
                f"mounts active: {len(dead_holders)} holder(s)",
                {
                    "code": "MountsActive",
                    "holders": [{k: v for k, v in h.items() if not k.startswith("_")} for h in dead_holders],
                },
            )
        proj["branches"].pop(name)
        proj["tombstones"].add(name)
        return {"ok": True}

    def branch_list_all(self, project: str, prefix: str | None = None) -> list[dict[str, Any]]:
        self._record("branch_list_all", project, prefix=prefix)
        proj = self._require_project(project, ["branch", "list", project])
        return [
            {"branch": name, "commit": br["commit"]}
            for name, br in sorted(proj["branches"].items())
            if prefix is None or name.startswith(prefix)
        ]

    def commit_list(
        self, project: str, branch: str, *, at: str | None = None, limit: int = 100, cursor: str | None = None
    ) -> dict[str, Any]:
        self._record("commit_list", project, branch, at=at, limit=limit, cursor=cursor)
        cmd = ["commit", "list", project, branch]
        proj = self._require_project(project, cmd)
        self._require_branch(project, branch, cmd)
        history = list(proj["branch_history"].get(branch, []))
        if at:
            if at not in history:
                raise Refusal(cmd, "NotFound", f"commit {at} not in branch {branch}")
            history = history[history.index(at):]
        start = int(cursor) if cursor is not None else 0
        chunk = history[start: start + limit]
        items = [{k: v for k, v in proj["commits"][cid].items() if k != "files"} for cid in chunk]
        next_cursor = str(start + limit) if start + limit < len(history) else None
        return {"items": items, "next_cursor": next_cursor}

    def commit_get(self, project: str, commit: str, *, branch: str | None = None) -> dict[str, Any]:
        self._record("commit_get", project, commit, branch=branch)
        cmd = ["commit", "get", project, commit]
        proj = self._require_project(project, cmd)
        matches = [cid for cid in proj["commits"] if cid == commit or (len(commit) >= 8 and cid.startswith(commit))]
        if not matches:
            raise Refusal(cmd, "NotFound", f"commit {commit} not found")
        if len(matches) > 1:
            raise Refusal(cmd, "InvalidInput", "ambiguous commit prefix", {"matches": len(matches)})
        cid = matches[0]
        if branch is not None and cid not in proj["branch_history"].get(branch, []):
            raise Refusal(cmd, "NotFound", f"commit {commit} not in branch {branch}")
        return {k: v for k, v in proj["commits"][cid].items() if k != "files"}

    def file_read(self, project: str, branch: str, path: str) -> dict[str, Any] | None:
        self._record("file_read", project, branch, path)
        proj = self.projects.get(project)
        if proj is None or branch not in proj["branches"]:
            return None
        norm = "/" + path.lstrip("/")
        content = proj["branches"][branch]["files"].get(norm)
        if content is None:
            return None
        return {"path": norm, "content": content}

    def file_write(self, project: str, branch: str, path: str, content: str, message: str) -> dict[str, Any]:
        self._record("file_write", project, branch, path, content, message)
        cmd = ["file", "write", project, branch, path]
        proj = self._require_project(project, cmd)
        br = self._require_branch(project, branch, cmd)
        norm = "/" + path.lstrip("/")
        br["files"][norm] = content
        cid = self._new_commit(proj, branch, br["commit"], message, br["files"], via="file")
        br["commit"] = cid
        return {"ok": True, "commit": cid, "path": norm}

    def file_stat(self, project: str, branch: str, path: str) -> dict[str, Any] | None:
        self._record("file_stat", project, branch, path)
        proj = self.projects.get(project)
        if proj is None or branch not in proj["branches"]:
            return None
        norm = "/" + path.lstrip("/")
        content = proj["branches"][branch]["files"].get(norm)
        if content is None:
            return None
        return {"path": norm, "size": len(content.encode("utf-8")), "type": "file"}

    def file_mv(self, project: str, branch: str, from_path: str, to_path: str, message: str) -> dict[str, Any]:
        self._record("file_mv", project, branch, from_path, to_path, message)
        cmd = ["file", "mv", project, branch, from_path, to_path]
        proj = self._require_project(project, cmd)
        br = self._require_branch(project, branch, cmd)
        src, dst = "/" + from_path.lstrip("/"), "/" + to_path.lstrip("/")
        if src not in br["files"]:
            raise Refusal(cmd, "NotFound", f"no file {src}")
        br["files"][dst] = br["files"].pop(src)
        cid = self._new_commit(proj, branch, br["commit"], message, br["files"], via="file")
        br["commit"] = cid
        return {"ok": True, "commit": cid}

    def workspace_list_all(self, *, allow_lost_host_sandbox: bool = False) -> list[dict[str, Any]]:
        self._record("workspace_list_all", allow_lost_host_sandbox=allow_lost_host_sandbox)
        if not self.sandbox_present:
            raise Refusal(["workspace", "list"], "NotFound", "no Sandbox named host", {"code": "NoSuchSandbox"})
        if self.sandbox_state == "broken" and self.sandbox_reason == "lost":
            if allow_lost_host_sandbox:
                return []
            raise AppError("incomplete LayerFS workspace inventory: host sandbox lost")
        return [
            {
                "workspace": ws["workspace"],
                "project": ws["project"],
                "branch": ws["branch"],
                "path": ws["path"],
                "mounted_at": ws["mounted_at"],
            }
            for ws in self.workspaces.values()
        ]

    def sandbox_get(self) -> dict[str, Any] | None:
        self._record("sandbox_get")
        if not self.sandbox_present:
            return None
        return {
            "sandbox": "host",
            "state": self.sandbox_state,
            "reason": self.sandbox_reason,
            "stores": sorted(self.daemons.keys()),
            "daemons": [dict(d) for d in self.daemons.values()],
            "workspaces": [
                {
                    "workspace": ws["workspace"],
                    "id": ws["id"],
                    "branch": ws["branch"],
                    "path": ws["path"],
                }
                for ws in self.workspaces.values()
            ],
        }

    def _host_capacity(self) -> int:
        for m in self.machines.values():
            if m["machine"].endswith("-host"):
                return int(m["workspaces"])
        return 16

    def workspace_mount(
        self, project: str, branch: str, path: str, name: str, *, writeback: bool = False
    ) -> dict[str, Any]:
        self._record("workspace_mount", project, branch, path, name, writeback=writeback)
        cmd = ["workspace", "mount", project, branch]
        self._require_branch(project, branch, cmd)
        ws_name = name if name.startswith("host:") else f"host:{name}"
        norm_path = norm_abs(path)
        for existing in self.workspaces.values():
            if existing["workspace"] == ws_name:
                raise Refusal(cmd, "Conflict", f"workspace {ws_name} already mounted")
            if existing["path"] == norm_path:
                raise Refusal(cmd, "InUse", f"path {norm_path} already mounted")
            if existing["project"] == project and existing["branch"] == branch:
                raise Refusal(cmd, "InUse", f"branch {project}/{branch} already mounted")
        store = self._store_for_project(project)
        daemon = self.daemons.get(store)
        if daemon is None or daemon.get("ended"):
            daemon = {"store": store, "ended": False, "workspace_capacity": self._host_capacity()}
            self.daemons[store] = daemon
        store_count = sum(1 for ws in self.workspaces.values() if self._store_for_project(ws["project"]) == store)
        if store_count >= daemon["workspace_capacity"]:
            raise Refusal(cmd, "LimitExceeded", f"daemon capacity {daemon['workspace_capacity']} reached")
        self.sandbox_present = True
        self.sandbox_state = "ready"
        self.sandbox_reason = None
        ws_id = self._next_id(f"ws-{ws_name}")[:16]
        mounted_at = utc_now()
        self.workspaces[ws_name] = {
            "workspace": ws_name,
            "id": ws_id,
            "project": project,
            "branch": branch,
            "path": norm_path,
            "mounted_at": mounted_at,
            "writeback": writeback,
            "dirty_files": {},
        }
        if self.materialize_mounts:
            os.makedirs(norm_path, exist_ok=True)
            for rel, content in self.projects[project]["branches"][branch]["files"].items():
                dest = Path(norm_path) / rel.lstrip("/")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
        return {
            "workspace": ws_name,
            "id": ws_id,
            "project": project,
            "branch": branch,
            "path": norm_path,
            "mounted_at": mounted_at,
        }

    def set_workspace_dirty(self, workspace: str, path: str, content: str) -> None:
        ws = self.workspaces[workspace]
        ws["dirty_files"]["/" + path.lstrip("/")] = content

    def workspace_status(self, workspace: str) -> dict[str, Any]:
        self._record("workspace_status", workspace)
        ws = self.workspaces.get(workspace)
        if ws is None:
            raise Refusal(["workspace", "status", workspace], "NotFound", f"no workspace {workspace}")
        return {
            "workspace": workspace,
            "dirty": bool(ws["dirty_files"]),
            "changes": len(ws["dirty_files"]),
            "writeback": ws["writeback"],
            "drain": None,
        }

    def workspace_drain(self, workspace: str) -> dict[str, Any]:
        self._record("workspace_drain", workspace)
        return self.workspace_status(workspace)

    def workspace_changes(self, workspace: str) -> list[dict[str, Any]]:
        self._record("workspace_changes", workspace)
        ws = self.workspaces.get(workspace)
        if ws is None:
            raise Refusal(["workspace", "changes", workspace], "NotFound", f"no workspace {workspace}")
        return [{"path": p, "change": "modified"} for p in sorted(ws["dirty_files"])]

    def workspace_commit(self, workspace: str, message: str) -> dict[str, Any]:
        self._record("workspace_commit", workspace, message)
        ws = self.workspaces.get(workspace)
        if ws is None:
            raise Refusal(["workspace", "commit", workspace], "NotFound", f"no workspace {workspace}")
        proj = self.projects[ws["project"]]
        br = proj["branches"][ws["branch"]]
        if not ws["dirty_files"]:
            return {"unchanged": True, "commit": br["commit"], "branch": ws["branch"]}
        br["files"].update(ws["dirty_files"])
        ws["dirty_files"].clear()
        cid = self._new_commit(proj, ws["branch"], br["commit"], message, br["files"], via="workspace")
        br["commit"] = cid
        return {"commit": cid, "branch": ws["branch"], "message": message}

    def workspace_unmount(self, workspace: str, *, discard: bool = False) -> dict[str, Any]:
        self._record("workspace_unmount", workspace, discard=discard)
        ws = self.workspaces.get(workspace)
        if ws is None:
            raise Refusal(["workspace", "unmount", workspace], "NotFound", f"no workspace {workspace}")
        if ws["dirty_files"] and not discard:
            raise Refusal(["workspace", "unmount", workspace], "Dirty", "workspace has uncommitted changes")
        self.workspaces.pop(workspace)
        return {"ok": True, "workspace": workspace}

    def machine_list(self) -> list[dict[str, Any]]:
        self._record("machine_list")
        return [dict(m) for m in self.machines.values()]

    def machine_update_workspaces(self, machine: str, capacity: int) -> dict[str, Any]:
        self._record("machine_update_workspaces", machine, capacity)
        cap = normalize_workspace_capacity(capacity)
        if machine not in self.machines:
            raise Refusal(["machine", "update", machine], "NotFound", f"no machine {machine}")
        self.machines[machine]["workspaces"] = cap
        return {"ok": True, "machine": machine, "workspaces": cap}

    def host_machine_name(self, *, macos: bool | None = None) -> str:
        self._record("host_machine_name", macos=macos)
        preferred = "macos-host" if (is_macos() if macos is None else macos) else "linux-host"
        machines = [dict(m) for m in self.machines.values()]
        for item in machines:
            if item.get("machine") == preferred or item.get("platform") == preferred:
                if isinstance(item.get("machine"), str) and item["machine"]:
                    return item["machine"]
        for item in machines:
            name, plat = item.get("machine"), item.get("platform")
            if isinstance(name, str) and (name.endswith("-host") or (isinstance(plat, str) and plat.endswith("-host"))):
                return name
        raise AppError(f"no host machine found in layerfs machine list (expected {preferred})")


def make_temp_git_repo(
    base_dir: Path,
    *,
    name: str = "repo",
    files: dict[str, str] | None = None,
    cargo: bool = False,
    gitignore: str | None = None,
) -> Path:
    """Create a real temporary git repository with an initial commit on `main`."""
    repo = base_dir / name
    repo.mkdir(parents=True, exist_ok=True)
    run_git(str(repo), ["init", "-b", "main"])
    run_git(str(repo), ["config", "user.name", "Test User"])
    run_git(str(repo), ["config", "user.email", "test@example.com"])
    initial_files = dict(files or {"README.md": "hello\n"})
    if cargo:
        initial_files.setdefault(
            "Cargo.toml",
            '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n',
        )
    if gitignore is not None:
        initial_files[".gitignore"] = gitignore
    for rel, content in initial_files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    run_git(str(repo), ["add", "-A"])
    run_git(str(repo), ["commit", "-m", "initial commit"])
    return Path(real(str(repo)))


class TempStateEnv(contextlib.AbstractContextManager["TempStateEnv"]):
    """Isolated T3_LFS_STATE_DIR + temp root fixture that never touches ~/.local/state."""

    def __init__(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="t3lw-v2-test-")
        self.root = Path(real(self._td.name))
        self.state_root = self.root / "state"
        self.external_dirs_root = self.root / "targets"
        self._prev_state: str | None = None
        self._prev_ext: str | None = None
        self.paths: Paths | None = None

    def __enter__(self) -> TempStateEnv:
        self._prev_state = os.environ.get("T3_LFS_STATE_DIR")
        self._prev_ext = os.environ.get("T3_LFS_EXTERNAL_DIRS_ROOT")
        os.environ["T3_LFS_STATE_DIR"] = str(self.state_root)
        os.environ["T3_LFS_EXTERNAL_DIRS_ROOT"] = str(self.external_dirs_root)
        self.paths = Paths(self.state_root)
        init_logging(self.paths)
        return self

    def __exit__(self, *exc_info: Any) -> None:
        if self._prev_state is None:
            os.environ.pop("T3_LFS_STATE_DIR", None)
        else:
            os.environ["T3_LFS_STATE_DIR"] = self._prev_state
        if self._prev_ext is None:
            os.environ.pop("T3_LFS_EXTERNAL_DIRS_ROOT", None)
        else:
            os.environ["T3_LFS_EXTERNAL_DIRS_ROOT"] = self._prev_ext
        self._td.cleanup()

    def make_config(
        self,
        repo_root: Path | str,
        *,
        lfs_project: str = "demo/app",
        external_dirs: list[str] | None = None,
        save: bool = True,
        **extra: Any,
    ) -> dict[str, Any]:
        assert self.paths is not None
        repo_real = real(str(repo_root))
        cfg: dict[str, Any] = {
            "version": 1,
            "repoRoot": repo_real,
            "repoKey": path_id(repo_real),
            "lfsProject": lfs_project,
            "baseRef": "main",
            "externalDirs": list(external_dirs) if external_dirs is not None else [],
            "externalDirsRoot": str(self.external_dirs_root),
            **extra,
        }
        if save:
            save_config(cfg, paths=self.paths)
        else:
            cfg["stateDir"] = str(self.paths.root)
        return cfg

    def make_receipt(
        self,
        config: dict[str, Any],
        wt_root: Path | str,
        *,
        home: str = "/tmp/fake-layerfs-home",
        phase: str = "mounted",
        **extra: Any,
    ) -> dict[str, Any]:
        root_norm = norm_abs(str(wt_root))
        rid = path_id(root_norm)
        return {
            "version": 1,
            "id": rid,
            "root": root_norm,
            "mountPath": root_norm,
            "repoRoot": config["repoRoot"],
            "lfsProject": config["lfsProject"],
            "lfsBranch": f"t3-{rid}",
            "home": norm_abs(home),
            "workspace": f"host:t3-{rid}",
            "workspaceId": "ws-0123456789ab",
            "phase": phase,
            **extra,
        }
