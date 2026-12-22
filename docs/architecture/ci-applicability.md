# CI 检查适用性（#167 P0b / AC13）

已合并的 [#171](https://github.com/dymzz/engineering-ci/pull/171) 决定既有 CI Check 的计划范围。
真实执行和 Required 证据分别由对应入口提供。测试目标选择由
[#66](https://github.com/dymzz/engineering-ci/issues/66) Selection 负责，
Tach 图和非代码映射由 [#162 A2](https://github.com/dymzz/engineering-ci/issues/162) 负责项目采用。

## 职责与边界

`engineering_ci.ci_check_inputs` 维护本仓 Dagger CI 检查的实际输入合同。
Dagger 模块从它构造容器 Source 排除集，`engineering_ci.ci_applicability` 从同一
声明决定候选需要执行哪些 Check。后者只是 CI 适配层（事件、原生 Actions outputs、
计划报告），不另建路径选择权威。

- 只读取 Git 变更集与共享输入合同；不执行 Check、不重跑测试、不写证据账本。
- 不选择 pytest 目标，不替代 Selection/Plan，也不把“不适用”当作通过。
- 不做证据复用：既有 Run/Attempt 结果能否再次使用仍是 #63 T1-a/T2 接纳。
- 不产生 Required、Release 或授权结论（#61）。
- 报告是**计划**（`layer_3_planned_scope`），不是 Job/step 实际开始、跳过、失败或
  取消的事实；实际执行由既有 Run/Job/Attempt 与原生 Result 权威（#52/#75/#86）记录。

## 三层分离

| 层 | 负责方 | 实际内容 |
| --- | --- | --- |
| 1. Workflow 触发 | GitHub Actions | `push` main、`pull_request` main、`workflow_dispatch`、`workflow_call`；不新增触发事件 |
| 2. 候选范围 | `ci_applicability` | 按**累积**变更集决定各原生 Check 的计划范围与原因 |
| 3. 执行范围 | Workflow Job/step | 独立全量信号、失败回退和适用计划决定调用范围，本 Job 前置步骤成功后调用原生 `dagger check` |

PR 与 push 的累积差分确定候选完整义务；相对既有有效证据的“实际增量”当前**未计算**，
报告显式记录 `increment.status = unavailable`、原因
`trusted_evidence_admission_unavailable` 与 owner #63。现有实现不会仅因“上一次曾通过”
跳过当前检查。

## 共享输入合同

[`src/engineering_ci/ci_check_inputs.py`](../../src/engineering_ci/ci_check_inputs.py)
同时被 [`.dagger/src/engineering_ci_module/repository.py`](../../.dagger/src/engineering_ci_module/repository.py)
（Source 排除集）与 CI 计划消费，避免第二套路径权威。逐 Check 输入：

| Check | 计划适用的实际输入 |
| --- | --- |
| `lint` | 非 Source 排除路径中的 `.py`/`.pyi`/`.ipynb`；任意层级的 `pyproject.toml`、`ruff.toml`、`.ruff.toml`、`.gitignore` |
| `format-check` | 同上，另加 `.md`（含 Markdown 代码块；Dagger Source 内的 Markdown 才可被容器读取） |
| `pyright-contracts` | Dagger Repository Source 内的非排除路径，用于锁定项目的准备及配置范围内的导入解析 |
| `vulture` | `.py`/`.pyi`，以及 `config/vulture_whitelist.py` |
| `deptry` | `.py`/`.pyi`，根与 `.dagger/` 的 `pyproject.toml`/`uv.lock`，以及 `weaver-requirements.txt` |
| `tach` | `.py`/`.pyi`、根 `tach.toml`、Tach 读取的 `tach.domain.toml` 和各层 `.gitignore` |
| `local-links` | Lychee 实际读取的 `README.md`、`AGENTS.md`、`.dagger/AGENTS.md`，根默认配置/忽略文件 `lychee.toml`、`.lycheeignore`、`.ignore`（仅作适用性输入，不作为待扫描文档），以及 `docs/`、`guides/`、`design/`、`scripts/`、`.agent/` 下的 `.md`/`.markdown`/`.html`/`.htm`/`.css`/`.txt`/`.xml` 与任意层级的 `.ignore`（未扫描目录如 `tests/.ignore`、`.dagger/.ignore` 不触发）。`docs/verification/**/*.txt` 是捕获记录，不作为输入。已解析的 `deleted_paths` 非空时，即使被删文件本身不是文档，也适用，以便回查未修改的引用者 |
| `tests` | Dagger Repository Source 内任一非排除路径（完整 pytest 义务） |
| `version` | 两个项目的 `pyproject.toml`/`uv.lock`、`src/engineering_ci/release/`、`_paths.py`、包 `__init__.py` |
| `lock` | 任意 `pyproject.toml`（含 workspace 成员），根与 `.dagger/` 的 `uv.lock`、`uv.toml` |

已用锁定 Ruff `0.16.10` 实测（2026-11-27）：`ruff check .` 解析 `.py/.pyi/.ipynb`
与 Ruff 配置、遵循 `.gitignore`，但不 lint Markdown；`ruff format --check .` 还会格式化
Markdown 代码块。故 `format-check` 与 `lint` 的 Markdown 输入不同，不按扩展名猜测。

文档/元数据语义由 `ci_check_inputs` 的 Source 排除子集表达：`guides/`、`design/`、
`docs/**/*.md`、`AGENTS.md`、`.agent/`、`scripts/*.md` 等。只有全部变更都属于该子集时，
`tests` 和 `pyright-contracts` 才不适用；`local-links` 仍然适用。 `docs/` 下 Schema、脚本等非 Markdown 文件仍触发这两项。子集与
`SOURCE_EXCLUDES` 的一致性由 `tests/test_ci_applicability.py` 校验。离线链接 Check 使用
`LINK_SOURCE_EXCLUDES`，不把这些文档从 Lychee 的目录输入中去掉。

共享执行基础设施（`.dagger/src/engineering_ci_module/`、`.dagger/sdk/`、Dagger/根
manifests、根与 `.dagger/` 的 `uv.toml`、Workflow、`ci_check_inputs.py`/`ci_applicability.py`）变化时升级为全部 Check；
无法精确判定的非文档输入触发完整 `tests` 和 `pyright-contracts`。

## 决策规则

| 情形 | 结果 |
| --- | --- |
| 显式全量（Release caller、手动 Dispatch、未知事件） | 全部 `applicable`，原因 `explicit_caller_full` / `explicit_workflow_dispatch` 等 |
| 变更集不完整 / base/head 不可解析 / diff 不可用 | 全部 `applicable`（fail-closed） |
| 空变更集 | 全部 `not_applicable`，原因 `no_changed_paths` |
| 含 toolchain 输入 | 全部 `applicable`，原因 `toolchain_inputs` |
| 含自验证输入 | 全部 `applicable`，原因 `self_verification_inputs` |
| 仅 Source 排除文档 | `local-links` 适用；其余 `not_applicable`。仓库 Source 检查原因为 `source_excluded_changes` |
| Python 变更 | lint、format、pyright-contracts、vulture、deptry、tach、tests 适用。`local-links`、version 和 lock 各按其输入判断 |
| 删除或改名（`--no-renames` 下为删除加新增） | `local-links` 适用，原因 `deleted_paths`。普通内容修改不因此扩大 |
| 混合变更 | 各 Check 义务取并集，不因存在文档变更而缩小 |

Git 路径身份原样保留：POSIX 上文件名中的反斜杠不是分隔符，也不做无条件归一化。
目录前缀以 `/` 结尾，`guides/` 不会误匹配 `guides-other/`。

## 自验证不可由候选策略取消

自验证路径包括共享 Check 合同、适用性分类器、ChangeSet 生产者 `selection.py`、CLI 入口
`cli/__init__.py`、适用性测试、`ci.yml` 和 Dagger 模块源码。Workflow 的独立 Git/Bash step
从实际累积差分识别这些路径，将 `force_full` 作为独立 Job output 交给下游，并给分类器传入
`--full --full-reason self_verification_inputs`。分类器自身也对这组路径升级。回归测试执行真实守卫，
再用各项均为 `false` 的分类器输出核对下游 checkout、安装和 Check 条件。

非全量决策还要用独立 Git 差分核对 Applicability 和 Plan 的路径覆盖。只要覆盖一致，
同时存在变化路径和 `not_applicable` 是合法的。路径缺失或原件无法读取时，决策步骤失败，
由既有 Job 回退触发全量检查。Summary 记录回退原因，拒绝的原件留在
`ci-applicability-diagnostics`，正式 Plan Artifact ID 仅在决策成功时发布。

## Workflow 接线

`ci.yml` 新增 `change-applicability` Job，输出每个 Check 的布尔值；`python-ci`、
`sync-tool-tests`、`version-metadata` 通过 `needs` 消费。语义分三层：

- **Job 回退**：三个下游 Job 使用 `if: ${{ !cancelled() }}`，决策 Job 失败或跳过时仍启动，
  并把原生 Check 全部执行（保留决策失败事实，Workflow 仍为失败）。
- **本 Job 前置**：每个 checkout/安装/Check step 使用 `success() && !cancelled()`，本 Job
  的 checkout 或工具安装失败后不会继续尝试 Check。
- **计划跳过**：仅在决策成功、独立 `force_full` 明确为 `false`、该调用涉及的全部 Check
  都明确输出 `false` 时才跳过。独立全量、输出缺失和决策失败均触发原生检查。

`dagger-native-telemetry` 不受计划 gate：A.1 离线合同回归是宿主 pytest，输入域不等于
Dagger Source，不能借 Source 排除减少；其 live/offline 选择仍由既有 telemetry 范围与
显式 `[reverify-a1]` 决定。

`python-ci` 的 checkout、CLI 安装和本 Job 的 Check 共用既有 15 分钟预算。完成 Node
准备的 Pyright 报告调用用时约 411 秒。Run 48261309384 上 Vulture、deptry、Tach 的
step 墙钟分别约 5.68 秒、3.77 秒、3.94 秒，这是 step 观察而不是原生耗时，也不构成把
预算提到 30 分钟的依据。[原生准备与 Check 原件](../verification/python-static-adoption/README.md)

Release 的 `core-tests` 通过 `workflow_call.full_verification: true` 显式请求全量。
Pyright step 的非零退出沿 `python-ci` 和复用 Workflow 的 Job 结果进入发布的验证决策。
手动 Dispatch 保持全量，`coverage: true` 同样强制全量。`core_artifact_id`、`core-*`
及 Ruff 工具 Artifact 继续供 Release Manifest v1 消费。独立 Pyright 证据按
[#189](https://github.com/dymzz/engineering-ci/issues/189) 与
[#53](https://github.com/dymzz/engineering-ci/issues/53) 的发布和资产合同对账。
Workflow 级 `paths`/`paths-ignore` 不使用：跳过整个 Workflow 会让未来配置的 Required Check 长期 pending。

## 报告与查询

- Actions Artifact `ci-applicability`（保留 7 天）保存计划报告；
- `change-applicability` Job Summary 打印单项适用性、原因、输入数及成组调用计划；
- 本地只读复算：

```sh
uv run --locked --no-sync python -m engineering_ci.cli ci-applicability \
  --event pull_request --base origin/main --head HEAD --json
```

`layer_2_candidate` 保留实际请求的 base/head（push 为 before/after）和已解析的 commit/Tree。
无比较基线的全量运行仍记录可解析的目标。`generator.contract.target_binding` 核对加载的合同
文本、目标 Tree 中的合同文本和当前 checkout Tree。不同目标 Tree 上的查询记录为当前合同复算。
`layer_3_planned_scope.checks` 表示独立适用义务，`invocations` 表示原生调用计划。version 或 lock
任一项适用时，`version-metadata` 计划同时调用两项。
`tests` 计划记录 `repository-test-artifacts` 与原始 pytest 退出 gate。它们共同消费本仓 `tests`
Check 所用的同次 Dagger computation，普通报告交付随后进行。
`execution_observation` 明确 `not_observed_in_this_report` 并指向 #52/#75/#86；查询历史 Run
只下载既有 Artifact 与 Job 日志，不重跑 Workflow 或 pytest。

## 触发策略核查

- `push` main 与 `pull_request` main 都会执行，合并后 push 会再次验证同一内容；由于证据
  接纳尚不可用，本切片不据旧 PR 结果跳过 push Check。
- 不新增自动触发，不改分支保护或治理策略；手动 Dispatch 仍是显式全量入口。
- GitHub API 实查（2026-11-27）：`branches/main` 返回 `protected=false`、protection
  `enabled=false` 且 required checks 为空；`/rulesets` 为 `[]`。Required/接纳配置因此为
  **未知/缺失**，交维护者与 #61，本切片不新建聚合器。
- 离线 Lychee 由 `local-links` 在适用的文档变更和全量验证中执行。纯指南候选因此适用 `local-links`，不再把全部 Check 记为 `not_applicable`。在线链接检查仍不在本切片。

## 验证

`tests/test_ci_applicability.py` 以真实临时 Git 仓库覆盖：纯指南/设计文档、`docs/` 合同
Schema、根 Markdown、Notebook、嵌套 Ruff 配置与 `.gitignore`、Python/version/lock
实现与 workspace 成员输入、Dagger 模块与 toolchain 升级、自验证输入、混合变更、
不完整/空变更集、显式全量与 Release call、路径身份/目录边界、Workflow 输出与硬编码
自验证一致性、Dagger Source 合同消费、CLI 报告/输出。不启动 Actions、不运行完整 CI。

实际 Actions 证据（Draft PR #171）在修订后由新 Run 重新采集；历史 Run
`46060510318`（head `220e76a`）与 `46061866069`（head `059510f`）上的两次完整执行
只作为旧候选事实保留，不能用来说明本修订的行为。纯文档候选的 Actions skip 反例仍需
合并后的真实纯文档 PR，本切片不额外启动 Workflow。

## 后续边界

1. #162 A2 的项目映射和 #66 的 Plan 交接具备适用证据后，`tests` 义务消费实际
   Selection Plan 的 `selection.status` 和 `check_scope`，替换当前保守的 Source 级判断。
2. 相对既有有效证据的实际增量复用仍依赖 #63 接纳；在此之前不跳过当前 Required 义务。
3. Required Check/Ruleset 配置缺失状态由具有权限的维护者核实；真实失败/跳过 Workflow
   反例与正式 Release 适用合同需在获授权后以定向 Run 验证。
