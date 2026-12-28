"""Core v2 worktree lifecycle: init, sync, create, remove, settle, snapshot, and user actions."""

from __future__ import annotations

import contextlib, json, os, re, shutil, stat, subprocess, tempfile, time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from . import config as cfg_mod, external_dirs as ext_mod, git_ops as git_mod, layerfs as lfs_mod, mounts as mnt_mod
from .contracts import BaselineProvider, BaselineSeed
from .errors import AppError, Refusal

MountsProvider = Callable[[], dict[str, dict[str, str]]]
SyncRunner = Callable[[str, str], list[dict[str, str]]]

DEFAULT_RSYNC_IO_TIMEOUT, DEFAULT_RSYNC_SUBPROCESS_TIMEOUT = 120, 600.0
BASELINE_MTIME_MARGIN_NS = 2_000_000_000
T3_CREATE_COMMAND, T3_REMOVE_COMMAND, T3_SETTLE_COMMAND = "t3-lfs-worktree create", "t3-lfs-worktree remove", "t3-lfs-worktree settle"
_LFS_NAME_PART_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_.-]{0,61}[a-z0-9])?$")
_WIN_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)
_GIT_HEAD_MSG_RE = re.compile(r"\bgitHead=([0-9a-f]{40}|[0-9a-f]{64})\b")
_MOUNT_HOLDER_OP_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _validate_lfs_project_name(raw: str) -> tuple[str, str, str]:
    project = str(raw or "").strip()
    parts = project.split("/")
    if len(parts) != 2:
        raise AppError("lfs_project must be formatted as <store>/<project>")
    store, project_name = parts
    for label, seg in (("store", store), ("project", project_name)):
        if not _LFS_NAME_PART_RE.fullmatch(seg) or seg.split(".", 1)[0] in _WIN_RESERVED_NAMES:
            raise AppError(f"invalid LayerFS {label} name {seg!r}: must be 1-63 chars of [a-z0-9_.-] with alphanumeric start/end")
    return project, store, project_name

def _repair_dead_mount_holders(lfs: Any, project: str, branch: str, detail: dict[str, Any], *, operator: str | None = None) -> int:
    """Release proven-dead host mount holders for project/branch via settle -> release (--expect-dead, never --force)."""
    holders = detail.get("holders")
    if not isinstance(holders, list) or not holders or not hasattr(lfs, "store_repair_mount_holders"):
        return 0
    try:
        inv = lfs_mod.get_inventory(lfs)
    except Exception as exc:
        cfg_mod.log("warn", f"skipping dead mount holder repair for {project}/{branch}: inventory unavailable ({exc})")
        return 0
    if inv.rows_for(project=project, branch=branch) or inv.instances_for(branch=branch):
        return 0
    ops: list[str] = []
    for h in holders:
        if isinstance(h, dict) and h.get("kind") == "mount" and h.get("entity") == branch and h.get("sandbox") == "host":
            op = h.get("op")
            if isinstance(op, str) and _MOUNT_HOLDER_OP_RE.fullmatch(op) and op not in ops:
                ops.append(op)
    op_label, released = (operator or "").strip() or "t3-layerfs-worktree", 0
    for op in ops:
        try:
            lfs.store_repair_mount_holders(project, branch, "settle", op=op, expect_dead=True)
        except Refusal as r_exc:
            if r_exc.code == "NotFound":
                released += 1; continue
            cfg_mod.log("warn", f"dead mount holder settle refused for {project}/{branch} op={op}: {r_exc}")
            break
        except Exception as exc:
            cfg_mod.log("warn", f"dead mount holder settle failed for {project}/{branch} op={op}: {exc}")
            break
        try:
            lfs.store_repair_mount_holders(project, branch, "release", op=op, expect_dead=True, operator=op_label)
            released += 1
        except Refusal as r_exc:
            if r_exc.code == "NotFound":
                released += 1; continue
            cfg_mod.log("warn", f"dead mount holder release refused for {project}/{branch} op={op}: {r_exc}")
            break
        except Exception as exc:
            cfg_mod.log("warn", f"dead mount holder release failed for {project}/{branch} op={op}: {exc}")
            break
    return released

def _branch_remove_with_retry(lfs: Any, project: str, branch: str, *, expected_id: str | None = None, max_attempts: int = 3, retry_delay: float = 0.05, operator: str | None = None) -> tuple[bool, str | None]:
    """Delete a LayerFS branch with dead-holder repair (at most once) and brief retries on Busy/InUse."""
    attempt, repaired_holders = 0, False
    while attempt < max_attempts:
        try:
            br_rec = lfs.branch_get(project, branch)
            if br_rec is None:
                return True, None
            if expected_id and br_rec.get("id") and br_rec.get("id") != expected_id:
                return False, f"LayerFS branch {project}/{branch} id changed"
            lfs.branch_remove(project, branch)
            return True, None
        except Refusal as exc:
            if exc.code == "NotFound":
                return True, None
            if exc.code == "InUse" and isinstance(exc.detail, dict) and exc.detail.get("code") == "MountsActive":
                if not repaired_holders:
                    repaired_holders = True
                    if _repair_dead_mount_holders(lfs, project, branch, exc.detail, operator=operator) > 0:
                        continue
                return False, str(exc)
            if (exc.busy() or exc.code == "InUse") and attempt + 1 < max_attempts:
                attempt += 1; time.sleep(retry_delay * attempt); continue
            return False, str(exc)
        except Exception as exc:
            return False, str(exc)
    return False, f"could not remove branch {project}/{branch}"


def _mounts(mp: MountsProvider | None) -> dict[str, dict[str, str]]: return mnt_mod.parse_mountinfo() if mp is None else mp()

def _is_mounted(path: str, mp: MountsProvider | None) -> bool: return cfg_mod.norm_abs(path) in _mounts(mp)

def _ws_present(inv: Any, workspace: str) -> bool: return bool(inv.rows_for(workspace=workspace) or inv.instances_for(workspace=workspace))

def _default_path(path_arg: str | None) -> str: return path_arg or os.environ.get("T3CODE_WORKTREE_PATH") or os.environ.get("T3_WORKTREE_ROOT") or os.getcwd()

@contextlib.contextmanager
def _worktree_locks(paths: cfg_mod.Paths, config: dict[str, Any], root_id: str, action: str, *, with_project: bool = True, allow_maintenance: bool = False) -> Iterator[None]:
    """Acquire locks in canonical order (project -> worktree) with double-checked maintenance guard."""
    if not allow_maintenance:
        cfg_mod.require_no_maintenance(paths, action)
    with contextlib.ExitStack() as stack:
        if with_project:
            stack.enter_context(cfg_mod.file_lock(paths.locks / f"project-{cfg_mod.project_key(config)}.lock", timeout=180.0))
        stack.enter_context(cfg_mod.file_lock(paths.locks / f"worktree-{root_id}.lock", timeout=60.0))
        if not allow_maintenance:
            cfg_mod.require_no_maintenance(paths, action)
        yield

@contextlib.contextmanager
def _layout_plan_lock(plan: dict[str, Any], action: str, *, reverse: bool = False) -> Iterator[tuple[list[dict[str, Any]], str, str]]:
    raw_targets = list(plan.get("targets") or [])
    if not raw_targets:
        raise AppError(f"layout plan requires non-empty targets for {action}")
    targets = []
    for raw_target in raw_targets:
        item = dict(raw_target)
        cfg = item.get("config")
        if isinstance(cfg, dict) and isinstance(cfg.get("repoRoot"), str) and cfg["repoRoot"]:
            item.setdefault("repoRoot", cfg["repoRoot"])
            item.setdefault("repositoryPath", item.get("repoRoot") or cfg["repoRoot"])
        targets.append(item)
    mnt_mod.reject_nested_layout_items(targets, context=action)
    targets.sort(key=lambda t: len(Path(t["worktreePath"]).parts), reverse=reverse)
    paths = cfg_mod.config_paths(targets[0]["config"])
    cfg_mod.init_logging(paths)
    cfg_mod.require_no_maintenance(paths, action)
    task_root, task_project = cfg_mod.norm_abs(plan["taskRoot"]), cfg_mod.norm_abs(plan.get("taskProjectPath") or plan["taskRoot"])
    with cfg_mod.file_lock(paths.locks / f"layout-{cfg_mod.path_id(task_root)}.lock", timeout=180.0):
        cfg_mod.require_no_maintenance(paths, action)
        yield targets, task_root, task_project

def _mount_source(path: str, mp: MountsProvider | None) -> dict[str, str]:
    target = cfg_mod.norm_abs(path)
    if (mount := _mounts(mp).get(target)) is None or not mnt_mod.mount_is_layerfs(mount):
        raise AppError(f"missing or unexpected OS mount at {target}: {mount}")
    return mount

def _require_identity(config: dict[str, Any], lfs: Any) -> str:
    home = lfs_mod.layerfs_home(lfs)
    if (expected := config.get("layerfsHome")) and cfg_mod.real(expected) != home:
        raise AppError(f"LayerFS home mismatch: config expects {expected}, active home is {home}")
    return home

def _read_text(resp: dict[str, Any] | None) -> str | None:
    return next((v for k in ("text", "content") if isinstance(resp, dict) and isinstance(v := resp.get(k), str)), None)

def _sync_external_links(ctx: str, config: dict[str, Any], receipt: dict[str, Any], *, seed_sources: dict[str, str] | None = None) -> list[dict[str, Any]]:
    if not (config.get("externalDirs") or receipt.get("externalDirs")):
        return []
    try:
        checks = ext_mod.ensure_external_links(config, receipt, seed_sources=seed_sources or None)
    except AppError as exc:
        if not seed_sources:
            raise
        cfg_mod.log("warn", f"{ctx}: APFS seed clone failed ({exc}); falling back to empty external dirs")
        checks = ext_mod.ensure_external_links(config, receipt, seed_sources=None)
    for c in checks:
        if c.status in ("real_dir_conflict", "file_conflict", "missing", "wrong_target"):
            cfg_mod.log("warn", f"{ctx}: external dir {c.rel_path!r} at {receipt['root']} status={c.status}: {c.detail}")
    return [{"relPath": c.rel_path, "linkPath": c.link_path, "targetPath": c.target_path, "status": c.status, **({"actualTarget": c.actual_target} if c.actual_target is not None else {}), **({"detail": c.detail} if c.detail is not None else {})} for c in checks]

def _resolve_receipt_for_path(config: dict[str, Any], path_val: str) -> tuple[str, dict[str, Any] | None]:
    root = cfg_mod.norm_abs(path_val)
    if (rec := cfg_mod.load_receipt(config, root)) is not None:
        return root, rec
    try:
        top = cfg_mod.norm_abs(git_mod.git_stdout(root, ["rev-parse", "--show-toplevel"]))
        return top, cfg_mod.load_receipt(config, top)
    except Exception:
        return root, None

def _new_receipt(config: dict[str, Any], root: str, root_id: str, home: str, *, lfs_branch: str, task_root: str | None = None, task_project_path: str | None = None, git_branch: str | None = None) -> dict[str, Any]:
    return {"version": 2, "id": root_id, "root": root, "mountPath": root, "taskRoot": task_root or root, "taskProjectPath": task_project_path or root, "repoRoot": config["repoRoot"], "projectRoot": config["repoRoot"], "lfsProject": config["lfsProject"], "lfsBranch": lfs_branch, "lfsBranchId": None, "home": home, "caller": config.get("caller"), "gitBranch": git_branch, "gitAdmin": None, "workspace": None, "workspaceName": None, "workspaceId": None, "mountSource": None, "listedAt": None, "directory": None, "phase": "preparing", "externalDirs": list(config["externalDirs"]), "createdAt": cfg_mod.utc_now()}

def _branch_get_checked(lfs: Any, project: str, branch: str, expected_id: str | None) -> dict[str, Any]:
    if (br := lfs.branch_get(project, branch)) is None:
        raise AppError(f"LayerFS branch {project}/{branch} is missing")
    if expected_id and br.get("id") and br.get("id") != expected_id:
        raise AppError(f"LayerFS branch instance changed for {project}/{branch}: expected {expected_id}, found {br.get('id')}")
    return br

def _is_tombstone_conflict(exc: BaseException) -> bool:
    if not isinstance(exc, Refusal) or exc.code not in ("Exists", "NameTaken", "Conflict"):
        return False
    if isinstance(d := exc.detail, dict):
        if d.get("code") == "BranchTombstone":
            return True
        if isinstance(h := d.get("holder"), dict) and h.get("kind") == "branch":
            return h.get("state") in ("retired", "deleted")
    low = exc.message.lower()
    return "tombstone" in low or (("removed" in low or "deleted" in low) and ("compaction" in low or "compact" in low))

def _fork_worktree_branch(config: dict[str, Any], lfs: Any, root_id: str, receipt: dict[str, Any], *, preferred: str | None = None, from_branch: str = "main", at: str | None = None, skip_live: bool = False, persist_preparing: bool = True) -> tuple[str, dict[str, Any]]:
    """Persist preparing receipt before each branch_fork attempt; advance suffix on tombstone conflicts."""
    project, base, seen = config["lfsProject"], f"t3-{root_id}", set()
    init_names = ([preferred] if isinstance(preferred, str) and preferred != base and cfg_mod.valid_receipt_lfs_branch(preferred, root_id) else []) + [base]
    for name in (*init_names, *(f"{base}-{i}" for i in range(2, 10000))):
        if name in seen: continue
        seen.add(name)
        if lfs.branch_get(project, name) is not None:
            if skip_live: continue
            raise AppError(f"refusing to fork LayerFS branch {project}/{name}: already used by a live branch")
        if persist_preparing: receipt.update({"lfsBranch": name, "lfsBranchId": None, "phase": "preparing"}); cfg_mod.save_receipt(config, receipt)
        try: br = lfs.branch_fork(project, name, from_branch, at=at)
        except Refusal as exc:
            if _is_tombstone_conflict(exc): cfg_mod.log("warn", f"LayerFS branch {project}/{name} is tombstoned; trying next suffix"); continue
            raise
        if not isinstance(br, dict): raise AppError(f"invalid branch_fork response for {project}/{name}: {br}")
        return name, br
    raise AppError(f"cannot find free LayerFS branch name for {project} starting at {base}")

def _find_live_branch(config: dict[str, Any], lfs: Any, root: str, *, admin: str | None) -> tuple[str, dict[str, Any]] | None:
    project, root_id, exp = config["lfsProject"], cfg_mod.path_id(root), (cfg_mod.norm_abs(admin) if admin else None)
    cands = [(n, br, next((cfg_mod.norm_abs(ln.strip()[7:].strip()) for ln in (_read_text(lfs.file_read(project, n, "/.git")) or "").splitlines() if ln.strip().startswith("gitdir:") and ln.strip()[7:].strip()), None)) for row in lfs.branch_list_all(project, prefix=f"t3-{root_id}") if cfg_mod.valid_receipt_lfs_branch(n := row.get("branch"), root_id) and (br := lfs.branch_get(project, n)) is not None]
    pool = [c for c in cands if c[2] == exp] if exp is not None else cands
    if len(pool) > 1: raise AppError(f"multiple live LayerFS branches match worktree {root} (admin={admin})")
    return (pool[0][0], pool[0][1]) if pool else None

def _resolve_refs_for_create(config: dict[str, Any], branch: str, start_ref: str | None = None) -> tuple[bool, str | None, str]:
    repo = config["repoRoot"]
    git_mod.run_git(repo, ["check-ref-format", "--branch", branch])
    if git_mod.run_git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False).returncode == 0:
        return True, branch, git_mod.resolve_commit(repo, f"refs/heads/{branch}")
    if start_ref and start_ref.strip(): return False, start_ref.strip(), git_mod.resolve_commit(repo, start_ref.strip())
    env_base, fallback = (os.environ.get("T3_WORKTREE_BASE") or "").strip(), (config.get("baseRef") or "").strip()
    if not (base := env_base or fallback): raise AppError("no start_ref, T3_WORKTREE_BASE, or configured baseRef")
    try: return False, base, git_mod.resolve_commit(repo, base)
    except AppError:
        if fallback and fallback != base: return False, fallback, git_mod.resolve_commit(repo, fallback)
        raise

def _read_worktree_head(root: str, admin: str | None) -> tuple[str | None, str | None]:
    if admin and os.path.isdir(admin) and os.path.isdir(root):
        try:
            st = git_mod.inspect_worktree_head_state(root, admin)
            return st.head_sha, st.branch
        except AppError:
            pass
    if os.path.isdir(root) and (proc := git_mod.run_git(root, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], check=False)).returncode == 0:
        return proc.stdout.decode("utf-8", "replace").strip() or None, git_mod.read_admin_head_branch(admin)
    return None, git_mod.read_admin_head_branch(admin)

def _validate_target_mountpoint(root: str, mp: MountsProvider | None, *, expected_dir: dict[str, int] | None = None) -> None:
    """Read-only pre-check that root is unmounted and (if present) an empty real directory."""
    if _is_mounted(root, mp):
        raise AppError(f"untracked OS mount already present at {root}")
    if os.path.lexists(root):
        st = os.lstat(root)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or not mnt_mod.directory_is_empty(root):
            raise AppError(f"mountpoint {root} is not an empty real directory")
        if expected_dir and mnt_mod.dir_identity(root) != expected_dir:
            raise AppError(f"mountpoint directory identity changed for {root}")


def _prepare_mountpoint(root: str, expected_dir: dict[str, int] | None, mp: MountsProvider | None) -> dict[str, int]:
    _validate_target_mountpoint(root, mp, expected_dir=expected_dir)
    if os.path.lexists(root):
        return mnt_mod.dir_identity(root)
    os.makedirs(os.path.dirname(root), exist_ok=True)
    os.mkdir(root)
    return mnt_mod.dir_identity(root)

def _mount_and_bind(config: dict[str, Any], lfs: Any, project: str, branch: str, path: str, ws_name: str, *, mounts_provider: MountsProvider | None = None, on_mounted: Callable[[str, str], None] | None = None) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    out = lfs.workspace_mount(project, branch, path, ws_name, writeback=cfg_mod.writeback_enabled(config))
    ws, ws_id = out.get("workspace"), out.get("id")
    if ws != f"host:{ws_name}" or cfg_mod.nfc_path(str(out.get("path") or "")) != path or out.get("branch") != branch or not isinstance(ws_id, str) or not ws_id.strip():
        raise AppError(f"unexpected LayerFS mount response: {out}")
    if on_mounted:
        on_mounted(ws, ws_id)
    last_err: Exception | None = None
    for attempt in range(10):
        try:
            row, inst = lfs_mod.validate_workspace_identity(lfs_mod.get_inventory(lfs), workspace=ws, workspace_id=ws_id, path=path, branch=branch, project=project, require_live=True)
            if row is None or inst is None:
                raise AppError(f"workspace not live after mount: {ws}")
            return ws, ws_id, row, {"mountSource": _mount_source(path, mounts_provider), "listedAt": row.get("mounted_at")}
        except (AppError, OSError) as exc:
            last_err = exc; time.sleep(0.02 * (attempt + 1))
    raise AppError(f"could not bind workspace {ws} at {path}: {last_err}")

def _workspace_commit_with_retry(config: dict[str, Any], lfs: Any, *, workspace: str, workspace_id: str, path: str, branch: str, project: str, message: str, deadline: float | None = None) -> dict[str, Any]:
    deadline = deadline or (time.monotonic() + max(0.05, float(config.get("retrySeconds", 30))))
    while True:
        try:
            lfs_mod.validate_workspace_identity(lfs_mod.get_inventory(lfs), workspace=workspace, workspace_id=workspace_id, path=path, branch=branch, project=project, require_live=True)
            lfs.workspace_drain(workspace)
            return lfs.workspace_commit(workspace, message)
        except Refusal as exc:
            if not (exc.busy() or exc.code == "InUse"):
                raise
            if time.monotonic() >= deadline:
                raise AppError(f"workspace commit for {workspace} stayed busy: {exc}") from exc
            time.sleep(0.05)

def _workspace_unmount_with_retry(config: dict[str, Any], lfs: Any, *, workspace: str, workspace_id: str | None, path: str, branch: str, project: str, discard: bool, commit_on_dirty: bool, commit_message: str, mounts_provider: MountsProvider | None = None, deadline: float | None = None) -> None:
    deadline = deadline or (time.monotonic() + max(0.05, float(config.get("retrySeconds", 30))))
    while True:
        try:
            inv = lfs_mod.get_inventory(lfs)
            if not _ws_present(inv, workspace):
                if _is_mounted(path, mounts_provider): raise AppError(f"OS mount remains at {path} while workspace {workspace} is absent")
                return
            lfs_mod.validate_workspace_identity(inv, workspace=workspace, workspace_id=workspace_id, path=path, branch=branch, project=project, require_live=False)
            if not discard: lfs.workspace_drain(workspace)
            lfs.workspace_unmount(workspace, discard=discard)
        except Refusal as exc:
            if exc.code == "NotFound":
                if _is_mounted(path, mounts_provider): raise AppError(f"workspace {workspace} absent but OS mount remains at {path}") from exc
                if not _ws_present(lfs_mod.get_inventory(lfs), workspace): return
            elif exc.code == "Dirty" and commit_on_dirty:
                _workspace_commit_with_retry(config, lfs, workspace=workspace, workspace_id=workspace_id or "", path=path, branch=branch, project=project, message=commit_message, deadline=deadline); continue
            elif not (exc.busy() or exc.code == "InUse"): raise
            if time.monotonic() >= deadline: raise AppError(f"workspace unmount for {workspace} failed after retries: {exc}") from exc
            time.sleep(0.05); continue
        for _ in range(20):
            if not _ws_present(lfs_mod.get_inventory(lfs), workspace) and not _is_mounted(path, mounts_provider): return
            time.sleep(0.02)
        raise AppError(f"workspace {workspace} still visible after unmount at {path}")

# ---------------------------------------------------------------------------
# Clean git export, rsync mirroring (with timeouts), AppleDouble & overlay
# ---------------------------------------------------------------------------

def _git_tree_entries(repo: str, commit: str, *, reject_unsupported: bool = False) -> dict[str, tuple[str, str, str]]:
    proc = git_mod.run_git(repo, ["ls-tree", "-r", "-z", "--full-tree", commit], timeout=120.0)
    entries, findings, gitlinks, gitmodules = {}, [], [], []
    for raw in proc.stdout.split(b"\0"):
        meta_b, sep, path_b = raw.partition(b"\t")
        if not sep or len(parts := meta_b.decode("utf-8", "replace").split()) != 3:
            continue
        mode, obj_type, sha = parts
        rel, name = os.fsdecode(path_b), os.fsdecode(path_b).rsplit("/", 1)[-1]
        if mode == "160000":
            gitlinks.append(rel)
        if name == ".gitmodules":
            gitmodules.append(rel)
        elif reject_unsupported and name == ".gitattributes" and obj_type == "blob":
            blob = git_mod.run_git(repo, ["cat-file", "blob", sha], timeout=60.0).stdout.decode("utf-8", "replace")
            if any(ln.strip() and not ln.strip().startswith("#") and "filter=lfs" in ln.strip().split() for ln in blob.splitlines()):
                findings.append(f"Git LFS is not supported: filter=lfs in {rel}")
        if obj_type == "blob":
            entries[rel] = (mode, obj_type, sha)
        elif not reject_unsupported:
            raise AppError(f"unsupported git tree entry {obj_type} at {rel} in {commit[:12]}")
    if reject_unsupported and (all_f := findings + [f"Git submodules are not supported: {p}" for p in (gitmodules or gitlinks)]):
        raise AppError("repository uses unsupported features: " + "; ".join(all_f))
    return entries

def export_clean_tree(repo: str, commit: str, destination: str) -> None:
    """Export tracked files at commit via temporary index (ignoring export-ignore/subst)."""
    _git_tree_entries(repo, commit, reject_unsupported=True)
    dest = Path(destination)
    if dest.exists() or dest.is_symlink():
        mnt_mod.rmtree_readonly(str(dest))
    dest.mkdir(parents=True)
    index_dir = tempfile.mkdtemp(prefix="lfs-index-", dir=str(dest.parent))
    env = {"GIT_INDEX_FILE": os.path.join(index_dir, "index")}
    try:
        git_mod.run_git(repo, ["read-tree", commit], env=env, timeout=600.0)
        git_mod.run_git(repo, ["checkout-index", "-a", "-f", f"--prefix={str(dest).rstrip('/')}/"], env=env, timeout=600.0)
    finally:
        mnt_mod.rmtree_readonly_quiet(index_dir)

def gnu_rsync_command() -> str:
    if not cfg_mod.is_macos():
        return "rsync"
    if not (exe := shutil.which("rsync")):
        raise AppError("GNU rsync is required on macOS; install with `brew install rsync`")
    try:
        proc = subprocess.run([exe, "--version"], capture_output=True, text=True, env=cfg_mod.clean_env(), timeout=15.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AppError(f"GNU rsync version probe failed for {exe}: {exc}") from exc
    first = next((ln.strip() for ln in ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines() if ln.strip()), "")
    if proc.returncode != 0 or not re.match(r"^rsync\s+version\s+\d+(?:\.\d+)+\s+protocol version\s+\d+", first) or "openrsync" in first.lower() or "compatible" in first.lower():
        raise AppError(f"GNU rsync is required on macOS; found {exe} ({first or 'unknown'})")
    return exe

def _stage_and_align_macos_tree(source_dir: str, mount_dir: str) -> list[dict[str, str]]:
    if not cfg_mod.is_macos(): return []
    mappings, token, counter = [], cfg_mod.nonce(8), 0
    is_ad = lambda n: len(n) > 2 and n.startswith("._")

    def copy_ad(src: str, dst: str, prel: str, orig: str, staged: str) -> None:
        nonlocal counter
        if staged != orig: mappings.append({"original": f"{prel}/{orig}" if prel else orig, "parent": prel, "safe": staged})
        st = os.lstat(src); mode = stat.S_IMODE(st.st_mode) & 0o777
        if stat.S_ISDIR(st.st_mode):
            os.mkdir(dst, 0o700)
            for e in sorted(os.scandir(src), key=lambda x: x.name):
                counter += 1; cn = f".t3-lfs-ad-{token}-{counter}" if is_ad(e.name) else e.name
                copy_ad(e.path, os.path.join(dst, cn), f"{prel}/{orig}" if prel else orig, e.name, cn)
            os.chmod(dst, mode)
        elif stat.S_ISLNK(st.st_mode): os.symlink(os.readlink(src), dst)
        elif stat.S_ISREG(st.st_mode): shutil.copyfile(src, dst); os.chmod(dst, mode)
        else: raise AppError(f"unsupported AppleDouble file type: {src}")

    try:
        for cur, dirs, files in os.walk(source_dir, topdown=True, followlinks=False):
            rel = "" if cur == source_dir else os.path.relpath(cur, source_dir).replace(os.sep, "/")
            ddir, keep = (mount_dir if not rel else os.path.join(mount_dir, rel)), []
            for name in sorted([*dirs, *files]):
                if not rel and name == ".git": continue
                src_p, dst_p = os.path.join(cur, name), os.path.join(ddir, name)
                if is_ad(name):
                    counter += 1; copy_ad(src_p, os.path.join(ddir, sn := f".t3-lfs-ad-{token}-{counter}"), rel, name, sn); continue
                sst = os.lstat(src_p)
                if stat.S_ISDIR(sst.st_mode) and not stat.S_ISLNK(sst.st_mode): keep.append(name)
                if not stat.S_ISLNK(sst.st_mode) and os.path.lexists(dst_p) and not stat.S_ISLNK((dst_st := os.lstat(dst_p)).st_mode) and stat.S_IFMT(sst.st_mode) == stat.S_IFMT(dst_st.st_mode):
                    os.chmod(dst_p, stat.S_IMODE(sst.st_mode) & 0o777)
            dirs[:] = keep
        os.chmod(mount_dir, stat.S_IMODE(os.lstat(source_dir).st_mode) & 0o777)
    except OSError as exc: raise AppError(f"macOS tree staging/chmod failed for {mount_dir}: {exc}") from exc
    return mappings

def mirror_clean_tree(export_dir: str, mount_dir: str, *, io_timeout: int = DEFAULT_RSYNC_IO_TIMEOUT, subprocess_timeout: float = DEFAULT_RSYNC_SUBPROCESS_TIMEOUT) -> list[dict[str, str]]:
    if not os.path.isdir(mount_dir) or os.path.lexists(os.path.join(mount_dir, ".git")):
        raise AppError(f"invalid mount directory for clean tree mirror: {mount_dir}")
    cmd = [gnu_rsync_command(), "-a", "--delete", "--no-times", "--checksum", "--no-specials", "--no-devices", "--chmod=ug-s,-t", f"--timeout={int(io_timeout)}", "--exclude=/.git", export_dir.rstrip("/") + "/", mount_dir.rstrip("/") + "/"]
    if cfg_mod.is_macos():
        cmd[2:2] = ["--no-perms", "--inplace", "--delete-excluded", "--exclude=._?*", "--filter=P /.git"]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=cfg_mod.clean_env(), timeout=subprocess_timeout)
    except subprocess.TimeoutExpired as exc:
        raise AppError(f"rsync clean tree timed out after {subprocess_timeout}s") from exc
    except OSError as exc:
        raise AppError(f"rsync clean tree failed to launch: {exc}") from exc
    if proc.returncode != 0:
        raise AppError(f"rsync clean tree failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    mappings = _stage_and_align_macos_tree(export_dir, mount_dir)
    if os.path.lexists(os.path.join(mount_dir, ".git")):
        raise AppError(f"clean tree unexpectedly contains .git in {mount_dir}")
    return mappings

def overlay_source_tree(repo: str, export_dir: str, mount_dir: str, *, baseline_commit: str | None, target_commit: str, stamp_ns: int) -> dict[str, Any]:
    """Overlay only git-tracked diff onto a baseline workspace without touching build outputs."""
    target_entries, base_entries = _git_tree_entries(repo, target_commit), ({} if baseline_commit is None else _git_tree_entries(repo, baseline_commit))
    changed_paths = sorted(p for p, ent in target_entries.items() if base_entries.get(p) != ent)
    removed_paths = sorted(p for p in base_entries if p not in target_entries)
    root_abs, exp_abs = os.path.abspath(mount_dir), os.path.abspath(export_dir)
    def safe_join(base: str, rel: str) -> str:
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts) or os.path.commonpath([base, full := os.path.abspath(os.path.join(base, *parts))]) != base:
            raise AppError(f"unsafe tracked path {rel!r}")
        return full
    def rm_entry(p: str) -> None:
        if os.path.lexists(p):
            st = os.lstat(p); mnt_mod.rmtree_readonly(p) if (stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)) else os.unlink(p)
    for rel in removed_paths:
        dst = safe_join(root_abs, rel); rm_entry(dst); parent = os.path.dirname(dst)
        while parent != root_abs and parent.startswith(root_abs + os.sep):
            try: os.rmdir(parent); parent = os.path.dirname(parent)
            except OSError: break
    changed: list[str] = []
    for rel in changed_paths:
        src, dst = safe_join(exp_abs, rel), safe_join(root_abs, rel)
        sst, dst_st = os.lstat(src), (os.lstat(dst) if os.path.lexists(dst) else None)
        if stat.S_ISLNK(sst.st_mode):
            if dst_st and stat.S_ISLNK(dst_st.st_mode) and os.readlink(dst) == os.readlink(src): continue
            rm_entry(dst); os.makedirs(os.path.dirname(dst), exist_ok=True); os.symlink(os.readlink(src), dst)
            try: os.utime(dst, ns=(stamp_ns, stamp_ns), follow_symlinks=False)
            except (OSError, NotImplementedError): pass
            changed.append(rel); continue
        if not stat.S_ISREG(sst.st_mode): raise AppError(f"unsupported exported tree entry: {src}")
        mode = stat.S_IMODE(sst.st_mode) & 0o777
        same = dst_st is not None and stat.S_ISREG(dst_st.st_mode) and dst_st.st_size == sst.st_size and Path(src).read_bytes() == Path(dst).read_bytes()
        if same and (stat.S_IMODE(dst_st.st_mode) & 0o777) == mode: continue
        if not same: rm_entry(dst); os.makedirs(os.path.dirname(dst), exist_ok=True); shutil.copyfile(src, dst)
        os.chmod(dst, mode); os.utime(dst, ns=(stamp_ns, stamp_ns)); changed.append(rel)
    return {"changedPaths": changed, "removedPaths": removed_paths}

def ensure_local_t3_json(repo_root: str) -> dict[str, Any]:
    """Generate or safely merge untracked repo-root t3.json without touching tracked files or symlinks."""
    root = cfg_mod.norm_abs(repo_root); t3_path = Path(root) / "t3.json"
    if os.path.islink(t3_path): return {"state": "skipped", "path": str(t3_path), "reason": "t3.json is a symlink; left unchanged"}
    tracked = git_mod.run_git(root, ["ls-files", "--error-unmatch", "--", "t3.json"], check=False).returncode == 0
    existing: dict[str, Any] | None = None
    if t3_path.exists():
        try: parsed = json.loads(t3_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc: return {"state": "skipped", "path": str(t3_path), "reason": f"t3.json cannot be parsed: {exc}"}
        if not isinstance(parsed, dict): return {"state": "skipped", "path": str(t3_path), "reason": "t3.json is not a JSON object"}
        existing = parsed
    desired_layout = {"create": T3_CREATE_COMMAND, "remove": T3_REMOVE_COMMAND}
    settle_script = {"name": "LayerFS settle snapshot", "command": T3_SETTLE_COMMAND, "icon": "build", "runOnSettle": True}
    layout = (existing or {}).get("worktreeLayout")
    conflict = "t3.json worktreeLayout is not a JSON object" if (existing is not None and "worktreeLayout" in existing and not isinstance(layout, dict)) else next((f"t3.json worktreeLayout.{k} is {layout[k]!r}, expected {v!r}" for k, v in desired_layout.items() if isinstance(layout, dict) and k in layout and layout[k] != v), None)
    compat = isinstance(layout, dict) and layout.get("create") == T3_CREATE_COMMAND and layout.get("remove") == T3_REMOVE_COMMAND
    if tracked: return {"state": "tracked-compatible" if (compat and not conflict) else "skipped", "path": str(t3_path), "reason": "t3.json is tracked by git and compatible; left unchanged" if (compat and not conflict) else (f"{conflict}; tracked by git, left unchanged" if conflict else "t3.json is tracked by git; left unchanged")}
    if conflict: return {"state": "skipped", "path": str(t3_path), "reason": f"{conflict}; left unchanged"}
    if existing is None:
        merged, state = {"defaultThreadEnvMode": "worktree", "worktreeLayout": desired_layout, "scripts": [settle_script]}, "written"
    else:
        merged, state = dict(existing), "unchanged"
        if "defaultThreadEnvMode" not in merged: merged["defaultThreadEnvMode"], state = "worktree", "merged"
        new_layout = dict(layout) if isinstance(layout, dict) else {}
        for k, v in desired_layout.items():
            if k not in new_layout: new_layout[k], state = v, "merged"
        merged["worktreeLayout"] = new_layout
        scripts = merged.get("scripts")
        if scripts is None: merged["scripts"], state = [settle_script], "merged"
        elif isinstance(scripts, list):
            if not any(isinstance(s, dict) and s.get("command") == T3_SETTLE_COMMAND for s in scripts): merged["scripts"], state = [*scripts, settle_script], "merged"
        else: return {"state": "skipped", "path": str(t3_path), "reason": "t3.json scripts is not a JSON list; left unchanged"}
    excl = Path(git_mod.git_common_dir(root)) / "info" / "exclude"
    txt = excl.read_text(encoding="utf-8") if excl.exists() else ""
    if not any(ln.strip() in ("/t3.json", "t3.json") for ln in txt.splitlines()):
        cfg_mod.write_text_atomic(excl, txt + ("\n" if txt and not txt.endswith("\n") else "") + "/t3.json\n")
    if state in ("written", "merged"): cfg_mod.write_text_atomic(t3_path, json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
    return {"state": state, "path": str(t3_path), "reason": None}

def init_repo(repo_root: str | None, lfs_project: str, *, layerfs_bin: str | None = None, layerfs_root: str | None = None, layerfs_bundle: str | None = None, base_ref: str | None = None, caller: str | None = None, writeback: bool | None = None, workspace_capacity: int | None = None, keep_branch_on_remove: bool | None = None, external_dirs: Sequence[str] | None = None, external_dirs_root: str | None = None, lfs: Any | None = None, paths: cfg_mod.Paths | None = None, mounts_provider: MountsProvider | None = None, sync_runner: SyncRunner | None = None) -> dict[str, Any]:
    """Initialize or update repository config, LayerFS store/project/capacity, excludes, and t3.json."""
    try:
        repo = cfg_mod.real(git_mod.git_stdout(repo_root or os.getcwd(), ["rev-parse", "--show-toplevel"]))
    except AppError as exc:
        raise AppError(f"repo_root must be inside a git repository: {repo_root or os.getcwd()}") from exc
    project, store, project_name = _validate_lfs_project_name(lfs_project)
    rpaths = paths or cfg_mod.Paths()
    cfg_mod.init_logging(rpaths)
    cfg_mod.require_no_maintenance(rpaths, "init")
    prev = ex if isinstance(ex := cfg_mod.read_json(cfg_mod.config_file_for_repo(rpaths, repo)), dict) else {}
    r_base = base_ref.strip() if isinstance(base_ref, str) and base_ref.strip() else (prev.get("baseRef") or git_mod.detect_base_ref(repo))
    target_commit = git_mod.resolve_commit(repo, r_base)
    _git_tree_entries(repo, target_commit, reject_unsupported=True)
    if writeback is True and not cfg_mod.writeback_supported():
        raise AppError("--writeback is not supported on macOS host NFSv3 mounts")
    r_wb = bool(writeback) if writeback is not None else (bool(prev["writeback"]) and cfg_mod.writeback_supported() if isinstance(prev.get("writeback"), bool) else cfg_mod.writeback_supported())
    r_cap = cfg_mod.normalize_workspace_capacity(workspace_capacity if workspace_capacity is not None else prev.get("workspaceCapacity"))
    r_keep = cfg_mod.normalize_keep_branch_on_remove(keep_branch_on_remove if keep_branch_on_remove is not None else prev.get("keepBranchOnRemove"))
    r_ext = cfg_mod.normalize_external_dirs(list(external_dirs)) if external_dirs is not None else (cfg_mod.normalize_external_dirs(prev["externalDirs"]) if prev and prev.get("externalDirs") is not None else ext_mod.detect_default_external_dirs(repo))
    r_ext_root = cfg_mod.normalize_external_dirs_root(external_dirs_root if external_dirs_root is not None else prev.get("externalDirsRoot"))
    r_bin = layerfs_bin or prev.get("layerfsBin") or os.environ.get("LAYERFS_BIN") or "layerfs"
    if lfs is None:
        found = os.path.abspath(os.path.expanduser(r_bin)) if "/" in r_bin else shutil.which(r_bin)
        if not found:
            raise AppError(f"LayerFS binary not found: {r_bin}; pass layerfs_bin")
        r_bin = os.path.abspath(found)
    raw_root = layerfs_root if layerfs_root is not None else (prev.get("layerfsRoot") if prev else os.environ.get("LAYERFS_ROOT"))
    config: dict[str, Any] = {
        **prev, "version": 2, "repoRoot": repo, "repoKey": cfg_mod.path_id(repo), "lfsProject": project, "store": store, "projectName": project_name, "baseRef": r_base,
        "layerfsBin": r_bin, "layerfsRoot": os.path.abspath(os.path.expanduser(raw_root)) if raw_root else None, "layerfsBundle": os.path.abspath(os.path.expanduser(layerfs_bundle)) if layerfs_bundle else prev.get("layerfsBundle"),
        "pathEnv": os.environ.get("PATH", ""), "caller": (caller or prev.get("caller") or os.environ.get("LAYERFS_CALLER") or "t3-layerfs-worktree").strip(),
        "writeback": r_wb, "workspaceCapacity": r_cap, "keepBranchOnRemove": r_keep, "externalDirs": r_ext, "externalDirsRoot": r_ext_root,
        "retrySeconds": int(prev.get("retrySeconds") or 30), "stateDir": str(rpaths.root), "createdAt": prev.get("createdAt") or cfg_mod.utc_now(),
    }
    client = lfs if lfs is not None else lfs_mod.LayerFS(config)
    with cfg_mod.file_lock(rpaths.locks / f"project-{cfg_mod.project_key(config)}.lock", timeout=180.0):
        cfg_mod.require_no_maintenance(rpaths, "init")
        client.home_init()
        config["layerfsHome"] = home = lfs_mod.layerfs_home(client)
        host_machine = client.host_machine_name()
        cap_deferred, init_warnings, cur_cap = False, [], lfs_mod.host_workspace_capacity(client, host_machine, store=store)
        if cur_cap is None or cur_cap < r_cap:
            try: client.machine_update_workspaces(host_machine, r_cap)
            except Refusal as exc:
                if exc.code != "InUse": raise
                cap_deferred = True; msg = f"deferred updating {host_machine} workspaces ({cur_cap if cur_cap is not None else 'unknown'} -> {r_cap}): host sandbox in use ({exc}); run `t3-lfs-worktree doctor --fix` after active mounts are idle/unmounted"
                init_warnings.append(msg); cfg_mod.log("warn", msg)
        if client.store_get(store) is None:
            client.store_create(store)
        created = False
        if client.project_get(project) is None:
            tmp = tempfile.mkdtemp(prefix="lfs-init-", dir=str(rpaths.tmp))
            try:
                export_clean_tree(repo, target_commit, tmp)
                client.project_init(project, tmp)
            finally:
                mnt_mod.rmtree_readonly_quiet(tmp)
            created = True
        if isinstance(fmt := (client.store_get_format(store) or {}).get("format"), dict) and isinstance(ver := (fmt.get("version") if isinstance(fmt.get("version"), int) else fmt.get("sqlite")), int):
            config["layerfsStoreFormat"] = ver
        saved_cfg = cfg_mod.save_config(config, paths=rpaths)
        if created:
            if (main_br := client.branch_get(project, "main")) is None or not main_br.get("commit"):
                raise AppError(f"LayerFS project {project} has no main branch after project_init")
            save_meta(config, git_commit=target_commit, base_ref=r_base, layerfs_main_commit=str(main_br["commit"]))
            sync_res: dict[str, Any] = {"status": "initialized", "gitCommit": target_commit, "layerfsMainCommit": str(main_br["commit"])}
        else:
            sync_res = sync_main_locked(config, client, mounts_provider=mounts_provider, sync_runner=sync_runner)
        git_mod.sync_managed_excludes(repo, r_ext)
        t3_res = ensure_local_t3_json(repo)
    cfg_mod.log("init", f"initialized {repo} -> {project} ({r_base}@{target_commit[:12]})")
    return {"status": "initialized", "repoRoot": repo, "lfsProject": project, "baseRef": r_base, "gitCommit": target_commit, "layerfsHome": home, "hostMachine": host_machine, "workspaceCapacity": r_cap, "keepBranchOnRemove": r_keep, "externalDirs": r_ext, "externalDirsRoot": r_ext_root, "t3Json": t3_res, "configFile": str(saved_cfg), "stateDir": str(rpaths.root), "sync": sync_res, **({"workspaceCapacityDeferred": True, "warnings": init_warnings} if cap_deferred else {})}

# ---------------------------------------------------------------------------
# Main and thread-branch tree sync (journaled, timeout-guarded)
# ---------------------------------------------------------------------------

def load_meta(config: dict[str, Any]) -> dict[str, Any]:
    return val if isinstance(val := cfg_mod.read_json(cfg_mod.meta_file(config), {}), dict) else {}

def save_meta(config: dict[str, Any], *, git_commit: str, base_ref: str, layerfs_main_commit: str) -> None:
    cfg_mod.atomic_write_json(cfg_mod.meta_file(config), {"version": 2, "repoRoot": config["repoRoot"], "lfsProject": config["lfsProject"], "baseRef": base_ref, "gitCommit": git_commit, "layerfsMainCommit": layerfs_main_commit, "home": config.get("layerfsHome"), "syncedAt": cfg_mod.utc_now()})

def _cleanup_temp_mount(config: dict[str, Any], lfs: Any, *, path: str | None, ws_name: str | None, workspace: str | None, ws_id: str | None, branch: str, expected_dir: dict[str, int] | None, discard: bool, commit_on_dirty: bool = False, mounts_provider: MountsProvider | None = None) -> None:
    if not path or not ws_name or not workspace or not cfg_mod.path_is_within(cfg_mod.real(str(cfg_mod.config_paths(config).tmp)), cfg_mod.real(os.path.dirname(path))):
        raise AppError(f"invalid temporary mount state/path: {path!r}")
    inv = lfs_mod.get_inventory(lfs)
    if _ws_present(inv, workspace):
        lfs_mod.validate_workspace_identity(inv, workspace=workspace, workspace_id=ws_id, path=path, branch=branch, project=config["lfsProject"], require_live=False)
        _workspace_unmount_with_retry(config, lfs, workspace=workspace, workspace_id=ws_id, path=path, branch=branch, project=config["lfsProject"], discard=discard, commit_on_dirty=commit_on_dirty, commit_message="t3 sync cleanup", mounts_provider=mounts_provider)
    elif _is_mounted(path, mounts_provider): raise AppError(f"untracked OS mount at temporary path {path}")
    if os.path.lexists(path): mnt_mod.safe_rmdir(path, expected_dir)

def _finish_main_sync(config: dict[str, Any], lfs: Any, journal: dict[str, Any], *, published: bool, commit: str | None, discard: bool, commit_on_dirty: bool = False, mounts_provider: MountsProvider | None = None) -> None:
    wn = journal.get("tempWorkspaceName")
    _cleanup_temp_mount(config, lfs, path=journal.get("tempPath"), ws_name=wn, workspace=journal.get("tempWorkspace") or (f"host:{wn}" if wn else None), ws_id=journal.get("tempWorkspaceId"), branch=journal["tempBranch"], expected_dir=journal.get("directory"), discard=discard, commit_on_dirty=commit_on_dirty, mounts_provider=mounts_provider)
    if br_name := journal.get("tempBranch"):
        removed, err = _branch_remove_with_retry(lfs, config["lfsProject"], br_name, expected_id=journal.get("tempBranchId"))
        if not removed:
            raise AppError(f"refusing to finish sync: could not remove temp branch {br_name}: {err}")
    if published and commit is not None:
        save_meta(config, git_commit=journal["targetGitCommit"], base_ref=journal.get("baseRef") or config.get("baseRef") or "main", layerfs_main_commit=str(commit))
    cfg_mod.journal_file(config).unlink(missing_ok=True)


def _populate_and_commit_temp(config: dict[str, Any], lfs: Any, *, project: str, branch: str, branch_id: str | None, temp_path: str, ws: str, ws_id: str, target_commit: str, message: str, baseline: dict[str, Any] | None = None, unmount_after: bool = False, on_phase: Callable[[str], None] | None = None, mounts_provider: MountsProvider | None = None, sync_runner: SyncRunner | None = None) -> dict[str, Any]:
    export_dir, apple_double = tempfile.mkdtemp(prefix="lfs-export-", dir=str(cfg_mod.config_paths(config).tmp)), []
    try:
        if on_phase: on_phase("populating")
        export_clean_tree(config["repoRoot"], target_commit, export_dir)
        if baseline: overlay_source_tree(config["repoRoot"], export_dir, temp_path, baseline_commit=str(baseline.get("gitCommit") or ""), target_commit=target_commit, stamp_ns=max(time.time_ns(), int(baseline.get("maxMtimeNs") or 0) + BASELINE_MTIME_MARGIN_NS))
        else: apple_double = (sync_runner or mirror_clean_tree)(export_dir, temp_path)
    finally: mnt_mod.rmtree_readonly_quiet(export_dir)
    if on_phase: on_phase("committing")
    _workspace_commit_with_retry(config, lfs, workspace=ws, workspace_id=ws_id, path=temp_path, branch=branch, project=project, message=message)
    if unmount_after or apple_double:
        _workspace_unmount_with_retry(config, lfs, workspace=ws, workspace_id=ws_id, path=temp_path, branch=branch, project=project, discard=False, commit_on_dirty=not apple_double, commit_message=message, mounts_provider=mounts_provider)
        for m in sorted(apple_double, key=lambda x: (x["original"].count("/"), x["original"])):
            src, dst = "/" + (m["safe"] if not m["parent"] else f"{m['parent']}/{m['safe']}"), "/" + m["original"]
            if lfs.file_stat(project, branch, dst) is not None: raise AppError(f"cannot restore AppleDouble path {dst}: destination exists")
            lfs.file_mv(project, branch, src, dst, f"t3 restore AppleDouble path {dst}")
    return _branch_get_checked(lfs, project, branch, branch_id)


def _recover_main_sync_journal(config: dict[str, Any], lfs: Any, *, mounts_provider: MountsProvider | None = None) -> dict[str, Any] | None:
    """Recover a leftover main-sync journal via read-only main-head verification (never blindly publishes)."""
    jf = cfg_mod.journal_file(config)
    if not isinstance(journal := cfg_mod.read_json(jf), dict):
        return None
    if journal.get("lfsProject") != config["lfsProject"] or journal.get("repoRoot") != config["repoRoot"]:
        raise AppError(f"sync journal identity mismatch in {jf}")
    if (main := lfs.branch_get(config["lfsProject"], "main")) is None:
        raise AppError("LayerFS main branch is missing")
    phase, main_head = journal.get("phase"), main.get("commit")
    published, pub_commit = False, None
    if phase == "published":
        published, pub_commit = True, journal.get("publishedCommit")
    elif phase == "publishing" and main_head != journal.get("oldMainCommit"):
        try:
            cinfo = lfs.commit_get(config["lfsProject"], str(main_head or ""))
        except Refusal:
            cinfo = {}
        if not (cinfo.get("via") == "publish" and cinfo.get("source_branch") == journal.get("tempBranch")):
            raise AppError(f"LayerFS main moved unexpectedly while recovering {jf}")
        published, pub_commit = True, main_head
        journal.update({"phase": "published", "publishedCommit": pub_commit})
        cfg_mod.atomic_write_json(jf, journal)
    _finish_main_sync(config, lfs, journal, published=published, commit=pub_commit, discard=not published, mounts_provider=mounts_provider)
    return {"status": "synced" if published else "recovered_abort", "gitCommit": journal.get("targetGitCommit"), **({"layerfsMainCommit": pub_commit} if published else {})}

def sync_main_locked(config: dict[str, Any], lfs: Any, *, force: bool = False, mounts_provider: MountsProvider | None = None, sync_runner: SyncRunner | None = None) -> dict[str, Any]:
    """Mirror clean git baseRef tree into LayerFS main via a journaled temp branch (caller holds project lock)."""
    _require_identity(config, lfs)
    project, repo, base_ref = config["lfsProject"], config["repoRoot"], config.get("baseRef") or "main"
    target_commit = git_mod.resolve_commit(repo, base_ref)
    _git_tree_entries(repo, target_commit, reject_unsupported=True)
    jf = cfg_mod.journal_file(config)
    recovered = _recover_main_sync_journal(config, lfs, mounts_provider=mounts_provider) if jf.exists() else None
    meta, main = load_meta(config), lfs.branch_get(project, "main")
    if main is None:
        raise AppError(f"LayerFS project {project} has no main branch")
    main_head = main.get("commit")
    if not force and meta.get("gitCommit") == target_commit and meta.get("layerfsMainCommit") == main_head:
        return {"status": "unchanged", "gitCommit": target_commit, "layerfsMainCommit": main_head, **({"recovered": recovered} if recovered else {})}

    temp_branch, temp_name = f"sync-{int(time.time())}-{cfg_mod.nonce(3)}", f"sync-{cfg_mod.nonce(4)}"
    temp_path = cfg_mod.norm_abs(os.path.join(str(cfg_mod.config_paths(config).tmp), f"tsync-{cfg_mod.nonce(4)}"))
    os.makedirs(temp_path)
    journal: dict[str, Any] = {
        "version": 2, "repoRoot": repo, "lfsProject": project, "baseRef": base_ref, "oldMainCommit": main_head,
        "targetGitCommit": target_commit, "tempBranch": temp_branch, "tempPath": temp_path,
        "directory": mnt_mod.dir_identity(temp_path), "tempWorkspaceName": temp_name,
        "phase": "forking", "createdAt": cfg_mod.utc_now(),
    }
    cfg_mod.atomic_write_json(jf, journal)

    def _save_journal(**updates: Any) -> None:
        journal.update(updates)
        cfg_mod.atomic_write_json(jf, journal)

    try:
        forked = lfs.branch_fork(project, temp_branch, "main")
        _save_journal(tempBranchId=forked.get("id"), phase="mounting")
        ws, ws_id, _r, _e = _mount_and_bind(config, lfs, project, temp_branch, temp_path, temp_name, mounts_provider=mounts_provider, on_mounted=lambda w, wid: _save_journal(tempWorkspace=w, tempWorkspaceId=wid))
        source_commit = _populate_and_commit_temp(config, lfs, project=project, branch=temp_branch, branch_id=journal.get("tempBranchId"), temp_path=temp_path, ws=ws, ws_id=ws_id, target_commit=target_commit, message=f"sync {base_ref} {target_commit[:12]}", on_phase=lambda p: _save_journal(phase=p), mounts_provider=mounts_provider, sync_runner=sync_runner)["commit"]
        if source_commit == main_head:
            _finish_main_sync(config, lfs, journal, published=True, commit=main_head, discard=False, commit_on_dirty=True, mounts_provider=mounts_provider)
            return {"status": "unchanged", "gitCommit": target_commit, "layerfsMainCommit": main_head}
        _save_journal(phase="publishing", sourceCommit=source_commit)
        pub = lfs.branch_publish(project, temp_branch, expected=main_head)
        new_main = pub.get("commit")
        if not new_main or (pub.get("source_commit") and pub.get("source_commit") != source_commit) or (lfs.branch_get(project, "main") or {}).get("commit") != new_main:
            raise AppError(f"publish response mismatch for sync branch: {pub}")
        _save_journal(phase="published", publishedCommit=new_main)
        _finish_main_sync(config, lfs, journal, published=True, commit=new_main, discard=False, mounts_provider=mounts_provider)
        return {"status": "synced", "gitCommit": target_commit, "layerfsMainCommit": new_main}
    except BaseException as exc:
        try:
            if jf.exists() and (rec := _recover_main_sync_journal(config, lfs, mounts_provider=mounts_provider)) and rec.get("status") == "synced":
                cfg_mod.log("warn", f"main sync finished during recovery after error: {exc}")
                return rec
        except Exception as cexc:
            cfg_mod.log("error", f"main sync cleanup retained journal {jf}: {cexc}")
        raise

def _drop_branch_sync(config: dict[str, Any], lfs: Any, receipt: dict[str, Any], mp: MountsProvider | None) -> None:
    if isinstance(bs := receipt.get("branchSync"), dict):
        wn = bs.get("workspaceName")
        _cleanup_temp_mount(config, lfs, path=bs.get("mountPath"), ws_name=wn, workspace=bs.get("workspace") or (f"host:{wn}" if wn else None), ws_id=bs.get("workspaceId"), branch=receipt["lfsBranch"], expected_dir=bs.get("directory"), discard=True, mounts_provider=mp)
        receipt.pop("branchSync", None)

def sync_branch_tree(config: dict[str, Any], lfs: Any, receipt: dict[str, Any], target_commit: str, *, target_label: str, baseline: dict[str, Any] | None = None, mounts_provider: MountsProvider | None = None, sync_runner: SyncRunner | None = None) -> dict[str, Any]:
    """Sync a worktree branch to target_commit (overlay tracked diff when forked from baseline)."""
    project, branch = config["lfsProject"], receipt["lfsBranch"]
    _git_tree_entries(config["repoRoot"], target_commit, reject_unsupported=True)
    if receipt.get("branchSync"):
        _drop_branch_sync(config, lfs, receipt, mounts_provider); cfg_mod.save_receipt(config, receipt)
    temp_path = cfg_mod.norm_abs(os.path.join(str(cfg_mod.config_paths(config).tmp), f"bsync-{cfg_mod.nonce(4)}"))
    os.mkdir(temp_path); ws_name = f"bsync-{cfg_mod.nonce(4)}"
    bs: dict[str, Any] = {"targetGitCommit": target_commit, "targetLabel": target_label, "mountPath": temp_path, "directory": mnt_mod.dir_identity(temp_path), "workspaceName": ws_name, **({"baseline": dict(baseline)} if baseline else {})}
    receipt["phase"], receipt["branchSync"] = "syncing_branch", bs; cfg_mod.save_receipt(config, receipt)
    try:
        ws, ws_id, _r, _e = _mount_and_bind(config, lfs, project, branch, temp_path, ws_name, mounts_provider=mounts_provider, on_mounted=lambda w, wid: (bs.update({"workspace": w, "workspaceId": wid}), cfg_mod.save_receipt(config, receipt)))
        br = _populate_and_commit_temp(config, lfs, project=project, branch=branch, branch_id=receipt.get("lfsBranchId"), temp_path=temp_path, ws=ws, ws_id=ws_id, target_commit=target_commit, message=f"sync thread branch {target_label} {target_commit[:12]}", baseline=baseline, unmount_after=True, mounts_provider=mounts_provider, sync_runner=sync_runner)
        mnt_mod.safe_rmdir(temp_path, bs.get("directory")); receipt.pop("branchSync", None); cfg_mod.save_receipt(config, receipt)
        return br
    except BaseException:
        try:
            _drop_branch_sync(config, lfs, receipt, mounts_provider); cfg_mod.save_receipt(config, receipt)
        except Exception as cexc:
            cfg_mod.log("error", f"branch sync cleanup failed for {receipt['root']}: {cexc}")
        raise

# ---------------------------------------------------------------------------
# Multi-repo plan resolution, create, failure rollback, and remove
# ---------------------------------------------------------------------------

def resolve_layout_plan(raw_plan: dict[str, Any] | str | None = None, *, paths: cfg_mod.Paths | None = None, auto_init_fn: Callable[[str, cfg_mod.Paths], dict[str, Any] | None] | None = None) -> dict[str, Any]:
    """Resolve a T3 worktreeLayout invocation from JSON payload/dict or T3_WORKTREE_* env vars."""
    def _load_cfg(repo_path: str) -> dict[str, Any]:
        try:
            return cfg_mod.load_config_for_repo_path(repo_path, paths=paths)[0]
        except AppError:
            if auto_init_fn is None:
                raise
            created = auto_init_fn(repo_path, paths or cfg_mod.Paths())
            if created is None:
                raise
            return created
    if raw_plan is None and (env_json := (os.environ.get("T3_WORKTREE_PLAN_JSON") or "").strip()):
        raw_plan = env_json
    if raw_plan is not None:
        data = json.loads(raw_plan) if isinstance(raw_plan, str) else raw_plan
        if not isinstance(data, dict) or not os.path.isabs(task_root := cfg_mod.norm_abs(str(data.get("taskRoot") or data.get("root") or ""))):
            raise AppError("layout plan must be a JSON object with an absolute taskRoot")
        task_project = cfg_mod.norm_abs(str(data.get("taskProjectPath") or data.get("projectPath") or task_root))
        if not isinstance(raw_targets := data.get("targets") or data.get("repositories") or [], list) or not raw_targets:
            raise AppError("layout plan contains no targets")
        raw_items = []
        for item in raw_targets:
            if not isinstance(item, dict) or not isinstance(wt_raw := item.get("worktreePath") or item.get("root"), str) or not wt_raw:
                raise AppError(f"invalid layout target: {item!r}")
            rp = item.get("repositoryPath") or item.get("repoRoot")
            cfg = item["config"] if isinstance(item.get("config"), dict) else _load_cfg(str(rp or ""))
            raw_items.append((cfg, cfg_mod.norm_abs(rp) if isinstance(rp, str) and rp else cfg["repoRoot"], cfg_mod.norm_abs(wt_raw), item.get("startRef"), item.get("role") or "repository"))
        branch, extra = str(data.get("branch") or "").strip(), {}
    else:
        if not (root_env := os.environ.get("T3_WORKTREE_ROOT") or ""): raise AppError("T3_WORKTREE_ROOT is missing")
        root_lex, proj_lex = cfg_mod.lex_abs(root_env), cfg_mod.lex_abs(os.environ.get("T3_WORKTREE_PROJECT_PATH") or root_env)
        if (rel_proj := os.path.relpath(proj_lex, root_lex)) == ".." or rel_proj.startswith(".." + os.sep) or os.path.isabs(rel_proj):
            raise AppError(f"T3_WORKTREE_PROJECT_PATH {proj_lex} must be inside T3_WORKTREE_ROOT {root_lex}")
        proj_root_env = (os.environ.get("T3_PROJECT_ROOT") or "").strip()
        proj_root_lex = cfg_mod.lex_abs(proj_root_env) if proj_root_env else cfg_mod.lex_abs(os.getcwd())
        specs = ([(_load_cfg(proj_root_lex), proj_root_lex, "project")] if proj_root_env and git_mod.is_git_repo_root(proj_root_lex) else []) + [(_load_cfg(rlex := cfg_mod.lex_abs(val)), rlex, "repository") for ln in (os.environ.get("T3_WORKTREE_REPOSITORIES") or "").splitlines() if (val := ln.strip())]
        if not specs:
            if proj_root_env: raise AppError("no initialized repositories found for layout")
            specs.append((_load_cfg(proj_root_lex), proj_root_lex, "project"))
        anchor_lex = proj_root_lex
        if rel_proj != ".":
            for _ in Path(os.path.normpath(rel_proj)).parts: anchor_lex = os.path.dirname(anchor_lex)
            if os.path.normpath(os.path.join(anchor_lex, rel_proj)) != proj_root_lex:
                raise AppError(f"T3_WORKTREE_PROJECT_PATH {proj_lex} does not match project root {proj_root_lex}")
        task_root, task_project, raw_items = cfg_mod.norm_abs(root_lex), cfg_mod.norm_abs(proj_lex), []
        for cfg, rlex, role in specs:
            if role == "project": wt = task_project
            else:
                rel_repo = os.path.relpath(rlex, anchor_lex)
                if rel_repo in ("", ".") or rel_repo == ".." or rel_repo.startswith(".." + os.sep) or os.path.isabs(rel_repo):
                    raise AppError(f"repository {rlex} is outside layout anchor {anchor_lex}")
                wt = cfg_mod.norm_abs(os.path.join(root_lex, rel_repo))
            raw_items.append((cfg, cfg_mod.norm_abs(rlex), wt, None, role))
        branch, extra = (os.environ.get("T3_WORKTREE_BRANCH") or "").strip(), {"projectRoot": cfg_mod.norm_abs(proj_root_lex), "anchor": cfg_mod.norm_abs(anchor_lex)}

    if not cfg_mod.path_is_within(task_root, task_project): raise AppError(f"taskProjectPath {task_project} must be inside taskRoot {task_root}")
    targets, seen_paths = [], {}
    for cfg, repo_path, wt_path, start_ref, role in raw_items:
        if not cfg_mod.path_is_within(task_root, wt_path): raise AppError(f"worktree path {wt_path} outside taskRoot {task_root}")
        repo_real = cfg_mod.real(cfg["repoRoot"])
        if (dup := next((t for t in targets if cfg_mod.real(t["config"]["repoRoot"]) == repo_real), None)) is not None:
            if dup["worktreePath"] == wt_path: continue
            raise AppError(f"repository {repo_path} maps to two worktree paths")
        if (other := seen_paths.get(wt_path)) is not None and cfg_mod.real(other["config"]["repoRoot"]) != repo_real:
            raise AppError(f"two repositories map to the same worktree path {wt_path}")
        target = {"config": cfg, "repoRoot": cfg["repoRoot"], "repositoryPath": repo_path, "worktreePath": wt_path, "startRef": start_ref, "role": role}
        targets.append(target); seen_paths[wt_path] = target
    mnt_mod.reject_nested_layout_items(targets, context="layout plan")
    return {"taskRoot": task_root, "taskProjectPath": task_project, **extra, "branch": branch, "targets": targets}

layout_plan_from_env = resolve_layout_plan

def _unmount_receipt_workspace(config: dict[str, Any], lfs: Any, receipt: dict[str, Any], *, discard: bool, commit_before: bool = False, commit_prefix: str = "T3 worktree cleanup snapshot", mounts_provider: MountsProvider | None = None) -> None:
    root, ws = receipt["root"], receipt.get("workspace")
    if ws:
        inv, mounted = lfs_mod.get_inventory(lfs), _is_mounted(root, mounts_provider)
        if _ws_present(inv, ws):
            ws_id = receipt.get("workspaceId")
            lfs_mod.validate_workspace_identity(inv, workspace=ws, workspace_id=ws_id, path=root, branch=receipt["lfsBranch"], project=receipt["lfsProject"], require_live=False)
            _branch_get_checked(lfs, receipt["lfsProject"], receipt["lfsBranch"], receipt.get("lfsBranchId"))
            if mounted:
                msg = commit_prefix
                if commit_before:
                    head_sha, cur_branch = _read_worktree_head(root, receipt.get("gitAdmin"))
                    msg = f"{commit_prefix} {cur_branch or receipt.get('gitBranch') or ''}" + (f" gitHead={head_sha}" if head_sha else "")
                    receipt["phase"] = "committing"; cfg_mod.save_receipt(config, receipt)
                    cout = _workspace_commit_with_retry(config, lfs, workspace=ws, workspace_id=ws_id or (inv.instances_for(workspace=ws)[0].get("id") if inv.instances_for(workspace=ws) else ""), path=root, branch=receipt["lfsBranch"], project=receipt["lfsProject"], message=msg)
                    receipt.update({"lastSnapshotCommit": cout.get("commit"), "lastSnapshotAt": cfg_mod.utc_now(), **({"lastSnapshotGitHead": head_sha} if head_sha else {})})
                receipt["phase"] = "unmounting"; cfg_mod.save_receipt(config, receipt)
                _workspace_unmount_with_retry(config, lfs, workspace=ws, workspace_id=ws_id, path=root, branch=receipt["lfsBranch"], project=receipt["lfsProject"], discard=discard, commit_on_dirty=not discard, commit_message=msg, mounts_provider=mounts_provider)
            else:
                try: lfs.workspace_unmount(ws, discard=discard)
                except Refusal as exc:
                    if exc.code != "NotFound": raise
        elif mounted: raise AppError(f"untracked OS mount at {root}")
    elif _is_mounted(root, mounts_provider): raise AppError(f"untracked OS mount at {root}")
    if _is_mounted(root, mounts_provider): raise AppError(f"OS mount remains at {root}")

def _cleanup_receipt_for_retry(config: dict[str, Any], lfs: Any, receipt: dict[str, Any], *, discard_mount: bool = False, allow_nonempty_root: bool = False, mounts_provider: MountsProvider | None = None) -> None:
    root = receipt["root"]
    _drop_branch_sync(config, lfs, receipt, mounts_provider)
    _unmount_receipt_workspace(config, lfs, receipt, discard=discard_mount, commit_prefix="T3 worktree recovery snapshot", mounts_provider=mounts_provider)
    receipt.update({k: None for k in ("workspace", "workspaceName", "workspaceId", "mountSource", "listedAt")})
    if os.path.lexists(root):
        st = os.lstat(root)
        if not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode) and mnt_mod.directory_is_empty(root):
            mnt_mod.safe_rmdir(root, receipt.get("directory") if mnt_mod.dir_identity(root) == receipt.get("directory") else None)
        elif allow_nonempty_root:
            cfg_mod.log("warn", f"preserving non-empty or non-directory path {root} during create rollback")
        else:
            raise AppError(f"mountpoint {root} is not an empty real directory during recovery")
    if (admin := receipt.get("gitAdmin")) and os.path.isdir(admin):
        try:
            git_mod.validate_admin(config["repoRoot"], admin)
            git_mod.unlock_admin(admin)
        except Exception as exc:
            cfg_mod.log("warn", f"could not unlock git admin during recovery: {exc}")

def cleanup_create_failure(config: dict[str, Any], lfs: Any, receipt: dict[str, Any] | None, *, branch_created: bool, git_branch_created: bool = False, git_admin_created: bool = False, external_dirs_created: bool = False, error: str, mounts_provider: MountsProvider | None = None) -> None:
    """Safely roll back a failed create/fork attempt without leaving orphaned mounts, branches, or APFS dirs."""
    if receipt is None:
        return
    receipt.update({"phase": "create_failed", "lastError": error, "failedAt": cfg_mod.utc_now()})
    unmounted_ok = False
    try:
        _cleanup_receipt_for_retry(config, lfs, receipt, discard_mount=branch_created, allow_nonempty_root=True, mounts_provider=mounts_provider)
        unmounted_ok = not _is_mounted(receipt["root"], mounts_provider)
    except Exception as exc:
        receipt["lastError"] += f"; cleanup incomplete: {exc}"
        cfg_mod.log("error", f"create failure cleanup incomplete for {receipt['root']}: {exc}")
    git_ok = not (git_branch_created or git_admin_created) or unmounted_ok
    if git_ok and (git_branch_created or git_admin_created):
        repo, admin_removed = config["repoRoot"], not git_admin_created
        if git_admin_created and isinstance(admin := receipt.get("gitAdmin"), str) and admin:
            try:
                if os.path.isdir(admin):
                    git_mod.validate_admin(repo, admin)
                    git_mod.unlock_admin(admin)
                    mnt_mod.rmtree_readonly_quiet(admin)
                admin_removed, receipt["gitAdmin"], receipt["adminLocked"] = True, None, False
            except Exception as exc:
                git_ok = False
                receipt["lastError"] += f"; git admin cleanup failed: {exc}"
                cfg_mod.log("warn", f"could not remove new git admin {admin}: {exc}")
        if git_branch_created and isinstance(br := receipt.get("gitBranch"), str) and br:
            if not admin_removed:
                git_ok = False
            else:
                try:
                    if git_mod.run_git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{br}"], check=False).returncode == 0:
                        git_mod.run_git(repo, ["update-ref", "-d", f"refs/heads/{br}"])
                    receipt["gitBranch"] = None
                except Exception as exc:
                    git_ok = False
                    receipt["lastError"] += f"; git branch cleanup failed: {exc}"
                    cfg_mod.log("warn", f"could not remove new git branch {br}: {exc}")
    branch_removed = not branch_created
    if branch_created:
        if unmounted_ok and git_ok:
            removed, rm_err = _branch_remove_with_retry(lfs, config["lfsProject"], receipt["lfsBranch"], expected_id=receipt.get("lfsBranchId"))
            if removed:
                branch_removed = True
                receipt.pop("cleanupPendingBranch", None)
            else:
                receipt["cleanupPendingBranch"] = True
                receipt["lastError"] += f"; branch remove failed: {rm_err}"
                cfg_mod.log("warn", f"could not remove newly forked branch {receipt['lfsBranch']}: {rm_err}")
        else:
            receipt["cleanupPendingBranch"] = True
    ext_ok = True
    if (branch_created or external_dirs_created) and unmounted_ok:
        try:
            ext_mod.cleanup_external_dirs(config, receipt)
        except Exception as exc:
            ext_ok = False
            receipt["lastError"] += f"; external dir cleanup failed: {exc}"
            cfg_mod.log("warn", f"could not clean external dirs after create failure: {exc}")
    try:
        if branch_created and unmounted_ok and git_ok and branch_removed and ext_ok:
            cfg_mod.forget_receipt(config, receipt)
        else:
            cfg_mod.save_receipt(config, receipt)
    except Exception:
        pass

def _wire_and_mount_worktree(config: dict[str, Any], lfs: Any, receipt: dict[str, Any], *, branch_name: str, branch_exists: bool, start_ref: str | None, start_commit: str, context: str, pointer_msg: str, verify_git_checkout: bool, ext_dirs: list[str], seed_sources: dict[str, str] | None = None, mounts_provider: MountsProvider | None = None, last_snapshot_commit: str | None = None, flags: dict[str, bool] | None = None) -> tuple[str, bool, str, list[dict[str, Any]]]:
    root, root_id, repo, project, lfs_branch = receipt["root"], receipt["id"], config["repoRoot"], receipt["lfsProject"], receipt["lfsBranch"]
    admin, admin_created = git_mod.ensure_git_admin(config, root, branch_name, None if branch_exists else start_ref)
    if flags is not None:
        flags["gitAdminCreated"], flags["gitBranchCreated"] = admin_created, not branch_exists
    receipt["gitAdmin"], receipt["gitBranch"] = admin, branch_name; cfg_mod.save_receipt(config, receipt)
    for row in lfs_mod.get_inventory(lfs).rows:
        if (row.get("branch") == lfs_branch and row.get("path") != root) or (row.get("path") == root and row.get("branch") != lfs_branch):
            raise AppError(f"conflicting LayerFS workspace mount for {root}/{lfs_branch}: {row}")
    if _read_text(lfs.file_read(project, lfs_branch, "/.git")) != (desired := f"gitdir: {admin}\n"):
        lfs.file_write(project, lfs_branch, "/.git", desired, pointer_msg)
    receipt["directory"] = _prepare_mountpoint(root, receipt.get("directory"), mounts_provider)
    ws_name = f"wt-{root_id}-{cfg_mod.nonce(3)}"
    receipt.update({"phase": "mounting", "workspaceName": ws_name, "workspace": f"host:{ws_name}", "workspaceId": None, "mountSource": None, "listedAt": None, "adminLocked": True}); cfg_mod.save_receipt(config, receipt)
    workspace, _ws_id, row, extra = _mount_and_bind(config, lfs, project, lfs_branch, root, ws_name, mounts_provider=mounts_provider, on_mounted=lambda _w, wid: (receipt.__setitem__("workspaceId", wid), cfg_mod.save_receipt(config, receipt)))
    now = cfg_mod.utc_now()
    receipt.pop("cleanupPendingBranch", None)
    receipt.update({"phase": "mounted", "mountSource": extra.get("mountSource"), "listedAt": row.get("mounted_at"), "mountedAt": now, "lastSnapshotGitHead": start_commit, "lastError": None, **({"lastSnapshotCommit": last_snapshot_commit, "lastSnapshotAt": now} if last_snapshot_commit is not None else {})})
    cfg_mod.save_receipt(config, receipt)
    if verify_git_checkout:
        hp = git_mod.run_git(root, ["symbolic-ref", "--short", "HEAD"], check=False)
        if hp.returncode == 0 and (hb := hp.stdout.decode("utf-8", "replace").strip()) != branch_name: raise AppError(f"mounted worktree is on branch {hb!r}, expected {branch_name!r}")
        if hp.returncode != 0 and git_mod.run_git(root, ["rev-parse", "--verify", "HEAD"], check=False).returncode != 0: raise AppError(f"mounted worktree has no valid HEAD at {root}")
        if cfg_mod.real(git_mod.git_stdout(root, ["rev-parse", "--path-format=absolute", "--git-common-dir"])) != git_mod.git_common_dir(repo): raise AppError(f"mounted worktree common dir mismatch at {root}")
    ext_links = (git_mod.sync_managed_excludes(repo, ext_dirs), _sync_external_links(context, config, receipt, seed_sources=seed_sources))[1] if ext_dirs else []
    git_mod.refresh_worktree_index(root); git_mod.unlock_admin(admin); receipt["adminLocked"] = False; cfg_mod.save_receipt(config, receipt)
    return admin, admin_created, workspace, ext_links

def _resolve_baseline_seed(config: dict[str, Any], lfs: Any, project: str, base_commit: str, provider: BaselineProvider | None) -> tuple[str, BaselineSeed | None, dict[str, str]]:
    if provider is None: return "main", None, {}
    try: seed = provider.resolve_for_create(config, base_commit)
    except Exception as exc: cfg_mod.log("warn", f"baseline provider failed for {config['repoRoot']}; falling back to main: {exc}"); return "main", None, {}
    if seed is not None and seed.kind == "layerfs_branch":
        bbr = lfs.branch_get(project, seed.branch) if seed.branch else None
        if bbr is not None and (not seed.branch_id or bbr.get("id") == seed.branch_id): return str(seed.branch), seed, {}
        cfg_mod.log("warn", f"baseline branch {seed.branch!r} missing or id mismatch; falling back to main")
    elif seed is not None and seed.kind == "apfs_dir":
        seeds = {rel: src for rel, src in seed.external_seeds.items() if isinstance(src, str) and os.path.isdir(src) and not os.path.islink(src)}
        for rel in set(seed.external_seeds) - set(seeds): cfg_mod.log("warn", f"APFS baseline seed for {rel!r} missing/invalid; skipping")
        return "main", (seed if seeds else None), seeds
    return "main", None, {}

def create_layout(config: dict[str, Any], lfs: Any, root_input: str, branch: str, start_ref: str | None = None, *, task_root: str | None = None, task_project_path: str | None = None, baseline_provider: BaselineProvider | None = None, mounts_provider: MountsProvider | None = None, sync_runner: SyncRunner | None = None) -> dict[str, Any]:
    """Create or idempotently verify a LayerFS worktree checkout."""
    root, t_root, t_proj = cfg_mod.norm_abs(root_input), cfg_mod.norm_abs(task_root or root_input), cfg_mod.norm_abs(task_project_path or root_input)
    if not (branch_name := str(branch or "").strip()) or not isinstance(repo := config.get("repoRoot"), str) or not os.path.isdir(repo):
        raise AppError(f"invalid branch or missing repository: branch={branch!r}, repo={config.get('repoRoot')!r}")
    base_commit = git_mod.resolve_commit(repo, config.get("baseRef") or "main")
    _git_tree_entries(repo, base_commit, reject_unsupported=True)
    home, paths, root_id = _require_identity(config, lfs), cfg_mod.config_paths(config), cfg_mod.path_id(root)
    cfg_mod.init_logging(paths)
    receipt: dict[str, Any] | None = None
    flags = {"branchCreated": False, "gitBranchCreated": False, "gitAdminCreated": False, "externalDirsCreated": False}

    with _worktree_locks(paths, config, root_id, "create"):
        git_mod.cleanup_stale_layout_admins(config, repo, paths)
        if (receipt := cfg_mod.load_receipt(config, root)) is not None:
            cfg_mod.validate_receipt(receipt, config, home)
        branch_exists, resolved_start_ref, start_commit = _resolve_refs_for_create(config, branch_name, start_ref)
        if start_commit != base_commit:
            _git_tree_entries(repo, start_commit, reject_unsupported=True)
        project = config["lfsProject"]
        if receipt is not None and receipt.get("phase") == "mounted":
            if lfs_mod.receipt_is_healthy(config, lfs, receipt, lfs_mod.get_inventory(lfs), _mounts(mounts_provider)):
                updates = {k: v for k, v in (("gitBranch", git_mod.read_admin_head_branch(receipt.get("gitAdmin"))), ("taskRoot", t_root), ("taskProjectPath", t_proj)) if v and receipt.get(k) != v}
                ext_links = _sync_external_links("create(already-mounted)", config, receipt)
                if updates:
                    receipt.update(updates)
                    cfg_mod.save_receipt(config, receipt)
                return {"status": "already-mounted", "root": root, "branch": receipt.get("gitBranch") or branch_name, "workspace": receipt["workspace"], "lfsBranch": receipt["lfsBranch"], "externalLinks": ext_links, "branchCreated": False}
            if os.path.lexists(root) and not (os.path.isdir(root) and not os.path.islink(root) and mnt_mod.directory_is_empty(root)):
                raise AppError(f"worktree path {root} exists without its LayerFS mount; refusing to overwrite")
            _cleanup_receipt_for_retry(config, lfs, receipt, mounts_provider=mounts_provider)
        elif receipt is not None:
            _cleanup_receipt_for_retry(config, lfs, receipt, mounts_provider=mounts_provider)
            if receipt.get("phase") == "create_failed" and receipt.get("cleanupPendingBranch"):
                removed, rm_err = _branch_remove_with_retry(lfs, project, receipt["lfsBranch"], expected_id=receipt.get("lfsBranchId"))
                if not removed:
                    raise AppError(
                        f"cannot clean up previous failed LayerFS branch {project}/{receipt['lfsBranch']}: {rm_err}"
                    )
                receipt.pop("cleanupPendingBranch", None)
            receipt["phase"] = "preparing"
            cfg_mod.save_receipt(config, receipt)

        _validate_target_mountpoint(root, mounts_provider)

        base_branch = f"t3-{root_id}"
        if receipt is not None:
            lfs_branch = receipt["lfsBranch"]
            lfs_br = lfs.branch_get(project, lfs_branch)
        else:
            found_live = _find_live_branch(config, lfs, root, admin=git_mod.find_worktree_admin(repo, root))
            lfs_branch, lfs_br = found_live if found_live is not None else (base_branch, lfs.branch_get(project, base_branch))
        if lfs_br is not None and not branch_exists:
            raise AppError(f"refusing to create new git branch {branch_name!r} at {root}: LayerFS branch {project}/{lfs_branch} already exists")

        try:
            sync_main_locked(config, lfs, mounts_provider=mounts_provider, sync_runner=sync_runner)
            meta = load_meta(config)
            if receipt is None:
                receipt = _new_receipt(config, root, root_id, home, lfs_branch=lfs_branch, task_root=t_root, task_project_path=t_proj, git_branch=branch_name)
            else:
                receipt.update({"home": home, "taskRoot": t_root, "taskProjectPath": t_proj, "gitBranch": branch_name, "externalDirs": list(config["externalDirs"])})
            from_branch, baseline_seed, apfs_seeds = _resolve_baseline_seed(config, lfs, project, str(meta.get("gitCommit") or base_commit), baseline_provider) if lfs_br is None else ("main", None, {})
            if lfs_br is None:
                lfs_branch, lfs_br = _fork_worktree_branch(config, lfs, root_id, receipt, preferred=lfs_branch, from_branch=from_branch)
                flags["branchCreated"] = True
            elif receipt.get("lfsBranchId") and lfs_br.get("id") and lfs_br.get("id") != receipt["lfsBranchId"]:
                raise AppError(f"LayerFS branch instance changed for {lfs_branch}")
            receipt["lfsBranch"] = lfs_branch
            receipt["lfsBranchId"] = lfs_br.get("id")
            if baseline_seed is not None:
                receipt["baselineSource"] = {"kind": baseline_seed.kind, "branch": baseline_seed.branch, "gitCommit": baseline_seed.git_commit}
            cfg_mod.save_receipt(config, receipt)
            if flags["branchCreated"]:
                if baseline_seed is not None and baseline_seed.kind == "layerfs_branch":
                    if start_commit != baseline_seed.git_commit:
                        sync_branch_tree(config, lfs, receipt, start_commit, target_label=resolved_start_ref or branch_name, baseline={"branch": baseline_seed.branch, "gitCommit": baseline_seed.git_commit, "maxMtimeNs": int(baseline_seed.max_mtime_ns)}, mounts_provider=mounts_provider, sync_runner=sync_runner)
                elif start_commit != meta.get("gitCommit"):
                    sync_branch_tree(config, lfs, receipt, start_commit, target_label=resolved_start_ref or branch_name, mounts_provider=mounts_provider, sync_runner=sync_runner)
            flags["externalDirsCreated"] = bool(config["externalDirs"])
            admin, _ac, workspace, ext_links = _wire_and_mount_worktree(config, lfs, receipt, branch_name=branch_name, branch_exists=branch_exists, start_ref=resolved_start_ref, start_commit=start_commit, context="create", pointer_msg="t3 worktree pointer", verify_git_checkout=True, ext_dirs=list(config["externalDirs"]), seed_sources=apfs_seeds, mounts_provider=mounts_provider, flags=flags)
            cfg_mod.log("create", f"mounted {workspace} ({lfs_branch}) at {root} on branch {branch_name}")
            return {"status": "mounted", "root": root, "branch": branch_name, "workspace": workspace, "lfsBranch": lfs_branch, "admin": admin, "externalLinks": ext_links, "branchCreated": flags["branchCreated"], "gitBranchCreated": flags["gitBranchCreated"], "gitAdminCreated": flags["gitAdminCreated"]}
        except BaseException as exc:
            cfg_mod.log("error", f"create failed for {root} (branch {branch_name}): {exc}")
            with contextlib.suppress(Exception):
                setattr(exc, "_t3_lfs_logged", True)
            cleanup_create_failure(config, lfs, receipt, branch_created=flags["branchCreated"], git_branch_created=flags["gitBranchCreated"], git_admin_created=flags["gitAdminCreated"], external_dirs_created=flags["externalDirsCreated"], error=str(exc), mounts_provider=mounts_provider)
            raise

def create_layout_plan(plan: dict[str, Any], *, baseline_provider: BaselineProvider | None = None, lfs_factory: Callable[[dict[str, Any]], Any] = lfs_mod.LayerFS, mounts_provider: MountsProvider | None = None, sync_runner: SyncRunner | None = None) -> dict[str, Any]:
    """Create all worktrees in a single- or multi-repo plan, rolling back on failure."""
    if not (branch := str(plan.get("branch") or "").strip()):
        raise AppError("layout plan requires branch")
    with _layout_plan_lock(plan, "create") as (targets, task_root, task_project):
        task_root_existed, completed = os.path.lexists(task_root), []
        try:
            for t in targets:
                client = lfs_factory(t["config"])
                res = create_layout(t["config"], client, t["worktreePath"], branch, t.get("startRef"), task_root=task_root, task_project_path=task_project, baseline_provider=baseline_provider, mounts_provider=mounts_provider, sync_runner=sync_runner)
                completed.append((t, client, res))
            if not any(cfg_mod.norm_abs(t["worktreePath"]) == task_project for t in targets):
                if os.path.lexists(task_project) and (stat.S_ISLNK((st := os.lstat(task_project)).st_mode) or not stat.S_ISDIR(st.st_mode)):
                    raise AppError(f"project folder path {task_project} is not a real directory")
                os.makedirs(task_project, exist_ok=True)
            strip = ("branchCreated", "gitBranchCreated", "gitAdminCreated")
            if len(targets) == 1:
                return {k: v for k, v in completed[0][2].items() if k not in strip}
            results = [{**{k: v for k, v in res.items() if k not in strip}, "repositoryPath": t.get("repositoryPath") or t["config"]["repoRoot"]} for t, _c, res in completed]
            return {"status": "already-mounted" if all(r.get("status") == "already-mounted" for r in results) else "mounted", "root": task_root, "projectPath": task_project, "branch": branch, "repositories": results}
        except BaseException as exc:
            for t, client, res in reversed(completed):
                if res.get("status") != "already-mounted" and (rec := cfg_mod.load_receipt(t["config"], t["worktreePath"])) is not None:
                    try:
                        cleanup_create_failure(t["config"], client, rec, branch_created=bool(res.get("branchCreated")), git_branch_created=bool(res.get("gitBranchCreated")), git_admin_created=bool(res.get("gitAdminCreated")), external_dirs_created=bool(t["config"].get("externalDirs")), error=f"multi-repository create rollback: {exc}", mounts_provider=mounts_provider)
                    except Exception as rb_exc:
                        cfg_mod.log("error", f"rollback failed for {t['worktreePath']}: {rb_exc}")
            if not task_root_existed:
                cleanup_empty_layout_dirs(task_root, task_project, [t["worktreePath"] for t in targets], mounts_provider=mounts_provider)
            raise

def cleanup_empty_layout_dirs(task_root: str, task_project_path: str, target_paths: Iterable[str], *, mounts_provider: MountsProvider | None = None) -> None:
    """Remove only empty real directories left inside a T3 task folder."""
    t_root, cands = cfg_mod.norm_abs(task_root), {cfg_mod.norm_abs(task_root)}
    for start in (task_project_path, *target_paths):
        cur = cfg_mod.norm_abs(start)
        while cfg_mod.path_is_within(t_root, cur):
            cands.add(cur)
            if cur == t_root or (parent := os.path.dirname(cur)) == cur: break
            cur = parent
    for cand in sorted(cands, key=lambda v: len(Path(v).parts), reverse=True):
        if os.path.lexists(cand):
            try:
                st = os.lstat(cand)
                if not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode) and not _is_mounted(cand, mounts_provider) and mnt_mod.directory_is_empty(cand): os.rmdir(cand)
            except OSError: continue

def remove_layout_root(config: dict[str, Any], lfs: Any, root_input: str, *, keep_branch: bool | None = None, mounts_provider: MountsProvider | None = None) -> dict[str, Any]:
    """Unmount and clean up a managed worktree (default: --discard + branch_remove + external dirs)."""
    root, home, paths = cfg_mod.norm_abs(root_input), _require_identity(config, lfs), cfg_mod.config_paths(config)
    cfg_mod.init_logging(paths)
    effective_keep = config["keepBranchOnRemove"] if keep_branch is None else bool(keep_branch)
    with _worktree_locks(paths, config, cfg_mod.path_id(root), "remove"):
        if (receipt := cfg_mod.load_receipt(config, root)) is None:
            cleaned_admin = False
            if (admin := git_mod.find_worktree_admin(config["repoRoot"], root)) is not None:
                try:
                    git_mod.validate_admin(config["repoRoot"], admin)
                    if git_mod.read_admin_lock_reason(admin) in (cfg_mod.ADMIN_LOCK_SETTLED, cfg_mod.ADMIN_LOCK_CREATE):
                        git_mod.unlock_admin(admin); git_mod.run_git(config["repoRoot"], ["worktree", "prune"], check=False)
                        if os.path.isdir(admin) and (not os.path.lexists(root) or mnt_mod.directory_is_empty(root)): mnt_mod.rmtree_readonly_quiet(admin)
                        cleaned_admin = True
                except Exception as exc: cfg_mod.log("warn", f"git admin cleanup skipped for {root}: {exc}")
            return {"status": "absent", "root": root, **({"cleanedAdmin": True} if cleaned_admin else {})}
        cfg_mod.validate_receipt(receipt, config, home)
        prev_phase = receipt.get("phase") or "mounted"
        branch_removed, unmount_complete = False, (prev_phase == "removing_root" and not _is_mounted(root, mounts_provider))
        try:
            if prev_phase in ("preparing", "failed", "create_failed", "syncing_branch"):
                _cleanup_receipt_for_retry(config, lfs, receipt, discard_mount=not effective_keep, mounts_provider=mounts_provider)
            else:
                if os.path.lexists(root) and (stat.S_ISLNK((st := os.lstat(root)).st_mode) or not stat.S_ISDIR(st.st_mode)):
                    raise AppError(f"mountpoint {root} is not a real directory")
                _unmount_receipt_workspace(config, lfs, receipt, discard=not effective_keep, commit_before=effective_keep, mounts_provider=mounts_provider)
            unmount_complete = True
            receipt["phase"] = "removing_root"
            cfg_mod.save_receipt(config, receipt)
            if not effective_keep:
                if lfs.branch_get(receipt["lfsProject"], receipt["lfsBranch"]) is not None:
                    removed_ok, rm_err = _branch_remove_with_retry(lfs, receipt["lfsProject"], receipt["lfsBranch"], expected_id=receipt.get("lfsBranchId"), operator=config.get("caller"))
                    if not removed_ok:
                        raise AppError(f"could not remove LayerFS branch {receipt['lfsProject']}/{receipt['lfsBranch']}: {rm_err}")
                    branch_removed = True
                branch_removed = bool(_remove_orphan_branches(config, lfs, receipt)) or branch_removed
            ext_removed = ext_mod.cleanup_external_dirs(config, receipt)
            if os.path.lexists(root):
                if not mnt_mod.directory_is_empty(root):
                    raise AppError(f"mountpoint {root} is not empty after unmount")
                mnt_mod.safe_rmdir(root, receipt.get("directory"))
            if (admin := receipt.get("gitAdmin")) and os.path.isdir(admin):
                try:
                    git_mod.validate_admin(config["repoRoot"], admin)
                    git_mod.unlock_admin(admin)
                except Exception as exc:
                    cfg_mod.log("warn", f"git admin unlock skipped for {root}: {exc}")
            git_mod.run_git(config["repoRoot"], ["worktree", "prune"], check=False)
            if admin and os.path.isdir(admin) and not os.path.lexists(root):
                mnt_mod.rmtree_readonly_quiet(admin)
            cfg_mod.forget_receipt(config, receipt)
            cfg_mod.log("remove", f"removed {root} (branchRemoved={branch_removed}, externalDirsRemoved={ext_removed})")
            return {"status": "removed", "root": root, "workspace": receipt.get("workspace"), "lfsBranch": receipt["lfsBranch"], "branchRemoved": branch_removed, "branchKept": not branch_removed, "externalDirsRemoved": ext_removed}
        except BaseException as exc:
            try:
                receipt.update({"phase": "removing_root" if unmount_complete else prev_phase, "lastError": str(exc)})
                cfg_mod.save_receipt(config, receipt)
            except Exception:
                pass
            raise

def remove_layout_plan(plan: dict[str, Any], *, keep_branch: bool | None = None, lfs_factory: Callable[[dict[str, Any]], Any] = lfs_mod.LayerFS, mounts_provider: MountsProvider | None = None) -> dict[str, Any]:
    """Remove every worktree in a layout plan (children first) and clean empty parent dirs."""
    with _layout_plan_lock(plan, "remove", reverse=True) as (targets, task_root, task_project):
        results = [{**remove_layout_root(t["config"], lfs_factory(t["config"]), t["worktreePath"], keep_branch=keep_branch, mounts_provider=mounts_provider), "repositoryPath": t.get("repositoryPath") or t["config"]["repoRoot"]} for t in targets]
        cleanup_empty_layout_dirs(task_root, task_project, [t["worktreePath"] for t in targets], mounts_provider=mounts_provider)
    if len(targets) == 1 and task_root == task_project == cfg_mod.norm_abs(targets[0]["worktreePath"]):
        return {k: v for k, v in results[0].items() if k != "repositoryPath"}
    return {"status": "removed" if any(r.get("status") == "removed" for r in results) else "absent", "root": task_root, "projectPath": task_project, "repositories": results}

# ---------------------------------------------------------------------------
# Settle, manual snapshot (Option 2: commit only), and user Actions
# ---------------------------------------------------------------------------

def _require_mounted_receipt(config: dict[str, Any], lfs: Any, root: str, home: str, action: str, mp: MountsProvider | None) -> dict[str, Any]:
    if (receipt := cfg_mod.load_receipt(config, root)) is None: raise AppError(f"no LayerFS receipt for {root}")
    cfg_mod.validate_receipt(receipt, config, home)
    if receipt.get("phase") != "mounted" or not receipt.get("workspace") or not receipt.get("workspaceId"):
        raise AppError(f"cannot {action} {root}: worktree is not mounted (phase={receipt.get('phase')})")
    lfs_mod.validate_workspace_identity(lfs_mod.get_inventory(lfs), workspace=receipt["workspace"], workspace_id=receipt["workspaceId"], path=root, branch=receipt["lfsBranch"], project=receipt["lfsProject"], require_live=True)
    if receipt.get("mountSource") and _mount_source(root, mp) != receipt["mountSource"]:
        raise AppError(f"cannot {action} {root}: OS mount identity differs")
    return receipt

def _snapshot_worktree(config: dict[str, Any], lfs: Any, path_arg: str | None, *, action: str, message_prefix: str, mounts_provider: MountsProvider | None = None, allow_maintenance: bool = False) -> dict[str, Any]:
    root, _ = _resolve_receipt_for_path(config, _default_path(path_arg))
    home, paths = _require_identity(config, lfs), cfg_mod.config_paths(config)
    with _worktree_locks(paths, config, cfg_mod.path_id(root), action, with_project=False, allow_maintenance=allow_maintenance):
        if cfg_mod.load_receipt(config, root) is None: return {"status": "skipped", "root": root}
        receipt = _require_mounted_receipt(config, lfs, root, home, action, mounts_provider)
        ws, ws_id = receipt["workspace"], receipt["workspaceId"]
        head_sha, cur_branch = _read_worktree_head(root, receipt.get("gitAdmin")); snap_at = cfg_mod.utc_now()
        msg = " ".join([message_prefix, *(p for p in (cur_branch or receipt.get("gitBranch"), f"gitHead={head_sha}" if head_sha else None, snap_at) if p)])
        out = _workspace_commit_with_retry(config, lfs, workspace=ws, workspace_id=ws_id, path=root, branch=receipt["lfsBranch"], project=receipt["lfsProject"], message=msg)
        ext_links = _sync_external_links(action, config, receipt)
        receipt.update({"lastSnapshotCommit": out.get("commit"), "lastSnapshotAt": snap_at, **({"lastSnapshotGitHead": head_sha} if head_sha else {}), **({"gitBranch": cur_branch} if cur_branch else {})})
        cfg_mod.save_receipt(config, receipt); cfg_mod.log(action, f"committed {ws} for {root}: {out.get('commit') or 'unchanged'}")
        return {"status": "snapshotted", "root": root, "workspace": ws, "commit": out.get("commit"), "unchanged": bool(out.get("unchanged")), "gitHead": head_sha, "externalLinks": ext_links}

def settle_layout(config: dict[str, Any], lfs: Any, path_arg: str | None = None, *, mounts_provider: MountsProvider | None = None) -> dict[str, Any]:
    return _snapshot_worktree(config, lfs, path_arg, action="settle", message_prefix="T3 settle snapshot", mounts_provider=mounts_provider)

def snapshot_layout(config: dict[str, Any], lfs: Any, path_arg: str | None = None, *, message_prefix: str = "T3 manual snapshot", mounts_provider: MountsProvider | None = None, allow_maintenance: bool = False) -> dict[str, Any]:
    return _snapshot_worktree(config, lfs, path_arg, action="snapshot", message_prefix=message_prefix, mounts_provider=mounts_provider, allow_maintenance=allow_maintenance)

def _multi_snapshot(path_arg: str | None, *, action: str, single_fn: Callable[..., dict[str, Any]], paths: cfg_mod.Paths | None = None, lfs_factory: Callable[[dict[str, Any]], Any] = lfs_mod.LayerFS, mounts_provider: MountsProvider | None = None) -> dict[str, Any]:
    configs, rpaths = cfg_mod.all_configs(paths=paths); by_repo = {cfg_mod.real(c["repoRoot"]): c for c in configs if c.get("repoRoot")}
    all_entries = [(cfg, lfs_factory(cfg), rec) for f in sorted(rpaths.receipts.glob("*.json")) if isinstance(rec := cfg_mod.read_json(f), dict) and (cfg := by_repo.get(cfg_mod.real(rec.get("repoRoot") or ""))) is not None]
    target = cfg_mod.norm_abs(_default_path(path_arg))
    entries = [e for e in all_entries if cfg_mod.receipt_task_project_path(e[2]) == target or cfg_mod.receipt_task_root(e[2]) == target] or [e for e in all_entries if cfg_mod.norm_abs(e[2].get("root") or "") == target]
    if not entries:
        try: top = cfg_mod.norm_abs(git_mod.git_stdout(target, ["rev-parse", "--show-toplevel"])); entries = [e for e in all_entries if cfg_mod.norm_abs(e[2].get("root") or "") == top]
        except Exception: entries = []
    cfg_mod.init_logging(rpaths); cfg_mod.require_no_maintenance(rpaths, action)
    if not entries: return {"status": "skipped", "root": target}
    mnt_mod.reject_nested_layout_items([e[2] for e in entries], context=action)
    entries.sort(key=lambda e: (len(Path(e[2]["root"]).parts), e[2]["root"]))
    results = [single_fn(cfg, client, rec["root"], mounts_provider=mounts_provider) for cfg, client, rec in entries]
    if len(results) == 1: return results[0]
    status = "snapshotted" if all(r.get("status") == "snapshotted" for r in results) else ("skipped" if all(r.get("status") == "skipped" for r in results) else "partial")
    return {"status": status, "root": cfg_mod.receipt_task_project_path(entries[0][2]), "results": results}

def settle_layouts(path_arg: str | None = None, *, paths: cfg_mod.Paths | None = None, lfs_factory: Callable[[dict[str, Any]], Any] = lfs_mod.LayerFS, mounts_provider: MountsProvider | None = None) -> dict[str, Any]:
    return _multi_snapshot(path_arg, action="settle", single_fn=settle_layout, paths=paths, lfs_factory=lfs_factory, mounts_provider=mounts_provider)

def snapshot_layouts(path_arg: str | None = None, *, paths: cfg_mod.Paths | None = None, lfs_factory: Callable[[dict[str, Any]], Any] = lfs_mod.LayerFS, mounts_provider: MountsProvider | None = None) -> dict[str, Any]:
    return _multi_snapshot(path_arg, action="snapshot", single_fn=snapshot_layout, paths=paths, lfs_factory=lfs_factory, mounts_provider=mounts_provider)

def history_layout(config: dict[str, Any], lfs: Any, path_arg: str | None = None, *, limit: int = 30) -> dict[str, Any]:
    """Return LayerFS commit history for the worktree's current branch."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1: raise AppError(f"invalid history limit: {limit!r}")
    root, receipt = _resolve_receipt_for_path(config, _default_path(path_arg))
    if receipt is None: raise AppError(f"no LayerFS receipt for {root}")
    cfg_mod.validate_receipt(receipt, config, _require_identity(config, lfs))
    out = lfs.commit_list(receipt["lfsProject"], receipt["lfsBranch"], limit=limit)
    return {"status": "ok", "root": root, "lfsProject": receipt["lfsProject"], "lfsBranch": receipt["lfsBranch"], "workspace": receipt.get("workspace"), "commits": list(out.get("items") or []), "nextCursor": out.get("next_cursor")}

def _record_orphan_branch(receipt: dict[str, Any], branch: str, branch_id: str | None) -> bool:
    lid, active = receipt.get("id"), receipt.get("lfsBranch")
    if not isinstance(lid, str) or branch in ("main", active) or not cfg_mod.valid_receipt_lfs_branch(branch, lid): return False
    items = [dict(x) for x in (receipt.get("orphanBranches") or []) if isinstance(x, dict) and isinstance(x.get("branch"), str) and x["branch"] != active]
    if (existing := next((e for e in items if e["branch"] == branch), None)) is None:
        items.append({"branch": branch, "id": branch_id})
    elif branch_id and not existing.get("id"):
        existing["id"] = branch_id
    receipt["orphanBranches"] = items
    return True
def _remove_orphan_branches(config: dict[str, Any], lfs: Any, receipt: dict[str, Any]) -> list[str]:
    if not isinstance(raw := receipt.get("orphanBranches"), list) or not raw: return []
    lid, project, active = receipt.get("id"), receipt["lfsProject"], receipt.get("lfsBranch")
    removed, remaining, errors, seen = [], [], [], set()
    for item in raw:
        branch, bid = (item.get("branch"), item.get("id")) if isinstance(item, dict) else (item if isinstance(item, str) else None, None)
        if not isinstance(lid, str) or not isinstance(branch, str) or branch == "main" or not cfg_mod.valid_receipt_lfs_branch(branch, lid):
            cfg_mod.log("warn", f"skipping unmanaged orphan branch entry {item!r} for {receipt['root']}")
            continue
        if branch == active or branch in seen: continue
        seen.add(branch)
        ok, err = _branch_remove_with_retry(lfs, project, branch, expected_id=bid, operator=config.get("caller"))
        if ok: removed.append(branch)
        else:
            remaining.append({"branch": branch, "id": bid})
            errors.append(f"{branch}: {err}")
    if remaining:
        receipt["orphanBranches"] = remaining
        cfg_mod.save_receipt(config, receipt)
        raise AppError(f"could not remove orphan LayerFS branches for {receipt['root']}: {'; '.join(errors)}")
    receipt.pop("orphanBranches", None)
    return removed
def _probe_rollback_state(lfs: Any, root: str, mounts_provider: MountsProvider | None, *, max_attempts: int = 3) -> tuple[Any | None, bool | None]:
    inv: Any | None = None
    for attempt in range(max_attempts):
        try:
            inv = lfs_mod.get_inventory(lfs)
            break
        except Exception as inv_exc:
            if attempt + 1 < max_attempts: time.sleep(0.02 * (attempt + 1))
            else: cfg_mod.log("warn", f"restore rollback inventory probe failed for {root}: {inv_exc}")
    try:
        return inv, _is_mounted(root, mounts_provider)
    except Exception as mnt_exc:
        cfg_mod.log("warn", f"restore rollback mount probe failed for {root}: {mnt_exc}")
        return inv, None
def _scan_new_workspaces(inv: Any | None, *, root: str, project: str, target_branch: str, old_ws: str, ws_info: dict[str, str | None], ws_name: str | None, include_fallbacks: bool = True) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for item in ((*inv.rows, *inv.instances) if inv is not None else ()):
        ws = item.get("workspace")
        if not isinstance(ws, str) or not ws or ws == old_ws or ws in found: continue
        row, inst = inv.row_for(ws), inv.instance_for(ws)
        if (at_root := item.get("path") == root) or (item.get("branch") == target_branch and (row is None or row.get("project") == project)):
            found[ws] = {"workspace": ws, "workspaceId": inst.get("id") if isinstance(inst, dict) else None, "listedAt": row.get("mounted_at") if isinstance(row, dict) else None, "branch": (row or inst or item).get("branch") or target_branch, "atRoot": at_root}
    for ws, ws_id in (((ws_info.get("workspace"), ws_info.get("workspaceId")), (f"host:{ws_name}" if ws_name else None, None)) if include_fallbacks else ()):
        if isinstance(ws, str) and ws and ws != old_ws:
            if ws in found:
                found[ws]["workspaceId"] = found[ws].get("workspaceId") or ws_id
            elif inv is None or _ws_present(inv, ws):
                row, inst = (inv.row_for(ws), inv.instance_for(ws)) if inv is not None else (None, None)
                found[ws] = {"workspace": ws, "workspaceId": (inst.get("id") if isinstance(inst, dict) else None) or ws_id, "listedAt": row.get("mounted_at") if isinstance(row, dict) else None, "branch": target_branch, "atRoot": True}
    return list(found.values())
def _rollback_restore_failure(config: dict[str, Any], lfs: Any, receipt: dict[str, Any], *, root: str, root_id: str, project: str, old_branch: str, old_branch_id: str | None, old_ws: str, old_ws_id: str, new_branch: str, new_branch_id: str | None, new_ws_info: dict[str, str | None], discard: bool, exc: BaseException, mounts_provider: MountsProvider | None, new_ws_name: str | None = None, old_unmount_done: bool = False) -> None:
    """Restore original mount or persist honest state, and clean or track orphan branches."""
    inv, mounted_now = _probe_rollback_state(lfs, root, mounts_provider)
    def _save_quiet() -> None:
        with contextlib.suppress(Exception):
            cfg_mod.save_receipt(config, receipt)
    def _pick_live(branch: str, ws_info: dict[str, str | None], ws_name: str | None, allow_inv_none: bool) -> dict[str, Any] | None:
        live = _scan_new_workspaces(inv, root=root, project=project, target_branch=branch, old_ws=old_ws, ws_info=ws_info, ws_name=ws_name, include_fallbacks=False)
        if (cand := next((c for c in live if c.get("atRoot")), live[0] if live else None)) is not None: return cand
        if inv is None and allow_inv_none and mounted_now is True and (fb := ws_info.get("workspace") or (f"host:{ws_name}" if ws_name else None)) and fb != old_ws:
            return {"workspace": fb, "workspaceId": ws_info.get("workspaceId"), "listedAt": None, "branch": branch}
        return None
    def _save_failed_mount(branch: str, branch_id: str | None, ws: str, ws_id: str | None, listed_at: Any, msg: str, *, orphan: tuple[str, str | None] | None = None) -> None:
        mnt_src: dict[str, str] | None = None
        with contextlib.suppress(Exception):
            m = _mounts(mounts_provider).get(cfg_mod.norm_abs(root))
            mnt_src = m if m is not None and mnt_mod.mount_is_layerfs(m) else None
        receipt.update({"lfsBranch": branch, "lfsBranchId": branch_id, "workspaceName": ws[5:] if ws.startswith("host:") else ws, "workspace": ws, "workspaceId": ws_id, "mountSource": mnt_src, "listedAt": listed_at, "phase": "failed", "lastError": msg})
        if orphan is not None: _record_orphan_branch(receipt, orphan[0], orphan[1])
        _save_quiet()
    def _try_unmount(ws: str, ws_id: str | None, branch: str, *, disc: bool, msg: str, label: str) -> None:
        nonlocal inv, mounted_now
        try:
            _workspace_unmount_with_retry(config, lfs, workspace=ws, workspace_id=ws_id, path=root, branch=branch, project=project, discard=disc, commit_on_dirty=not disc, commit_message=msg, mounts_provider=mounts_provider)
        except Exception as um_exc:
            cfg_mod.log("warn", f"restore rollback failed to unmount {label} {ws}: {um_exc}")
        finally:
            inv, mounted_now = _probe_rollback_state(lfs, root, mounts_provider)
    for cand in _scan_new_workspaces(inv, root=root, project=project, target_branch=new_branch, old_ws=old_ws, ws_info=new_ws_info, ws_name=new_ws_name):
        _try_unmount(cand["workspace"], cand.get("workspaceId"), cand.get("branch") or new_branch, disc=True, msg="t3 restore rollback", label="partial new workspace")
    if (surviving := _pick_live(new_branch, new_ws_info, new_ws_name, old_unmount_done)) is not None:
        live_ws, live_branch = surviving["workspace"], surviving.get("branch") or new_branch
        _save_failed_mount(live_branch, new_branch_id if live_branch == new_branch else None, live_ws, surviving.get("workspaceId"), surviving.get("listedAt"), f"restore failed with new workspace {live_ws} still mounted on {live_branch}: {exc}", orphan=(old_branch, old_branch_id))
        return
    removed_new, rm_err = _branch_remove_with_retry(lfs, project, new_branch, expected_id=new_branch_id)
    orphan_recorded = False
    if not removed_new:
        cfg_mod.log("warn", f"restore rollback could not remove orphan branch {project}/{new_branch}: {rm_err}")
        orphan_recorded = _record_orphan_branch(receipt, new_branch, new_branch_id)
    if inv is not None and _ws_present(inv, old_ws) and mounted_now is False:
        _try_unmount(old_ws, old_ws_id, old_branch, disc=bool(discard), msg="T3 pre-restore safety snapshot", label="stale old workspace")
    if (inv is not None and _ws_present(inv, old_ws) and mounted_now is not False) or (inv is None and not old_unmount_done and mounted_now is not False):
        if orphan_recorded: _save_quiet()
        return
    remount_err: str | None = None
    if inv is not None and not _ws_present(inv, old_ws) and mounted_now is False:
        rb_ws_name, rb_ws_info = f"wt-{root_id}-{cfg_mod.nonce(3)}", {"workspace": None, "workspaceId": None}
        try:
            if (admin := receipt.get("gitAdmin")) and _read_text(lfs.file_read(project, old_branch, "/.git")) != (ptr := f"gitdir: {admin}\n"):
                lfs.file_write(project, old_branch, "/.git", ptr, "t3 restore rollback worktree pointer")
            _prepare_mountpoint(root, receipt.get("directory"), mounts_provider)
            rb_ws, rb_ws_id, rb_row, rb_extra = _mount_and_bind(config, lfs, project, old_branch, root, rb_ws_name, mounts_provider=mounts_provider, on_mounted=lambda w, wid: rb_ws_info.update({"workspace": w, "workspaceId": wid}))
            receipt.update({"lfsBranch": old_branch, "lfsBranchId": old_branch_id, "workspaceName": rb_ws_name, "workspace": rb_ws, "workspaceId": rb_ws_id, "mountSource": rb_extra.get("mountSource"), "listedAt": rb_row.get("mounted_at"), "mountedAt": cfg_mod.utc_now(), "phase": "mounted", "lastError": None})
            cfg_mod.save_receipt(config, receipt)
            try:
                _sync_external_links("restore-rollback", config, receipt)
                git_mod.refresh_worktree_index(root)
            except Exception as post_exc:
                cfg_mod.log("warn", f"restore rollback post-mount refresh warning for {root}: {post_exc}")
            cfg_mod.log("warn", f"restore failed ({exc}); rolled back {root} to {old_branch} ({rb_ws})")
            return
        except Exception as rb_exc:
            remount_err = str(rb_exc)
            cfg_mod.log("error", f"restore rollback remount of {old_branch} failed for {root}: {rb_exc}")
            inv, mounted_now = _probe_rollback_state(lfs, root, mounts_provider)
            if (rb_cand := _pick_live(old_branch, rb_ws_info, rb_ws_name, True)) is not None:
                _save_failed_mount(old_branch, old_branch_id, rb_cand["workspace"], rb_cand.get("workspaceId"), rb_cand.get("listedAt"), f"restore failed after unmount: {exc}; rollback remount bind failed: {remount_err}")
                return
    err_msg = f"restore failed after unmount: {exc}" + (f"; rollback remount failed: {remount_err}" if remount_err else "")
    receipt.update({"lfsBranch": old_branch, "lfsBranchId": old_branch_id, "workspaceName": None, "workspace": None, "workspaceId": None, "mountSource": None, "listedAt": None, "phase": "failed", "lastError": err_msg})
    _save_quiet()

def restore_layout(config: dict[str, Any], lfs: Any, commit_id: str, path_arg: str | None = None, *, discard: bool = False, mounts_provider: MountsProvider | None = None) -> dict[str, Any]:
    """Restore a worktree to an earlier LayerFS commit by forking a new branch and remounting."""
    if not (target_cid := str(commit_id or "").strip()):
        raise AppError("commit_id is required for restore")
    root, _ = _resolve_receipt_for_path(config, _default_path(path_arg))
    root_id, home, paths = cfg_mod.path_id(root), _require_identity(config, lfs), cfg_mod.config_paths(config)
    with _worktree_locks(paths, config, root_id, "restore"):
        receipt = _require_mounted_receipt(config, lfs, root, home, "restore", mounts_provider)
        project, old_branch, old_branch_id = receipt["lfsProject"], receipt["lfsBranch"], receipt.get("lfsBranchId")
        old_ws, old_ws_id = receipt["workspace"], receipt["workspaceId"]
        resolved_cid = str(lfs.commit_get(project, target_cid, branch=old_branch).get("commit") or target_cid)
        safety_commit = None if discard else _workspace_commit_with_retry(config, lfs, workspace=old_ws, workspace_id=old_ws_id, path=root, branch=old_branch, project=project, message=f"T3 pre-restore safety snapshot before {resolved_cid[:12]} {cfg_mod.utc_now()}").get("commit")
        new_branch, new_br = _fork_worktree_branch(config, lfs, root_id, receipt, from_branch=old_branch, at=resolved_cid, skip_live=True, persist_preparing=False)
        new_ws_info: dict[str, str | None] = {"workspace": None, "workspaceId": None}
        old_unmount_done, new_ws_name = False, None
        try:
            if (admin := receipt.get("gitAdmin")) and _read_text(lfs.file_read(project, new_branch, "/.git")) != (ptr := f"gitdir: {admin}\n"):
                lfs.file_write(project, new_branch, "/.git", ptr, "t3 restore worktree pointer")
            _workspace_unmount_with_retry(config, lfs, workspace=old_ws, workspace_id=old_ws_id, path=root, branch=old_branch, project=project, discard=bool(discard), commit_on_dirty=not discard, commit_message="T3 pre-restore safety snapshot", mounts_provider=mounts_provider)
            old_unmount_done = True
            new_ws_name = f"wt-{root_id}-{cfg_mod.nonce(3)}"
            new_ws, new_ws_id, row, extra = _mount_and_bind(config, lfs, project, new_branch, root, new_ws_name, mounts_provider=mounts_provider, on_mounted=lambda w, wid: new_ws_info.update({"workspace": w, "workspaceId": wid}))
        except BaseException as exc:
            _rollback_restore_failure(config, lfs, receipt, root=root, root_id=root_id, project=project, old_branch=old_branch, old_branch_id=old_branch_id, old_ws=old_ws, old_ws_id=old_ws_id, new_branch=new_branch, new_branch_id=new_br.get("id"), new_ws_info=new_ws_info, discard=bool(discard), exc=exc, mounts_provider=mounts_provider, new_ws_name=new_ws_name, old_unmount_done=old_unmount_done)
            raise
        head_sha, cur_branch = _read_worktree_head(root, receipt.get("gitAdmin"))
        now = cfg_mod.utc_now()
        receipt.update({"lfsBranch": new_branch, "lfsBranchId": new_br.get("id"), "workspaceName": new_ws_name, "workspace": new_ws, "workspaceId": new_ws_id, "mountSource": extra.get("mountSource"), "listedAt": row.get("mounted_at"), "mountedAt": now, "lastSnapshotCommit": resolved_cid, "lastSnapshotAt": now, "phase": "mounted", "lastError": None, **({"lastSnapshotGitHead": head_sha} if head_sha else {}), **({"gitBranch": cur_branch} if cur_branch else {})})
        cfg_mod.save_receipt(config, receipt)
        ext_links = _sync_external_links("restore", config, receipt)
        git_mod.refresh_worktree_index(root)
        cfg_mod.log("restore", f"restored {root} to {resolved_cid[:12]} on branch {new_branch}")
        return {"status": "restored", "root": root, "restoredCommit": resolved_cid, "previousBranch": old_branch, "safetyCommit": safety_commit, "lfsBranch": new_branch, "workspace": new_ws, "externalLinks": ext_links}

def fork_snapshot_layout(config: dict[str, Any], lfs: Any, commit_id: str, dest_path: str, *, source_path: str | None = None, git_branch: str | None = None, mounts_provider: MountsProvider | None = None) -> dict[str, Any]:
    """Fork a source worktree's LayerFS commit into a brand-new worktree with isolated APFS external dirs."""
    if not (target_cid := str(commit_id or "").strip()):
        raise AppError("commit_id is required for fork-snapshot")
    src_root, _ = _resolve_receipt_for_path(config, _default_path(source_path))
    dst_root = cfg_mod.norm_abs(dest_path)
    if dst_root == src_root:
        raise AppError(f"fork destination {dst_root} must differ from source {src_root}")
    mnt_mod.reject_nested_layout_items([{"root": src_root, "repoRoot": config["repoRoot"]}, {"root": dst_root, "repoRoot": config["repoRoot"]}], context="fork-snapshot")
    home, paths, dst_id, repo = _require_identity(config, lfs), cfg_mod.config_paths(config), cfg_mod.path_id(dst_root), config["repoRoot"]
    dst_receipt: dict[str, Any] | None = None
    flags = {"branchCreated": False, "gitBranchCreated": False, "gitAdminCreated": False, "externalDirsCreated": False}
    with _worktree_locks(paths, config, dst_id, "fork-snapshot"):
        if (src_receipt := cfg_mod.load_receipt(config, src_root)) is None:
            raise AppError(f"no LayerFS receipt for source worktree {src_root}")
        cfg_mod.validate_receipt(src_receipt, config, home)
        if cfg_mod.load_receipt(config, dst_root) is not None:
            raise AppError(f"destination {dst_root} already has a LayerFS receipt")
        project, src_branch = src_receipt["lfsProject"], src_receipt["lfsBranch"]
        commit_info = lfs.commit_get(project, target_cid, branch=src_branch)
        resolved_cid = str(commit_info.get("commit") or target_cid)
        new_git_branch = (git_branch or f"fork-{dst_id[:8]}-{resolved_cid[:8]}").strip()
        git_mod.run_git(repo, ["check-ref-format", "--branch", new_git_branch])
        if git_mod.run_git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{new_git_branch}"], check=False).returncode == 0:
            raise AppError(f"refusing to fork snapshot: git branch {new_git_branch!r} already exists")
        _validate_target_mountpoint(dst_root, mounts_provider)
        snap_git_head: str | None = None
        if isinstance(msg := (commit_info.get("message") if isinstance(commit_info, dict) else None), str) and (m := _GIT_HEAD_MSG_RE.search(msg)) is not None:
            if git_mod.run_git(repo, ["cat-file", "-e", f"{m.group(1)}^{{commit}}"], check=False).returncode == 0:
                snap_git_head = m.group(1)
        src_head, _ = _read_worktree_head(src_root, src_receipt.get("gitAdmin"))
        start_ref = snap_git_head or src_receipt.get("lastSnapshotGitHead") or src_head or config.get("baseRef") or "main"
        start_commit = git_mod.resolve_commit(repo, start_ref)
        ext_dirs = list(config["externalDirs"] or src_receipt.get("externalDirs") or [])
        dst_receipt = _new_receipt(config, dst_root, dst_id, home, lfs_branch=f"t3-{dst_id}", git_branch=new_git_branch)
        dst_receipt["externalDirs"] = ext_dirs
        try:
            dst_lfs_branch, dst_br = _fork_worktree_branch(config, lfs, dst_id, dst_receipt, from_branch=src_branch, at=resolved_cid)
            flags["branchCreated"] = True
            dst_receipt.update({"lfsBranch": dst_lfs_branch, "lfsBranchId": dst_br.get("id"), "forkedFrom": {"root": src_root, "lfsBranch": src_branch, "commit": resolved_cid}})
            cfg_mod.save_receipt(config, dst_receipt)
            flags["externalDirsCreated"] = bool(ext_dirs)
            dst_admin, _ac, dst_ws, ext_links = _wire_and_mount_worktree(config, lfs, dst_receipt, branch_name=new_git_branch, branch_exists=False, start_ref=start_ref, start_commit=start_commit, context="fork-snapshot", pointer_msg="t3 fork-snapshot pointer", verify_git_checkout=False, ext_dirs=ext_dirs, mounts_provider=mounts_provider, last_snapshot_commit=resolved_cid, flags=flags)
            cfg_mod.log("fork-snapshot", f"forked {src_branch}@{resolved_cid[:12]} to {dst_root} ({dst_lfs_branch})")
            return {"status": "forked", "root": dst_root, "sourceRoot": src_root, "sourceCommit": resolved_cid, "branch": new_git_branch, "lfsBranch": dst_lfs_branch, "workspace": dst_ws, "admin": dst_admin, "externalLinks": ext_links}
        except BaseException as exc:
            cleanup_create_failure(config, lfs, dst_receipt, branch_created=flags["branchCreated"], git_branch_created=flags["gitBranchCreated"], git_admin_created=flags["gitAdminCreated"], external_dirs_created=flags["externalDirsCreated"], error=str(exc), mounts_provider=mounts_provider)
            raise
