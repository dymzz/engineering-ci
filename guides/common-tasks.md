# 常用操作

在实际任务对应的 engineering-ci checkout 或 linked worktree 操作。宿主工具环境准备及共享边界见[开始使用](getting-started.md)，参数见[CLI 参考](cli-reference.md)。
新消费者使用[新仓库接入](new-repository.md)，不把消费者当成本仓库的发布目标。

<a name="engineering-verification-entry-and-selection"></a>

## 工程验证入口与选择

先按实际变更、受影响工程性质及验收要求确定验证义务，再选择 [AGENTS.md 的标准工程命令](../AGENTS.md#3-engineering-commands)。详细入口按目的区分：

- 单项 Dagger Check：见[本地检查](../docs/architecture/local-checks.md)；定向 pytest 见[本仓 pytest 调用报告](#本仓-pytest-调用报告)。
- 公共合同类型和全 `tests` 重复候选使用[本仓静态检查入口](../docs/architecture/testing/python-static-analysis.md#engineering-ci-project-adoption)。
- 综合验证：见[显式本地综合验证](#显式本地综合验证)；Index / Ref 检查见 [Lefthook](#lefthook-本地入口)。
- 远端候选检查：按实际候选与要求查询现有 GitHub Actions；发布验证及证据接纳见[发布准备](../docs/delivery/release-readiness.md)及既有证据合同。

同一任务可使用多个入口。开发诊断不能替代输入、环境、范围或结果合同不同的工程检查；单项检查不等于综合验证。按实际变化和风险选择，保留各原生执行路径。

### 执行前的环境与对象绑定

在实际检出目录使用 [AGENTS.md 标准入口](../AGENTS.md#3-engineering-commands)。Python 入口自动绑定解释器和候选 Source。环境准备及维护时的手工绑定见[开始使用](getting-started.md)。实际受检对象、适用配置和候选实现必须一致；不把未合并的环境能力当作现行能力。验证错误行为的定向探针可以使用不同入口，但须明确目的和隔离范围。

### 原生结果与验证义务对账

保留实际入口、受检对象、验证范围、原生退出状态、结果及引用。输出截断、Shell 管道或后续命令成功不得覆盖原生失败。结构化报告按本次执行的显式引用读取，并对账适用义务；pytest 不只引用终端通过数量。

区分本次证明、已有适用证据证明、失败、未验证及有依据的不适用。证据适用性比较 Source、Rule、Tool/Implementation、Environment、Scope 和证明层次；组件合同、交接合同、来源认证与生产接线不能相互替代。实际变化、矛盾、未知或明确请求才触发补充验证。Hook 只证明该 Invocation 的范围；CI 只证明对应候选和实际 Job，不自动证明其他性质或受信接纳。先履行提交前适用本地义务，随后补实际 Hook/远端对账。

复用同一 Run/Attempt/Job 与原生等待结果，仅因独立事实需求、矛盾或等待失败另行查询。义务、证据、缺口及下一动作按[图谱与交接维护](../docs/architecture/agent-instructions.md#graph-maintenance-on-every-submission)返回原权威。

### CI 候选适用性

`ci.yml` 的 `change-applicability` Job 按实际累积变更集决定既有 Dagger Check 是否执行，
规则与边界见 [CI 检查适用性](../docs/architecture/ci-applicability.md)。不适用只记录
`not_applicable` 与原因，不产生原生退出或 PASS；正式 Release 与手动 Dispatch 保持全量。
决策报告为 Artifact `ci-applicability`，查询既有 Run 时直接下载，不重跑 Workflow 或 pytest：

```sh
gh run download RUN_ID --repo dymzz/engineering-ci -n ci-applicability
```

本地只读复算同一决策（不执行 Check）：

```sh
python -I -S src/engineering_ci/cli ci-applicability \
  --event pull_request --base origin/main --head HEAD --json
```

相对既有有效证据的增量复用仍属 #63 接纳，未实现前不因此跳过 Required 义务；
测试目标由 [#66 的 Selection 入口](../docs/architecture/selection.md)生成，不把本决策当作受影响测试清单。

### 本仓 Tach 与受影响测试

根 `tach.toml` 记录 `src/engineering_ci` 的静态 import 关系。使用已装的 Tach
`0.35.3` 在仓库根运行 `tach check --exact`，或使用已有 Dagger 容器入口：

```sh
dagger call tach-check --source .
```

Dagger 返回 JSON，实际状态和原生退出码见 `status` 和 `exit_code`。
在干净 checkout 上可从明确的 Git 基线生成并校验 Selection Plan：

```sh
python -I -S src/engineering_ci/cli select --mode commit \
  --base origin/main --head HEAD --validate-tach --json
```

检查 `selection` 的目标或升级原因，以及同一 Source 的 `tach_graph_validation`。
已登记的模块与 fixture 消费者可生成定向目标。缺少登记、未知路径和全局配置变化会升级到发现的测试清单。
`select --run` 可用于直接诊断。图验证使用上面的 `--json --validate-tach`，核对结果后通过
`python -I -S src/engineering_ci/cli execute --plan <file>` 执行适用的 Plan。
例如只修改 `src/engineering_ci/dependency_security.py` 时，Plan 会沿
`tools.security` 和 `workflow_actions` 的反向依赖选择已登记的直接及传递消费者。
用上述入口执行这些目标，并从同次 pytest 报告核对实际节点。共享配置变更按升级后的 Plan 判断范围。
本仓采用范围与维护方式见 [Selection 的项目配置](../docs/architecture/selection.md#engineering-ci-project-adoption)。

## 开发、审查与合并

先按 [AGENTS.md 启动流程](../AGENTS.md#1-start-or-resume-work)确定实际 checkout 和环境；版本必须与功能代码进入同一 PR。

<a name="consumer-environment"></a>

### 跨仓消费者环境

进入独立消费者目录直接调用 Git / uv / Dagger 时，清除 ECI 的 `UV_PROJECT_ENVIRONMENT`、`UV_PROJECT`、`VIRTUAL_ENV`、`PYTHONPATH`（PowerShell：`Remove-Item Env:UV_PROJECT_ENVIRONMENT, Env:UV_PROJECT, Env:VIRTUAL_ENV, Env:PYTHONPATH -ErrorAction SilentlyContinue`；sh：`unset UV_PROJECT_ENVIRONMENT UV_PROJECT VIRTUAL_ENV PYTHONPATH`）或重设为消费者自身环境。先退出旧虚拟环境或恢复未激活的 PATH；仅清除变量不能移除旧 Scripts/bin。遵循消费者自己的准备方式。以下是从 ECI checkout 代跑消费者的不同情况：

从 ECI 会话调用 `python -P -m engineering_ci.tools.consumer --consumer <目录>` 时注意工具会向 `cwd=consumer` 拉起 `dagger` 与 `git`：只 `cd` 到消费者目录不会改变本进程已继承的变量，也盖不住这些子进程。`tools.consumer` 以当前解释器前缀（`sys.prefix`）区分**ECI 工具的宿主环境**与**消费者目标环境**：等于宿主前缀且不在消费者内的外置共享环境按宿主剥离；指向其他路径的 `UV_PROJECT_ENVIRONMENT` 仍作为消费者目标保留。

外置共享环境下的可执行方式——以该宿主解释器直接启动工具，`UV_PROJECT_ENVIRONMENT` 等宿主变量无需手工清除：

```powershell
$env:PYTHONPATH = "<当前检出>/src"   # 需要当前检出候选源码时
& "<共享 .venv>/Scripts/python.exe" -P -m engineering_ci.tools.consumer --consumer <消费者目录>
```

```sh
PYTHONPATH="<当前检出>/src" "<共享 .venv>/bin/python" -P -m engineering_ci.tools.consumer --consumer <消费者目录>
```

标准入口 `uv run --locked --no-sync python -P -m engineering_ci.tools.consumer ...` 在 `UV_PROJECT_ENVIRONMENT` 指向共享环境且 `PYTHONPATH` 指向当前检出 `src/` 时同样适用。若改用其他解释器启动，工具无法从解释器前缀识别原宿主环境。先退出已激活的 ECI 虚拟环境（`deactivate`），或在未激活该环境的新 Shell 中执行；若曾手动修改 `PATH`，先恢复原 `PATH`，确认不含 ECI 宿主 `Scripts`/`bin` 项。仅清除环境变量不会恢复 `PATH`。随后使用明确选定、已满足 ECI 运行时依赖的解释器绝对路径，并在本次调用作用域清除或重设 ECI 绑定。不要假定系统 Python 已安装所需依赖：

```powershell
Remove-Item Env:UV_PROJECT_ENVIRONMENT, Env:UV_PROJECT, Env:VIRTUAL_ENV -ErrorAction SilentlyContinue
$env:PYTHONPATH = "<当前检出>/src"
& "<已准备的其他解释器绝对路径>" -P -m engineering_ci.tools.consumer --consumer <消费者目录>
# 或仅把本次调用的消费者目标环境改指消费者自己的环境：
# $env:UV_PROJECT_ENVIRONMENT = "<消费者目录>/.venv"
# & "<共享 .venv>/Scripts/python.exe" -P -m engineering_ci.tools.consumer --consumer <消费者目录>
```

```sh
env -u UV_PROJECT_ENVIRONMENT -u UV_PROJECT -u VIRTUAL_ENV \
  PYTHONPATH="<当前检出>/src" "<已准备的其他解释器绝对路径>" -P -m engineering_ci.tools.consumer --consumer <消费者目录>
```

查看状态并核对或准备版本。手工通过 uv 消费共享依赖环境时始终携带 `--no-sync`。
以下以 v0.7.0 为例：

```text
git status --short --branch
git diff
python -I -S src/engineering_ci/cli version show
# 仅在本轮需要准备该版本时执行。
python -I -S src/engineering_ci/cli version set v0.7.0
```

开发中的检查按上方[工程验证入口与选择](#工程验证入口与选择)执行。

### 本仓 pytest 调用报告

标准入口绑定共享环境，再调用现有 pytest 启动器或 Select。定向 pytest 显式传入测试文件、节点或子目录。

```text
python -I -S src/engineering_ci/cli pytest tests/test_selection.py -q
python -I -S src/engineering_ci/cli pytest tests/test_selection.py -k explicit
python -I -S src/engineering_ci/cli select --base origin/main --mode worktree --list
```

维护或原生调试可按[运行时与 Hook 绑定](getting-started.md#运行时与-hook-绑定)显式绑定，再调用所选解释器上的 `pytest` 或 `python -P -m engineering_ci.cli`。
裸 `pytest`、仓库根、`tests/` 及等价路径在执行用例前核验范围。`-k`、`-m`、`--lf`
必须实际缩小范围，`--ff` 只调顺序。没有匹配项时保留 pytest 原生退出。合法 `--collect-only`
可查看清册，显式完整运行用 `pytest --full-suite`。`select --run` 使用既有 Selection，必要时报告
全量升级。Verify 和仓库专用 Dagger 检查从其已知执行意图接入。Guard 约束正常 pytest 入口，
Agent 的实际命令授权由宿主执行边界负责。

本仓根 `pytest` / `python -m pytest` 每次正常调用会在
`.artifacts/pytest/<invocation-id>/` 自动保留原生 `pytest-reportlog.jsonl`
（pytest-reportlog）、`junit.xml`，以及 `metadata.json`（配置时）与 `summary.json`
（结束时）。summary 分别记录阶段 `exitstatus`（`exitstatus_scope=pytest_sessionfinish_hook_stage`）、
`selection`（选中/未选 node ID 清册）、`collection`（是否完整、收集错误、usage/interrupt/internal
信号）与 `execution`：后者以原生 `pytest_runtest_logstart`/`logfinish` 表达已启动/结束，
setup/call/teardown report 仅作阶段结果（`phase_counts`），并保留 selected-but-not-started、
started-not-finished 及重复实例多重性；collect-only 标 `execution.status=not_run`，不当作执行通过。
sessionfinish hook 异常（不归因具体 writer）记录在 `sessionfinish_hook_exception`；
`native_exit_observation` 在进程内把 `outer_process_exit` 标为 `unknown`，真实进程退出由
外层调用者观察，二者不互相替代。
`collection_finish` 的 finally 回调及“无 failed CollectReport”不等于收集成功；异常退出或
未正常返回时标 `unknown`/`incomplete`。
报告交付分别表达：`report_sealed` 仅表示 summary 封存成功；`report_delivery.status` 为
`limited`/`unknown`/`incomplete`/`failed`；`native_artifacts_available` 仅表示文件存在且非空
（物理可用），`limited_checks_passed` 仅表示定向末尾/格式检查通过，`content_completeness`
恒为 `unverified`（本插件不做完整内容解析），`attribution_verified` 表示同次目录归属。
显式传入的 `--report-log` / `--junitxml` 路径不被覆盖；JUnit 路径按 pytest 原生
`expanduser`/`expandvars` 展开；不能证明同次归属时 `report_delivery.status=unknown`，
不声明完整。历史 `report.jsonl` 目录不迁移、保持可读。metadata 初始化失败时自动
reportlog/JUnit 选项不会提交，显式路径仍由原生 writer 使用。`--durations` 默认值由根
`addopts` 提供，显式 CLI 仍覆盖。原生 faulthandler 在慢用例仍运行时提供堆栈诊断。可用
`ECI_PYTEST_NO_AUTO_REPORT=1` 或 `--eci-no-auto-report` 关闭。报告是本地观察：
`outer_invocation_ref` 为 `unknown`、不证明外层 Invocation/Receipt；未观察到选择范围时标
`unknown`，不把事件行数当用例数。报告交付缺失或无法验证以 `report_delivery.status` 独立
表达，不能当作通过。Dagger 的本仓核心测试 bundle 从实际容器导出同次原生文件，有界保留在
`pytest-invocation/`。普通 Actions 的 `core-test-report` Artifact 保留七天，提供节点、阶段、计数和原始退出。
公开文件采用同次产物内一致的参数实例别名，去除捕获输出、失败正文及自定义属性。
Release 的 `core_artifact_id` 与 `core-*` 仍使用原证据路径。
共享出口遵循 [#48](https://github.com/dymzz/engineering-ci/issues/48)。

实际消费：从本次 pytest 输出的 `dir=` 完整路径（包括空格）或已核实的显式 Invocation 引用定位目录，保留外层实际进程退出；读取该目录的 `metadata.json`、`summary.json` 及所需原生报告，按实际义务对账目标、收集、选中/未执行、已启动/结束、失败、封存及归属。已有可用的同次报告直接复用，不按最新目录、相同 HEAD、时间接近或文件名猜测归属，不自动跟随未获授权的外部路径。未取得实际目录或报告时保留已观察退出及缺失/未知，不为补造报告再次运行 pytest。已有只读查询能力时使用其显式输入；尚未采用时直接读取上述文件，不新建解析服务。报告的有限检查和进程内观察不替代独立解析、实际退出及证据接纳。

综合 Verify 的 `--verify-dir` 在 `child_references.files` 逐项列出声明引用的摘要核验结果。
`pytest_invocation_delivery.reference_verification` 仅在 metadata、summary、ReportLog 和 JUnit 四个引用均核验通过时为
`verified`。未声明引用为 `unknown`，部分引用或缺失文件为 `incomplete`，摘要冲突等校验错误为 `failed`。
`pytest_invocation_delivery.diagnostic_directory` 在已定位报告文件时提供诊断路径。将该路径传给
`--pytest-invocation` 会独立读取报告，外层 Verify 的归属仍以原回执的逐项核验为准。
用 `gh run download RUN_ID --repo dymzz/engineering-ci -n core-test-report` 读取实际普通 CI 诊断，
也可将下载后已知报告目录显式传入查询。公开产物的参数别名用于本次产物内的查询与统计，
跨次节点比较使用适用的原始 Invocation。Live Collector 专项沿用其 opt-in 入口。

已保存的本地 pytest Invocation 可用 `python -I -S src/engineering_ci/cli verify report --pytest-invocation <dir>` 查询。
Host 从临时 Source 执行时将受管 pytest 报告写入原检出的 `.artifacts/pytest/`。
显式设置的相对 `ECI_PYTEST_REPORT_DIRECTORY` 按物化前的检出解析，临时 Source 清理后仍可查询。
该入口读取最终生产合同并进行独立对账。节点、阶段及历史查询参数见[显式本地综合验证](#显式本地综合验证)。

### 本地 pytest 试验

`pytest-experiments` 是显式依赖组；按[共享环境规则](getting-started.md#统一环境的管理与更新边界)选择独立环境，不混入共享 `.venv`：

- **源码开发试验（依赖-only）**。先显式准备独立环境 `UV_PROJECT_ENVIRONMENT=<独立试验环境路径> uv sync --locked --no-install-project --group dev --group pytest-experiments`，随后通过 `python -I -S src/engineering_ci/cli --environment <独立试验环境路径> pytest ...` 执行指定测试。
- **独立安装包试验**：仅在明确验证已安装发行版行为时使用专门的安装环境，并与受管源码开发路径隔离。

xdist 从隔离的明确文件开始，例如 `python -I -S src/engineering_ci/cli --environment <独立试验环境路径> pytest tests/test_eci_pytest_scope.py -n 2`。使用 testmon 时将 `TESTMON_DATAFILE` 指向本工作区 `.artifacts/` 下的数据库，先通过 `tests/<file>.py --testmon-noselect` 在已知范围内采集。
空库或过期库不能让隐式全套执行生效。CI、Verify 和发布验证继续由原适用义务决定范围。

### 提交与交付

检查当前目录快照。完成修改后用原生 Git 审阅并提交本次内容；
`git add -p` 逐块选择已跟踪改动，新文件用 `git status` 中的实际路径逐个暂存。
发布入口不会自行提交或把无关文件加入 PR。

```powershell
git add -p
git diff --cached
git commit -m "说明本次实际变更"
git push -u origin HEAD
gh pr view --json number,url,headRefOid
```

若当前分支尚无 PR，再执行 `gh pr create --draft --fill`；已有 PR 不重复创建。
提交信息与已合并 PR 供 GitHub 自动 Release Notes 使用，无需另造发布说明来源。

### Lefthook 本地入口

Lefthook 由开发依赖组 `--group dev` 锁定（当前 2.2.2）。先按[环境准备](getting-started.md#统一环境的管理与更新边界)维护或复用共享环境，再从主管理 checkout 安装共用 Hook：

```sh
uv run --locked --no-sync lefthook validate
uv run --locked --no-sync lefthook install
```

linked worktree 共享已安装的 Git Hook；直接验证配置时采用 [AGENTS.md 环境初始化](../AGENTS.md#environment-initialization)。必要时用 `uv run --locked --no-sync lefthook version` 确认锁定启动器，避免缺失时 uv 回退 PATH。已有 `core.hooksPath` 时默认安装返回冲突，保留原文件。

自动共享环境、只读核心就绪检查、特殊 Git 布局及候选源码前置的详细合同见[运行时与 Hook 绑定](getting-started.md#运行时与-hook-绑定)及[参数交接脚本](../scripts/lefthook-arguments.sh)。Hook 不自动同步环境；核心就绪检查不证明完整开发工具已就绪，也不替代受检 Index / 逐 Ref Source 的验证。Hook 之外的直接命令遵循根初始化，不依赖 Hook 隐式设置变量；定向 pytest 另有 `pyproject.toml` 的原生 `pythonpath = ["src"]`，Ruff 为独立可执行文件。

`git commit` 唤醒 Lefthook 的 Index 采集 Job。采集一次本次 Index 和基线，
再把 Invocation 引用传给 `pre-commit-checks` 的准备、检查及最终对账 Job。
本仓根目录已提供 `ci-effective-profile.json`（Index `whitespace` / `forwarding`
及 Workflow/脚本安全义务）与 `ci-selection.toml` 中的 `[commit] select_tests = false`：
普通 commit 激活 Profile→Plan→Host Job→Receipt，但不选择 pytest / 不因选中测试拉起 Dagger。
`forwarding` 仅在适用的 Python 变更上执行；`.github/workflows/` 变更唤醒同 Job 内的
`actionlint` / 离线 `zizmor`，`scripts/` 变更唤醒独立 `shellcheck`（与 Workflow 内联
ShellCheck 分域）。`workflow_shellcheck` 仍在引擎合同与既有单测中，但本仓 `checks`
与本地 Index/Push Profile **均未启用**：pinned Actionlint 1.7.12 向 ShellCheck 喂入较大
`run:` 脚本时存在 stdin 管道死锁风险（rhysd/actionlint#650/#702；actionlint-py 仍止于
1.7.12.25）。内联死锁的安全采用尚未完成，仍归 #58 / #162 A3；本切片不另建 Host
timeout / 进程树清理，也不按宿主 OS 抹除适用输入或伪造 inline PASS。PR/main 上的正式
Workflow 安全 Check 接线仍属 #63，不把本切片的本地 Profile 或 fixture 测试冒充生产
Source 覆盖。
`docs` / `vulture` / `tach` 仍未纳入本仓默认 Hygiene，留给后续 A2/B 切片。无 Profile
的兼容路径仍可只跑本地暂存空白检查。
准备 Job 从隔离检出读取暂存策略；
该检出采用 Git blob 的原始字节，原生 Git 检查采用受检 Tree 内的 `.gitattributes`
和干净的 Git 默认值。

配置版 `pre-commit` 先准备同一份 Plan。Lefthook 按适用性唤醒独立的 Host
Check Job 并安全并行。共享 Workflow 分析的检查在同一 Job 内复用原生结果，
含共享前置条件的 Plan 和 Dagger Plan 仍整体执行。最后的对账 Job 核对同一次
Invocation 的全部适用结果。失败、缺失、过滤及异源结果都会阻断最终消费。
正式接纳由 #63/#61 决定。

需要 Dagger 时，在 Lefthook 准备 Job 显式传入 `--dagger-module`。ECI 开发检出
使用 `--dagger-module .`，由本次暂存或目标 Ref 的 ECI 模块源码提供函数。
当 Python 包从同一 ECI 仓库的另一检出导入时，Git 的共同目录和 worktree 注册
确认调用方属于该仓库。模块源码仍来自本次受检树。
消费者把该参数设为 `github.com/dymzz/engineering-ci@<40 位提交 SHA>`，固定到
提供兼容 `plan-execution` 接口的 ECI 修订。消费者自己的 Dagger 配置可以保留，
它的受检树作为独立的 `--source` 输入。缺少模块引用或使用非固定修订的调用会
在准备阶段阻断。Hook 保留一次 Dagger 执行的原生结果包，核对包中的 Plan、
目录字节、原始退出和本次 Invocation。

复验固定修订的跨仓调用时，将 `ECI_TEST_DAGGER_MODULE` 设为已发布的 ECI 模块引用，
然后运行 `python -I -S src/engineering_ci/cli pytest -q tests/test_native_hooks.py::test_installed_lefthook_uses_pinned_dagger_module`。
测试使用已有的 Dagger CLI、Engine 和 Tach，在隔离 Git 仓库中运行 Lefthook，核对能通过的首次提交和因暂存空白失败被拒绝的提交（未设置 `ECI_TEST_DAGGER_MODULE` 时在默认 PR CI 中跳过；消费者仓库的长期接入配置由 [新仓库接入](new-repository.md) 在后续阶段承接）。

需要 Git 比较的 Dagger Plan 会携带受检 Tree 与基线所需的 Git 对象和 Index，
由隔离检出生成 Git 配置。该输入不包含调用方的 Git 配置、其他引用或完整历史。
Git 须支持 `--attr-source` 和 `show-ref --exists`。
要单独采集新一次 Invocation、运行暂存空白检查并输出原生结果，运行
`python -I -S src/engineering_ci/cli hooks check pre-commit --json`。

本仓的 `lefthook install` 安装 `pre-commit` 和 `pre-push`。同次推送的每个 Ref
在自己的目标树内读取 `ci-selection.toml`、`ci-hygiene.toml` 和对应动作的
[Profile](../config/hook-profiles)。`refs/*` 下指向提交的新建、更新和强制更新
执行原生 Git 空白检查，并在适用的 `src/` Python 变更上执行 `forwarding`
（纯转发提醒为 Advisory：保留 findings、展示路径、Git exit 0；空白失败、
缺失/不可验证 Source 与基线仍阻断）。Workflow / `scripts/` 变更按适用性执行
actionlint、独立 ShellCheck 与离线 zizmor（项目策略见
[.github/zizmor.yml](../.github/zizmor.yml)；本地 Profile 暂不承担
`workflow_shellcheck` 内联义务，见上文）。新建以本机记录的
`refs/remotes/origin/main` 为比较基线，更新和强推使用 Git 交付的旧对象。删除读取
待删 Ref 的本地旧树，保留 `ref_deletion` 及逐 Ref 回执（不引入无执行目标的检查义务）。
`select_tests = false` 仅用于本地推送的测试选择，完整工程检查走 `verify`。

启用前将本仓策略带入要推送的分支。首次推送新 Ref 前，若本机还没有主线跟踪引用，
先获取 `origin/main`。缺少已声明基线、目标树策略、删除旧对象或最终回执时，Git 拒绝推送。
修改 Profile 时，在 `ci-selection.toml` 的 `[push].effective_profiles` 登记目标树内
的文件，并同步更新对应 `[[effective_profile]]` 的修订和审批摘要。

顶层 `lefthook:` 调用参数交接脚本，Git Hook 仍由 Lefthook 原生安装。更新这项配置后，
运行 `uv run --locked --no-sync lefthook install` 同步已安装的 Hook。复用配置时带上同版脚本。
[lefthook.yml](../lefthook.yml) · [参数交接脚本](../scripts/lefthook-arguments.sh)

`pre-push` 的采集 Job `capture-refs` 通过 `files` 与 `{files}`
用 Hook 配置路径唤醒，规避 Lefthook 默认 `push` 文件比较可能为空的问题，并从 stdin
读取 `ECI-PRE-PUSH` 参数帧和全部 Git Ref；子任务成功后消费同一次 Invocation 的逐 Ref
Receipt，缺失最终对账时阻断。

用 `uv run --locked --no-sync lefthook uninstall` 卸载本地 Hook。

### Live Collector E2E（opt-in）

本仓的两条 Live Collector E2E（`tests/test_github_receiver.py`、
`tests/test_issue52_githubreceiver_e2e.py`）默认不运行，只在显式 opt-in 时执行；该开关
只约束这两条测试，不承诺其他测试或原生工具调用不使用 Docker / Dagger。
在本次命令环境设置 `ECI_RUN_LIVE_COLLECTOR_TESTS=1` 后再按下列入口定向执行。

```text
python -I -S src/engineering_ci/cli pytest -q tests/test_github_receiver.py::test_live_collector_to_otlp_to_weaver_v1_45_0_e2e
python -I -S src/engineering_ci/cli pytest -q tests/test_issue52_githubreceiver_e2e.py::test_live_githubreceiver_full_issue52_terminal_trusted_required_e2e
```

需要本机 `docker` / `dagger` 在 PATH、已拉取 `otelcol-contrib` 固定镜像，以及 Issue #52
路径可用的 `grpcio`。已设置 `ECI_RUN_LIVE_COLLECTOR_TESTS=1` 但缺少依赖时用例
**fail-closed**（`pytest.fail`），不会静默 skip；`ECI_SKIP_LIVE_COLLECTOR_TESTS=1`
优先，可临时压制。两条 E2E 使用固定工作目录
（`.artifacts/pytest-githubreceiver-e2e`、`.artifacts/pytest-issue52-e2e`）和固定端口
（`19428`、`19429`），不能与同一宿主上的另一个实例并发，需串行执行；本轮不实现并发隔离。
正式 #52/#74/#75 live 验收仍须在具备依赖的环境下显式开启并保留原有义务，普通 CI 通过
不证明 live 通过。

### 显式本地综合验证

Windows 和 Linux 在实际检出目录使用同一入口。入口在启动 Verify 前自动绑定依赖环境和候选 Source。

```text
python -I -S src/engineering_ci/cli verify --out .artifacts/verify
```

入口绑定解释器和候选源码后，由 Python Verify 一次核对环境组成、Lefthook 发行版与可执行文件版本，以及 Dagger 是否可用。宿主 Lefthook 以项目清单中的精确版本为准，无精确版本时才读 `uv.lock`。前置失败记录 `preflight_failed`。宿主符合精确版本时，metadata 工作组独立诊断候选锁的缺失、陈旧或损坏并保留原生失败。

若 Dagger 因候选模块的锁过期而无法加载 Check，metadata 工作组会保留 Dagger 的退出码，
再用绑定的 Python 输出版本诊断，并用可用的宿主 uv 离线检查根项目和模块的锁。

该入口启动一次原生 `lefthook run verify --no-auto-install`。Lefthook 并行调度 lint、
format、Pyright 合同、Vulture、deptry、Tach、离线本地链接、version/lock 和核心测试。
这些静态与链接 Job 执行
`dagger check --engineering-ci --check=pyright-contracts --progress=logs`、
`vulture`、`deptry`、`tach` 和 `local-links`，后四项同样带 `--progress=logs`。
固定 Dagger v1.0.0-beta.16 在非交互默认下使用 report frontend，只显示通过摘要，
不会保留 Check 内 `print()`；`--progress=logs`（或 `plain`）是原生替代，能输出同一次
`_run_static` 打印的 `static_same_run_evidence` JSON（原生 `exit_code`、`outcome`/
`reason`、有界 `findings` 含不阻断的普通 warning、`limitations`、`native_summary`、
策略输入）。成功、失败、长诊断和缓存命中复用均走同一打印；失败时额外抛出
`findings_summary`，失败轨迹仍可能含同次完整 `uvx` 原生 JSON。
Lefthook 的 `lefthook.stdout` / `lefthook.stderr` 随同一次 Verify 保存，是读取该
同次证据的入口。CI `python-ci` 的 Pyright step 使用同一 `--progress=logs`，Step 日志
是远端读回入口。Vulture、deptry、Tach 和 local-links 的 Step 使用同一 `--progress=logs`。
Pyright Job 没有 `child_references`；`child_references` 仍专属于
`core-tests` 的 pytest 产物合同。独立 `python-pyright` 使用 `tooling.SOURCE_NOISE`，
与仓库 Check 的 `repository.SOURCE_EXCLUDES` 不同，不能冒充该 Check 的同次证据。
区分四层退出：Pyright 原生进程退出、Dagger Check 退出、Lefthook 进程退出、
GitHub Step/Job 结论。`same_run_evidence` 中的 `policy` 是请求参数，
`native_json_available` 只表示内部是否持有结构化报告，二者都不能代替“配置已生效”
或外部产物交付证明。
核心测试组调用
`repository-test-artifacts` 导出同一次 pytest 的原始退出、JSON、可用的 JUnit 与摘要，
随后运行导出产物的原生 `ci.py gate`。裸 Lefthook 调用仍使用 `tests` Check。
本次 Invocation 目录保存 `lefthook.stdout`、`lefthook.stderr` 和 `verify-timing.json`。
`child_references` 记录 `core-tests/` 中实际导出的相对路径与 SHA-256。查询从回执直接定位，
并分别核验原始退出、引用和报告交付。报告声明 JUnit 可用时，必须存在实际引用，且
JUnit 的摘要、格式和计数与原生 JSON 一致。报告不可用时仍可查看已核验的原始退出。
预检从 Lefthook 生效配置取得完整 Job 路径，并保存在成功、失败和中断回执中。封存失败或报告准备中断时，
已取得的实际子产物引用仍可核验。顶层 `core-tests` 声明具有交付义务，缺少整个子记录、记录类型错误或生产者不符均使证据不完整。
预检尚未取得声明或历史回执缺少声明时，查询显示该义务未声明。其他 Job 按其完整路径核验。
`verify-timing.json` 同时记录过程内 `perf_counter` 单调耗时
（按 `cli_preflight`、`lefthook_native`、`report_preparation` 拆分，显式标注排除
`seal` 后写盘与外层 `uv`/Shell 启动耗时）、有界解析得到的 Lefthook Job/嵌套 Group
分级与跳过/失败耗时明细（区分 Group 的原生 `cumulative_child_durations` 累计和、`wall_clock_seconds="unknown"` 与根部 `lefthook_reported_wall_seconds` 及 `bytes_parsed`；缺失 summary 或缺项显式记为 `"unknown"`），以及宿主 UTC
起止边界（发生时钟回拨时 `completed_at_ns=null` 并保持单调耗时与
`time_source_verified=false`）；HEAD/config 为启动前观察，不认证工作区 Tree。

若准备工作失败（含输出文件打开或进程拉起失败 `output_open_failed` / `spawn_failed`）、
收到中断信号（含统一 `subprocess.Popen` 启动后等待异常 `wait_failed`、原生返回后报告准备阶段中断 `report_preparation_interrupted`，以及 `Popen` 前后尚未观察到任何子进程输出即中断时记 `native_started="unknown"` 与 `started_at_ns=null`）或最终回执落盘失败（`seal_failed`），
会在同目录写入 `verify-status.json`（按实际进展区分 `native_started`、已有观察事实、`native_exit_code`、明确来源 `native_exit_source` 及 `outer_exit_code=130`，不将已捕获/reap 的子进程退出码盲目抹成 `null`，亦不写虚假完成回执 `verify-timing.json`）；若 `verify-timing.json` 与 `verify-status.json` 并存或 timing 文件损坏，`verify report` 会显式记录 `verify_timing_status_conflict`/`verify_timing_invalid` 而不掩盖封存失败。其中
`seal_failed` 会保留真实的 `native_exit_code`，而 `verify` CLI 以 `native_exit_code or 1`
退出（即原生检查退 `0` 但无法封存回执时返回 `1`）；`SIGKILL` 等不可捕获强杀仅保证强杀前已落盘字节。
返回原生检查退出状态；被中断时返回 `130`、保留已写入的部分输出并在 `stderr` 打印目录路径。原始输出写文件而非实时透传终端，
请从 `stderr` 提示的 Invocation 目录定位输出。

真实 Git Hook（`pre-commit` / `pre-push`）沿用已有 Invocation、Plan、Execution 和 Receipt。
`.timing-*` 记录实际 prepare、run、reconcile、consume 阶段，保留首次有效激活计时。
pre-push 逐 Ref 记录耗时及已观察的退出。后验 Source 校验失败或 Execution 封存失败时，
`.observation*` 尽力保存原始报告，计时记录保留已知退出。生产对账只读取完成 Source
校验后封存的 `.execution*`。外层 Git、Shell 和 uv 启动成本由单独测量记录（#162 R17）。

`verify report` 从显式路径读取原始证据。传入 `--verify-dir` 可查询该次核心测试交接。
Hook 支持 `--hook-root` 与 `--invocation-ref` 成对使用，或单独使用 `--hook-invocation`。
历史 Hook 的字节、Plan、激活、执行包络与 Receipt 检验复用生产端校验。查询分别显示
Plan 预期单元、观察单元、缺失单元和未封存观察。Git 实时 Source 检验由 Hook 自身完成。

报告分别显示具体执行身份、Artifact 成员关系、内容等价和 Run/Attempt/Trace 上下文。
Hook 和独立 Report 共用原生结果发生判定。封存的报告仍保留未执行状态和结果拒绝原因。
Plan 范围声明与观察到的兼容投影分别记录。#87 A.1 保留原 Trace 和 isolation，
B 执行绑定保持未知。GitHub 性能汇总保留原始指标，固定 Attempt 的 Job 清册由 #131/#75 提供。
Dagger 和查询共用标准库 pytest/JUnit 计数规则。`--pytest-invocation` 读取[本仓 pytest 调用报告](#本仓-pytest-调用报告)
所声明的文件，并保留其 selection、collection、execution、report_delivery、封存状态和
`sessionfinish_hook_exception`。
生产者的 Hook 阶段退出与外层进程退出分别记录。ReportLog 的独立解析状态、节点实例与阶段结果计数对账均可查询。
原生 subtest 报告计入阶段结果，父用例的实例和耗时由其原生 `TestReport` 记录。
阶段计数差异进入完整性冲突，保留原始节点观察。历史比较要求节点和阶段计数均已对账，
缺少阶段事实的旧报告仍可查询。查阅 Invocation 外的文件时，显式传 `--junit-xml` 或
`--pytest-reportlog`。查询保留原始文件，完整性冲突或输出路径覆盖输入时退出 2。

```text
python -I -S src/engineering_ci/cli verify report --verify-dir .artifacts/verify/<verify-invocation> --hook-root . --invocation-ref invocation:<32hex> --execution-report <bundle-dir-or-report.json> --pytest-invocation <pytest-invocation-dir> --junit-xml <junit.xml> --pytest-reportlog <pytest-reportlog.jsonl> --dagger-telemetry <dagger-trace-receipt.json> --ci-performance <ci-performance-report.json>
```

验证范围、证据复用和各入口的区别见[工程验证入口与选择](#工程验证入口与选择)。
裸 `lefthook run verify --no-auto-install` 可用于原生诊断，不代替 ECI verify 的同次输出记录。

可对已保存的产物使用 `--test-records`、`--test-node`、`--test-module` 和
`--test-phase setup|call|teardown|case_total`。记录受原始读取上限约束，结果保留
重复实例的观察顺序、阶段结果及未知耗时。ReportLog 用 pytest node ID 和模块路径，
JUnit 用 `classname::name` 和 `case_total`。模块/阶段的统计为实际可见记录累计。

```text
python -I -S src/engineering_ci/cli verify report --pytest-invocation <baseline-invocation-dir> --pytest-invocation <candidate-invocation-dir> --test-node 'tests/test_sample.py::test_case' --test-phase call --compare-tests
```

`--compare-tests` 以第一份 ReportLog 样本为基线。比较要求每份样本各有一个边界完整的
Session，并要求不同 Invocation、相同的经对账选中实例范围和一致的 pytest/Python/插件版本、
平台、根目录及调用参数。来源冲突、交付不完整、范围未知或实例无法配对时，查询保留原始记录
及不可比原因。查询不启动测试。

Windows 终端下若遇到 Dagger 非交互调用无输出挂起（历史观察与诊断见
[上游观察](../.agent/upstream-observations.md#dagger-beta-windows-非交互版本探测挂起)），
可仅在当前命令进程作用域设置 `FORCE_DARK_MODE=1` 后执行，不改动全局环境变量
（非所有 Windows 调用都会触发该现象，例如当前 `dagger version` 捕获输出测试可在不设置时正常返回）。

### 审查与合并

独立工程审阅使用 [ECI Review Requirements](../docs/architecture/eci-review-requirements.md)；本节仅描述 GitHub PR 操作，不替代审阅合同。

在当前分支用原生 gh 读取 PR 的编号与 head。用输出中的实际值替换下文的 `PR_NUMBER` 和 `HEAD_SHA`：

```text
gh pr view --json number,url,headRefOid
gh pr checks PR_NUMBER --watch
```

按当前候选、实际 Workflow 和适用 Required 规则核对检查。现有 `ci.yml` 含 `change-applicability / candidate scope`、`python-ci / checks`、`sync-tool-tests`、`version-metadata`、`dagger-native-telemetry / a1-gate` 五个 Job；范围决策不等于实际 Check 通过。完成独立审阅和适用检查后再 Ready 和合并。合并权限遵循 [AGENTS.md](../AGENTS.md#delivery)。
如果检查尚未完成或失败，在此停止；修复并提交到同一分支，再查同一 PR。

```text
gh pr ready PR_NUMBER
gh pr merge PR_NUMBER --squash --delete-branch --match-head-commit HEAD_SHA
# 以下在主管理 checkout 切回 main 同步共享依赖（保留 --inexact 超集）
git switch main
git pull --ff-only
uv sync --locked --no-install-project --inexact --group dev
python -I -S src/engineering_ci/cli version check
```

若合并后仍有未交付改动，保留它们并另行交付，不能认为已合并 PR 的 CI 已验证这些内容。
版本不符时先核对实际提交，不通过补改 main 元数据绕过 PR。

## 默认发布流程

main 已包含相应版本且完成 Release Readiness 后，由获授权的操作者请求一次正式发布。
下面命令通过当前 checkout 的 Python CLI 触发真正的 Release Workflow，无需额外提交、Push 或 PR 操作：

```text
python -I -S src/engineering_ci/cli release publish --repo dymzz/engineering-ci --version v0.7.0 --wait
```

GitHub 在同一 Run 完成完整验收、生成 Manifest、准备 Draft、读回验证 Asset，再正式发布。
本地检查与 PR 检查不替代正式发布门禁。不需要先执行一次 validate 再重复完整验收。
成功必须显示 `published` 和实际 Release URL，不能仅依据请求命令退出 0。

不加 `--wait` 时只请求并返回已知 Run；中断时保存终端输出的完整继续命令。
例如输出带有真实 Run ID 的 `release.py wait ... --run ...`，复制它即可等待同一执行。
只想查询则将动作改成 `status` 或 `verify`，保留输出中的 repo、version、run。
这些动作不会新建 Workflow，不再扫描旧状态库或猜测 latest。

## 显式非发布验证

只有需要单独验证候选分支时使用；BRANCH 必须替换为确实包含该版本的远端分支：

```sh
python -I -S src/engineering_ci/cli release validate --repo dymzz/engineering-ci --version v0.7.0 --ref BRANCH --wait
```

它只运行非发布模式；`validated` 与 `published` 分别表示验证通过和正式发布通过。
候选分支验证不能冒充合并后 main 的发布证据。

## 大阶段分支备份

每个已验收的大阶段完成后备份已提交、已 Push 且验证对应的 SHA；同一版本仍用同一开发 PR，
不提前合并中间态。未提交文件不在备份中。合并后备份以 GitHub 确认的 merge SHA 为准。

使用任务确定的阶段、版本与 SHA 命名备份分支。以下变量来自当前阶段的交付记录：

```powershell
git branch $backup $verifiedSha
git push origin "refs/heads/${backup}:refs/heads/${backup}"
git ls-remote --exit-code origin "refs/heads/${backup}"
```

核对远端 SHA 等于来源。同名不同 SHA 或 Push 失败时停止并报告，不覆盖备份，不改账号或工作区。
需要继续开发时从备份创建开发分支，不能在备份分支上继续修改；操作前保留当前未提交改动。
备份不代表正式发布通过。

## GitHub 认证与工程调用入口

复用当前账号已有认证，按宿主 gh、Dagger 模块源、容器私有依赖和业务 API 区分凭据边界。
只读诊断及调用方 Secret 入口见[Dagger 认证](../docs/configuration/dagger.md#按执行位置选择-github-认证入口)。
遇到配置或凭据存储权限错误时，先确认实际执行上下文，不自行重新登录、换账号、扩大权限或建立替代工作区。
已删除的 Vesryn 依赖不再需要认证桥；实际私有消费者依赖继续由调用方显式提供受支持的 Secret。

## 停止与继续

| 实际停点 | 继续方式 |
| --- | --- |
| 本地检查失败 | 按 Dagger 的原始失败修复，再执行受影响 Check；不读取历史 passed 收据 |
| PR 检查或审查未完成 | 使用上面当前分支的 `gh pr view / checks`，继续同一 PR |
| 已知 Run，等待中断、超时或权限不足 | 使用输出中的相同 Run 执行 status；需要等待时使用 wait |
| 明确 HTTP 拒绝 | 修正仓库、ref、版本或权限；该次意图已清除，可重新请求 |
| POST 响应丢失、204 无 Run ID 或结果异常 | 未决意图保留，停止 POST；按输出的 repo / workflow / commit 查询，人工确认实际 Run 后用显式 `--run` |
| Tag / SHA / 版本 / Manifest 冲突 | 检查实际远端事实；不覆盖 Tag、不补写历史正式 Release |
| Artifact 或日志下载失败 | 保留已成功文件，选择新的输出目录按同一 Run 重新下载；不承诺字节恢复 |

未决意图位于命令输出的 `.test-tools/release-*.json`。它只阻止本目录同请求重复 POST，
不是跨机器锁。不要在确认远端是否接收之前删除它或换目录重发。文件损坏同样停止。
fine-grained PAT 不支持 `gh run watch` 时，status 仍只查同一 Run API；不更换账号或扩大权限。

## 下载已有 Run

通过当前 checkout 的薄入口调用下载，并将输出中的真实 Run ID 传入 `--run`。下例 RUN_ID 表示该明确 ID：

```sh
python -I -S src/engineering_ci/cli download --repo dymzz/engineering-ci --run RUN_ID --save-log
python -I -S src/engineering_ci/cli download --repo dymzz/engineering-ci --run RUN_ID --artifact core-tests --out .test-tools/run-evidence
python -I -S src/engineering_ci/cli download --repo dymzz/engineering-ci --interactive
```

下载不会 Dispatch。日志为选定 attempt 的 `run.log`，Artifact 由 gh 按 Run 下载；
输出目录和原生工具规则见[CLI 参考](cli-reference.md)。取到失败 Run 的日志不表示测试通过。
