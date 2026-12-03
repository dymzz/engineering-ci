# 开始使用 Engineering CI

首次或变更环境的准备与维护见本页；任务实际执行初始化见 [AGENTS.md](../AGENTS.md#environment-initialization)。实际操作见[常用操作](common-tasks.md)，命令与输出见[CLI 参考](cli-reference.md)。

如果是在另一个新 Python 仓库使用共享 CI，直接从[新仓库接入](new-repository.md)
开始；本页面向 engineering-ci 自身的开发。

## 环境与目录

开发目录与分支按实际任务选择，普通 checkout 和 linked worktree 均适用。
在实际操作的检出目录执行 Git 和工程检查，不绑定宿主机绝对路径或主 checkout。

根项目要求 Python 3.14、uv。ECI 宿主工具环境由 uv 统一管理，供多个开发检出和
Agent 复用；不因创建 worktree 就重复安装同一组工具依赖。实际受检 Source、Index、
配置、Plan、Invocation 和结果仍按各自执行范围独立。

### 统一环境的管理与更新边界

由**一个指定的主管理 checkout**（通常为主 checkout 的 `main`）维护共享
`.venv`。该环境提供解释器和锁定依赖，执行入口按当前候选检出的 `src/` 绑定 ECI。
使用发行版提供的 `engineering-ci` 控制台入口时，选择安装了发行版的独立环境。

在主管理 checkout 准备或更新共享环境，安装 GitHub CLI 并确认权限：

```sh
uv sync --locked --no-install-project --inexact --group dev
gh auth status
```

迁移曾安装 ECI 项目的共享环境时，在主管理 checkout 的维护时段先确认目标解释器，
再执行一次 `uv pip uninstall --python <共享环境的实际 Python> engineering-ci`。
默认路径在 Windows 为 `.venv/Scripts/python.exe`，在 POSIX 为 `.venv/bin/python`。
`--no-install-project --inexact` 会保留已安装的项目，迁移需要这次显式卸载。
随后按上文同步并核对锁定依赖。

开发组包含本仓 pytest、Coverage、Ruff、Lefthook 等工具。基础运行可使用
`uv sync --locked --no-install-project --inexact --no-dev`。若某个开发分支在 `uv.lock`
新增了兼容的锁定依赖，可在共享环境增量补装并保留兼容超集包：

```sh
UV_PROJECT_ENVIRONMENT=<共享环境路径> uv sync --locked --no-install-project --inexact --group dev
```

当需要按某检出锁文件核对完整开发依赖是否齐备时，在环境准备或测试前运行只读校验：

```sh
UV_PROJECT_ENVIRONMENT=<共享环境路径> uv sync --locked --check --no-install-project --inexact --offline
```

普通薄入口会在调用上述只读校验前先核实环境目录、实际解释器 `sys.prefix`、候选源码及
所需工具的实际安装来源（发行版元数据、控制台脚本与 `uv.lock` 版本）；`uv sync --check`
的退出 0 单独不构成“环境存在且就绪”。入口使用 uv 原生有效 cache 配置，保留合法宿主
自定义 `cache-dir`；若项目/用户配置实际禁用 cache（包括带引号键或 `uv.toml` 覆盖），
入口明确拒绝，而不 grep 猜测。它不把继承的 `UV_CACHE_DIR` / `UV_NO_CACHE` / 调用方
config 覆盖当作宿主权威，也不自动创建、同步或清理环境。维护操作仍显式执行上述
`uv sync` 命令，并按实际需要选择 `--group dev`；不要为普通操作重新指定临时 cache。

若分支引入与共享环境不兼容的锁定版本冲突，通过显式独立的
`UV_PROJECT_ENVIRONMENT=<独立环境路径> uv sync --locked --no-install-project --group dev` 隔离管理，
不把单个分支冲突强行混入共享环境；普通入口用 `--environment <独立环境路径>` 选择它。

### 运行时与 Hook 绑定

uv 通过绝对路径 `UV_PROJECT_ENVIRONMENT` 指定共享项目环境，通过 `--project` /
`UV_PROJECT` 指定项目管理位置（`uv.toml`/`pyproject.toml` 不提供静态
`project-environment` 配置键）：
- **Git Hook（已自动接线）**：[`scripts/lefthook-arguments.sh`](../scripts/lefthook-arguments.sh)
  在 linked worktree 中默认将 `UV_PROJECT_ENVIRONMENT` 指向主 checkout 的 `.venv`
  （支持标准 `.git` 及配置了 `core.worktree` 的 `--separate-git-dir` 布局；bare 仓
  或未配置 `core.worktree` 的 `--separate-git-dir` 须显式传入 `UV_PROJECT_ENVIRONMENT`；
  不把任意遗留 `worktree/.venv` 当作显式授权）。Hook 入口执行一次共同的受管源码环境组成检查（拒绝仍安装 `engineering-ci` 或残留隐式绑定的共享 `.venv`，不逐 Job 重复校验）与只读
  `uv sync --locked --check --no-install-project --no-dev --inexact --offline` 校验
  运行时环境就绪，不在每次 Hook 调度前强加不适用的全开发依赖（如 `ruff`/`pytest`）门禁，
  也不在 Hook 内自动 `uv sync`。在 ECI 自身 checkout 中独立将当前检出的 `src/` 前置到
  `PYTHONPATH`。
- **Hook 之外的本地入口（推荐）**：使用仓库自带的薄入口，入口在任何操作前解析共享环境、
  候选 `src/`、解释器与所需工具，并执行一次只读锁定就绪检查：
  ```powershell
  bash scripts/engineering-ci.sh verify --out .artifacts/verify
  pwsh -NoProfile -File scripts/engineering-ci.ps1 cli version show
  ```
  ```sh
  scripts/engineering-ci.sh pytest -q tests/test_engineering_entry.py
  scripts/engineering-ci.sh ruff check src tests
  ```
  操作类型为 `verify` / `cli` / `pytest` / `ruff`。普通 entry 使用确定性默认：linked
  worktree 复用主管理 checkout 的 `.venv`，候选源码固定为当前检出 `src/`；也可用
  `--environment <已准备路径>` 选择显式隔离环境。CLI 帮助、`cli version`、
  `verify report`、`cli ci-applicability` 和 Select 生成或列出计划使用绑定的解释器与候选源码，
  可以在宿主没有 uv 时运行。执行 `select --run` 时仍检查所需的运行时依赖。
  直接 `pytest`、`select --run` 和 `execute` 在所选解释器内验证并调用已安装的
  pytest。ECI 自测要求选定依赖环境完成迁移，检测到项目安装或旧检出启动路径时给出维护诊断。
  自测为本次 pytest 绑定候选源码。Hook 和 pytest 按实际 Git 归属过滤已确认的 ECI 旧检出路径，
  保留合法外部路径的相对表示和顺序，包括碰巧含 `engineering_ci` 同名目录的路径。
  普通子进程继承父会话的源码绑定，也可通过自身 `cwd` 和 `PYTHONPATH` 选择其他目标。
  薄入口、Hook、Select 和 Execute 使用同一受管 Source 合同。仓库根的 `.eci-source`
  声明记录受管身份，较早的检出也可从 Git 中已提交的项目元数据确认。Execute 的物化
  Source 继承显式绑定的检出身份，再校验自己实际使用的 `pyproject.toml`。受管 Source
  缺失 manifest、TOML 损坏或项目名不符时，在启动工具前报错。独立消费者保留
  原生启动配置、相对路径和显式参考路径。适用 ECI
  合同的调用要求 `uv.lock` 提供 pytest 版本，仓库的默认
  报告还要求锁定的 `pytest-reportlog` 已激活。可用 `--eci-no-auto-report`
  或 `ECI_PYTEST_NO_AUTO_REPORT=1` 关闭，`--version` 和 `--help` 同样跳过报告检查。
  `ruff` 验证并执行所选环境的控制台脚本。完整 `verify` 使用所选环境中的 Python、
  项目明确固定版本的 Lefthook 和宿主 Dagger。候选版本和锁由 Verify 的 metadata 工作组在 Dagger 内检查，
  错配可从本次 Verify 的原生输出定位。适用的环境、工具或依赖就绪检查失败时，
  入口在启动前以非零退出并给出原因；**不会**创建 `.venv`、执行写式
  `uv sync`、改 cache 或回退系统工具。入口使用 uv 原生参数绑定实际解释器与依赖组，
  清除会改变该请求的继承覆盖，并保留合法宿主自定义 cache-dir；有效配置禁用 cache 时
  明确拒绝。Windows 的 `engineering-ci.ps1` 定位 Git for Windows 的 Bash（可用
  `ECI_GIT_BASH` 显式指定），不会回退到 WSL 的 `bash`；找不到时明确失败。Hook 仍自动走
  [`scripts/lefthook-arguments.sh`](../scripts/lefthook-arguments.sh)。
- 维护或使用未受管原生命令时仍可手工会话绑定：设置
  `UV_PROJECT_ENVIRONMENT=<共享环境路径>`，执行 ECI 自身 CLI / `verify` 时同时设置
  `PYTHONPATH=<当前检出>/src`。同一 Shell 切换目录不会重置环境变量，切换到任何 ECI
  checkout 都需重绑 `PYTHONPATH`，进入独立消费者项目前
  须清除 ECI 特定 `UV_PROJECT_ENVIRONMENT` / `UV_PROJECT` / `VIRTUAL_ENV` / `PYTHONPATH`
  或在同一命令作用域重设为消费者自己的环境（`tools.consumer` 跨仓调用时剥离 ECI 检出绑定，
  并把等于当前解释器前缀的共享环境视为宿主环境；另一路径的
  `UV_PROJECT_ENVIRONMENT` 仍作为消费者目标保留）。本仓不新建总 Runner，也不强迫原生
  `git` / `ruff` / `pytest` / `dagger` 经过 Python CLI。

Git Hook 安装及运行见[常用操作](common-tasks.md#lefthook-本地入口)。
Run 等待、日志和 Artifact 下载使用原生 gh，无额外下载器。
`--out` 和具体请求意图路径相对于调用目录，命令见[CLI 参考](cli-reference.md)。

## 工程验证入口

按[工程验证入口与选择](common-tasks.md#engineering-verification-entry-and-selection)及 [AGENTS.md 标准命令](../AGENTS.md#3-engineering-commands)选择适用入口。

Windows 的完整本地 PR 检查默认在 Dagger Linux 容器内执行，需要 Docker Linux
Engine 和固定版本的 Dagger，安装见[Dagger 配置](../docs/configuration/dagger.md)。
例如单项检查：

```sh
dagger check --engineering-ci --check=lint
```

需要单项选择或报告导出时，见[本地检查](../docs/architecture/local-checks.md)。
原生 Windows pytest 定向诊断按实际测试目标执行；Linux 专用测试的 skipped
不代表已在 Linux 验证。
