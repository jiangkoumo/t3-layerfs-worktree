"""Read-only T3 project auto-onboard discovery/lazy-init and macOS APFS auto-baseline scheduling."""
from __future__ import annotations

from collections import Counter
import contextlib, fcntl, json, os, re, shutil, signal, sqlite3, stat, subprocess, sys, tempfile, time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from .baseline import _validate_record_live, backend_kind, effective_baseline_command, load_baseline_record
from .config import (
    Paths, all_configs, atomic_write_json, clean_env, config_file_for_repo, file_lock, is_macos,
    load_config, log, maintenance_active, norm_abs, normalize_external_dirs,
    normalize_external_dirs_root, path_id, path_is_within, project_key, read_json, real, utc_now,
)
from .errors import AppError
from .git_ops import resolve_commit, run_git
from .lifecycle import T3_CREATE_COMMAND, T3_REMOVE_COMMAND, ensure_local_t3_json, init_repo

AUTO_ONBOARD_CONFIG_FILE, AUTO_ONBOARD_STATE_FILE = "auto-onboard.json", "auto-onboard-v2-state.json"
AUTO_BASELINE_CONFIG_FILE, AUTO_BASELINE_STATE_FILE = "auto-baseline.json", "auto-baseline-state.json"
_MAX_ONBOARD_RETRY, _MAX_BASELINE_RETRY, _WARN_COOLDOWN = 3600.0, 86400.0, 300.0
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_WIN_RESERVED = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))})

def _pos_float(val: Any, default: float, label: str) -> float:
    if val is None: return default
    if isinstance(val, bool) or not isinstance(val, (int, float)) or float(val) <= 0:
        raise AppError(f"invalid {label}: {val!r} (expected positive number)")
    return float(val)

def _norm_excluded(raw: Any) -> list[str]:
    if raw is None: return []
    if not isinstance(raw, (list, tuple)): raise AppError(f"invalid excluded list: {raw!r}")
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, str) or not (s := item.strip()) or "\x00" in s: continue
        p = real(s) if os.path.exists(os.path.expanduser(s)) else norm_abs(s)
        if p not in seen: seen.add(p); out.append(p)
    return out

def _system_temp_roots() -> tuple[str, ...]: return ("/tmp", "/var/tmp", "/private/tmp", "/var/folders", "/private/var/folders", tempfile.gettempdir())
def _t3_home_roots() -> tuple[str, ...]:
    t3_home = (os.environ.get("T3CODE_HOME") or "").strip()
    return (os.path.expanduser("~/.t3"), *([os.path.expanduser(t3_home)] if t3_home else []))
def _within_any(raw_abs: str, repo_real: str, bases: list[str] | tuple[str, ...]) -> bool:
    return any(path_is_within(c, repo_real) or path_is_within(c, raw_abs) for b in bases if b for c in {norm_abs(b), real(b)})
def _parse_utc(raw: Any) -> float | None:
    if not isinstance(raw, str) or not (text := raw.strip()): return None
    try: dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError: return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
def _lock_is_held(lock_path: Path) -> bool:
    try: fd = os.open(str(lock_path), os.O_RDONLY)
    except OSError: return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with contextlib.suppress(OSError): fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError: return True
    finally: os.close(fd)
def _try_acquire_nb_lock(lock_path: Path) -> int | None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: os.close(fd); return None
    except BaseException: os.close(fd); raise
    with contextlib.suppress(OSError): os.ftruncate(fd, 0); os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    return fd
def _release_nb_lock(fd: int | None) -> None:
    if fd is None: return
    with contextlib.suppress(OSError): fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(OSError): os.close(fd)
def _warn_limited(gate: dict[str, tuple[float, str]] | None, key: str, msg: str, now: float, *, dedup_key: str | None = None) -> None:
    if gate is not None:
        token = msg if dedup_key is None else dedup_key
        until, prev = gate.get(key, (0.0, ""))
        if now < until and token == prev: return
        gate[key] = (now + _WARN_COOLDOWN, token)
    log("warn", msg)
def _load_dict(path: Path) -> dict[str, Any]:
    try: return val if isinstance(val := read_json(path), dict) else {}
    except (OSError, json.JSONDecodeError): return {}

# --- A. Auto-onboard: read-only T3 discovery & lazy init on first create ---

def load_auto_onboard_config(paths: Paths) -> dict[str, Any]:
    out: dict[str, Any] = {"version": 2, "enabled": False, "excluded": [], "layerfsBin": None, "layerfsRoot": None, "store": None, "t3StateDb": None, "scanSeconds": 2.0, "retrySeconds": 60.0}
    cfg_path = paths.root / AUTO_ONBOARD_CONFIG_FILE
    if not cfg_path.exists(): return out
    try: raw = read_json(cfg_path)
    except (OSError, json.JSONDecodeError) as exc: log("warn", f"ignoring unreadable {cfg_path}: {exc}"); return out
    if not isinstance(raw, dict): log("warn", f"ignoring non-object {cfg_path}"); return out
    out["version"], out["enabled"] = (raw["version"] if isinstance(raw.get("version"), int) else 2), bool(raw.get("enabled", False))
    try:
        out["excluded"], out["scanSeconds"], out["retrySeconds"] = _norm_excluded(raw.get("excluded")), _pos_float(raw.get("scanSeconds"), 2.0, "scanSeconds"), _pos_float(raw.get("retrySeconds"), 60.0, "retrySeconds")
    except AppError as exc: log("warn", f"invalid field in {cfg_path}: {exc}; using defaults")
    for k in ("layerfsBin", "layerfsRoot", "store", "t3StateDb"):
        if isinstance(v := raw.get(k), str) and v.strip(): out[k] = v.strip()
    return out

def configure_auto_onboard(paths: Paths, *, enabled: bool, t3_db: str | None = None, layerfs_bin: str | None = None, layerfs_root: str | None = None, store: str | None = None, excluded: list[str] | None = None, scan_seconds: float | None = None, retry_seconds: float | None = None) -> dict[str, Any]:
    cfg = load_auto_onboard_config(paths); cfg.update(version=2, enabled=bool(enabled))
    for k, v in (("t3StateDb", t3_db), ("layerfsBin", layerfs_bin), ("layerfsRoot", layerfs_root)):
        if v is not None: cfg[k] = os.path.abspath(os.path.expanduser(v.strip())) if v.strip() else None
    if store is not None: cfg["store"] = store.strip() or None
    if excluded is not None: cfg["excluded"] = _norm_excluded(excluded)
    if scan_seconds is not None: cfg["scanSeconds"] = _pos_float(scan_seconds, 2.0, "scanSeconds")
    if retry_seconds is not None: cfg["retrySeconds"] = _pos_float(retry_seconds, 60.0, "retrySeconds")
    cfg_path = paths.root / AUTO_ONBOARD_CONFIG_FILE; atomic_write_json(cfg_path, cfg)
    return {"status": "enabled" if cfg["enabled"] else "disabled", "configFile": str(cfg_path), **cfg}

def t3_state_db_path(settings: dict[str, Any]) -> str:
    for raw in (os.environ.get("T3_LFS_T3_STATE_DB"), os.environ.get("T3CODE_STATE_DB"), settings.get("t3StateDb")):
        if isinstance(raw, str) and raw.strip(): return os.path.abspath(os.path.expanduser(raw.strip()))
    if t3_home := (os.environ.get("T3CODE_HOME") or "").strip():
        return os.path.abspath(os.path.join(os.path.expanduser(t3_home), "userdata", "statev2.sqlite"))
    return os.path.abspath(os.path.join(os.path.expanduser("~"), ".t3", "userdata", "statev2.sqlite"))

def _db_fingerprint(db_path: str) -> tuple[tuple[int, int] | None, ...]:
    out: list[tuple[int, int] | None] = []
    for p in (db_path, f"{db_path}-wal", f"{db_path}-shm"):
        try: st = os.stat(p); out.append((st.st_mtime_ns, st.st_size))
        except OSError: out.append(None)
    return tuple(out)

def _read_t3_project_roots(db_path: str) -> tuple[list[str] | None, str | None]:
    """Strictly read-only query of projection_projects.workspace_root."""
    if not os.path.isfile(db_path): return None, f"T3 state DB not found: {db_path}"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{quote(db_path, safe='/')}?mode=ro", uri=True, timeout=1.0)
        conn.execute("PRAGMA query_only = ON")
        cols = {row[1] for row in conn.execute("PRAGMA table_info(projection_projects)").fetchall()}
        if not cols: return None, "projection_projects table missing"
        if "workspace_root" not in cols: return None, "projection_projects.workspace_root column missing"
        where = [f"{c} IS NULL" for c in ("deleted_at", "archived_at") if c in cols]
        sql = "SELECT workspace_root FROM projection_projects" + (" WHERE " + " AND ".join(where) if where else "")
        return [r[0] for r in conn.execute(sql).fetchall() if isinstance(r[0], str) and r[0].strip()], None
    except (sqlite3.Error, OSError) as exc:
        return None, f"failed to query T3 state DB {db_path}: {exc}"
    finally:
        if conn is not None:
            with contextlib.suppress(sqlite3.Error): conn.close()

def _check_t3_json_conflict(repo_real: str) -> str | None:
    t3_path = Path(repo_real) / "t3.json"
    if os.path.islink(t3_path): return "t3_json_symlink"
    if not t3_path.exists(): return None
    try: parsed = json.loads(t3_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError): return "t3_json_invalid"
    if not isinstance(parsed, dict): return "t3_json_invalid"
    if "worktreeLayout" in parsed:
        layout = parsed["worktreeLayout"]
        if not isinstance(layout, dict) or ("create" in layout and layout["create"] != T3_CREATE_COMMAND) or ("remove" in layout and layout["remove"] != T3_REMOVE_COMMAND):
            return "t3_json_conflict"
    return None

def _validate_onboard_candidate(raw_path: str, settings: dict[str, Any], configured: set[str]) -> tuple[str | None, str | None, bool]:
    if not isinstance(raw_path, str) or not (s := raw_path.strip()) or "\x00" in s: return None, "invalid_path", False
    expanded = os.path.expanduser(s).rstrip(os.sep) or os.sep
    if not os.path.isabs(expanded): return None, "relative_path", False
    try: st = os.lstat(expanded)
    except OSError: return None, "missing_directory", False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode): return None, "not_a_directory", False
    raw_abs, repo_real = norm_abs(expanded), real(expanded)
    if repo_real in configured: return None, "already_configured", False
    if _within_any(raw_abs, repo_real, settings["excluded"]): return None, "excluded", False
    if _within_any(raw_abs, repo_real, (*_system_temp_roots(), *_t3_home_roots())): return None, "blocked_path", False
    try:
        bare = run_git(repo_real, ["rev-parse", "--is-bare-repository"], check=False, timeout=15.0)
        if bare.returncode == 0 and bare.stdout.decode("utf-8", "replace").strip().lower() == "true": return None, "bare_repo", False
        dot_git = os.path.join(repo_real, ".git")
        if os.path.lexists(dot_git):
            try: gst = os.lstat(dot_git)
            except OSError: return None, "git_stat_failed", True
            if stat.S_ISLNK(gst.st_mode) or not stat.S_ISDIR(gst.st_mode): return None, "linked_worktree", False
        else:
            return (None, "not_git_root", False) if run_git(repo_real, ["rev-parse", "--show-toplevel"], check=False, timeout=15.0).returncode == 0 else (None, "not_git_repo", True)
        top = run_git(repo_real, ["rev-parse", "--show-toplevel"], check=False, timeout=15.0)
        if top.returncode != 0: return None, "git_probe_failed", True
        if not (top_s := top.stdout.decode("utf-8", "replace").strip()) or real(top_s) != repo_real: return None, "not_git_root", False
        if run_git(repo_real, ["rev-parse", "--verify", "--quiet", "HEAD"], check=False, timeout=15.0).returncode != 0: return None, "empty_repo", True
    except AppError as exc: return None, f"git_probe_failed: {exc}", True
    if conflict := _check_t3_json_conflict(repo_real): return None, conflict, False
    return repo_real, None, False

def auto_onboard_status(paths: Paths) -> dict[str, Any]:
    """Pure read-only summary of auto-onboard settings and persisted scan state."""
    s, st = load_auto_onboard_config(paths), _load_dict(paths.meta / AUTO_ONBOARD_STATE_FILE)
    projs = st.get("projects") if isinstance(st.get("projects"), dict) else {}
    return {"enabled": bool(s["enabled"]), "t3StateDb": t3_state_db_path(s), "scanSeconds": s["scanSeconds"], "retrySeconds": s["retrySeconds"], "excludedCount": len(s["excluded"]), "scanError": st.get("scanError"), "updatedAt": st.get("updatedAt"), "summary": dict(Counter(str(v.get("status") or "unknown") for v in projs.values() if isinstance(v, dict))), "projects": projs}

def auto_onboard_once(paths: Paths, *, force: bool = False, runtime_state: dict[str, Any] | None = None, warn_gate: dict[str, tuple[float, str]] | None = None, now_fn: Callable[[], float] | None = None, nonblocking_lock: bool = False) -> dict[str, Any]:
    """Scan T3 statev2.sqlite read-only and write hidden t3.json for eligible new git repos."""
    now, settings = (now_fn or time.time)(), load_auto_onboard_config(paths)
    db_path = t3_state_db_path(settings)
    base_res = {"t3StateDb": db_path, "ready": [], "skipped": [], "retrying": [], "scanError": None}
    if not settings["enabled"]: return {"status": "disabled", "enabled": False, **base_res}
    if maintenance_active(paths): return {"status": "paused", "enabled": True, "reason": "maintenance_active", **base_res}
    state_file, lock_path = paths.meta / AUTO_ONBOARD_STATE_FILE, paths.locks / "auto-onboard.lock"
    with contextlib.ExitStack() as stack:
        if nonblocking_lock:
            if (nb_fd := _try_acquire_nb_lock(lock_path)) is None: return {"status": "busy", "reason": "lock_held", "enabled": True, **base_res}
            stack.callback(_release_nb_lock, nb_fd)
        else: stack.enter_context(file_lock(lock_path, timeout=30.0))
        prev_state = _load_dict(state_file)
        prev_projs = prev_state.get("projects") if isinstance(prev_state.get("projects"), dict) else {}
        fp = _db_fingerprint(db_path)
        due_retry = any(isinstance(v, dict) and v.get("status") == "retry" and float(v.get("nextRetryAt") or 0.0) <= now for v in prev_projs.values())
        if not force and runtime_state is not None and runtime_state.get("dbFingerprint") == fp and not due_retry:
            return {"status": "unchanged", "enabled": True, "skippedDbRead": True, **base_res, "scanError": prev_state.get("scanError")}
        roots, scan_err = _read_t3_project_roots(db_path)
        if scan_err is not None or roots is None:
            if runtime_state is not None: runtime_state.pop("dbFingerprint", None)
            _warn_limited(warn_gate, "onboard-db", f"auto-onboard scan skipped: {scan_err}", now)
            atomic_write_json(state_file, {"version": 2, "t3StateDb": db_path, "scanError": scan_err, "updatedAt": utc_now(), "projects": prev_projs})
            return {"status": "error", "enabled": True, **base_res, "scanError": scan_err}
        if runtime_state is not None: runtime_state["dbFingerprint"] = fp
        configs, _ = all_configs(paths=paths)
        configured = {real(c["repoRoot"]) for c in configs if isinstance(c.get("repoRoot"), str) and c["repoRoot"]}
        projs_out: dict[str, dict[str, Any]] = {}
        ready, skipped, retrying, seen = [], [], [], set()
        def _mark_retry(key: str, prev: dict[str, Any], reason: str | None) -> None:
            att = int(prev.get("attempts") or 0) + 1
            delay = min(_MAX_ONBOARD_RETRY, float(settings["retrySeconds"]) * (2 ** min(att - 1, 10)))
            projs_out[key] = {"status": "retry", "reason": reason, "attempts": att, "nextRetryAt": now + delay, "updatedAt": utc_now()}
            retrying.append({"path": key, "reason": reason, "attempts": att, "retryIn": delay})
            if prev.get("reason") != reason: _warn_limited(warn_gate, f"onboard:{key}", f"auto-onboard retrying {key} ({reason}, retry in {delay:.0f}s)", now)
        for raw in roots:
            if raw in seen: continue
            seen.add(raw)
            key = raw
            try:
                key = real(os.path.expanduser(raw)) if os.path.exists(os.path.expanduser(raw)) else raw
                prev = prev_projs.get(key) if isinstance(prev_projs.get(key), dict) else {}
                if not force and prev.get("status") == "retry" and now < float(prev.get("nextRetryAt") or 0.0):
                    projs_out[key] = prev; retrying.append({"path": key, "reason": prev.get("reason"), "deferred": True}); continue
                repo_real, reason, retryable = _validate_onboard_candidate(raw, settings, configured)
                if repo_real is None:
                    if retryable: _mark_retry(key, prev, reason)
                    else: projs_out[key] = {"status": "skipped", "reason": reason, "updatedAt": utc_now()}; skipped.append({"path": key, "reason": reason})
                    continue
                key = repo_real; t3_res = ensure_local_t3_json(repo_real)
            except Exception as exc: _mark_retry(key, prev_projs.get(key) if isinstance(prev_projs.get(key), dict) else {}, str(exc)); continue
            if t3_res.get("state") == "skipped":
                projs_out[repo_real] = {"status": "skipped", "reason": t3_res.get("reason"), "updatedAt": utc_now()}; skipped.append({"path": repo_real, "reason": t3_res.get("reason")})
            else:
                projs_out[repo_real] = {"status": "ready", "t3JsonState": t3_res.get("state"), "updatedAt": utc_now()}; ready.append({"path": repo_real, "t3JsonState": t3_res.get("state")})
                if t3_res.get("state") in ("written", "merged"): log("onboard", f"prepared hidden t3.json ({t3_res['state']}) for {repo_real}")
        atomic_write_json(state_file, {"version": 2, "t3StateDb": db_path, "scanError": None, "updatedAt": utc_now(), "projects": projs_out})
        return {"status": "ok", "enabled": True, "skippedDbRead": False, "t3StateDb": db_path, "ready": ready, "skipped": skipped, "retrying": retrying, "scanError": None}

def slugify_repo_name(name: str) -> str:
    slug = _SLUG_RE.sub("-", (name or "").lower()).strip("-")[:63].strip("-")
    return "repo" if (not slug or slug in _WIN_RESERVED) else slug
def _resolve_layerfs_bin(settings: dict[str, Any], configs: list[dict[str, Any]]) -> str | None:
    if isinstance(raw := settings.get("layerfsBin"), str) and raw.strip(): return raw.strip()
    counts = Counter(b for c in configs if isinstance(c.get("layerfsBin"), str) and (b := c["layerfsBin"].strip()) and os.path.isfile(os.path.expanduser(b)) and os.access(os.path.expanduser(b), os.X_OK))
    return counts.most_common(1)[0][0] if counts else shutil.which("layerfs")
def _allocate_lfs_project(repo_real: str, settings: dict[str, Any], configs: list[dict[str, Any]]) -> str:
    slug = slugify_repo_name(os.path.basename(repo_real)); store = settings.get("store") or slug
    used = {str(c["lfsProject"]) for c in configs if isinstance(c.get("repoRoot"), str) and real(c["repoRoot"]) != repo_real and c.get("lfsProject")}
    if (cand := f"{store}/{slug}") not in used: return cand
    dedup = f"{store}/{slug[:56].rstrip('-') or 'repo'}-{path_id(repo_real)[:6]}"
    return dedup if dedup not in used else f"{store}/{slug[:46].rstrip('-') or 'repo'}-{path_id(repo_real)}"

def lazy_init_for_create(repo_path: str, paths: Paths, *, init_repo_fn: Callable[..., dict[str, Any]] = init_repo, lfs: Any | None = None) -> dict[str, Any] | None:
    """Lazily initialize an eligible repository during `create` when auto-onboard is enabled."""
    settings = load_auto_onboard_config(paths)
    if not settings["enabled"]: return None
    repo_real, reason, _ = _validate_onboard_candidate(repo_path, settings, set())
    if repo_real is None: log("warn", f"auto-onboard lazy init refused for {repo_path}: {reason}"); return None
    with file_lock(paths.locks / "auto-onboard.lock", timeout=30.0):
        if config_file_for_repo(paths, repo_real).exists(): return load_config(repo_real, paths=paths)[0]
        configs, _ = all_configs(paths=paths); lfs_proj = _allocate_lfs_project(repo_real, settings, configs)
        kwargs: dict[str, Any] = {"layerfs_bin": _resolve_layerfs_bin(settings, configs), "layerfs_root": settings.get("layerfsRoot"), "paths": paths}
        if lfs is not None: kwargs["lfs"] = lfs
        log("onboard", f"lazy-initializing {repo_real} -> {lfs_proj}")
        init_repo_fn(repo_real, lfs_proj, **kwargs); cfg, _ = load_config(repo_real, paths=paths)
        with contextlib.suppress(Exception):
            st_file = paths.meta / AUTO_ONBOARD_STATE_FILE; st = _load_dict(st_file)
            projs = st.get("projects") if isinstance(st.get("projects"), dict) else {}
            projs[repo_real] = {"status": "initialized", "lfsProject": lfs_proj, "updatedAt": utc_now()}
            atomic_write_json(st_file, {"version": 2, "t3StateDb": t3_state_db_path(settings), "scanError": st.get("scanError"), "updatedAt": utc_now(), "projects": projs})
        return cfg

# --- B. Auto-baseline: macOS APFS warmup & 24h low-load refresh ---

def load_auto_baseline_config(paths: Paths, *, macos: bool | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"version": 2, "enabled": is_macos() if macos is None else macos, "minFreeGb": 40.0, "maxLoadAvg": 3.0, "refreshIntervalSeconds": 86400.0, "retryBaseSeconds": 1800.0, "checkIntervalSeconds": 60.0}
    cfg_path = paths.root / AUTO_BASELINE_CONFIG_FILE
    if not cfg_path.exists(): return out
    raw = _load_dict(cfg_path)
    if isinstance(raw.get("enabled"), bool): out["enabled"] = raw["enabled"]
    for k, d in (("minFreeGb", 40.0), ("maxLoadAvg", 3.0), ("refreshIntervalSeconds", 86400.0), ("retryBaseSeconds", 1800.0), ("checkIntervalSeconds", 60.0)):
        try: out[k] = _pos_float(raw.get(k), d, k)
        except AppError as exc: log("warn", f"invalid field in {cfg_path}: {exc}; using default {d}")
    return out

def configure_auto_baseline(paths: Paths, *, enabled: bool, min_free_gb: float | None = None, max_load: float | None = None, refresh_hours: float | None = None, macos: bool | None = None) -> dict[str, Any]:
    cfg = load_auto_baseline_config(paths, macos=macos); cfg.update(version=2, enabled=bool(enabled))
    if min_free_gb is not None: cfg["minFreeGb"] = _pos_float(min_free_gb, 40.0, "minFreeGb")
    if max_load is not None: cfg["maxLoadAvg"] = _pos_float(max_load, 3.0, "maxLoadAvg")
    if refresh_hours is not None: cfg["refreshIntervalSeconds"] = _pos_float(refresh_hours, 24.0, "refreshHours") * 3600.0
    cfg_path = paths.root / AUTO_BASELINE_CONFIG_FILE; atomic_write_json(cfg_path, cfg)
    return {"status": "enabled" if cfg["enabled"] else "disabled", "configFile": str(cfg_path), **cfg}

def resolve_auto_baseline_command(config: dict[str, Any], repo_root: str, commit: str) -> tuple[str, str, bool]:
    """Return (command, source, pass_cli_flag); respects repo/local config before Cargo fallback."""
    try: cmd, source = effective_baseline_command(config, repo_root, commit); return cmd, source, False
    except AppError as exc:
        if not str(exc).startswith("no baseline command configured"): raise
        return ("cargo build --locked", "auto-cargo-locked", True) if os.path.isfile(os.path.join(repo_root, "Cargo.lock")) else ("cargo build", "auto-cargo", True)

def _nearest_dir(path: str) -> str:
    cur = os.path.abspath(path)
    while not os.path.exists(cur) and (parent := os.path.dirname(cur)) != cur: cur = parent
    return cur if os.path.exists(cur) else "/"
def _has_active_cargo_process() -> bool:
    if not is_macos() and os.path.isdir("/proc"):
        for e in os.listdir("/proc"):
            if e.isdigit():
                with contextlib.suppress(OSError):
                    if Path(f"/proc/{e}/comm").read_text(encoding="utf-8", errors="replace").strip() in ("cargo", "rustc"): return True
        return False
    try:
        proc = subprocess.run(["ps", "-eo", "comm="], capture_output=True, text=True, env=clean_env(), timeout=5.0)
        return proc.returncode == 0 and any(os.path.basename(ln.strip()) in ("cargo", "rustc") for ln in proc.stdout.splitlines() if ln.strip())
    except (OSError, subprocess.TimeoutExpired): return False
def _check_safety_gates(settings: dict[str, Any], ext_root: str, *, disk_free_probe: Callable[[str], int] | None = None, load_avg_probe: Callable[[], float] | None = None, active_cargo_probe: Callable[[], bool] | None = None) -> tuple[str | None, str | None]:
    probe_dir = _nearest_dir(ext_root)
    free_b = disk_free_probe(probe_dir) if disk_free_probe is not None else shutil.disk_usage(probe_dir).free
    if free_b < int(float(settings["minFreeGb"]) * (1024 ** 3)): return "low_disk_space", f"free {free_b / (1024 ** 3):.1f} GiB < {settings['minFreeGb']:.1f} GiB on {probe_dir}"
    load1 = load_avg_probe() if load_avg_probe is not None else os.getloadavg()[0]
    if load1 > float(settings["maxLoadAvg"]): return "high_load", f"1m load {load1:.2f} > {settings['maxLoadAvg']:.2f}"
    if (active_cargo_probe() if active_cargo_probe is not None else _has_active_cargo_process()): return "active_cargo_process", "active cargo/rustc process detected"
    return None, None

def _select_baseline_candidates(paths: Paths, settings: dict[str, Any], state_repos: dict[str, Any], *, now: float, macos: bool | None = None, warn_gate: dict[str, tuple[float, str]] | None = None) -> list[dict[str, Any]]:
    configs, _ = all_configs(paths=paths); cands: list[dict[str, Any]] = []
    for cfg in configs:
        if cfg.get("autoBaseline") is False: continue
        repo = real(cfg["repoRoot"])
        if "target" not in normalize_external_dirs(cfg.get("externalDirs")) or not os.path.isfile(os.path.join(repo, "Cargo.toml")): continue
        try: head = resolve_commit(repo, str(cfg.get("baseRef") or "main"))
        except AppError: continue
        rs = state_repos.get(repo) if isinstance(state_repos.get(repo), dict) else {}
        if rs.get("failedCommit") and rs.get("failedCommit") != head:
            rs = {**rs, "attempts": 0, "failedCommit": None, "nextRetryAt": None}; state_repos[repo] = rs
        elif float(rs.get("nextRetryAt") or 0.0) > now: continue
        rec = load_baseline_record(cfg)
        seed, _ = (None, "missing") if rec is None else _validate_record_live(cfg, rec, macos=macos, base_commit=head)
        if seed is None: trigger, prio, built_ts = "initial_warmup", 0, 0.0
        else:
            built_ts = _parse_utc(rec.get("builtAt")) or 0.0
            if (now - built_ts) < float(settings["refreshIntervalSeconds"]) or rec.get("gitCommit") == head: continue
            trigger, prio = "refresh_stale", 1
        try: cmd, src, pass_flag = resolve_auto_baseline_command(cfg, repo, head)
        except AppError as exc: _warn_limited(warn_gate, f"auto-baseline-cmd:{repo}", f"auto-baseline skipping {repo}: {exc}", now); continue
        cands.append({"priority": prio, "builtTs": built_ts, "repoRoot": repo, "config": cfg, "commit": head, "trigger": trigger, "command": cmd, "commandSource": src, "passCommandFlag": pass_flag, "externalDirsRoot": normalize_external_dirs_root(cfg.get("externalDirsRoot"))})
    cands.sort(key=lambda c: (c["priority"], c["builtTs"], c["repoRoot"]))
    return cands

def _build_baseline_cmd(cand: dict[str, Any]) -> list[str]:
    cli_entry = Path(real(__file__)).resolve().parent.parent / "bin" / "t3-lfs-worktree"
    base = [sys.executable, str(cli_entry)] if cli_entry.is_file() else [sys.executable, "-c", "import sys; from t3_lfs_worktree.cli import main; raise SystemExit(main(sys.argv[1:]))"]
    nice_bin = shutil.which("nice") or "/usr/bin/nice"
    cmd = ([nice_bin, "-n", "10"] if os.path.exists(nice_bin) else []) + base + ["baseline", "--repo", cand["repoRoot"], "build"]
    return cmd + (["--command", cand["command"]] if cand["passCommandFlag"] else []) + ["--json"]

def _terminate_process_group(proc: Any, *, wait_seconds: float = 5.0) -> None:
    if proc.poll() is not None: return
    pid = getattr(proc, "pid", None)
    try: os.killpg(os.getpgid(pid), signal.SIGTERM) if isinstance(pid, int) and pid > 1 else proc.terminate()
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(Exception): proc.terminate()
    deadline = time.monotonic() + max(0.1, wait_seconds)
    while proc.poll() is None and time.monotonic() < deadline: time.sleep(0.05)
    if proc.poll() is None:
        if isinstance(pid, int) and pid > 1:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError): os.killpg(os.getpgid(pid), signal.SIGKILL)
        with contextlib.suppress(Exception): proc.kill(); proc.wait(timeout=2.0)

def _record_baseline_outcome(paths: Paths, settings: dict[str, Any], meta: dict[str, Any], rc: int, log_path: Path, now: float) -> dict[str, Any]:
    state_file = paths.meta / AUTO_BASELINE_STATE_FILE; state = _load_dict(state_file)
    repos = state.get("repos") if isinstance(state.get("repos"), dict) else {}
    repo, prev = meta["repoRoot"], (repos.get(meta["repoRoot"]) if isinstance(repos.get(meta["repoRoot"]), dict) else {})
    if rc == 0:
        repos[repo] = {"status": "ok", "lastCommit": meta["commit"], "lastBuiltAt": utc_now(), "lastCommand": meta["command"], "lastError": None, "attempts": 0, "failedCommit": None, "nextRetryAt": None, "updatedAt": utc_now()}
        log("baseline", f"auto-baseline succeeded for {repo} ({meta['trigger']})")
        out: dict[str, Any] = {"status": "built", "repoRoot": repo, "commit": meta["commit"], "command": meta["command"], "exitCode": 0}
    else:
        tail = ""
        with contextlib.suppress(OSError):
            txt = log_path.read_text(encoding="utf-8", errors="replace").strip(); tail = txt[-500:] if len(txt) > 500 else txt
        att = int(prev.get("attempts") or 0) + 1
        delay = min(_MAX_BASELINE_RETRY, float(settings["retryBaseSeconds"]) * (2 ** min(att - 1, 10)))
        err_msg = f"exit code {rc}" + (f": {tail}" if tail else "")
        repos[repo] = {"status": "failed", "lastCommit": prev.get("lastCommit"), "lastBuiltAt": prev.get("lastBuiltAt"), "lastCommand": meta["command"], "lastError": err_msg, "attempts": att, "failedCommit": meta["commit"], "nextRetryAt": now + delay, "updatedAt": utc_now()}
        log("warn", f"auto-baseline failed for {repo} (attempt {att}, retry in {delay:.0f}s): {err_msg}")
        out = {"status": "failed", "repoRoot": repo, "commit": meta["commit"], "command": meta["command"], "exitCode": rc, "attempts": att, "retryIn": delay, "error": err_msg}
    state.update({"version": 2, "running": None, "updatedAt": utc_now(), "repos": repos}); atomic_write_json(state_file, state)
    return out

def _prepare_and_spawn_baseline(paths: Paths, settings: dict[str, Any], *, now: float, macos: bool | None = None, dry_run: bool = False, warn_gate: dict[str, tuple[float, str]] | None = None, disk_free_probe: Callable[[str], int] | None = None, load_avg_probe: Callable[[], float] | None = None, active_cargo_probe: Callable[[], bool] | None = None, popen_factory: Callable[..., Any] | None = None) -> tuple[Any | None, Path | None, dict[str, Any] | None, dict[str, Any] | None]:
    state_file = paths.meta / AUTO_BASELINE_STATE_FILE; state = _load_dict(state_file)
    repos = state.get("repos") if isinstance(state.get("repos"), dict) else {}
    cands = _select_baseline_candidates(paths, settings, repos, now=now, macos=macos, warn_gate=warn_gate)
    brief = [{"repoRoot": c["repoRoot"], "trigger": c["trigger"], "commit": c["commit"], "command": c["command"], "commandSource": c["commandSource"]} for c in cands]
    if not cands: return None, None, None, {"status": "idle", "dryRun": bool(dry_run), "candidates": [], "lockHeld": _lock_is_held(paths.locks / "auto-baseline.lock") if dry_run else False}
    sel = cands[0]
    defer_reason, defer_detail = _check_safety_gates(settings, sel["externalDirsRoot"], disk_free_probe=disk_free_probe, load_avg_probe=load_avg_probe, active_cargo_probe=active_cargo_probe)
    if defer_reason is not None:
        if not dry_run:
            state.update({"version": 2, "lastDeferredReason": defer_reason, "lastDeferredDetail": defer_detail, "lastDeferredAt": utc_now(), "updatedAt": utc_now(), "repos": repos}); atomic_write_json(state_file, state)
            _warn_limited(warn_gate, f"auto-baseline-defer:{defer_reason}", f"auto-baseline deferred ({defer_reason}): {defer_detail}", now, dedup_key=defer_reason)
        return None, None, None, {"status": "deferred", "reason": defer_reason, "detail": defer_detail, "dryRun": bool(dry_run), "candidates": brief}
    if dry_run: return None, None, None, {"status": "would_build", "dryRun": True, "selected": brief[0], "candidates": brief, "lockHeld": _lock_is_held(paths.locks / "auto-baseline.lock")}
    log_path = paths.logs / f"auto-baseline-{project_key(sel['config'])}.log"; log_path.parent.mkdir(parents=True, exist_ok=True)
    env = {**clean_env(), "T3_LFS_STATE_DIR": str(paths.root), "T3_LFS_EXTERNAL_DIRS_ROOT": sel["externalDirsRoot"]}
    with log_path.open("wb") as log_fh:
        proc = (popen_factory or subprocess.Popen)(_build_baseline_cmd(sel), env=env, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT, start_new_session=True)
    try: state.update({"version": 2, "running": {"repoRoot": sel["repoRoot"], "pid": getattr(proc, "pid", None), "command": sel["command"], "startedAt": utc_now()}, "lastDeferredReason": None, "lastDeferredDetail": None, "updatedAt": utc_now(), "repos": repos}); atomic_write_json(state_file, state)
    except BaseException: _terminate_process_group(proc); raise
    return proc, log_path, sel, None

def auto_baseline_status(paths: Paths, *, macos: bool | None = None) -> dict[str, Any]:
    """Pure read-only summary of auto-baseline settings and persisted state."""
    s, st, held = load_auto_baseline_config(paths, macos=macos), _load_dict(paths.meta / AUTO_BASELINE_STATE_FILE), _lock_is_held(paths.locks / "auto-baseline.lock")
    return {"enabled": bool(s["enabled"]), "backend": backend_kind(macos=macos), "minFreeGb": s["minFreeGb"], "maxLoadAvg": s["maxLoadAvg"], "refreshIntervalSeconds": s["refreshIntervalSeconds"], "retryBaseSeconds": s["retryBaseSeconds"], "checkIntervalSeconds": s["checkIntervalSeconds"], "lockHeld": held, "running": st.get("running") if held else None, "lastDeferredReason": st.get("lastDeferredReason"), "lastDeferredDetail": st.get("lastDeferredDetail"), "lastDeferredAt": st.get("lastDeferredAt"), "updatedAt": st.get("updatedAt"), "repos": st.get("repos") if isinstance(st.get("repos"), dict) else {}}

def auto_baseline_tick(paths: Paths, *, dry_run: bool = False, macos: bool | None = None, now_fn: Callable[[], float] | None = None, disk_free_probe: Callable[[str], int] | None = None, load_avg_probe: Callable[[], float] | None = None, active_cargo_probe: Callable[[], bool] | None = None, popen_factory: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Evaluate auto-baseline candidates/gates and optionally execute one build under global lock."""
    now, settings = (now_fn or time.time)(), load_auto_baseline_config(paths, macos=macos)
    if not settings["enabled"] or backend_kind(macos=macos) != "apfs_dir":
        return {"status": "disabled", "reason": "disabled" if not settings["enabled"] else "unsupported_backend", "dryRun": bool(dry_run)}
    if maintenance_active(paths): return {"status": "deferred", "reason": "maintenance_active", "dryRun": bool(dry_run)}
    lock_fd = None if dry_run else _try_acquire_nb_lock(paths.locks / "auto-baseline.lock")
    if not dry_run and lock_fd is None: return {"status": "busy", "reason": "lock_held", "dryRun": False}
    try:
        proc, log_path, sel, immediate = _prepare_and_spawn_baseline(paths, settings, now=now, macos=macos, dry_run=dry_run, disk_free_probe=disk_free_probe, load_avg_probe=load_avg_probe, active_cargo_probe=active_cargo_probe, popen_factory=popen_factory)
        if immediate is not None: return immediate
        assert proc is not None and log_path is not None and sel is not None
        try: rc = int(proc.wait())
        except BaseException:
            _terminate_process_group(proc)
            if st := _load_dict(paths.meta / AUTO_BASELINE_STATE_FILE):
                st.update(running=None, updatedAt=utc_now()); atomic_write_json(paths.meta / AUTO_BASELINE_STATE_FILE, st)
            raise
        return _record_baseline_outcome(paths, settings, sel, rc, log_path, (now_fn or time.time)())
    finally:
        _release_nb_lock(lock_fd)

class AutomationScheduler:
    """Single-threaded non-blocking scheduler owned exclusively by watch_loop."""
    def __init__(self, paths: Paths, *, macos: bool | None = None, now_fn: Callable[[], float] | None = None, mono_fn: Callable[[], float] | None = None, disk_free_probe: Callable[[str], int] | None = None, load_avg_probe: Callable[[], float] | None = None, active_cargo_probe: Callable[[], bool] | None = None, popen_factory: Callable[..., Any] | None = None) -> None:
        self.paths, self.macos, self._now, self._mono = paths, macos, (now_fn or time.time), (mono_fn or time.monotonic)
        self._disk_probe, self._load_probe, self._cargo_probe, self._popen_factory = disk_free_probe, load_avg_probe, active_cargo_probe, popen_factory
        self._onboard_rt, self._warn_gate, self._last_onboard, self._last_baseline = {}, {}, -1e9, -1e9
        self.active_proc, self._active_lock_fd, self._active_meta, self._active_log_path = None, None, None, None

    def _poll_active_baseline(self) -> dict[str, Any] | None:
        if self.active_proc is None: return None
        if (rc := self.active_proc.poll()) is None:
            return {"status": "running", "repoRoot": (self._active_meta or {}).get("repoRoot"), "pid": getattr(self.active_proc, "pid", None)}
        meta, log_path, lock_fd = self._active_meta, self._active_log_path, self._active_lock_fd
        self.active_proc = self._active_meta = self._active_log_path = self._active_lock_fd = None
        try:
            return _record_baseline_outcome(self.paths, load_auto_baseline_config(self.paths, macos=self.macos), meta, int(rc), log_path, self._now()) if (meta and log_path) else {"status": "completed", "exitCode": int(rc)}
        finally: _release_nb_lock(lock_fd)

    def tick_baseline(self, *, force: bool = False) -> dict[str, Any]:
        if active := self._poll_active_baseline(): return active
        mono, settings = self._mono(), load_auto_baseline_config(self.paths, macos=self.macos)
        if not settings["enabled"] or backend_kind(macos=self.macos) != "apfs_dir": return {"status": "disabled"}
        if not force and (mono - self._last_baseline) < float(settings["checkIntervalSeconds"]): return {"status": "throttled"}
        self._last_baseline = mono
        if maintenance_active(self.paths): return {"status": "deferred", "reason": "maintenance_active"}
        if (lock_fd := _try_acquire_nb_lock(self.paths.locks / "auto-baseline.lock")) is None: return {"status": "busy", "reason": "lock_held"}
        started = False
        try:
            proc, log_path, sel, immediate = _prepare_and_spawn_baseline(self.paths, settings, now=self._now(), macos=self.macos, warn_gate=self._warn_gate, disk_free_probe=self._disk_probe, load_avg_probe=self._load_probe, active_cargo_probe=self._cargo_probe, popen_factory=self._popen_factory)
            if immediate is not None: return immediate
            assert proc is not None and log_path is not None and sel is not None
            self.active_proc, self._active_lock_fd, self._active_meta, self._active_log_path, started = proc, lock_fd, sel, log_path, True
            log("baseline", f"started auto-baseline for {sel['repoRoot']} ({sel['trigger']}, pid={getattr(proc, 'pid', None)})")
            return {"status": "started", "repoRoot": sel["repoRoot"], "pid": getattr(proc, "pid", None), "command": sel["command"]}
        finally:
            if not started: _release_nb_lock(lock_fd)

    def tick_onboard(self, *, force: bool = False) -> dict[str, Any]:
        mono, settings = self._mono(), load_auto_onboard_config(self.paths)
        if not settings["enabled"]: return {"status": "disabled"}
        if not force and (mono - self._last_onboard) < float(settings["scanSeconds"]): return {"status": "throttled"}
        try: return auto_onboard_once(self.paths, force=force, runtime_state=self._onboard_rt, warn_gate=self._warn_gate, now_fn=self._now, nonblocking_lock=True)
        finally: self._last_onboard = self._mono()

    def tick(self) -> dict[str, Any]:
        return {"onboard": self.tick_onboard(), "baseline": self.tick_baseline()}

    def shutdown(self, *, wait_seconds: float = 5.0) -> None:
        proc, lock_fd = self.active_proc, self._active_lock_fd
        self.active_proc = self._active_meta = self._active_log_path = self._active_lock_fd = None
        if proc is not None:
            log("watch", f"terminating running auto-baseline process group pid={getattr(proc, 'pid', None)}")
            _terminate_process_group(proc, wait_seconds=wait_seconds)
            with contextlib.suppress(Exception):
                st_file = self.paths.meta / AUTO_BASELINE_STATE_FILE
                if st := _load_dict(st_file): st.update(running=None, updatedAt=utc_now()); atomic_write_json(st_file, st)
        _release_nb_lock(lock_fd)
