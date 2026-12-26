"""Dual-backend build baseline management (Linux LayerFS branch + macOS APFS cp -cR)."""

from __future__ import annotations

import json, os, re, shutil, stat, subprocess, tempfile, time
from pathlib import Path
from typing import Any, Callable, Literal

from .config import (
    ADMIN_LOCK_CREATE, BASELINE_BRANCH_PREFIX, BASELINE_CONFIG_FILE, Paths,
    atomic_write_json, clean_env, config_file_for_repo, config_paths, file_lock,
    is_macos, load_config, log, merge_path_env, nonce, norm_abs,
    normalize_external_dirs, normalize_external_dirs_root, path_compare_key,
    path_id, path_is_within, project_key, read_json, real,
    require_no_maintenance, save_config, utc_now, write_text_atomic, writeback_enabled,
)
from .contracts import BaselineSeed
from .errors import AppError, Refusal
from .git_ops import git_stdout, resolve_commit, run_git, unlock_admin, validate_admin
from .layerfs import LayerFS, layerfs_home
from .mounts import dir_identity, directory_is_empty, is_mount_point, rmtree_readonly, rmtree_readonly_quiet, safe_rmdir

REPO_BASELINE_CONFIG_FILE = ".t3-layerfs-baseline.json"
V2_BASELINE_BRANCH_PREFIX = "t3-baseline-"
DEFAULT_BUILD_TIMEOUT = 3600.0
BASELINE_LOCK_TIMEOUT = 180.0
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

CommandRunner = Callable[[str, str, dict[str, str], Path, float], int | tuple[int, str] | None]


def backend_kind(*, macos: bool | None = None) -> Literal["apfs_dir", "layerfs_branch"]:
    return "apfs_dir" if (is_macos() if macos is None else macos) else "layerfs_branch"

def _linux_writeback_enabled(config: dict[str, Any], *, macos: bool | None) -> bool:
    if macos is None:
        return writeback_enabled(config)
    return False if macos else (bool(config.get("writeback", True)) if isinstance(config.get("version"), int) and config["version"] >= 2 else True)

def resolve_baseline_repo(parent_repo: str | None, sub_repo: str | None) -> str | None:
    """Resolve inherited `--repo` between `baseline --repo X` and subcommand `--repo Y`."""
    parent = parent_repo.strip() if isinstance(parent_repo, str) and parent_repo.strip() else None
    sub = sub_repo.strip() if isinstance(sub_repo, str) and sub_repo.strip() else None
    if parent and sub and path_compare_key(parent) != path_compare_key(sub):
        raise AppError(f"conflicting --repo options: parent {parent!r} vs subcommand {sub!r}")
    return sub or parent

def _validated_repo_key(config: dict[str, Any]) -> str:
    raw = config.get("repoKey")
    if raw is None:
        repo_root = config.get("repoRoot")
        if not isinstance(repo_root, str) or not repo_root:
            raise AppError("config missing repoKey and repoRoot")
        raw = path_id(real(repo_root))
    if not isinstance(raw, str) or not _SAFE_KEY_RE.fullmatch(raw):
        raise AppError(f"unsafe repoKey for baseline path: {raw!r}")
    return raw

def _strict_within(parent: str, child: str, label: str) -> None:
    if not path_is_within(parent, child) or path_compare_key(parent) == path_compare_key(child):
        raise AppError(f"{label} {child} escapes {parent}")

def _apfs_baselines_hierarchy(config: dict[str, Any]) -> tuple[str, str, str]:
    ext_root = normalize_external_dirs_root(config.get("externalDirsRoot"))
    repo_dir = norm_abs(os.path.join(ext_root, _validated_repo_key(config)))
    baselines_root = norm_abs(os.path.join(repo_dir, "baselines"))
    _strict_within(ext_root, repo_dir, "baseline repo dir")
    _strict_within(repo_dir, baselines_root, "baselines root")
    return ext_root, repo_dir, baselines_root

def _assert_real_dir(path: str, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise AppError(f"{label} does not exist: {path}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise AppError(f"{label} is not a real directory: {path}")

def _assert_no_symlinks_and_resolved(ext_root: str, baselines_root: str, items: list[str], target: str, *, check_resolved: bool) -> None:
    for item in items:
        if os.path.islink(item):
            raise AppError(f"refusing symlink in APFS baseline hierarchy: {item}")
    if check_resolved:
        target_real = real(target)
        _strict_within(real(ext_root), target_real, "resolved APFS baseline path")
        _strict_within(real(baselines_root), target_real, "resolved APFS baseline path")

def _validate_apfs_staging_root(config: dict[str, Any], staging_root: Any, *, must_exist: bool = False) -> str:
    if not isinstance(staging_root, str) or not staging_root.strip() or not os.path.isabs(staging_root):
        raise AppError(f"invalid APFS baseline stagingRoot: {staging_root!r}")
    ext_root, repo_dir, baselines_root = _apfs_baselines_hierarchy(config)
    target = norm_abs(staging_root)
    _strict_within(ext_root, target, "APFS baseline stagingRoot")
    _strict_within(baselines_root, target, "APFS baseline stagingRoot")
    if path_compare_key(os.path.dirname(target)) != path_compare_key(baselines_root) or not _SAFE_KEY_RE.fullmatch(os.path.basename(target)):
        raise AppError(f"APFS baseline stagingRoot {target} must be a direct child of {baselines_root}")
    if must_exist: _assert_real_dir(target, "APFS baseline directory")
    _assert_no_symlinks_and_resolved(ext_root, baselines_root, [ext_root, repo_dir, baselines_root, target], target, check_resolved=os.path.lexists(target))
    return target

def _validate_apfs_seed_path(config: dict[str, Any], rel_path: str, seed_path: Any, *, staging_root: str | None = None, must_exist: bool = False) -> tuple[str, str]:
    clean_rel = normalize_external_dirs([rel_path])[0]
    if not isinstance(seed_path, str) or not seed_path.strip() or not os.path.isabs(seed_path):
        raise AppError(f"invalid APFS baseline seed path for {clean_rel!r}: {seed_path!r}")
    ext_root, repo_dir, baselines_root = _apfs_baselines_hierarchy(config)
    target = norm_abs(seed_path)
    _strict_within(ext_root, target, "APFS baseline seed")
    _strict_within(baselines_root, target, "APFS baseline seed")
    parts = Path(target[len(baselines_root.rstrip("/")) + 1:]).parts
    if len(parts) < 2 or parts[0] in ("", ".", ".."):
        raise AppError(f"APFS baseline seed {target} lacks staging root under {baselines_root}")
    staging = _validate_apfs_staging_root(config, staging_root or os.path.join(baselines_root, parts[0]), must_exist=must_exist)
    expected = norm_abs(os.path.join(staging, clean_rel))
    if path_compare_key(target) != path_compare_key(expected):
        raise AppError(f"APFS baseline seed {target} does not match expected path {expected}")
    walk, cur = [ext_root, repo_dir, baselines_root, staging], staging
    for seg in clean_rel.split("/"): walk.append(cur := os.path.join(cur, seg))
    if must_exist: _assert_real_dir(target, "APFS baseline seed")
    _assert_no_symlinks_and_resolved(ext_root, baselines_root, walk, target, check_resolved=must_exist or os.path.lexists(target))
    return clean_rel, target

def _safe_remove_apfs_baseline_dir(config: dict[str, Any], staging_root: str) -> bool:
    _, repo_dir, baselines_root = _apfs_baselines_hierarchy(config)
    target = _validate_apfs_staging_root(config, staging_root, must_exist=False)
    if not os.path.lexists(target):
        return False
    _assert_real_dir(target, "APFS baseline path")
    rmtree_readonly(target)
    for parent in (baselines_root, repo_dir):
        if os.path.isdir(parent) and not os.path.islink(parent) and directory_is_empty(parent):
            _quiet(f"rmdir {parent}", lambda p=parent: os.rmdir(p))
    return True

def baseline_record_file(config: dict[str, Any]) -> Path:
    return config_paths(config).meta / f"baseline-{project_key(config)}.json"

def _validate_and_normalize_record(config: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    version = raw.get("version")
    if version not in (1, 2):
        raise AppError(f"unsupported baseline record version: {version!r}")
    if raw.get("lfsProject") != config.get("lfsProject") or real(str(raw.get("repoRoot") or "")) != real(config["repoRoot"]):
        raise AppError("baseline record project or repoRoot does not match config")
    kind = raw.get("kind") or ("layerfs_branch" if version == 1 else None)
    if kind not in ("layerfs_branch", "apfs_dir"):
        raise AppError(f"unsupported baseline record kind: {kind!r}")
    git_commit = raw.get("gitCommit")
    if not isinstance(git_commit, str) or not _HEX_SHA_RE.fullmatch(git_commit):
        raise AppError(f"baseline record has invalid gitCommit: {git_commit!r}")
    command = raw.get("command") if "command" in raw else raw.get("buildCommand")
    built_at = raw.get("builtAt") if "builtAt" in raw else raw.get("createdAt")
    if not isinstance(command, str) or not command.strip() or not isinstance(built_at, str) or not built_at.strip():
        raise AppError("baseline record is missing command or builtAt")
    record = {**raw, "kind": kind, "command": command.strip(), "builtAt": built_at.strip()}
    if "commandSource" not in record and isinstance(raw.get("buildCommandSource"), str) and raw["buildCommandSource"].strip():
        record["commandSource"] = raw["buildCommandSource"].strip()
    if kind == "layerfs_branch":
        branch, branch_id, max_mtime = record.get("branch"), record.get("branchId"), record.get("maxMtimeNs")
        if not isinstance(branch, str) or not branch.startswith((V2_BASELINE_BRANCH_PREFIX, BASELINE_BRANCH_PREFIX)):
            raise AppError(f"baseline record has invalid branch: {branch!r}")
        if branch_id is not None and (not isinstance(branch_id, str) or not branch_id.strip()):
            raise AppError(f"baseline record has invalid branchId: {branch_id!r}")
        if not isinstance(max_mtime, int) or isinstance(max_mtime, bool) or max_mtime < 0:
            raise AppError(f"baseline record has invalid maxMtimeNs: {max_mtime!r}")
        return record
    raw_seeds = record.get("externalSeeds")
    if not isinstance(raw_seeds, dict) or not raw_seeds:
        raise AppError("apfs_dir baseline record requires non-empty externalSeeds")
    staging = _validate_apfs_staging_root(config, record["stagingRoot"]) if record.get("stagingRoot") is not None else None
    _, _, baselines_root = _apfs_baselines_hierarchy(config)
    normalized_seeds: dict[str, str] = {}
    for rel, seed_path in raw_seeds.items():
        if not isinstance(rel, str):
            raise AppError(f"invalid externalSeeds key: {rel!r}")
        clean_rel, clean_seed = _validate_apfs_seed_path(config, rel, seed_path, staging_root=staging)
        staging = staging or _validate_apfs_staging_root(config, os.path.join(baselines_root, Path(clean_seed[len(baselines_root.rstrip("/")) + 1:]).parts[0]))
        normalized_seeds[clean_rel] = clean_seed
    record["stagingRoot"], record["externalSeeds"] = staging, normalized_seeds
    return record

def load_baseline_record(config: dict[str, Any]) -> dict[str, Any] | None:
    path = baseline_record_file(config)
    if not path.exists():
        return None
    try:
        raw = read_json(path)
        return _validate_and_normalize_record(config, raw) if isinstance(raw, dict) else (_ for _ in ()).throw(AppError("baseline record is not a JSON object"))
    except (OSError, json.JSONDecodeError, AppError) as exc:
        log("warn", f"ignoring invalid baseline record {path}: {exc}")
        return None

def _save_baseline_record(config: dict[str, Any], record: dict[str, Any]) -> None:
    atomic_write_json(baseline_record_file(config), _validate_and_normalize_record(config, record))

def _baseline_command_from_commit(repo_root: str, commit: str) -> tuple[str, str] | None:
    for filename in (REPO_BASELINE_CONFIG_FILE, BASELINE_CONFIG_FILE):
        proc = run_git(repo_root, ["show", f"{commit}:{filename}"], check=False, timeout=30.0)
        if proc.returncode != 0:
            continue
        try:
            payload = json.loads(proc.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AppError(f"{filename} at {commit[:12]} is not valid JSON: {exc}") from exc
        cmd = (payload.get("baselineCommand") if "baselineCommand" in payload else payload.get("command")) if isinstance(payload, dict) else None
        if not isinstance(cmd, str) or not cmd.strip():
            raise AppError(f"{filename} at {commit[:12]} must be a JSON object with non-empty 'baselineCommand'")
        return cmd.strip(), filename
    return None

def effective_baseline_command(config: dict[str, Any], repo_root: str | None = None, commit: str | None = None) -> tuple[str, str]:
    """Resolve baseline build command: local config first, then repo commit config file."""
    if "baselineCommand" in config and config.get("baselineCommand") is not None:
        raw = config.get("baselineCommand")
        if not isinstance(raw, str) or not raw.strip():
            raise AppError("local baselineCommand in repository config must be a non-empty string")
        return raw.strip(), "local-config"
    repo = real(repo_root or config["repoRoot"])
    target_commit = commit or resolve_commit(repo, str(config.get("baseRef") or "main"))
    if (from_repo := _baseline_command_from_commit(repo, target_commit)) is not None:
        return from_repo
    raise AppError(f"no baseline command configured for {repo}: configure local baselineCommand or add {REPO_BASELINE_CONFIG_FILE} at {target_commit[:12]}")

def configure_baseline(config: dict[str, Any], *, command: str | None = None, clear: bool = False) -> dict[str, Any]:
    """Persist or clear local `baselineCommand` in repository config under project lock."""
    if clear and command is not None:
        raise AppError("--clear and --command cannot be used together")
    if not clear and (not isinstance(command, str) or not command.strip()):
        raise AppError("baseline configure requires a non-empty command or clear=True")
    paths = config_paths(config)
    require_no_maintenance(paths, "baseline configure")
    with file_lock(paths.locks / f"project-{project_key(config)}.lock", timeout=60.0):
        require_no_maintenance(paths, "baseline configure")
        cfg_file = config_file_for_repo(paths, config["repoRoot"])
        target_cfg = load_config(config["repoRoot"], paths=paths)[0] if cfg_file.exists() else dict(config)
        if clear:
            target_cfg.pop("baselineCommand", None)
            config.pop("baselineCommand", None)
            status = "cleared"
        else:
            target_cfg["baselineCommand"] = config["baselineCommand"] = str(command).strip()
            status = "configured"
        saved_path = save_config(target_cfg, paths=paths)
        config["configFile"], config["stateDir"] = str(saved_path), str(paths.root)
    log("baseline", f"local baseline command {status} for {target_cfg['repoRoot']}")
    return {"status": status, "repoRoot": target_cfg["repoRoot"], "lfsProject": target_cfg.get("lfsProject"), "configFile": str(saved_path), "baselineCommand": target_cfg.get("baselineCommand"), "effectiveSource": "local-config" if target_cfg.get("baselineCommand") else REPO_BASELINE_CONFIG_FILE}

def _quiet(label: str, fn: Callable[[], Any]) -> None:
    try:
        fn()
    except Exception as exc:
        log("warn", f"{label}: {exc}")

def _create_baseline_git_admin(config: dict[str, Any], mount_path: str, commit: str) -> str:
    repo, place, admin = config["repoRoot"], os.path.join(str(config_paths(config).tmp), f"wt-admin-{nonce(4)}"), None
    if os.path.lexists(place):
        raise AppError(f"temporary worktree path already exists: {place}")
    try:
        run_git(repo, ["worktree", "add", "--no-checkout", "--detach", "--lock", "--reason", ADMIN_LOCK_CREATE, place, commit])
        admin = real(git_stdout(place, ["rev-parse", "--absolute-git-dir"]))
        validate_admin(repo, admin)
        write_text_atomic(Path(admin) / "gitdir", os.path.join(mount_path, ".git") + "\n")
        if is_mount_point(place):
            raise AppError(f"refusing to remove mounted temporary worktree {place}")
        rmtree_readonly_quiet(place)
        run_git(None, ["read-tree", "HEAD"], env={"GIT_DIR": admin})
        return admin
    except BaseException:
        if admin is not None:
            _quiet(f"failed baseline git admin cleanup {admin}", lambda: (validate_admin(repo, admin), unlock_admin(admin), rmtree_readonly_quiet(admin)))
        if os.path.isdir(place) and not is_mount_point(place):
            rmtree_readonly_quiet(place)
        run_git(repo, ["worktree", "prune"], check=False)
        raise

def _cleanup_baseline_git_admin(config: dict[str, Any], admin: str | None) -> None:
    if not admin:
        return
    repo = config["repoRoot"]
    try:
        if os.path.isdir(admin):
            validate_admin(repo, admin)
            unlock_admin(admin)
            rmtree_readonly_quiet(admin)
    finally:
        run_git(repo, ["worktree", "prune"], check=False)

def _run_build(command_runner: CommandRunner | None, command: str, cwd: str, env: dict[str, str], log_path: Path, timeout: float) -> tuple[int, str]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if command_runner is not None:
            res = command_runner(command, cwd, env, log_path, timeout)
            if res is None: return 0, ""
            if isinstance(res, int) and not isinstance(res, bool): return res, ""
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], int) and not isinstance(res[0], bool): return res[0], str(res[1] or "")
            raise AppError(f"invalid baseline command_runner return value: {res!r}")
        proc = subprocess.run(command, shell=True, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        if command_runner is None:
            log_path.write_bytes(exc.stdout if isinstance(exc.stdout, bytes) else (exc.stdout or "").encode("utf-8", "replace"))
        raise AppError(f"baseline build command timed out after {timeout}s") from exc
    output = proc.stdout or b""
    log_path.write_bytes(output)
    text = output.decode("utf-8", "replace").strip()
    return proc.returncode, text[-2000:] if len(text) > 2000 else text

def _scan_max_mtime_ns(root: str) -> int:
    max_ns = 0
    for cur_dir, dirs, files in os.walk(root, followlinks=False):
        for name in (*dirs, *files):
            try:
                max_ns = max(max_ns, os.lstat(os.path.join(cur_dir, name)).st_mtime_ns)
            except OSError:
                continue
    return max_ns

def _fork_baseline_branch(lfs: Any, project: str, from_branch: str = "main") -> tuple[str, dict[str, Any]]:
    last_exc: Exception | None = None
    for _ in range(8):
        candidate = f"{V2_BASELINE_BRANCH_PREFIX}{nonce(4)}"
        try:
            return candidate, lfs.branch_fork(project, candidate, from_branch)
        except Refusal as exc:
            if exc.code != "Conflict":
                raise
            last_exc = exc
    raise AppError(f"could not allocate non-conflicting baseline branch in {project}: {last_exc}")

def _remove_baseline_branch_best_effort(lfs: Any, project: str, branch: str, branch_id: str | None = None) -> bool:
    try:
        br = lfs.branch_get(project, branch)
        if br is None:
            return False
        if branch_id and br.get("id") and br.get("id") != branch_id:
            log("warn", f"skipping removal of baseline branch {branch}: id mismatch ({br.get('id')} != {branch_id})")
            return False
        lfs.branch_remove(project, branch)
        return True
    except Refusal as exc:
        if LayerFS.is_missing(exc):
            return False
        raise

def _cleanup_temp_mount_dir(paths: Paths, temp_path: str, directory_id: dict[str, int]) -> None:
    if not os.path.lexists(temp_path) or is_mount_point(temp_path) or not path_is_within(str(paths.tmp), temp_path):
        return
    if directory_is_empty(temp_path):
        safe_rmdir(temp_path, directory_id)
    elif dir_identity(temp_path) == directory_id:
        rmtree_readonly(temp_path)

def _export_clean_tree(repo: str, commit: str, destination: str, *, timeout: float = 600.0) -> None:
    if os.path.lexists(destination): rmtree_readonly(destination)
    os.makedirs(destination, exist_ok=True)
    index_dir = tempfile.mkdtemp(prefix="baseline-idx-", dir=os.path.dirname(destination))
    env = {"GIT_INDEX_FILE": os.path.join(index_dir, "index")}
    try:
        run_git(repo, ["read-tree", commit], env=env, timeout=timeout)
        run_git(repo, ["checkout-index", "-a", "-f", f"--prefix={destination.rstrip('/')}/"], env=env, timeout=timeout)
    finally:
        rmtree_readonly_quiet(index_dir)
    if os.path.lexists(os.path.join(destination, ".git")):
        raise AppError(f"exported clean tree at {commit[:12]} unexpectedly contains .git")

def _files_equal(src: str, dst: str) -> bool:
    with open(src, "rb") as sf, open(dst, "rb") as df:
        while (a := sf.read(65536)) == (b := df.read(65536)):
            if not a: return True
        return False

def _remove_tree_entry(path: str) -> None:
    if os.path.lexists(path):
        os.unlink(path) if os.path.islink(path) or not os.path.isdir(path) else rmtree_readonly(path)

def _sync_tree_from_export(export_dir: str, mount_dir: str, *, delete_extra: bool, preserve_symlinks: set[str] | None = None) -> None:
    if not os.path.isdir(mount_dir) or os.path.islink(mount_dir):
        raise AppError(f"baseline mount directory missing: {mount_dir}")
    preserved = preserve_symlinks or set()
    preserved_parents = {"/".join(parts[:i]) for rel in preserved for parts in (rel.split("/"),) for i in range(1, len(parts))}

    def prune_extra(dst_path: str, rel: str) -> None:
        if rel in preserved and os.path.islink(dst_path): return
        if rel in preserved_parents and os.path.isdir(dst_path) and not os.path.islink(dst_path):
            with os.scandir(dst_path) as it:
                children = [(e.path, f"{rel}/{e.name}") for e in it]
            for child_path, child_rel in children: prune_extra(child_path, child_rel)
            if directory_is_empty(dst_path): os.rmdir(dst_path)
            return
        _remove_tree_entry(dst_path)

    def sync_dir(src_dir: str, dst_dir: str, rel_prefix: str) -> None:
        with os.scandir(src_dir) as it:
            src_entries = {e.name: e.path for e in it if rel_prefix or e.name != ".git"}
        if delete_extra:
            with os.scandir(dst_dir) as it:
                extras = [(e.name, e.path) for e in it if (rel_prefix or e.name != ".git") and e.name not in src_entries]
            for name, path in extras: prune_extra(path, f"{rel_prefix}/{name}" if rel_prefix else name)
        for name, src_path in src_entries.items():
            rel, dst_path = (f"{rel_prefix}/{name}" if rel_prefix else name), os.path.join(dst_dir, name)
            if rel in preserved and os.path.islink(dst_path): continue
            src_st, dst_st = os.lstat(src_path), (os.lstat(dst_path) if os.path.lexists(dst_path) else None)
            mode, want = src_st.st_mode, stat.S_IMODE(src_st.st_mode) & 0o777
            if stat.S_ISLNK(mode):
                target = os.readlink(src_path)
                if not (dst_st and stat.S_ISLNK(dst_st.st_mode) and os.readlink(dst_path) == target):
                    _remove_tree_entry(dst_path)
                    os.symlink(target, dst_path)
            elif stat.S_ISDIR(mode):
                if dst_st and (stat.S_ISLNK(dst_st.st_mode) or not stat.S_ISDIR(dst_st.st_mode)):
                    _remove_tree_entry(dst_path)
                    dst_st = None
                os.mkdir(dst_path) if dst_st is None else (os.chmod(dst_path, (stat.S_IMODE(dst_st.st_mode) & 0o777) | 0o700) if stat.S_IMODE(dst_st.st_mode) & 0o700 != 0o700 else None)
                sync_dir(src_path, dst_path, rel)
                if (stat.S_IMODE(os.lstat(dst_path).st_mode) & 0o777) != want: os.chmod(dst_path, want)
            elif stat.S_ISREG(mode):
                is_reg = dst_st is not None and stat.S_ISREG(dst_st.st_mode) and not stat.S_ISLNK(dst_st.st_mode)
                if is_reg and dst_st.st_size == src_st.st_size and _files_equal(src_path, dst_path):
                    if (stat.S_IMODE(dst_st.st_mode) & 0o777) != want: os.chmod(dst_path, want)
                    continue
                if is_reg and stat.S_IMODE(dst_st.st_mode) & 0o200 == 0: os.chmod(dst_path, (stat.S_IMODE(dst_st.st_mode) & 0o777) | 0o200)
                elif dst_st is not None and not is_reg: _remove_tree_entry(dst_path)
                shutil.copyfile(src_path, dst_path, follow_symlinks=False)
                os.chmod(dst_path, want)
    try:
        sync_dir(export_dir, mount_dir, "")
    except OSError as exc:
        raise AppError(f"failed to align baseline source tree in {mount_dir}: {exc}") from exc

def _remove_mount_dotgit(mount_path: str) -> None:
    dotgit = os.path.join(mount_path, ".git")
    try:
        st = os.lstat(dotgit)
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            raise AppError(f"baseline build replaced temporary .git file with a directory: {dotgit}")
        os.unlink(dotgit)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise AppError(f"cannot remove temporary .git pointer {dotgit} after baseline build: {exc}") from exc

def _link_external_seeds_into_mount(mount_path: str, external_seeds: dict[str, str]) -> None:
    mount_norm = norm_abs(mount_path)
    for rel_path, seed_dir in external_seeds.items():
        link_path = norm_abs(os.path.join(mount_norm, rel_path))
        _strict_within(mount_norm, link_path, "baseline external link")
        try:
            os.makedirs(os.path.dirname(link_path), exist_ok=True)
            if os.path.lexists(link_path):
                if stat.S_ISLNK(os.lstat(link_path).st_mode):
                    os.unlink(link_path)
                else:
                    raise AppError(f"refusing to replace non-symlink path {link_path} in baseline build mount")
            os.symlink(seed_dir, link_path)
        except OSError as exc:
            raise AppError(f"failed to link external dir {rel_path} into baseline mount: {exc}") from exc

def _verify_mount_external_symlinks(mount_path: str, external_seeds: dict[str, str]) -> None:
    mount_norm = norm_abs(mount_path)
    for rel_path, seed_dir in external_seeds.items():
        link_path = norm_abs(os.path.join(mount_norm, rel_path))
        try:
            st = os.lstat(link_path)
            if not stat.S_ISLNK(st.st_mode) or path_compare_key(os.readlink(link_path)) != path_compare_key(seed_dir):
                raise AppError(f"baseline build replaced external dir symlink {rel_path}; artifacts would not land in APFS")
        except FileNotFoundError as exc:
            raise AppError(f"baseline build removed external dir symlink {rel_path}") from exc
        except NotADirectoryError as exc:
            raise AppError(f"baseline build replaced parent directory of external dir symlink {rel_path}: {exc}") from exc
        except OSError as exc:
            raise AppError(f"cannot verify external dir symlink {rel_path} after baseline build: {exc}") from exc

def _cleanup_previous_baseline(config: dict[str, Any], lfs: Any, previous: dict[str, Any] | None, *, keep_branch: str | None = None, keep_staging: str | None = None) -> None:
    if not isinstance(previous, dict):
        return
    if previous.get("kind") == "layerfs_branch" and isinstance(previous.get("branch"), str) and previous["branch"] != keep_branch:
        old_b, old_id = previous["branch"], previous.get("branchId")
        _quiet(f"cleanup old baseline branch {old_b}", lambda: _remove_baseline_branch_best_effort(lfs, config["lfsProject"], old_b, old_id))
    elif previous.get("kind") == "apfs_dir" and isinstance(previous.get("stagingRoot"), str):
        old_s = previous["stagingRoot"]
        if not keep_staging or path_compare_key(old_s) != path_compare_key(keep_staging):
            _quiet(f"cleanup old APFS baseline {old_s}", lambda: _safe_remove_apfs_baseline_dir(config, old_s))


def build_baseline(
    config: dict[str, Any], lfs: Any, *, commit: str | None = None, command: str | None = None,
    timeout: float = DEFAULT_BUILD_TIMEOUT, macos: bool | None = None, command_runner: CommandRunner | None = None,
    sync_main_fn: Callable[[dict[str, Any], Any], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Build a platform-appropriate compile baseline (Linux LayerFS branch or macOS APFS dir)."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise AppError(f"invalid baseline build timeout: {timeout!r}")
    kind, external_dirs = backend_kind(macos=macos), normalize_external_dirs(config.get("externalDirs"))
    if kind == "apfs_dir" and not external_dirs:
        raise AppError("macOS APFS baseline requires non-empty externalDirs (e.g. ['target']); configure externalDirs first")
    paths = config_paths(config)
    require_no_maintenance(paths, "baseline")
    with file_lock(paths.locks / f"project-{project_key(config)}.lock", timeout=BASELINE_LOCK_TIMEOUT):
        require_no_maintenance(paths, "baseline")
        repo, project, base_ref, home = real(config["repoRoot"]), config["lfsProject"], str(config.get("baseRef") or "main"), layerfs_home(lfs)
        if config.get("home") and real(str(config["home"])) != home:
            raise AppError(f"config home {config['home']!r} does not match LayerFS home {home!r}")
        previous = load_baseline_record(config)
        sync_result = sync_main_fn(config, lfs) if sync_main_fn is not None else None
        target_commit = resolve_commit(repo, str(commit or (sync_result.get("gitCommit") if isinstance(sync_result, dict) else None) or base_ref))
        configured_at_build: str | None = None
        if command is not None:
            if not isinstance(command, str) or not command.strip():
                raise AppError("baseline build command must be a non-empty string")
            build_cmd, cmd_source = command.strip(), "cli"
            try:
                configured_at_build = effective_baseline_command(config, repo, target_commit)[0]
            except AppError:
                pass
        else:
            build_cmd, cmd_source = effective_baseline_command(config, repo, target_commit)
        started, log_path = time.monotonic(), paths.logs / f"baseline-{project_key(config)}.log"
        staging_root, external_seeds, export_dir = None, {}, None
        temp_branch, branch_id, branch_created, workspace, admin = None, None, False, None, None
        temp_path = norm_abs(os.path.join(str(paths.tmp), f"baseline-{nonce(5)}"))
        os.mkdir(temp_path)
        directory_id = dir_identity(temp_path)
        try:
            if kind == "apfs_dir":
                _, _, baselines_root = _apfs_baselines_hierarchy(config)
                os.makedirs(baselines_root, exist_ok=True)
                staging_root = _validate_apfs_staging_root(config, os.path.join(baselines_root, f"b-{target_commit[:12]}-{nonce(4)}"))
                os.mkdir(staging_root)
                for rel_path in external_dirs:
                    _, seed_dir = _validate_apfs_seed_path(config, rel_path, os.path.join(staging_root, rel_path), staging_root=staging_root)
                    os.makedirs(seed_dir, exist_ok=True)
                    external_seeds[rel_path] = seed_dir
            temp_branch, forked_br = _fork_baseline_branch(lfs, project, "main")
            branch_created, branch_id, temp_name = True, str(forked_br.get("id") or "") or None, f"baseline-{nonce(4)}"
            mount_out = lfs.workspace_mount(project, temp_branch, temp_path, temp_name, writeback=_linux_writeback_enabled(config, macos=macos) if kind == "layerfs_branch" else False)
            workspace = str(mount_out.get("workspace") or f"host:{temp_name}")
            export_dir = tempfile.mkdtemp(prefix="baseline-export-", dir=str(paths.tmp))
            _export_clean_tree(repo, target_commit, export_dir)
            _sync_tree_from_export(export_dir, temp_path, delete_extra=True, preserve_symlinks=set(external_seeds) if kind == "apfs_dir" else None)
            if kind == "apfs_dir":
                rmtree_readonly_quiet(export_dir)
                export_dir = None
            admin = _create_baseline_git_admin(config, temp_path, target_commit)
            git_ptr = Path(temp_path) / ".git"
            if git_ptr.is_dir() and not git_ptr.is_symlink():
                raise AppError(f"baseline mount unexpectedly contains a .git directory: {git_ptr}")
            write_text_atomic(git_ptr, f"gitdir: {admin}\n")
            if kind == "apfs_dir":
                _link_external_seeds_into_mount(temp_path, external_seeds)
            base_env = clean_env()
            path_val = merge_path_env(str(config.get("pathEnv") or ""), base_env.get("PATH", ""))
            cargo_bin = os.path.expanduser("~/.cargo/bin")
            if os.path.isdir(cargo_bin):
                path_val = merge_path_env(path_val, cargo_bin)
            env = {**base_env, "PATH": path_val}
            build_started = time.monotonic()
            rc, tail_text = _run_build(command_runner, build_cmd, temp_path, env, log_path, float(timeout))
            build_duration, build_end_ns = time.monotonic() - build_started, time.time_ns()
            _remove_mount_dotgit(temp_path)
            _cleanup_baseline_git_admin(config, admin)
            admin = None
            if rc != 0:
                raise AppError(f"baseline build command failed with exit code {rc}" + (f":\n{tail_text}" if tail_text else ""))
            common = {
                "version": 2, "kind": kind, "repoRoot": repo, "repoKey": _validated_repo_key(config), "lfsProject": project,
                "home": home, "gitCommit": target_commit, "baseRef": base_ref, "command": build_cmd, "commandSource": cmd_source,
                "builtAt": utc_now(), "buildDurationSeconds": round(build_duration, 3), "buildLog": str(log_path),
                **({"configuredCommandAtBuild": configured_at_build} if cmd_source == "cli" else {}),
            }
            if kind == "layerfs_branch":
                if export_dir is not None:
                    _sync_tree_from_export(export_dir, temp_path, delete_extra=False)
                    rmtree_readonly_quiet(export_dir)
                    export_dir = None
                max_mtime_ns = max(_scan_max_mtime_ns(temp_path), build_end_ns)
                commit_out = lfs.workspace_commit(workspace, f"baseline {base_ref} {target_commit[:12]}")
                br_after = lfs.branch_get(project, temp_branch)
                if br_after is None:
                    raise AppError(f"baseline branch {temp_branch} vanished after commit")
                if branch_id and br_after.get("id") and br_after.get("id") != branch_id:
                    raise AppError(f"baseline branch {temp_branch} identity changed during build")
                lfs.workspace_unmount(workspace, discard=False)
                workspace = None
                _cleanup_temp_mount_dir(paths, temp_path, directory_id)
                record = {**common, "branch": temp_branch, "branchId": str(br_after.get("id") or "") or branch_id, "branchCommit": str(br_after.get("commit") or commit_out.get("commit") or "") or None, "maxMtimeNs": int(max_mtime_ns), "durationSeconds": round(time.monotonic() - started, 3)}
                _save_baseline_record(config, record)
                branch_created = False
                _cleanup_previous_baseline(config, lfs, previous, keep_branch=temp_branch)
                return {**record, "status": "built", "previousBaseline": previous.get("branch") if isinstance(previous, dict) else None, "sync": sync_result}
            _verify_mount_external_symlinks(temp_path, external_seeds)
            lfs.workspace_unmount(workspace, discard=True)
            workspace = None
            lfs.branch_remove(project, temp_branch)
            branch_created = False
            _cleanup_temp_mount_dir(paths, temp_path, directory_id)
            assert staging_root is not None
            validated_seeds = dict(_validate_apfs_seed_path(config, rel, seed, staging_root=staging_root, must_exist=True) for rel, seed in external_seeds.items())
            record = {**common, "stagingRoot": staging_root, "externalDirs": list(external_dirs), "externalSeeds": validated_seeds, "durationSeconds": round(time.monotonic() - started, 3)}
            _save_baseline_record(config, record)
            saved_staging, staging_root = staging_root, None
            _cleanup_previous_baseline(config, lfs, previous, keep_staging=saved_staging)
            return {**record, "status": "built", "previousBaseline": previous.get("stagingRoot") if isinstance(previous, dict) else None, "sync": sync_result}
        except BaseException:
            if export_dir: rmtree_readonly_quiet(export_dir)
            _quiet("baseline .git cleanup", lambda: _remove_mount_dotgit(temp_path))
            if admin: _quiet("baseline git admin cleanup", lambda a=admin: _cleanup_baseline_git_admin(config, a))
            if workspace: _quiet(f"baseline rollback unmount {workspace}", lambda ws=workspace: lfs.workspace_unmount(ws, discard=True))
            if branch_created and temp_branch: _quiet(f"baseline rollback branch remove {temp_branch}", lambda br=temp_branch, bid=branch_id: _remove_baseline_branch_best_effort(lfs, project, br, bid))
            _quiet("baseline temp mount cleanup", lambda: _cleanup_temp_mount_dir(paths, temp_path, directory_id))
            if staging_root: _quiet(f"baseline APFS staging cleanup {staging_root}", lambda st=staging_root: _safe_remove_apfs_baseline_dir(config, st))
            raise


def _resolve_base_commit_or_none(config: dict[str, Any], repo: str, base_commit: str | None = None) -> str | None:
    if base_commit is not None:
        return base_commit
    try:
        return resolve_commit(repo, str(config.get("baseRef") or "main"))
    except AppError:
        return None

def _validate_record_command(config: dict[str, Any], record: dict[str, Any], base_commit: str | None) -> str | None:
    repo = real(config["repoRoot"])
    target_commit = _resolve_base_commit_or_none(config, repo, base_commit)
    try:
        cur_cmd, cur_source = effective_baseline_command(config, repo, target_commit)
    except AppError:
        cur_cmd, cur_source = None, None
    cmd_source, rec_cmd = record.get("commandSource"), record["command"]
    has_local = "baselineCommand" in config and config.get("baselineCommand") is not None
    if cur_cmd is None:
        if cmd_source in ("cli", None):
            if has_local:
                return "command_invalid"
            return "command_missing" if cmd_source == "cli" and record.get("configuredCommandAtBuild") is not None else None
        return "repo_command_invalid" if cmd_source in (REPO_BASELINE_CONFIG_FILE, BASELINE_CONFIG_FILE) else "command_missing"
    if cur_cmd == rec_cmd or (cmd_source == "cli" and isinstance(record.get("configuredCommandAtBuild"), str) and cur_cmd == record["configuredCommandAtBuild"]):
        return None
    return "command_changed" if cur_source == "local-config" else "repo_command_changed"


def _validate_record_live(config: dict[str, Any], record: dict[str, Any], *, lfs: Any = None, macos: bool | None = None, base_commit: str | None = None) -> tuple[BaselineSeed | None, str | None]:
    expected = backend_kind(macos=macos)
    if record["kind"] != expected:
        return None, f"backend_mismatch ({record['kind']} != {expected})"
    if (cmd_reason := _validate_record_command(config, record, base_commit)) is not None:
        return None, cmd_reason
    if expected == "layerfs_branch":
        branch, branch_id, branch_commit = record["branch"], record.get("branchId"), record.get("branchCommit")
        if lfs is not None:
            try:
                br = lfs.branch_get(config["lfsProject"], branch)
            except (Refusal, AppError) as exc:
                return None, f"branch_lookup_failed: {exc}"
            if br is None: return None, "branch_missing"
            if branch_id and br.get("id") != branch_id: return None, "branch_id_mismatch"
            if branch_commit and br.get("commit") is not None and br.get("commit") != branch_commit: return None, "branch_commit_mismatch"
        return BaselineSeed(kind="layerfs_branch", git_commit=record["gitCommit"], branch=branch, branch_id=branch_id, max_mtime_ns=int(record.get("maxMtimeNs") or 0)), None
    configured_dirs = normalize_external_dirs(config.get("externalDirs"))
    if not configured_dirs:
        return None, "external_dirs_empty"
    raw_seeds, staging_root, matched = record.get("externalSeeds") or {}, record.get("stagingRoot"), {}
    for rel_path in configured_dirs:
        if rel_path not in raw_seeds:
            continue
        try:
            clean_rel, clean_seed = _validate_apfs_seed_path(config, rel_path, raw_seeds[rel_path], staging_root=staging_root, must_exist=True)
        except AppError as exc:
            return None, f"apfs_seed_invalid: {exc}"
        matched[clean_rel] = clean_seed
    return (BaselineSeed(kind="apfs_dir", git_commit=record["gitCommit"], external_seeds=matched), None) if matched else (None, "external_dirs_uncovered")

class BaselineManager:
    """`contracts.BaselineProvider` resolving validated Linux or macOS baseline seeds."""
    def __init__(self, lfs: Any = None, *, macos: bool | None = None) -> None:
        self.lfs, self.macos = lfs, macos
    def resolve_for_create(self, config: dict[str, Any], base_commit: str) -> BaselineSeed | None:
        record = load_baseline_record(config)
        if record is None:
            return None
        seed, reason = _validate_record_live(config, record, lfs=self.lfs, macos=self.macos, base_commit=base_commit)
        if seed is None:
            log("warn", f"baseline ignored for {config['repoRoot']}: {reason}")
        return seed

def baseline_status(config: dict[str, Any], lfs: Any = None, *, macos: bool | None = None) -> dict[str, Any]:
    """Report current platform backend, configured command, and baseline record validity."""
    expected, record, repo = backend_kind(macos=macos), load_baseline_record(config), real(config["repoRoot"])
    local_cmd, base_commit = (config.get("baselineCommand") if isinstance(config.get("baselineCommand"), str) else None), _resolve_base_commit_or_none(config, repo)
    try:
        eff_cmd, eff_source = effective_baseline_command(config, repo, base_commit)
    except AppError:
        eff_cmd, eff_source = None, None
    seed, reason = (None, "missing") if record is None else _validate_record_live(config, record, lfs=lfs, macos=macos, base_commit=base_commit)
    return {
        "backend": expected, "repoRoot": repo, "lfsProject": config.get("lfsProject"), "recordFile": str(baseline_record_file(config)),
        "configuredCommand": local_cmd.strip() if local_cmd and local_cmd.strip() else None, "effectiveCommand": eff_cmd, "effectiveCommandSource": eff_source,
        "externalDirs": normalize_external_dirs(config.get("externalDirs")), "exists": record is not None, "valid": seed is not None, "reason": reason, "record": record,
    }

def clear_baseline(config: dict[str, Any], lfs: Any = None) -> dict[str, Any]:
    """Safely remove the active baseline record and its LayerFS branch or APFS directory."""
    paths = config_paths(config)
    require_no_maintenance(paths, "baseline clear")
    with file_lock(paths.locks / f"project-{project_key(config)}.lock", timeout=BASELINE_LOCK_TIMEOUT):
        require_no_maintenance(paths, "baseline clear")
        record_path = baseline_record_file(config)
        if not record_path.exists():
            return {"status": "absent", "kind": None, "removedRecord": False, "removedBranch": None, "removedApfsDir": None}
        try:
            raw = read_json(record_path)
        except (OSError, json.JSONDecodeError):
            raw = None
        if not isinstance(raw, dict):
            record_path.unlink(missing_ok=True)
            return {"status": "cleared", "kind": None, "removedRecord": True, "removedBranch": None, "removedApfsDir": None, "corruptRecord": True}
        record = _validate_and_normalize_record(config, raw)
        removed_branch, removed_apfs_dir, kind = None, None, record["kind"]
        if kind == "layerfs_branch" and lfs is not None and _remove_baseline_branch_best_effort(lfs, config["lfsProject"], record["branch"], record.get("branchId")):
            removed_branch = record["branch"]
        elif kind == "apfs_dir" and isinstance(record.get("stagingRoot"), str) and record["stagingRoot"] and _safe_remove_apfs_baseline_dir(config, record["stagingRoot"]):
            removed_apfs_dir = record["stagingRoot"]
        record_path.unlink(missing_ok=True)
        log("baseline", f"cleared {kind} baseline for {config['repoRoot']}")
        return {"status": "cleared", "kind": kind, "removedRecord": True, "removedBranch": removed_branch, "removedApfsDir": removed_apfs_dir}
