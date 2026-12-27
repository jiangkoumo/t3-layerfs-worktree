# t3-layerfs-worktree (v2)

> **[English](./README.md)** | **中文**

让 T3 Code 的 `worktreeLayout` 在每个线程真实 git linked worktree 路径上透明挂载 [LayerFS](https://github.com/Ephemeral-AI-Lab/layerfs) Workspace：不改 T3 Code 源码、不依赖容器/Sandbox，仅用 Python 标准库与平台原生挂载（macOS NFSv3 / Linux FUSE `--writeback`）。

## 架构概览

| 维度 | macOS | Linux |
| --- | --- | --- |
| 挂载协议 | LayerFS loopback NFSv3（不支持 `--writeback`） | LayerFS FUSE（默认开启 `--writeback`） |
| 编译产物目录 | 外置到本地 APFS（`<externalDirsRoot>/<repoKey>/<wtId>/<dir>`）并在挂载内建符号链接；Rust 仓默认 `["target"]`，并在 `<git-common-dir>/info/exclude` 维护根锚定 `/target` 托管块 | 默认留在 FUSE 内（可用 `--external-dirs` 显式配置） |
| 编译基线 (`baseline`) | 本地 APFS `cp -cR` clonefile 零拷贝基线（新建线程克隆基线 `target` 到独立 APFS 目录） | LayerFS Branch 基线（新建线程从基线分支 fork 并增量覆盖源码 diff） |
| 挂载生命周期 | `--workspaces 64`（最高 256）常驻挂载至 `remove`；`settle` 仅执行一次 `workspace commit` 快照并记录 `lastSnapshotGitHead`，绝不卸载 | 同左 |
| 进程与资源隔离 | 启动自动提升 `RLIMIT_NOFILE` 至 65536；LaunchAgent 配置 `SoftResourceLimits.NumberOfFiles=65536` 与 `AbandonProcessGroup=true` | `workspace mount` 自动经 `systemd-run --user --scope` 脱离调用方 cgroup |
| 崩溃/重启恢复 (`watch`) | 自动重挂丢失/陈旧挂载；核对 `HEAD` 与 `lastSnapshotGitHead`，index 干净且无 merge/rebase 时安全 `git reset --hard HEAD`，否则标记冲突交用户处理；同步补建/改指外置符号链接（遇 NFS 实目录冲突绝不强删） | 同左 |

默认命令安装路径为 `~/.local/bin/t3-lfs-worktree`，状态目录为 `~/.local/state/t3-layerfs-worktree/`（可用 `T3_LFS_STATE_DIR` 覆盖），外置目录根默认为 `~/.local/share/t3-layerfs-worktree/targets`（可用 `T3_LFS_EXTERNAL_DIRS_ROOT` 覆盖）。

## 快速上手

### 1. 前置条件与安装

要求 Python 3.10+、`git`、[LayerFS 2.0](https://github.com/Ephemeral-AI-Lab/layerfs) CLI 及匹配 host daemon；macOS 需安装 Homebrew GNU `rsync`（`brew install rsync`）。确保 `~/.local/bin` 在 `PATH` 中。

```bash
./bin/t3-lfs-worktree install          # 默认软链到 ~/.local/bin/t3-lfs-worktree
# 或 ./bin/t3-lfs-worktree install --copy  # 独立拷贝 t3_lfs_worktree 包至 ~/.local/share/t3-layerfs-worktree/pkg
```

启用常驻 `watch` 服务：

```bash
# macOS
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jiangkoumo.t3-layerfs-worktree.plist

# Linux
systemctl --user daemon-reload
systemctl --user enable --now t3-layerfs-worktree.service
```

### 2. 初始化仓库

```bash
t3-lfs-worktree init \
  --repo /abs/path/to/repo \
  --project <store>/<project> \
  --layerfs-bin /path/to/layerfs-runtime/bin/layerfs \
  --workspaces 64
```

- `init` 会校验仓库、提升 host `--workspaces` 容量、创建/同步 LayerFS `main`、写入 `<git-common-dir>/info/exclude` 托管块，并在未跟踪时生成/合并仓库根目录 `t3.json`。
- macOS 检测到 `Cargo.toml` 且未传 `--external-dirs` 时默认开启 `["target"]`；可用 `--external-dirs target,web/dist` 自定义或 `--external-dirs ""` 清空；重跑 `init` 保留既有配置。
- 在 T3 项目设置 **Worktree layout** 中批准 `Create command` 与 `Remove command`。

### 3. （可选）构建编译基线

```bash
t3-lfs-worktree baseline --repo /abs/path/to/repo configure --command "cargo check"
t3-lfs-worktree baseline --repo /abs/path/to/repo build
t3-lfs-worktree baseline --repo /abs/path/to/repo status
```

## T3 Actions 模板 (`examples/t3.json`)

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

## 命令一览

| 命令 | 说明 |
| --- | --- |
| `install [--copy] [--json]` | 安装 `~/.local/bin/t3-lfs-worktree` 及平台 LaunchAgent / systemd 用户服务文件 |
| `init --project <store/project> [选项]` | 初始化或更新仓库配置、host `--workspaces`、LayerFS 主干、托管 exclude 与本地 `t3.json` |
| `create [--json]` | 由 T3 `worktreeLayout.create` 调用，支持单仓与多仓计划、基线加速及失败自动回滚 |
| `remove [--path PATH] [--keep-branch \| --discard-branch] [--json]` | 卸载工作区并清理 LayerFS Branch（默认 `--discard` + 删 Branch）、APFS 外置目录与 git admin |
| `settle [--path PATH] [--json]` | 线程 settled 时执行一次 `workspace commit` 并记录 `lastSnapshotGitHead`（不卸载） |
| `snapshot [--path PATH] [--json]` | 手动对当前工作区或任务根目录创建 LayerFS 快照 |
| `sync [--repo PATH] [--force] [--json]` | 将 LayerFS `main` 同步到仓库 `baseRef` 最新提交 |
| `history [--path PATH] [--limit N] [--json]` | 查看当前工作区 LayerFS 分支的快照历史 |
| `restore --commit <id> [--path PATH] [--discard] [--json]` | 回到指定 LayerFS 快照（默认先做安全快照），并自动重写外置符号链接 |
| `fork-snapshot --commit <id> --path <dest> [--source PATH] [--branch NAME] [--json]` | 从指定快照分叉出独立新工作区与独立 APFS 外置目录 |
| `baseline [--repo PATH] [build\|configure\|status\|clear]` | 管理编译基线（macOS APFS `cp -cR` / Linux LayerFS Branch） |
| `watch [--interval N]` | 常驻挂载巡检：崩溃重挂、HEAD 锚点核对恢复与外置符号链接修复 |
| `status [--json]` | 只读汇总维护态、watch 进程、系统 FD 上限、仓库容量/格式/基线与各收据健康度 |
| `doctor [--fix] [--json]` | 巡检并安全修复 host 容量、托管 exclude、丢失挂载、外置链接及实目录冲突安全迁移 |
| `gc [--compact] [--json]` | 回收死收据、陈旧临时目录、孤儿 APFS 目录与陈旧 git admin；`--compact` 压缩 Store |
| `upgrade --to <runtime-dir> [--json]` | 原子切换 LayerFS runtime：前置快照 → 卸载 → 等 daemon 停 → 备份 Store → `store upgrade` → 重挂（任步失败自动回退） |
| `auto-onboard {status\|enable\|disable\|scan}` | 只读发现 T3 `statev2.sqlite` 新 git 仓并写入隐藏 `t3.json`，首次 `create` 时懒初始化（绝不写 T3 DB） |
| `auto-baseline {status\|enable\|disable\|tick}` | macOS 上对开启 `externalDirs: ["target"]` 的 Cargo 仓低优先级自动预热与 24h 变更保鲜 APFS 基线 |

### 自动发现与 macOS 自动基线

```bash
# 开启只读 T3 新项目发现（默认关闭；支持 --t3-db/--layerfs-bin/--layerfs-root/--store/--exclude）
t3-lfs-worktree auto-onboard enable --layerfs-bin /path/to/layerfs
t3-lfs-worktree auto-onboard scan --json

# macOS 自动基线默认开启（Linux 默认关闭）；内置磁盘 >=40GiB、1m 负载 <=3.0、无活跃 cargo/rustc 三道闸门
t3-lfs-worktree auto-baseline status --json
t3-lfs-worktree auto-baseline tick --dry-run --json
```

错误退出码：`0` 成功，`1` 一般错误或 `Refusal`，`2` 维护态拒绝（`MaintenanceActiveError`）或参数错误，`130` 中断。

## 运行测试

```bash
T3_LFS_STATE_DIR=$(mktemp -d) T3_LFS_EXTERNAL_DIRS_ROOT=$(mktemp -d) \
  python3 -m unittest discover -s tests -v
```

所有单元测试在隔离临时目录运行，不触碰宿主机的 `~/.local/`、`~/.layerfs*` 或 `~/.t3/`。

## 从 v1 升级切流

v2 配置与收据读取向下兼容 v1 文件（自动忽略废弃字段，默认 `externalDirs=[]` 不影响现役挂载）。切流步骤：

1. **停旧前快照**：使用现役旧脚本对所有在挂工作区跑一次 `t3-lfs-worktree snapshot`（保存未提交改动）。
2. **停旧 `watch`**：
   - macOS：`launchctl bootout gui/$(id -u)/com.jiangkoumo.t3-layerfs-worktree`
   - Linux：`systemctl --user stop t3-layerfs-worktree.service`
3. **安装 v2 并刷新服务单元**：
   ```bash
   ./bin/t3-lfs-worktree install --copy
   # Linux: systemctl --user daemon-reload && systemctl --user enable --now t3-layerfs-worktree.service
   # macOS: launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jiangkoumo.t3-layerfs-worktree.plist
   ```
4. **验收巡检**：运行 `t3-lfs-worktree status` 与 `t3-lfs-worktree doctor` 确认全部既有挂载健康；如需在新 worktree 启用 APFS 外置构建目录或调整 `--workspaces 64`，对目标仓库重新执行一次 `t3-lfs-worktree init` 即可。

## License

[MIT](./LICENSE)
