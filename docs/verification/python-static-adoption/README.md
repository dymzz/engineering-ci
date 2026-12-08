# Pyright 与 Pylint 接入验收

本次对应 [#162 B1](https://github.com/dymzz/engineering-ci/issues/162)、[#167 P0a](https://github.com/dymzz/engineering-ci/issues/167) 和 [#178 工具矩阵](https://github.com/dymzz/engineering-ci/issues/178)。主线基线为 `503f2b1`，受检实现为 `0da873299a8e09611f0bc6571e18df81f09f9fc1`。原件包保存了从基线到实现提交的实际差分，执行记录可与该差分的字节摘要对账。[下载原始报告与命令](originals.zip)

## #192 合并后修订（main `74c45de`）

分支 `fix/eci-192-static-diagnostics-handoff`，相对已合并 [#192](https://github.com/dymzz/engineering-ci/pull/192)（最终 HEAD `4a1357b`，合并 `74c45de`）。对应 [Review 6237215649](https://github.com/dymzz/engineering-ci/pull/194#pullrequestreview-6237215649) 与 [Review 6241942549](https://github.com/dymzz/engineering-ci/pull/194#pullrequestreview-6241942549)。**权威原件是 ZIP**：[repair-192-followup.zip](repair-192-followup.zip)；[展开目录](repair-192-followup/) 为 LF 阅读副本。F02 探针源 `unused.py` 只保留在 ZIP。

| 项 | 实际结果 | 证据性质 |
| --- | --- | --- |
| A1 / K01 | 完整性 limitation 保留具体 path/line/rule/message 与省略数；`level=error` 与 findings/summary 截断下仍可定位 | 隔离函数测试；复用 F04/F07/K01 |
| F01 / K03 | 默认 report frontend 隐藏 `print()`（Run 48015198466）。`--progress=logs` 后托管 [Job 147405938735](https://github.com/dymzz/engineering-ci/actions/runs/48045560420/job/147405938735) 与本地 Verify stderr 均含 `static_same_run_evidence`（17 文件、clean） | CI Run [48045560420](https://github.com/dymzz/engineering-ci/actions/runs/48045560420)；`dagger/verify-*` |
| F02 / B3 | 显式 unused-import=error / `--project .` exit 1；**缺 `[tool.pyright]` 表**（非空表）原生 exit 0。仓库 `pyright-contracts` 前置拒绝：外层 exit 1、扫描未启动 | 原生 + `dagger/f02-gate-missing-tool-pyright/` |
| B2 循环 extends | 保持有效；原生 stderr/JSON 在 `native/pyright/circular-extends.*` | 原生执行 |
| F03b / Pylint | 固定 4.1.3：syn 10 / missing 1 / nested·dash 8；另见 `originals.zip/pylint-final-provider/`。空范围/skip-file 归 #167 S4 | `native/pylint/*` |
| F03a / F03b-R | ZIP 权威。Verify 为**部分**同次归档（`dagger/verify-archive-scope.json`）；stdout 已恢复为与 `verify-timing` 一致的原字节；6 个 pytest 子引用未入 ZIP，不以 ZIP 冒充完整 `verify report` 重放 | ZIP + scope 声明 |
| F04 / K04 | 候选 `7baed45` / CI 合成 `50cb27e5` / Run 48045560420；AC6 成本见下。不以绿 CI 代替其他验收 | Issue/PR 交接 |
| F05 / F06 | 展开 `unused.py` 触发 Ruff/a1 已修；测试强制 Pyright `--progress=logs` | CI 绿 + 测试 |

**身份**：Verify 观察到的 git HEAD `f8d4aef`（当时工作树已含后写入 `7baed45` 的修复）；打包/当前候选见 `manifest.json` → `identities`。

**AC6（#178）实测成本（不可跨环境比基线）**：[Job 147405938735](https://github.com/dymzz/engineering-ci/actions/runs/48045560420/job/147405938735) 原生分析约 3.909s、命令至报告约 13.68s；Node 58.3MiB、Pyright 5.9MiB。本地 Verify Pyright Job 87.86s、完整 Verify 511.04s。无可比历史基线，不宣称收益。

定向 pytest 按实际变更；不重跑历史 173。宿主读回：`python -I -S src/engineering_ci/cli verify report --verify-dir .artifacts/verify-194-fix/verify-dd957f1e2a7e45c68ab73ddb373d06b8`（不等于 ZIP 可完整重放）。

## 复审 6226702841

受审 HEAD 为 `1a6ad42`。[复审](https://github.com/dymzz/engineering-ci/pull/192#pullrequestreview-6226702841) 的 K01、F05-R、Pylint 扫描完整性和 K03 在本轮处理。以下结果来自 Windows 本地固定 Pyright `1.1.414` 与 Pylint `4.1.3` 的原生执行，以及本机固定 Dagger Engine，不是 GitHub 托管 Job 的结果。

| 项 | 实际结果 |
| --- | --- |
| K01 | 摘要原先对超过 100 项的报告重复使用 `omitted_findings`。现在 Pyright 的 `findings` 在两级截断前按严重度稳定排序，摘要按自身展示数量报告省略数。11、100、101 和 250 个 warning 加最后一个 error 的输入均显示该 error，省略数量与总数一致 |
| F05-R | 已原生复现：`include` 含绝对路径时，Pyright 只在 stderr 报 `Ignoring path ... because it is not relative.`，退出 `0`，`filesAnalyzed` 为 `1`，`errorCount` 为 `0`，含真实类型错误的 `contract.py` 未分析。非字符串或非数组 `include`、未知设置、非法规则值、不支持的 `pythonVersion` 和绝对 `strict` 路径同样退出 `0`。适配器现在保留这些加载器行并裁决为 `failure / pyright_analysis_incomplete`；绝对 `exclude`/`ignore` 只放宽范围，未观察到漏检，但同样保留 |
| Pylint | 真实重复、无重复、含语法错误目标、嵌套非 package 目录、连字符目录、缺失路径和不可解码文件均已原生执行。语法错误输出 `E0001` 且退出 `10`，缺失路径输出 `F0001` 且退出 `1`，均为既有 `failure`；其余目录均被分析。因此未发现需要改动扫描参数的遗漏。无 Python 文件的目录退出 `0` 并输出 `[]`，`# pylint: skip-file` 按原生语义跳过；JSON 报告没有分析文件数，空范围与干净结果无法区分，保留为 #167 S4 治理时的剩余判断 |
| K03 | `guides/common-tasks.md` 已校准：Verify 保存 Lefthook 原始流和 Job 退出；失败轨迹含同次 `uvx` 原生 JSON，成功只有通过摘要。完整 Pyright JSON 来自独立 `python-pyright`，其 Source 与仓库 Check 不同，不能当作同次执行证据 |

仓库 `pyright-contracts` 在改动后的适配器上仍分析 17 个文件、三类诊断为 0，Dagger 退出 `0`。在 `native_producer.py` 注入 `reportAssignmentType` 后，Dagger 退出 `1` 并显示该诊断，之后已恢复。本轮新增 7 个 `test_python_static.py` 用例：5 个在旧实现上失败、新实现通过，另 2 个（普通 stderr 不误判、Pylint 语法错误对照）是行为不变的对照。相关 pytest 173 通过，Ruff 检查和格式通过。K05、K06 保持原任务归属，未修改。K04 的 #162/#167/#178 反向引用由合并后修订 PR 在上方章节及对应 Issue 评论完成。

## 复审 6223249670

J01 的联合候选为 `f92258ae685ce986f8a76e36d02165b18e6f43c8`，两个父提交是 #192 受审 Head `b87ef78` 和已经合并 #191 的 `main` `a419bf3`。五个共同修改文件自动合并。根锁和 Dagger 模块锁均与该 `main` 一致，保留 #191 的 Schema 运行依赖、Hypothesis 测试依赖和共享配置实现。验收沿用同一 Windows 临时环境，按锁补齐缺少的五个依赖后通过标准 Python 入口。[复审](https://github.com/dymzz/engineering-ci/pull/192#pullrequestreview-6223249670) · [本轮原件](review-6223249670.zip)

| 验收 | 实际结果 |
| --- | --- |
| J01 Windows 完整 Verify | 退出 `0/0`，五组通过，核心 pytest 2802 通过、8 跳过。已用标准入口读回 sealed Receipt 并核对 9 个原始子产物 |
| J01 CI 适用性 | 相对 `a419bf3` 和 `503f2b1` 的实际 Git 候选均输出 `pyright_contracts=true`，原因为 `toolchain_inputs`。单路径对证分别覆盖 Schema、生成类型、锁和三个配置消费者 |
| J02 固定生产 Check | Pyright `1.1.414` 使用锁定项目解释器，实际分析 17 个文件，三类诊断均为 0，Check 退出 `0` |
| J02 同一 Check 的类型反例 | 按 #191 回执重放三类配置错误，加上原有 SourceRef 和原生退出类型错误。Dagger Check 与原生 Pyright 均退出 `1`，产生 5 条诊断，运行后已恢复工作树 |
| J03 报告统计 | 固定版完整原生样本三类计数均为 `1`，各有一项诊断。保留原生退出 `0` 的缺项回放由 `clean` 变为 `failure / pyright_report_unavailable`。展示筛选不影响原生诊断和裁决 |

本轮修订 5 个文件，新增 40 行、删除 10 行。沿用根 Pyright 配置、项目解释器准备、Dagger Check、Verify 和 `python-ci` 的原有接线。生成类型目录随项目范围一起检查。Windows 定向 pytest 261 通过、1 跳过，另有 86 个 subtest 通过。首次 pytest 临时目录位于主工作树下，隔离夹具触发 Source 绑定。原件保留该次退出及移到独立临时目录后整套通过的记录。CI 计划为本地原生证据。[#191 类型边界及反例](https://github.com/dymzz/engineering-ci/pull/191#issuecomment-7482461731) · [#191 最终对照](https://github.com/dymzz/engineering-ci/pull/191#issuecomment-7484531433)

本次对账把 #191 已交付的 Schema、生成类型和配置消费接入 #162 B1、#178 C4/AC5 现有 Check。复用 F03、F04、F05、F07 的已验原件。J04 的生成漂移由 #178 承接，J05 资产身份由 #51/#53/#186 承接，J06 环境复用与成本由 #173/#54/#86/#162 D 承接，J07 Release 版本化证据由 #53/#189 承接，J08 的新候选 R0801 清册随 #167 S4 治理。其余迁移沿用各领域原任务。[#178](https://github.com/dymzz/engineering-ci/issues/178) · [#167](https://github.com/dymzz/engineering-ci/issues/167)

## 复审 6217407940

本轮对应 [#192 复审](https://github.com/dymzz/engineering-ci/pull/192#pullrequestreview-6217407940) 的 F03。被审 Head 为 `7389797`，接线受检提交为 `6c1fb4367947dd9430f11b69ade1e1d49b95851b`。既有 `pyright-contracts` 由 Lefthook Verify 和 `python-ci` 的原生 step 消费。CI 使用共享 `CI_CHECKS` 的仓库 Source 输入、`pyright_contracts` output 与原有失败回退。[F03 原件](review-6217407940.zip)

| 实测输入 | Verify 原生和外层退出 | 从 `ci.yml` 提取的原命令退出 |
| --- | --- | --- |
| 正常候选 | `0`、`0`，五组通过 | `0` |
| 现有生产调用的参数类型错误 | `1`、`1`，Pyright 组失败，其他四组通过 | `1` |

反例在 `native_producer.py` 的 `source_ref` 调用处用 `cast` 注入错误的静态类型。两条入口都留下同次 `reportArgumentType` 诊断。综合 Verify 的两次回执、原始流及核心测试交付引用都已读回核验，核心 pytest 的原生退出均为 `0`。反例结束后检出已恢复。

70 项定向 pytest 及锁定 Ruff 通过。实际候选和 Release 强制全量的 `ci-applicability` 均输出 `pyright_contracts=true`，前者原因为 `toolchain_inputs`，后者为 `explicit_caller_full`。真实 Git 变更及 Workflow 条件测试覆盖相关输入、排除文档、缺失输出、决策失败、取消和本 Job 前置失败。原命令的两次实际调用使用本机的固定 Dagger Engine，属于本地原生执行证据。

Release 的 `core-tests` 通过 `full_verification: true` 使用 `ci.yml`，继承 `python-ci` 的原生 Job 结果。`verified` 把 `core-tests` 纳入原有 Job 验证。Release Manifest v1 的输入仍来自既有 Job 和 Artifact，独立的 Pyright 版本化证明按原任务对账。[Release 合同](../../architecture/ci-applicability.md#workflow-接线) · [#189](https://github.com/dymzz/engineering-ci/issues/189) · [#53](https://github.com/dymzz/engineering-ci/issues/53)

`python-ci` 的预算由 10 分钟调为 15 分钟，覆盖 checkout、固定 CLI、Ruff 和 Pyright。历史 Ruff-only 托管 Job 用时 79 秒，早期完成 Node 准备的 Pyright 报告用时约 411 秒。本次正常和类型错误的完整 Verify 命令分别用时约 374 和 362 秒，Pyright Job 分别用时约 18 和 20 秒。各项均按各自命令和采集范围记录。[历史 Job](https://github.com/dymzz/engineering-ci/actions/runs/47406983038/job/145300221838)

对账范围是 #162 B1 的实际采用及 #178 C4/AC5 的这两条消费入口。受控 Index/Ref 与 Plan、资产身份、缓存优化及更广消费者类型传播由原领域任务承接。F04、F05、F07 和 R0801 原采用证据继续见前序回执。

## 复审 6216112514

本轮以 `7322ee8` 的 [#192 回执](https://github.com/dymzz/engineering-ci/pull/192#pullrequestreview-6216112514) 为基线，处理 F07。复审已核销 F04 和 F05。本轮原生对照复用上一份原件的 `stub-only` 和 `migrated-warning` 输入，用配置、锁与源码摘要核对实际输入。[F07 原件](review-6216112514.zip)

| 公共 `python-pyright` 调用 | 修订前 | 修订后 |
| --- | --- | --- |
| 缺模块源码，默认 level | `failure`，原生 JSON 有 1 条导入 warning | `failure / pyright_analysis_incomplete`，原生 JSON 和展示均有该 warning |
| 缺模块源码，`level=error` | `clean`，原生统计记录 1 条 warning，诊断数组已被过滤 | `failure / pyright_analysis_incomplete`，原生 JSON 保留导入 warning，展示为 0 条 |
| 普通 warning，`level=error` | `clean`，展示为 0 条 | `clean`，原生 JSON 保留普通 warning，展示为 0 条 |

上述正常启动的 Pyright 调用原生退出均为 `0`，分析两个文件。普通 warning 使用 `level=warning` 时仍显示。固定版本对 `information` 的原生用法错误保持退出 `4`。同一次完整原生输出用于完整性裁决、原生报告保留和展示筛选。

标准仓库 Check、锁定 Ruff 和 49 个定向 pytest 节点通过，另有 84 个 subtest 通过。原件保存调用前后的源码差分、实际命令、原生输出和 pytest 报告。资产、缓存、阶段接线和类型传播的交接见前一轮复审。

## 复审 6212039344

本轮以 `6c563d3` 的 [#192 回执](https://github.com/dymzz/engineering-ci/pull/192#pullrequestreview-6212039344) 为基线。通过标准 Python 入口复用已准备的环境，锁定 Ruff 为 `0.16.10`。原始命令、报告、严格 Check 退出、输入文件、受检差分和 SHA256SUMS 已按同次执行保留。[复审原件](review-6212039344.zip)

| 场景 | 固定 Pyright `1.1.414` 的实际观察 | 修订前后 `dagger check` 退出 |
| --- | --- | --- |
| F04 只有缺失模块源码的 warning | 原生退出 `0`，分析 2 文件，`reportMissingModuleSource`，0 错误 | `0` → `1` |
| F05 移动 `native_producer.py`，保留旧 `include` | 原生退出 `0`，分析 1 文件，stderr 指出缺失的原路径 | `0` → `1` |
| 更新 `include` 并在新文件保留普通 warning | 原生退出 `0`，分析 2 文件，`reportUnusedImport` 指向 `native_producer_contract.py` | 修订后 `0` |

适配器将已有导入限制和原生枚举器的缺路径诊断用于报告分类。前两种情况得到 `failure / pyright_analysis_incomplete`，保持 Pyright 原生退出 `0`，由 Check 阻断。迁移后的普通 warning 保持可见，Check 通过。配置和受检输入仍由原生 Pyright 解释。正常检出的仓库 Check、47 个定向 pytest 节点和锁定 Ruff 均通过。

显式 Directory 的 `python-pyright` 返回原生 JSON 报告。`dagger api call pyright-contracts` 交付 Check 对象，其外层退出 `0`，轨迹显示 Check 裁决。表中门禁退出取自 `dagger check --engineering-ci --check=pyright-contracts` 在已信任检出上的可恢复输入对照。独立 `--workspace` 探针因模块信任前置中止，该原件用于解释尝试范围。

### 非阻断事项的交接

- F01 的现行准备使用 `pyright[nodejs]==1.1.414` 和 `nodejs-wheel==24.19.0`，正式扫描与版本夹具使用同一入口。资产身份与供应链复核依据原任务继续登记。[#51](https://github.com/dymzz/engineering-ci/issues/51) · [#53](https://github.com/dymzz/engineering-ci/issues/53)
- F02 的现行 Check 从实际项目 Source 同步解析环境。已有报告用时和 Check 用时的工作负载各有记录。等价环境复用和可比成本由缓存、Dagger 与采用成本任务承接。[#54](https://github.com/dymzz/engineering-ci/issues/54) · [#86](https://github.com/dymzz/engineering-ci/issues/86) · [#162 D](https://github.com/dymzz/engineering-ci/issues/162)
- F03 的现行消费入口是本仓原生 Dagger Check。Hook、Verify、CI 和受控 Plan 的适用阶段由后续消费者接线验收。[#178 C4](https://github.com/dymzz/engineering-ci/issues/178) · [#52](https://github.com/dymzz/engineering-ci/issues/52) · [#66](https://github.com/dymzz/engineering-ci/issues/66)
- F06 的当前类型范围覆盖两个配置入口。`execution`、`expected_checks`、`admission` 和 Dagger 结果的数据流覆盖随实际公共合同迁移核对。[#183](https://github.com/dymzz/engineering-ci/issues/183) · [#184](https://github.com/dymzz/engineering-ci/issues/184) · [#185](https://github.com/dymzz/engineering-ci/issues/185)

## Pyright 公共合同

| 验收项 | 实际观察 |
| --- | --- |
| 项目环境和范围 | Pyright `1.1.414`，目标 Python `3.14`，容器使用由项目锁准备的 `/workspace/.venv/bin/python`。`pyproject.toml` 选择 `check_contract.py` 和 `native_producer.py` 两个入口 |
| 正常输入 | 容器原生报告分析两个文件，0 条错误。仓库 `pyright-contracts` Check 退出 0 |
| 实际错误输入 | 在共享结果生产者的 `source_ref()` 和 `native_result()` 调用处临时分别传入错误的 Tree 类型和原生退出类型。Windows Pyright 和容器 Check 均拒绝，保留两条 `reportArgumentType`。改动随原件提供，运行后恢复了候选源码 |
| 扫描根 | 原生对照中项目配置只选择 `selected.py`，退出 0。追加 `.` 后 Pyright 也检查范围外的文件并退出 1。仓库 Check 使用配置范围，显式扫描路径仍由公共函数传给原生工具 |

基线两个生产模块实测有 7 条诊断。本轮修正了引用字段的类型推断、Expected 使用 Source 校验结果，以及结果生产者对缺失 Check 定义的处理。`SourceRef` 类型来自已有校验边界。Python 运行时继续验证 wire 输入和跨字段语义。

最初的容器调用在 `nodeenv` 准备阶段失败，Check 保留非零退出。有时限的准备试验分别在 wheel 下载和 Debian 包安装阶段超时。最终通过现有 uv 工具环境采用上游 `nodejs` extra 和 `nodejs-wheel==24.19.0`，正式扫描和版本夹具共享同一准备。完成下载并返回原生报告的调用耗时 410.7 秒，其中 Pyright 分析用时 1.065 秒。两项计时的范围各见原件。[上游 Pyright Python 安装说明](https://pypi.org/project/pyright/1.1.414/)

## Pylint 测试重复候选

既有 `python-pylint` 对整个 `tests` 目录运行。候选的 130 个原生条目均为 R0801，Pylint 退出 8。公共报告入口成功返回，简表显示 100 项，`native_json` 保留全部 130 项。原始消息中的参与范围是交叉定位依据，聚合条目上的 `path` 有时落在 fixture 模块。

| 原生消息中的参与位置 | 抽查裁决 |
| --- | --- |
| `test_github_receiver:[1134:1155]`、`test_issue52_githubreceiver_e2e:[1156:1177]` | 是相同的 Live Collector 工具和镜像就绪探测，可共享准备辅助代码。两个测试仍承担各自的运行观察 |
| `test_admission:[83:106]`、`test_historical_reuse:[83:106]` | Expected 构造辅助代码有共享候选。两组测试各自覆盖证据接纳和历史复用 |
| `test_issue52_githubreceiver_e2e:[148:162]`、`test_terminal_expected:[922:936]` | 相似区块是终端阶段配置。前者给端到端用例构造真实 Git Expected，后者验证本地 Plan 的终端义务，保留独有断言 |

## 交接

- Windows 标准 Python CLI 的 104 项定向回归通过。Ruff 检查和格式通过，代码提交的 Lefthook Index 对账为 `matched`。现有原生 `fixture-static-analysis` 通过，包含扫描器版本和显式目标兼容性。
- Dagger 原生 Check 清单列出 `pyright-contracts`。Windows 上 Dagger CLI `v1.0.0-beta.16` 对 linked worktree 打印了 `worktreeconfig` 读取警告，实际 Check 和报告通过目录输入执行。原件保存了警告及实际退出。
- 本轮按受影响合同使用 Dagger 类型 Check，按测试结构审阅使用 Pylint 报告。Hook 和 GitHub Actions 的调度沿用现有配置。更广的公共合同覆盖、阶段适用性和语义重复裁决由原任务继续维护。

[项目运行入口](../../architecture/testing/python-static-analysis.md#engineering-ci-project-adoption)。
