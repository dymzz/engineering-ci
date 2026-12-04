# CLI 参考

本页说明实际保留的用户入口。准备环境见[开始使用](getting-started.md)，连续操作见[常用操作](common-tasks.md)。

## 本地入口

Windows 和 Linux 标准命令为 `python -I -S src/engineering_ci/cli [--environment <path>] <操作>`。
入口经 `scripts/engineering-ci.sh` 自动解析共享环境、绑定候选 `src/` 并执行适用的就绪检查，失败即停止。
`--environment <path>` 可选择已准备的独立环境。命令见 [AGENTS.md](../AGENTS.md#3-engineering-commands)。

| 操作 | 用途 |
| --- | --- |
| `verify ...` | 通过绑定的 Python、固定版本的 Lefthook 和 Dagger 执行 Verify，metadata 工作组检查候选版本和锁 |
| `version`、`select` 等 | 分派现有 CLI。帮助、版本、报告、策略、源码清单、仓库卫生和 Select 计划使用绑定的解释器及各命令自己的原生工具。Release、下载和 Dagger 遥测查询也可在宿主没有 uv 时运行。OTLP 接收、Execute 和 `select --run` 校验运行时依赖 |
| `pytest ...` | 分派绑定解释器的 `pytest`；默认报告要求 `pytest-reportlog`，`--version`/`--help` 与显式关闭报告不要求 |
| `ruff ...` | 分派绑定解释器实际安装的 Ruff（版本与 `uv.lock` 一致）；不要求 ECI runtime、cache 或候选导入 |

## 用户入口

`engineering-ci` 提供 `version / release / download`。`scripts/` 保留 `release.py` 与 `download.py`
两个业务 CLI，以及上述薄入口/环境前置；业务脚本加载当前 checkout 的 `src/`。无参数或
`--help` 只显示帮助，不访问 GitHub。模块内部文件不作为直接运行的脚本。检查使用原生 `dagger check`。

| 命令 | 用途 | 远端修改 |
| --- | --- | --- |
| `release.py publish --version VERSION` | 请求 main 上完整验证并正式发布；已知请求复用 Run，已有正式版本核验后返回 | 最多一次 Dispatch；发布由 Workflow 完成 |
| `release.py validate --version VERSION --ref BRANCH` | 显式请求独立完整验证 | 最多一次 Dispatch；不创建 Tag / Release |
| `release.py status --version VERSION --run ID` | 查询指定 Run 与发布证据 | 无，只有 GET |
| `release.py verify --version VERSION --run ID` | 与 status 相同的只读证据核验 | 无，只有 GET |
| `release.py wait --version VERSION --run ID` | 原生等待指定 Run，再核验实际证据 | 无 Dispatch |
| `download.py --run ID` | 下载指定已有 Run 的 Artifact；可选日志 | 无 Dispatch |
| `download.py --interactive` | 终端中显式选择 Workflow 和 Run 后下载 | 无 Dispatch |

## Release 参数与结果

所有操作必须给出 `--version`，接受 `0.7.0` 或 `v0.7.0`，不推测版本。
`--repo OWNER/REPO` 可选；省略时由 `gh repo view` 使用当前仓库上下文识别，没有自建缓存。
`status / verify / wait` 必须显式给出 `--run`；`publish / validate --run` 只附着该已有 Run，不再 POST。
`validate` 必须给 `--ref`；`publish` 只接受 main 和 pass 场景。
`--scenario pass|assertion` 用于非发布 fixture 验证；assertion 保留真实失败。
`--wait` 在请求后等待，`--timeout` 是等待上限秒数，默认 2700。
`--json` 将操作结果写入 stdout，原生等待进度写入 stderr。

JSON 的 `requested` 只表示请求受理，`validated` 表示同 Run 的验证证据通过，
`published` 才表示 Release、Tag、Manifest 与 Actions 原始证据一致。
`publication.status` 单独给出 not_published / draft / published / unconfirmed。
查询和报告不把远端失败转成成功；publish 不接受仅 validated 为发布成功。
字段与意图边界见[CLI 契约](../docs/architecture/cli-boundaries.md)。

不提供 Git 暂存、提交、Push 或 PR 操作参数，也不提供旧状态恢复、Backend 或强制重发选项。
Git/PR 直接使用原生命令；Release Notes 由既有 Workflow 使用 GitHub 自动生成。

## Download 参数与输出

`--repo` 同上。`--out` 默认 `workflow-artifacts`，相对于调用目录。
`--artifact NAME` 可重复；未给出时交给 gh 下载全部 Artifact。
`--save-log` 保存所确认 attempt 的日志；`--no-artifacts` 只取日志或查询，不可与 `--artifact` 同用。
`--wait / --timeout` 使用原生等待；非交互调用必须给 `--run`，菜单不可与 `--json` 同用。

日志在 `--out/RUN_ID/run.log`，拒绝覆盖。Artifact 在 `--out/RUN_ID/artifacts`；
gh 单个 Artifact 直接提取到该目录，多个按名称建子目录。没有字节续传或下载后端配置。
输出包含已知 Run URL、SHA、attempt、远端结论及继续命令；一般 Artifact 为 Run 范围，
不能将下载成功或输出文件存在当成发布证据通过。
日志下载可对失败 Run 成功返回，远端 `conclusion=failure` 保持原值。

## 退出状态

| 退出码 | 含义 |
| --- | --- |
| 0 | 帮助、请求受理、验证/发布核验或下载操作成功；含义由 result / publication / conclusion 区分 |
| 1 | 验证失败、不一致、缺失或本地操作失败 |
| 2 | 参数、工具或本地文件环境错误 |
| 3 | 指定 Run 仍运行或 Dispatch 未决，不能再次 POST |
| 124 / 130 | 超时 / 用户中断 |
| 原生 gh 非零 | 保留原工具退出码，不由报告解析覆盖 |

PowerShell 查看 `$LASTEXITCODE`，Linux 查看 `$?`。fine-grained PAT 不支持 gh watch 的 checks:read 时，
使用输出中的同一 Run 调用 status；不会自动切换凭据。见[官方说明](https://cli.github.com/manual/gh_run_watch)。

## 其他操作

本仓普通工程操作使用 [AGENTS.md](../AGENTS.md#3-engineering-commands) 的标准 Python 入口，
自动绑定共享环境和当前候选源码，无须手动设置环境变量或传入 uv 参数。
仅在 linked worktree 中直接通过 `uv run` 调用下表专项模块或其他原生操作时，
按需在本次调用作用域设置 `UV_PROJECT_ENVIRONMENT=<共享 .venv 绝对路径>` 并使用 `--locked --no-sync`。
在共享依赖环境直接调用 `python -P -m engineering_ci...` 时，同时绑定 `PYTHONPATH=<当前检出>/src`；
独立 Git/gh/Dagger 和 Actions 内部命令保持各自原生环境合同。
`engineering-ci ...` 控制台命令由独立安装环境中的发行版提供。
`scripts/release.py` 与 `scripts/download.py` 已内置绑定所在检出的 `src/`。
会话切换及清理 ECI 变量的约定见[常用操作](common-tasks.md)。
`engineering_ci.tools.consumer` 跨仓操作独立消费者时会过滤继承自 ECI 检出的 `UV_PROJECT*` / `VIRTUAL_ENV` / `PYTHONPATH`。等于当前解释器前缀的共享环境是宿主环境，不传给消费者子进程；显式指向其他路径的 `UV_PROJECT_ENVIRONMENT` 仍保留。调用方式见[常用操作](common-tasks.md)。

| 功能 | 调用 |
| --- | --- |
| 本仓综合验证 | `python -I -S src/engineering_ci/cli verify --out .artifacts/verify`。用同一 Python 入口的 `verify report --verify-dir <Invocation>` 核验核心测试产物。用 `--test-records`、`--test-node`、`--test-module`、`--test-phase` 查询记录，或用 `--compare-tests` 比较兼容的历史 Invocation。见[显式本地综合验证](common-tasks.md#显式本地综合验证)。 |
| 原生定向检查 | `dagger check` / `dagger check --engineering-ci --check=...`；选择与报告见[本地检查](../docs/architecture/local-checks.md) |
| 版本 | `python -I -S src/engineering_ci/cli version show` / `check` / `set v0.7.0` |
| Actions 内部发布/证据 | `python -m engineering_ci.workflow_actions release ...` / `manifest ...` |
| 依赖安全 | `uv run --locked --no-sync python -P -m engineering_ci.tools.security ...` |
| 性能采样 | `uv run --locked --no-sync python -P -m engineering_ci.tools.performance ...` |
| 消费者同步 | `uv run --locked --no-sync python -P -m engineering_ci.tools.consumer ...` |

Actions 内部操作依赖当前 Workflow 上下文，不是另一套本地发布入口。
consumer 默认只读，修改/提交/推送由显式参数控制。
