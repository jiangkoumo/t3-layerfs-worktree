"""Command-line interface and subcommand dispatch for t3-layerfs-worktree v2."""

from __future__ import annotations

import argparse, json, os, sys
from typing import Any

from . import config as _cfg_mod
from .automation import (
    auto_baseline_status, auto_baseline_tick, auto_onboard_once, auto_onboard_status,
    configure_auto_baseline, configure_auto_onboard, lazy_init_for_create,
)
from .baseline import (
    BaselineManager, baseline_status, build_baseline, clear_baseline, configure_baseline,
    resolve_baseline_repo,
)
from .config import (
    Paths, file_lock, load_config, load_config_for_repo_path, norm_abs, normalize_external_dirs,
    project_key, read_json, receipt_file_for_root, require_no_maintenance,
)
from .errors import AppError, MaintenanceActiveError, Refusal
from .layerfs import LayerFS, raise_nofile_limit
from .lifecycle import (
    create_layout_plan, fork_snapshot_layout, history_layout, init_repo, remove_layout_plan,
    remove_layout_root, resolve_layout_plan, restore_layout, settle_layouts, snapshot_layouts,
    sync_main_locked,
)
from .ops import DEFAULT_UPGRADE_STOP_TIMEOUT, doctor_report, gc_state, install_tool, status_report, upgrade_runtime
from .watch import watch_loop


def _parse_external_dirs_arg(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    if raw.strip() == "":
        return []
    return normalize_external_dirs([part.strip() for part in raw.split(",")])


def _default_worktree_path(path_arg: str | None) -> str:
    return path_arg or os.environ.get("T3CODE_WORKTREE_PATH") or os.environ.get("T3_WORKTREE_ROOT") or os.getcwd()


def _load_config_for_worktree(path_val: str) -> tuple[dict[str, Any], Paths]:
    paths = Paths()
    rec = read_json(receipt_file_for_root(paths, norm_abs(path_val)))
    if isinstance(rec, dict) and isinstance(rec.get("repoRoot"), str) and rec["repoRoot"]:
        return load_config(rec["repoRoot"], paths=paths)
    return load_config_for_repo_path(path_val, paths=paths)


def _format_human(cmd: str, result: dict[str, Any]) -> str:
    if cmd == "status":
        lines = [
            f"maintenance: {result['maintenance']['planId']} ({result['maintenance'].get('phase')})" if result.get("maintenance") else "maintenance: inactive",
            f"watch: running pid={result['watch']['pid']}" if result.get("watch") else "watch: stopped",
            f"repositories: {len(result.get('repositories') or [])}, receipts: {len(result.get('receipts') or [])}",
        ]
        if isinstance(ao := result.get("autoOnboard"), dict):
            lines.append(f"auto-onboard: {'enabled' if ao.get('enabled') else 'disabled'} (db={ao.get('t3StateDb')})")
        if isinstance(ab := result.get("autoBaseline"), dict):
            lines.append(f"auto-baseline: {'enabled' if ab.get('enabled') else 'disabled'} (backend={ab.get('backend')}, running={bool(ab.get('running'))})")
        for r in result.get("repositories") or []:
            lines.append(f"  repo {r['repoRoot']} -> {r['lfsProject']} (workspaces={r.get('hostWorkspacesActual')}/{r.get('workspaceCapacity')}, externalDirs={r.get('externalDirs')})")
        for rec in result.get("receipts") or []:
            lines.append(f"  worktree {rec['root']} phase={rec.get('phase')} healthy={rec.get('healthy')} branch={rec.get('lfsBranch')}")
        for w in result.get("warnings") or []:
            lines.append(f"  warning: {w}")
        return "\n".join(lines)
    if cmd == "doctor":
        lines = [f"doctor: {'ok' if result.get('ok') else 'issues found'} (issues={len(result.get('issues') or [])}, fixes={len(result.get('fixes') or [])}, warnings={len(result.get('warnings') or [])})"]
        for item in result.get("fixes") or []:
            lines.append(f"  fixed [{item.get('code')}]: {item.get('message') or item.get('root') or item.get('repoRoot')}")
        for item in result.get("issues") or []:
            lines.append(f"  issue [{item.get('code')}]: {item.get('message') or item.get('root') or item.get('repoRoot')}")
        for item in result.get("warnings") or []:
            lines.append(f"  warning [{item.get('code')}]: {item.get('message') or item.get('root') or item.get('repoRoot')}")
        return "\n".join(lines)
    if cmd == "history":
        commits = result.get("commits") or []
        lines = [f"history {result.get('lfsProject')}/{result.get('lfsBranch')} ({len(commits)} commits):"]
        for c in commits:
            lines.append(f"  {str(c.get('commit') or '')[:12]}  {c.get('created_at') or ''}  {c.get('message') or ''}")
        return "\n".join(lines)
    if cmd == "install":
        lines = [f"installed ({result.get('mode')}): {result.get('binPath')}"]
        if result.get("pkgDir"):
            lines.append(f"package: {result['pkgDir']}")
        if result.get("serviceFile"):
            lines.append(f"service: {result['serviceFile']}")
        if not result.get("inPath"):
            lines.append("note: ~/.local/bin is not currently in PATH")
        return "\n".join(lines)
    if cmd == "gc":
        return (
            f"gc: removed receipts={len(result.get('removedReceipts') or [])}, "
            f"tmp={len(result.get('removedTmp') or [])}, externalDirs={len(result.get('removedExternalDirs') or [])}, "
            f"admins={len(result.get('cleanedAdmins') or [])}, compacted={len(result.get('compactedStores') or [])}"
        )
    if cmd == "upgrade":
        return f"upgraded runtime to {result.get('targetRuntime')} (stores={result.get('upgradedStores')}, remounted={len(result.get('remounted') or [])})"
    parts = [f"{cmd}: {result.get('status', 'ok')}"]
    for key in ("root", "repoRoot", "lfsProject", "lfsBranch", "workspace", "commit", "restoredCommit", "backend", "valid", "reason"):
        if result.get(key) is not None:
            parts.append(f"{key}={result[key]}")
    return " ".join(parts)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="t3-lfs-worktree", description="Manage LayerFS-backed git worktrees for T3 Code (v2).")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p = sub.add_parser("install", help="Install CLI launcher and platform watch service file")
    p.add_argument("--copy", action="store_true", help="Copy package instead of symlinking repo script")
    p.add_argument("--json", action="store_true", help="Output JSON")

    p = sub.add_parser("init", help="Initialize or update a repository for LayerFS worktrees")
    p.add_argument("--project", required=True, help="LayerFS project as <store>/<project>")
    p.add_argument("--repo", default=None, help="Repository path (defaults to cwd)")
    p.add_argument("--layerfs-bin", default=None, help="Path to layerfs binary")
    p.add_argument("--layerfs-root", default=None, help="Override LAYERFS_ROOT")
    p.add_argument("--layerfs-bundle", default=None, help="Override LAYERFS_BUNDLE")
    p.add_argument("--base-ref", default=None, help="Git base ref for LayerFS main")
    p.add_argument("--caller", default=None, help="LAYERFS_CALLER identifier")
    wb = p.add_mutually_exclusive_group()
    wb.add_argument("--writeback", dest="writeback", action="store_true", default=None, help="Enable Linux FUSE writeback")
    wb.add_argument("--no-writeback", dest="writeback", action="store_false", help="Disable Linux FUSE writeback")
    p.add_argument("--workspaces", type=int, default=None, help="Host workspace capacity (1..256, default 64)")
    kb = p.add_mutually_exclusive_group()
    kb.add_argument("--keep-branch-on-remove", dest="keep_branch_on_remove", action="store_true", default=None)
    kb.add_argument("--discard-branch-on-remove", dest="keep_branch_on_remove", action="store_false")
    p.add_argument("--external-dirs", default=None, help="Comma-separated relative dirs to externalize ('' clears)")
    p.add_argument("--external-dirs-root", default=None, help="Root directory for externalized dirs")
    p.add_argument("--json", action="store_true", help="Output JSON")

    p = sub.add_parser("create", help="Create LayerFS worktree(s) from T3 layout environment")
    p.add_argument("--json", action="store_true", help="Output JSON")

    p = sub.add_parser("remove", help="Remove LayerFS worktree(s)")
    p.add_argument("--path", default=None, help="Single worktree path to remove")
    rkb = p.add_mutually_exclusive_group()
    rkb.add_argument("--keep-branch", dest="keep_branch", action="store_true", default=None)
    rkb.add_argument("--discard-branch", dest="keep_branch", action="store_false")
    p.add_argument("--json", action="store_true", help="Output JSON")

    for name, help_txt in (("settle", "Snapshot mounted worktree(s) on thread settle (no unmount)"), ("snapshot", "Manually snapshot mounted worktree(s)")):
        p = sub.add_parser(name, help=help_txt)
        p.add_argument("--path", default=None, help="Worktree or task root path")
        p.add_argument("--json", action="store_true", help="Output JSON")

    p = sub.add_parser("sync", help="Sync LayerFS main branch with git baseRef")
    p.add_argument("--repo", default=None, help="Repository path (defaults to cwd)")
    p.add_argument("--force", action="store_true", help="Force re-sync even if commit matches")
    p.add_argument("--json", action="store_true", help="Output JSON")

    p = sub.add_parser("history", help="List LayerFS snapshot commits for a worktree")
    p.add_argument("--path", default=None, help="Worktree path")
    p.add_argument("--limit", type=int, default=30, help="Maximum commits to list")
    p.add_argument("--json", action="store_true", help="Output JSON")

    p = sub.add_parser("restore", help="Restore a worktree to an earlier LayerFS snapshot commit")
    p.add_argument("--commit", required=True, help="LayerFS commit id or prefix")
    p.add_argument("--path", default=None, help="Worktree path")
    p.add_argument("--discard", action="store_true", help="Discard uncommitted changes instead of safety snapshot")
    p.add_argument("--json", action="store_true", help="Output JSON")

    p = sub.add_parser("fork-snapshot", help="Fork a LayerFS snapshot into a new worktree")
    p.add_argument("--commit", required=True, help="LayerFS commit id or prefix")
    p.add_argument("--path", required=True, help="Destination worktree path")
    p.add_argument("--source", default=None, help="Source worktree path")
    p.add_argument("--branch", default=None, help="New git branch name")
    p.add_argument("--json", action="store_true", help="Output JSON")

    bp = sub.add_parser("baseline", help="Manage compile baselines (build/configure/status/clear)")
    bp.add_argument("--repo", default=None, help="Repository path")
    bp.add_argument("--command", default=None, help="Override build command")
    bp.add_argument("--json", action="store_true", help="Output JSON")
    bsub = bp.add_subparsers(dest="baseline_action")
    for act in ("build", "configure", "status", "clear"):
        sp = bsub.add_parser(act, help=f"Baseline {act}")
        sp.add_argument("--repo", dest="sub_repo", default=None, help="Repository path")
        sp.add_argument("--json", dest="sub_json", action="store_true", help="Output JSON")
        if act == "build":
            sp.add_argument("--command", dest="sub_command", default=None, help="Override build command")
            sp.add_argument("--commit", default=None, help="Git commit to build baseline at")
        elif act == "configure":
            grp = sp.add_mutually_exclusive_group()
            grp.add_argument("--command", dest="sub_command", default=None, help="Local baseline command")
            grp.add_argument("--clear", action="store_true", help="Clear local baseline command")

    p = sub.add_parser("watch", help="Run minimal mount recovery & external-link watch daemon")
    p.add_argument("--interval", type=float, default=1.0, help="Patrol interval in seconds")

    p = sub.add_parser("status", help="Show status of repositories, receipts, watch, and maintenance")
    p.add_argument("--json", action="store_true", help="Output JSON")

    p = sub.add_parser("doctor", help="Audit and optionally repair repositories and worktrees")
    p.add_argument("--fix", action="store_true", help="Apply safe repairs")
    p.add_argument("--json", action="store_true", help="Output JSON")

    p = sub.add_parser("gc", help="Garbage-collect dead receipts, tmp dirs, orphan APFS dirs, and stale admins")
    p.add_argument("--compact", action="store_true", help="Compact deduplicated LayerFS stores")
    p.add_argument("--json", action="store_true", help="Output JSON")

    p = sub.add_parser("upgrade", help="Atomically switch LayerFS runtime and upgrade stores")
    p.add_argument("--to", required=True, help="Target LayerFS runtime directory")
    p.add_argument("--stop-timeout", type=float, default=DEFAULT_UPGRADE_STOP_TIMEOUT, help=f"Seconds to wait for host daemons to idle-exit (default {int(DEFAULT_UPGRADE_STOP_TIMEOUT)})")
    p.add_argument("--json", action="store_true", help="Output JSON")

    ao = sub.add_parser("auto-onboard", help="Manage read-only T3 project auto-onboard discovery")
    ao.add_argument("--json", action="store_true", help="Output JSON")
    aosub = ao.add_subparsers(dest="auto_onboard_action", required=True)
    for act in ("status", "disable", "scan"):
        sp = aosub.add_parser(act, help=f"Auto-onboard {act}")
        sp.add_argument("--json", dest="sub_json", action="store_true", help="Output JSON")
    ao_en = aosub.add_parser("enable", help="Enable auto-onboard discovery")
    ao_en.add_argument("--t3-db", default=None, help="Path to T3 statev2.sqlite")
    ao_en.add_argument("--layerfs-bin", default=None, help="Default layerfs binary path")
    ao_en.add_argument("--layerfs-root", default=None, help="Default LAYERFS_ROOT override")
    ao_en.add_argument("--store", default=None, help="Default LayerFS store name")
    ao_en.add_argument("--exclude", action="append", default=None, help="Path to exclude (repeatable)")
    ao_en.add_argument("--scan-seconds", type=float, default=None, help="Scan interval in seconds")
    ao_en.add_argument("--retry-seconds", type=float, default=None, help="Initial retry backoff in seconds")
    ao_en.add_argument("--json", dest="sub_json", action="store_true", help="Output JSON")

    ab = sub.add_parser("auto-baseline", help="Manage macOS APFS automatic baseline warmup/refresh")
    ab.add_argument("--json", action="store_true", help="Output JSON")
    absub = ab.add_subparsers(dest="auto_baseline_action", required=True)
    for act in ("status", "disable"):
        sp = absub.add_parser(act, help=f"Auto-baseline {act}")
        sp.add_argument("--json", dest="sub_json", action="store_true", help="Output JSON")
    ab_en = absub.add_parser("enable", help="Enable auto-baseline scheduling")
    ab_en.add_argument("--min-free-gb", type=float, default=None, help="Minimum free GiB required")
    ab_en.add_argument("--max-load", type=float, default=None, help="Maximum 1-minute load average")
    ab_en.add_argument("--refresh-hours", type=float, default=None, help="Refresh interval in hours")
    ab_en.add_argument("--json", dest="sub_json", action="store_true", help="Output JSON")
    ab_tick = absub.add_parser("tick", help="Evaluate or run one auto-baseline cycle")
    ab_tick.add_argument("--dry-run", action="store_true", help="Evaluate candidates and gates without building")
    ab_tick.add_argument("--json", dest="sub_json", action="store_true", help="Output JSON")

    return parser


def _dispatch(args: argparse.Namespace) -> tuple[dict[str, Any] | None, int]:
    cmd = args.subcommand
    if cmd == "install":
        return install_tool(copy=bool(args.copy)), 0
    if cmd == "init":
        res = init_repo(
            args.repo, args.project,
            layerfs_bin=args.layerfs_bin, layerfs_root=args.layerfs_root, layerfs_bundle=args.layerfs_bundle,
            base_ref=args.base_ref, caller=args.caller, writeback=args.writeback,
            workspace_capacity=args.workspaces, keep_branch_on_remove=args.keep_branch_on_remove,
            external_dirs=_parse_external_dirs_arg(args.external_dirs), external_dirs_root=args.external_dirs_root,
        )
        return res, 0
    if cmd == "create":
        plan = resolve_layout_plan(auto_init_fn=lazy_init_for_create)
        return create_layout_plan(plan, baseline_provider=BaselineManager()), 0
    if cmd == "remove":
        if args.path:
            cfg, _ = _load_config_for_worktree(args.path)
            return remove_layout_root(cfg, LayerFS(cfg), args.path, keep_branch=args.keep_branch), 0
        plan = resolve_layout_plan()
        return remove_layout_plan(plan, keep_branch=args.keep_branch), 0
    if cmd == "settle":
        return settle_layouts(args.path), 0
    if cmd == "snapshot":
        return snapshot_layouts(args.path), 0
    if cmd == "sync":
        cfg, paths = load_config_for_repo_path(args.repo or os.getcwd())
        require_no_maintenance(paths, "sync")
        with file_lock(paths.locks / f"project-{project_key(cfg)}.lock", timeout=180.0):
            require_no_maintenance(paths, "sync")
            return sync_main_locked(cfg, LayerFS(cfg), force=bool(args.force)), 0
    if cmd == "history":
        target = _default_worktree_path(args.path)
        cfg, _ = _load_config_for_worktree(target)
        return history_layout(cfg, LayerFS(cfg), args.path, limit=args.limit), 0
    if cmd == "restore":
        target = _default_worktree_path(args.path)
        cfg, _ = _load_config_for_worktree(target)
        return restore_layout(cfg, LayerFS(cfg), args.commit, args.path, discard=bool(args.discard)), 0
    if cmd == "fork-snapshot":
        src = _default_worktree_path(args.source)
        cfg, _ = _load_config_for_worktree(src)
        return fork_snapshot_layout(cfg, LayerFS(cfg), args.commit, args.path, source_path=args.source, git_branch=args.branch), 0
    if cmd == "baseline":
        repo = resolve_baseline_repo(args.repo, getattr(args, "sub_repo", None))
        cfg, _ = load_config_for_repo_path(repo or os.getcwd())
        action = getattr(args, "baseline_action", None) or "build"
        parent_cmd, sub_cmd = getattr(args, "command", None), getattr(args, "sub_command", None)
        if parent_cmd is not None and sub_cmd is not None and parent_cmd != sub_cmd:
            raise AppError("conflicting --command options between baseline and subcommand")
        cmd_val = sub_cmd if sub_cmd is not None else parent_cmd
        if action == "configure":
            return configure_baseline(cfg, command=cmd_val, clear=bool(getattr(args, "clear", False))), 0
        if action == "status":
            return baseline_status(cfg, LayerFS(cfg)), 0
        if action == "clear":
            return clear_baseline(cfg, LayerFS(cfg)), 0
        return build_baseline(cfg, LayerFS(cfg), commit=getattr(args, "commit", None), command=cmd_val, sync_main_fn=sync_main_locked), 0
    if cmd == "watch":
        return None, watch_loop(interval=args.interval)
    if cmd == "status":
        return status_report(), 0
    if cmd == "doctor":
        res = doctor_report(fix=bool(args.fix))
        return res, (0 if res.get("ok") else 1)
    if cmd == "gc":
        return gc_state(compact=bool(args.compact)), 0
    if cmd == "upgrade":
        return upgrade_runtime(args.to, stop_timeout=args.stop_timeout), 0
    if cmd == "auto-onboard":
        paths, act = Paths(), args.auto_onboard_action
        if act == "status": return auto_onboard_status(paths), 0
        if act == "disable": return configure_auto_onboard(paths, enabled=False), 0
        if act == "scan": return auto_onboard_once(paths, force=True), 0
        return configure_auto_onboard(paths, enabled=True, t3_db=args.t3_db, layerfs_bin=args.layerfs_bin, layerfs_root=args.layerfs_root, store=args.store, excluded=args.exclude, scan_seconds=args.scan_seconds, retry_seconds=args.retry_seconds), 0
    if cmd == "auto-baseline":
        paths, act = Paths(), args.auto_baseline_action
        if act == "status": return auto_baseline_status(paths), 0
        if act == "disable": return configure_auto_baseline(paths, enabled=False), 0
        if act == "tick": return auto_baseline_tick(paths, dry_run=bool(args.dry_run)), 0
        return configure_auto_baseline(paths, enabled=True, min_free_gb=args.min_free_gb, max_load=args.max_load, refresh_hours=args.refresh_hours), 0
    raise AppError(f"unknown subcommand: {cmd}")


_HOOK_LOG_SUBCOMMANDS = frozenset({"create", "remove", "settle"})


def _emit_error(exc: Exception, *, want_json: bool, code: int, subcommand: str | None = None) -> int:
    if not getattr(exc, "_t3_lfs_logged", False):
        if _cfg_mod._log_paths is None and subcommand in _HOOK_LOG_SUBCOMMANDS:
            _cfg_mod.init_logging()
        if _cfg_mod._log_paths is not None:
            label = f"{subcommand} failed" if subcommand else "command failed"
            _cfg_mod.log("error", f"{label}: {exc}")
    if want_json:
        payload: dict[str, Any] = {"error": type(exc).__name__, "message": str(exc), "exitCode": code}
        if isinstance(exc, Refusal):
            payload["refusalCode"] = exc.code
            if exc.detail is not None:
                payload["detail"] = exc.detail
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
    else:
        print(f"error: {exc}", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    raise_nofile_limit(target=65536)
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    want_json = bool(getattr(args, "json", False) or getattr(args, "sub_json", False))
    try:
        result, rc = _dispatch(args)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2) if want_json else _format_human(args.subcommand, result))
        return rc
    except MaintenanceActiveError as exc:
        return _emit_error(exc, want_json=want_json, code=2, subcommand=getattr(args, "subcommand", None))
    except AppError as exc:
        return _emit_error(exc, want_json=want_json, code=1, subcommand=getattr(args, "subcommand", None))
    except KeyboardInterrupt:
        return 130
