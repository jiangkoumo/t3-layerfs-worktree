"""Git linked-worktree admin management, index refresh, excludes, and HEAD checks."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any, Sequence

from .config import (
    ADMIN_LOCK_CREATE, Paths, clean_env, config_paths, load_receipt, log, nonce,
    norm_abs, normalize_external_dirs, real, write_text_atomic,
)
from .contracts import HeadRecoveryResult, HeadState
from .errors import AppError
from .mounts import directory_is_empty, is_mount_point, rmtree_readonly, rmtree_readonly_quiet, safe_rmdir

EXCLUDE_BLOCK_START = "# >>> t3-lfs-worktree external dirs >>>"
EXCLUDE_BLOCK_END = "# <<< t3-lfs-worktree external dirs <<<"
_EXCLUDE_NO_TRAILING_NL = "# t3-lfs-worktree: no-trailing-newline"
_DETACHED_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = clean_env()
    if extra:
        env.update(extra)
    return env


def run_git(
    repo: str | None,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    check: bool = True,
    input_bytes: bytes | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[bytes]:
    cmd = ["git", *(["-C", repo] if repo is not None else []), *args]
    try:
        proc = subprocess.run(cmd, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env(env), timeout=timeout)
    except FileNotFoundError as exc:
        raise AppError("git executable not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise AppError(f"git {' '.join(args)} timed out after {timeout}s") from exc
    if check and proc.returncode != 0:
        raise AppError(f"git {' '.join(args)} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc


def git_stdout(repo: str | None, args: list[str], *, env: dict[str, str] | None = None, timeout: float = 120.0) -> str:
    return run_git(repo, args, env=env, timeout=timeout).stdout.decode("utf-8", "replace").strip()


def is_git_repo_root(path: str) -> bool:
    entry = os.path.join(path, ".git")
    if not os.path.lexists(entry):
        return False
    try:
        st = os.stat(entry)
    except OSError:
        return False
    return True if not stat.S_ISDIR(st.st_mode) else os.path.exists(os.path.join(entry, "HEAD"))


def git_common_dir(repo: str) -> str:
    return real(git_stdout(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"]))


def resolve_commit(repo: str, ref: str) -> str:
    ref = ref.strip()
    if not ref:
        raise AppError("empty git ref")
    candidates = [ref]
    if not ref.startswith("refs/") and "/" not in ref:
        candidates.append(f"refs/remotes/origin/{ref}")
    for candidate in candidates:
        proc = run_git(repo, ["rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"], check=False)
        if proc.returncode == 0:
            return proc.stdout.decode("utf-8", "replace").strip()
    raise AppError(f"cannot resolve git ref {ref!r} in {repo}")


def detect_base_ref(repo: str) -> str:
    proc = run_git(repo, ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], check=False)
    if proc.returncode == 0:
        value = proc.stdout.decode("utf-8", "replace").strip().removeprefix("origin/")
        if value:
            return value
    for name in ("main", "master"):
        if run_git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{name}"], check=False).returncode == 0:
            return name
    proc = run_git(repo, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.decode("utf-8", "replace").strip()
    raise AppError(f"cannot determine git base branch in {repo}; pass --base-ref")


def find_worktree_admin(repo: str, root: str) -> str | None:
    worktrees = os.path.join(git_common_dir(repo), "worktrees")
    target = real(os.path.join(root, ".git"))
    try:
        entries = os.listdir(worktrees)
    except FileNotFoundError:
        return None
    matches: list[str] = []
    for entry in entries:
        admin = os.path.join(worktrees, entry)
        if os.path.islink(admin) or not os.path.isdir(admin):
            continue
        try:
            gd = Path(admin, "gitdir").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if real(gd) == target:
            matches.append(admin)
    if len(matches) > 1:
        raise AppError(f"multiple git worktree admin dirs point at {root}: {matches}")
    return matches[0] if matches else None


def validate_admin(repo: str, admin: str) -> None:
    common = git_common_dir(repo)
    worktrees = os.path.join(common, "worktrees")
    if os.path.islink(admin) or not os.path.isdir(admin):
        raise AppError(f"invalid git admin directory: {admin}")
    if os.path.commonpath([real(admin), real(worktrees)]) != real(worktrees):
        raise AppError(f"git admin directory outside common worktrees: {admin}")
    try:
        commondir = Path(admin, "commondir").read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise AppError(f"git admin directory lacks commondir: {admin}") from exc
    if real(os.path.join(admin, commondir)) != common:
        raise AppError(f"git admin directory points to another repository: {admin}")


def read_admin_lock_reason(admin: str) -> str | None:
    try:
        text = Path(admin, "locked").read_text(encoding="utf-8", errors="replace").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AppError(f"cannot read git admin lock {admin}: {exc}") from exc
    return text or "locked"


def lock_admin(admin: str, reason: str) -> None:
    write_text_atomic(Path(admin, "locked"), reason)

def unlock_admin(admin: str) -> None:
    Path(admin, "locked").unlink(missing_ok=True)

def read_admin_head_branch(admin: str | None) -> str | None:
    if not admin or not os.path.isdir(admin):
        return None
    try:
        head = Path(admin, "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else None


def cleanup_stale_layout_admins(config: dict[str, Any], repo: str, paths: Paths) -> list[str]:
    """Remove admins left locked by an interrupted create (caller holds project lock)."""
    worktrees = os.path.join(git_common_dir(repo), "worktrees")
    try:
        entries = sorted(os.listdir(worktrees))
    except FileNotFoundError:
        return []
    cleaned: list[str] = []
    for entry in entries:
        admin = os.path.join(worktrees, entry)
        if os.path.islink(admin) or not os.path.isdir(admin):
            continue
        try:
            if read_admin_lock_reason(admin) != ADMIN_LOCK_CREATE:
                continue
            validate_admin(repo, admin)
        except AppError as exc:
            log("warn", f"skipped locked git admin {admin}: {exc}")
            continue
        target_root = None
        try:
            target = Path(admin, "gitdir").read_text(encoding="utf-8").strip()
            if target and os.path.basename(target) == ".git":
                target_root = norm_abs(os.path.dirname(target))
        except OSError:
            pass
        receipt = load_receipt(config, target_root) if target_root else None
        if receipt is not None and receipt.get("phase") == "mounted" and receipt.get("gitAdmin") == admin:
            unlock_admin(admin)
            log("warn", f"unlocked stale create lock on mounted git admin {admin}")
            cleaned.append(admin)
            continue
        unlock_admin(admin)
        rmtree_readonly_quiet(admin)
        if target_root:
            try:
                if (
                    os.path.commonpath([real(target_root), real(paths.tmp)]) == real(paths.tmp)
                    and os.path.isdir(target_root)
                    and not is_mount_point(target_root)
                    and directory_is_empty(target_root)
                ):
                    safe_rmdir(target_root)
            except (OSError, ValueError, AppError):
                pass
        cleaned.append(admin)
        log("warn", f"removed stale locked git admin {admin} left by interrupted create")
    if cleaned:
        run_git(repo, ["worktree", "prune"], check=False)
    return cleaned


def ensure_git_admin(config: dict[str, Any], root: str, branch: str, start_ref: str | None) -> tuple[str, bool]:
    """Return (admin dir, created_now); keeps a create lock until mount succeeds."""
    repo = config["repoRoot"]
    branch_exists = run_git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False).returncode == 0
    admin = find_worktree_admin(repo, root)
    if admin is not None:
        validate_admin(repo, admin)
        if not branch_exists:
            raise AppError(f"git admin {admin} exists but branch {branch} does not")
        try:
            head = Path(admin, "HEAD").read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise AppError(f"cannot read HEAD of git admin {admin}: {exc}") from exc
        if head.startswith("ref: "):
            ref = head[len("ref: "):]
            if run_git(repo, ["show-ref", "--verify", "--quiet", ref], check=False).returncode != 0:
                raise AppError(f"git admin {admin} references missing git ref {ref}")
        else:
            if not _DETACHED_SHA_RE.fullmatch(head):
                raise AppError(f"git admin {admin} has invalid detached HEAD {head!r}")
            if run_git(repo, ["cat-file", "-e", f"{head}^{{commit}}"], check=False).returncode != 0:
                raise AppError(f"git admin {admin} points at missing detached commit {head}")
        if not os.path.exists(os.path.join(admin, "index")):
            run_git(None, ["read-tree", "HEAD"], env={"GIT_DIR": admin})
        return admin, False

    place = os.path.join(config_paths(config).tmp, f"wt-admin-{nonce(4)}")
    if os.path.lexists(place):
        raise AppError(f"temporary worktree path already exists: {place}")
    os.makedirs(git_common_dir(repo), exist_ok=True)
    args = ["worktree", "add", "--no-checkout", "--lock", "--reason", ADMIN_LOCK_CREATE]
    if branch_exists:
        args += [place, branch]
    else:
        if not start_ref:
            raise AppError(f"branch {branch} does not exist and no base ref was supplied")
        args += ["-b", branch, place, start_ref]
    created_admin: str | None = None
    try:
        run_git(repo, args)
        admin = real(git_stdout(place, ["rev-parse", "--absolute-git-dir"]))
        created_admin = admin
        validate_admin(repo, admin)
        write_text_atomic(Path(admin) / "gitdir", os.path.join(root, ".git") + "\n")
        if is_mount_point(place):
            raise AppError(f"refusing to remove mounted temporary worktree {place}")
        rmtree_readonly(place)
    except BaseException:
        if created_admin is not None:
            try:
                validate_admin(repo, created_admin)
                unlock_admin(created_admin)
                rmtree_readonly_quiet(created_admin)
            except Exception as exc:
                log("warn", f"could not remove failed git admin {created_admin}: {exc}")
        if os.path.isdir(place) and not is_mount_point(place):
            rmtree_readonly_quiet(place)
        run_git(repo, ["worktree", "prune"], check=False)
        if not branch_exists:
            try:
                if run_git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False).returncode == 0:
                    run_git(repo, ["update-ref", "-d", f"refs/heads/{branch}"], check=False)
                    log("warn", f"removed newly created git branch {branch} after failed git admin setup")
            except Exception as exc:
                log("warn", f"could not remove newly created git branch {branch}: {exc}")
        raise
    run_git(None, ["read-tree", "HEAD"], env={"GIT_DIR": admin})
    return admin, True


def refresh_worktree_index(root: str, *, timeout: float = 120.0) -> bool:
    """Warm stat cache via `git update-index --refresh`; returns False on dirty tree (rc=1)."""
    proc = run_git(root, ["update-index", "--refresh"], check=False, timeout=timeout)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    stderr = proc.stderr.decode("utf-8", "replace").strip()
    log("warn", f"git update-index --refresh failed for {root} (rc={proc.returncode}): {stderr}")
    raise AppError(f"git update-index --refresh failed for {root}: {stderr or proc.returncode}")


def _split_lf_lines(text: str) -> list[str]:
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def sync_managed_excludes(repo_root: str, rel_paths: Sequence[str]) -> Path:
    """Idempotently maintain root-anchored external dir excludes in <git-common-dir>/info/exclude."""
    normalized = normalize_external_dirs(list(rel_paths))
    exclude_path = Path(git_common_dir(repo_root)) / "info" / "exclude"
    existing = exclude_path.read_bytes().decode("utf-8") if exclude_path.exists() else ""

    lines = _split_lf_lines(existing)
    starts = [i for i, ln in enumerate(lines) if ln.strip() == EXCLUDE_BLOCK_START]
    ends = [i for i, ln in enumerate(lines) if ln.strip() == EXCLUDE_BLOCK_END]
    if len(starts) != len(ends) or len(starts) > 1 or (starts and ends[0] < starts[0]):
        raise AppError(f"malformed managed exclude block in {exclude_path}")

    had_synthetic_nl = False
    if starts:
        s_idx, e_idx = starts[0], ends[0]
        block_body = [ln.strip() for ln in lines[s_idx + 1 : e_idx]]
        had_synthetic_nl = _EXCLUDE_NO_TRAILING_NL in block_body
        before = "".join(lines[:s_idx])
        after = "".join(lines[e_idx + 1 :])
        if had_synthetic_nl and before.endswith("\n"):
            before = before[:-1]
    else:
        before = existing
        after = ""

    if normalized:
        needs_leading_nl = bool(before) and not before.endswith("\n")
        block_lines = [EXCLUDE_BLOCK_START]
        if needs_leading_nl:
            block_lines.append(_EXCLUDE_NO_TRAILING_NL)
        block_lines.extend(f"/{rel}" for rel in normalized)
        block_lines.append(EXCLUDE_BLOCK_END)
        block = ("\n" if needs_leading_nl else "") + "\n".join(block_lines) + "\n"
        new_content = before + block + after
    else:
        if had_synthetic_nl and after and not before.endswith("\n"):
            before += "\n"
        new_content = before + after

    if new_content != existing and (exclude_path.exists() or new_content):
        write_text_atomic(exclude_path, new_content)
    return exclude_path


def _detect_in_progress_op(admin: str) -> str | None:
    p = Path(admin)
    if (p / "rebase-merge").exists() or (p / "rebase-apply").exists():
        return "rebase"
    for marker, op in (("MERGE_HEAD", "merge"), ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert")):
        if (p / marker).exists():
            return op
    if (p / "BISECT_LOG").exists() or (p / "BISECT_START").exists():
        return "bisect"
    if (p / "sequencer").is_dir() and any((p / "sequencer").iterdir()):
        return "sequencer"
    return None


def inspect_worktree_head_state(root: str, admin: str) -> HeadState:
    if not admin or not os.path.isdir(admin):
        raise AppError(f"git admin directory does not exist: {admin}")
    if not root or not os.path.isdir(root):
        raise AppError(f"worktree root directory does not exist: {root}")
    env = {"GIT_DIR": admin, "GIT_WORK_TREE": root}
    head_sha = git_stdout(root, ["rev-parse", "--verify", "HEAD^{commit}"], env=env)
    branch = read_admin_head_branch(admin)
    proc = run_git(root, ["diff", "--cached", "--quiet"], env=env, check=False)
    if proc.returncode not in (0, 1):
        raise AppError(f"git diff --cached --quiet failed for {root}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return HeadState(
        head_sha=head_sha,
        branch=branch,
        detached=branch is None,
        in_progress_op=_detect_in_progress_op(admin),
        index_clean=proc.returncode == 0,
    )


def sync_worktree_to_head_if_clean_index(root: str, admin: str) -> HeadRecoveryResult:
    """Reset tracked files to HEAD only when no git op is active and index matches HEAD."""
    state = inspect_worktree_head_state(root, admin)
    if state.in_progress_op is not None:
        return HeadRecoveryResult(synced=False, reason=f"in_progress_{state.in_progress_op}", head_state=state)
    if not state.index_clean:
        return HeadRecoveryResult(synced=False, reason="dirty_index", head_state=state)
    run_git(root, ["reset", "--hard", "HEAD"], env={"GIT_DIR": admin, "GIT_WORK_TREE": root})
    return HeadRecoveryResult(synced=True, reason="synced_to_head", head_state=state)
