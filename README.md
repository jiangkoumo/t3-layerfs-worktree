# t3-layerfs-worktree

> **English** | **[中文](./README.zh-CN.md)**

Instant, copy-on-write [LayerFS](https://github.com/Ephemeral-AI-Lab/layerfs) worktrees for [T3 Code](https://github.com/pingdotgg/t3code) — zero T3 Code source patches, no Docker/containers, zero third-party Python dependencies.

`t3-layerfs-worktree` hooks directly into T3 Code's native `worktreeLayout` (`t3.json`) so every worktree thread is backed by a deduplicated native LayerFS Workspace (macOS loopback NFSv3 / Linux FUSE `--writeback`) while remaining a normal git linked worktree.

## Highlights

- **Pure `t3.json` integration**: No patches or forks of T3 Code required; works with standard T3 Code `worktreeLayout` hooks.
- **Massive disk savings across parallel threads**: Source trees share deduplicated LayerFS blocks; on macOS, Rust `target/` directories live on local APFS and seed new threads via zero-copy `cp -cR` (`clonefile`) baselines.
- **Native host performance**: Linux uses FUSE `--writeback` with LayerFS branch baselines; macOS keeps build artifacts off loopback NFSv3 to avoid macOS XNU NFSv3 incremental linker races (`ld errno=17`) and slow writes.
- **Resilient lifecycle & snapshots**: Resident mounts (`--workspaces 64`), crash-recovery `watch` daemon with `HEAD`-anchor verification, snapshot/history/restore/fork-snapshot, atomic LayerFS runtime upgrades, and optional read-only T3 project auto-onboarding.

## Platform Architecture

| Area | macOS | Linux |
| --- | --- | --- |
| Mount backend | LayerFS loopback NFSv3 (`--writeback` unsupported) | LayerFS FUSE (`--writeback` enabled by default) |
| Build artifacts (`externalDirs`) | Stored on local APFS (`<externalDirsRoot>/<repoKey>/<wtId>/<dir>`) and symlinked into the mount; Cargo repos auto-enable `["target"]` with a managed `/target` block in `<git-common-dir>/info/exclude` | Kept inside FUSE by default (configurable via `--external-dirs`) |
| Compile baseline (`baseline`) | Local APFS `cp -cR` clonefile zero-copy baseline cloned into each new worktree's APFS dir | LayerFS Branch baseline forked per worktree with incremental tracked-file diff overlay |
| Mount lifecycle | Resident mounts (`--workspaces 64`, up to 256) until `remove`; `settle` takes a snapshot and records `lastSnapshotGitHead` without unmounting | Same |
| Process & FD isolation | Raises `RLIMIT_NOFILE` to 65536; LaunchAgent sets `SoftResourceLimits.NumberOfFiles=65536` and `AbandonProcessGroup=true` | Wraps `workspace mount` in `systemd-run --user --scope` so daemons survive service restarts |
| Crash recovery (`watch`) | Remounts lost/stale workspaces, checks `HEAD` vs `lastSnapshotGitHead` (safely resets only when index is clean and no merge/rebase is active), and repairs external symlinks without ever deleting real directories | Same |

Default paths (all overridable):
- Launcher: `~/.local/bin/t3-lfs-worktree`
- State & logs: `~/.local/state/t3-layerfs-worktree/` (`T3_LFS_STATE_DIR`)
- External APFS build dirs: `~/.local/share/t3-layerfs-worktree/targets` (`T3_LFS_EXTERNAL_DIRS_ROOT`)

## Prerequisites

- **Python 3.10+** (standard library only) and **git**
- **[LayerFS 2.0](https://github.com/Ephemeral-AI-Lab/layerfs)** CLI (`layerfs`) and matching host daemon (`layerfs-daemon`)
- **macOS**: Homebrew GNU `rsync` (`brew install rsync`; macOS built-in `openrsync` is rejected)
- **Linux**: FUSE + `systemd --user` (`systemd-run --user --scope` recommended)
- Ensure `~/.local/bin` is in your shell and T3 Code `PATH`

## Quick Start

### 1. Clone and install

```bash
git clone https://github.com/jiangkoumo/t3-layerfs-worktree.git
cd t3-layerfs-worktree

./bin/t3-lfs-worktree install --copy
# Or `./bin/t3-lfs-worktree install` to symlink directly to this checkout
```

`install` installs `~/.local/bin/t3-lfs-worktree` and generates the platform `watch` service unit.

### 2. Enable the background `watch` daemon

```bash
# macOS
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jiangkoumo.t3-layerfs-worktree.plist

# Linux
systemctl --user daemon-reload
systemctl --user enable --now t3-layerfs-worktree.service
```

### 3. Onboard repositories

**Option A — Initialize a specific repository:**

```bash
t3-lfs-worktree init \
  --repo /abs/path/to/repo \
  --project <store>/<project> \
  --layerfs-bin /path/to/layerfs-runtime/bin/layerfs \
  --workspaces 64
```

`init` validates the repo, raises host `--workspaces` capacity (deferring gracefully if mounts are active), initializes/syncs the LayerFS `main` branch, writes a managed exclude block in `.git/info/exclude`, and writes/merges a local untracked `t3.json` (excluded via `.git/info/exclude`).

On macOS, repositories with a root `Cargo.toml` automatically default to `--external-dirs target`. Override with `--external-dirs target,web/dist` or disable with `--external-dirs ""`.

**Option B — Enable zero-touch read-only T3 project discovery (optional):**

```bash
t3-lfs-worktree auto-onboard enable --layerfs-bin /path/to/layerfs-runtime/bin/layerfs
t3-lfs-worktree auto-onboard scan --json
```

`auto-onboard` reads T3's `statev2.sqlite` (`projection_projects`) strictly in read-only mode (`mode=ro`, `PRAGMA query_only=ON`, never writes to T3 DB and never touches legacy worktrees). During scans it only prepares hidden `t3.json` files; the LayerFS store and project are lazily initialized on the first `create` for that repo.

### 4. Approve in T3 Code

The first time you open a worktree thread for an initialized repository in T3 Code, approve the `worktreeLayout` commands (`t3-lfs-worktree create` / `t3-lfs-worktree remove`) in the project's **Worktree layout** settings. Subsequent threads mount transparently.

### 5. (Optional) Warm a compile baseline

```bash
t3-lfs-worktree baseline --repo /abs/path/to/repo configure --command "cargo build --locked"
t3-lfs-worktree baseline --repo /abs/path/to/repo build
t3-lfs-worktree baseline --repo /abs/path/to/repo status
```

On macOS, `auto-baseline` is enabled by default for initialized Cargo repos with `externalDirs: ["target"]` (disabled by default on Linux). It warms missing baselines and refreshes stale ones every 24h when `baseRef` advances, guarded by three host safety gates: free disk `>= 40 GiB`, 1-minute load average `<= 3.0`, and no active `cargo`/`rustc` processes.

```bash
t3-lfs-worktree auto-baseline status --json
t3-lfs-worktree auto-baseline tick --dry-run --json
```

## T3 Actions Template (`examples/t3.json`)

```json
{
  "defaultThreadEnvMode": "worktree",
  "worktreeLayout": {
    "create": "t3-lfs-worktree create",
    "remove": "t3-lfs-worktree remove"
  },
  "scripts": [
    {
      "name": "LayerFS settle snapshot",
      "command": "t3-lfs-worktree settle",
      "icon": "build",
      "runOnSettle": true
    },
    {
      "name": "LayerFS snapshot",
      "command": "t3-lfs-worktree snapshot",
      "icon": "play"
    },
    {
      "name": "LayerFS history",
      "command": "t3-lfs-worktree history",
      "icon": "debug"
    },
    {
      "name": "LayerFS status",
      "command": "t3-lfs-worktree status",
      "icon": "test"
    }
  ]
}
```

## Command Reference

| Command | Description |
| --- | --- |
| `install [--copy] [--json]` | Install `~/.local/bin/t3-lfs-worktree` and LaunchAgent / systemd user unit |
| `init --project <store/project> [opts]` | Initialize or update repo config, host `--workspaces`, LayerFS `main`, excludes, and local `t3.json` |
| `create [--json]` | Invoked by T3 `worktreeLayout.create`; supports single/multi-repo plans, baselines, and rollback |
| `remove [--path PATH] [--keep-branch \| --discard-branch] [--json]` | Unmount worktree and clean up LayerFS branch (default `--discard` + delete), APFS external dirs, and git admin |
| `settle [--path PATH] [--json]` | Snapshot mounted worktree(s) on thread settle and record `lastSnapshotGitHead` (no unmount) |
| `snapshot [--path PATH] [--json]` | Take an explicit LayerFS snapshot of the current worktree or task root |
| `sync [--repo PATH] [--force] [--json]` | Sync LayerFS `main` branch to the repository's `baseRef` commit |
| `history [--path PATH] [--limit N] [--json]` | List LayerFS snapshot commits for a worktree |
| `restore --commit <id> [--path PATH] [--discard] [--json]` | Restore a worktree to an earlier snapshot (takes a safety snapshot by default) |
| `fork-snapshot --commit <id> --path <dest> [--source PATH] [--branch NAME] [--json]` | Fork a snapshot into a new independent worktree with isolated APFS external dirs |
| `baseline [--repo PATH] [build\|configure\|status\|clear]` | Manage compile baselines (macOS APFS `cp -cR` / Linux LayerFS Branch) |
| `watch [--interval N]` | Run background mount recovery, `HEAD` reconciliation, external symlink patrol, and automation scheduler |
| `status [--json]` | Read-only summary of maintenance mode, `watch`, FD limits, repos, baselines, automation, and receipts |
| `doctor [--fix] [--json]` | Audit and safely repair capacity, managed excludes, lost mounts, external links, and real-dir conflicts |
| `gc [--compact] [--json]` | Clean dead receipts, stale tmp dirs, orphan APFS dirs, and stale git admins (`--compact` compacts stores) |
| `upgrade --to <runtime-dir> [--json]` | Atomically upgrade LayerFS runtime & stores with pre-snapshots, backup, and rollback on failure |
| `auto-onboard {status\|enable\|disable\|scan}` | Read-only discovery of new git repos in T3 `statev2.sqlite` + lazy `init` on first `create` |
| `auto-baseline {status\|enable\|disable\|tick}` | macOS low-priority automatic APFS baseline warmup and 24h refresh with disk/load/process safety gates |

Exit codes: `0` success, `1` error or LayerFS `Refusal`, `2` active maintenance lock (`MaintenanceActiveError`) or CLI usage error, `130` interrupted.

## Running Tests

```bash
T3_LFS_STATE_DIR=$(mktemp -d) T3_LFS_EXTERNAL_DIRS_ROOT=$(mktemp -d) \
  python3 -m unittest discover -s tests -v
```

All tests run in isolated temporary directories and never touch `~/.local/`, `~/.layerfs*`, or `~/.t3/`.

## License

[MIT](./LICENSE)
