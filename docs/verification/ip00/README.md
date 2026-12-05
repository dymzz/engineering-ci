# IP00 联合候选和验收

[#182](https://github.com/dymzz/engineering-ci/issues/182) 交付供 [#183](https://github.com/dymzz/engineering-ci/issues/183) 使用的实际候选 J。固定设计输入见 [#181](https://github.com/dymzz/engineering-ci/issues/181) 的 v1.1.1 原包，SHA-256 为 `2b954ba59e0e5df38093e952cb4bd29bcf6285373a455f5ec870cd742bd9c448`。按 §29.4 和 `metadata.v111.effective.ip00_design_handoff` 对账。实际 Git 引用、净差分和证据摘要见 [observations.json](observations.json)。

[PR #190 的最新复审回执](https://github.com/dymzz/engineering-ci/pull/190#pullrequestreview-6204799445)以 `c62b051` 为锚点，确认 J 可作为 #183 实施基线并核销 F02。F01-R1 和 F10 的修订与原件如下，等候 #182 复核。

## F01-R1 与 F10 修订

**使用范围。** [Windows 复审原件包](originals/windows-review-e9e7d6f.zip)对应修复候选 [e9e7d6f](https://github.com/dymzz/engineering-ci/commit/e9e7d6f5f2588964f96fa26ef123d03cadf17bf7)，Tree `4153eb558b9619500449451676973af9b7ba0184`。受管 Overlay 验证覆盖 `source_members`，报告记录 `source_limit=input_closure_not_proven`。完整输入闭包、严格 Expected 与跨次复用各需独立证据。综合 Windows Verify 和 #176 Actions 的原件仍锚定下文的历史 J。

### F01-R1 受管环境与物化 Overlay

- 通过 Windows 标准 Python CLI 执行 Select 和 Execute。夹具使用 `e9e7d6f` 的实际 `pyproject.toml`、`uv.lock`、受管 Source 声明和报告插件。原件中的夹具 Git bundle 保留基线与目标 Tree，`fixture-inputs.json` 记录对应文件的字节摘要与删除项。
- 启动器 argv 实际包含物化视图的 `uv.lock` 和原检出路径。相同调用内，pytest 以现有依赖-only uv 环境的 Python 3.14.3、pytest 9.0.3 执行 `tests/test_consume.py::test_materialized_managed_overlay`。进程观察核对了实际 cwd、解释器、前缀、锁字节、候选导入位置、生成后的 `payload.txt`，以及忽略别名和已删除模块均未进入消费视图。
- `f01-managed/execute.stdout.json` 保留原始 Execute Report，`invocation/` 保留同次 Metadata、Summary、ReportLog、JUnit 和进程观察。pytest 原生、启动器外层和 Execute 退出均为 0。首次探针在报告插件取走目录变量后抛出 `KeyError`，退出 1。修正探针的记录位置后复跑同一实现和环境，发布包对应通过的调用。
- 旧 `overlay-j/` 的独立消费者调用继续证明该入口语义。忽略的显式测试路径被拒绝、生成目标有效交付的既有对照沿用 J 的 12 个节点及 #176 原件。新增的同次 Report 衔接 #173、#66、#52、#86 的 X02 义务，也供 #167 AC11 与 #178 按实际范围复用。

### F10 原生测试的实现身份

- [Host Execute](../../../src/engineering_ci/execution.py) 与 [Dagger 结果适配](../../../.dagger/src/engineering_ci_module/native_results.py) 共用实际 Source 读取器的实现来源，摘要包含 `_paths.py`。Host 保留锁定 pytest 启动器和 Git 源码辅助文件，Dagger 纳入其实际 Source 过滤规则。两处沿用 [native_producer](../../../src/engineering_ci/native_producer.py) 的摘要构造，在 Source 核验前读摘要并在原生调用后复核。
- 读取不可用或调用期间来源变化时，报告继续保留原生退出，实现身份不可用于 Admission。Windows 定向 pytest 共 29 个节点通过，覆盖读取行为变化、旧批准键失配及调用期间变化。Dagger 适配用例使用测试替身。该 pytest Report 的绑定范围为 `process_local`，Source 观察为 `unknown`，候选检出归属另由原件中的执行前后 Git 记录证明。
- 锁定 Ruff 检查通过。Lefthook Index 的 `forwarding` 和 `whitespace` 通过，`index-hook/receipt.json` 的对账状态为 `matched`。对应命令、两个原生报告目录、Index Receipt 和 ZIP 成员校验均可从[原件包](originals/windows-review-e9e7d6f.zip)读取。
- 关系变更归 #182 X02 与本次回执两个 Finding。通用 ImplementationKey 和批准索引由 [#183 IP06.A1](https://github.com/dymzz/engineering-ci/issues/183) 承接，完整 NativeInvocation 生命周期由 [#185 IP07.B1](https://github.com/dymzz/engineering-ci/issues/185) 承接。下一步是按本次原件复核 #182 的两个验收项。

## 实际候选

J 是隔离 worktree `codex/eci-182-ip00` 检出的 [e98e8ce](https://github.com/dymzz/engineering-ci/commit/e98e8ce263bd1ace4989eaf857b438756c6e4ddd)，Tree 为 `6d2d9fdeb295e388ddbf8237f968029dc82c8864`。该提交合入已验收的 #176，两个父提交分别是 `6e23eba` 和 `3b7ab34`。#175 的实际合并提交 `4ccc55f` 已在祖先链中。J 的父提交和 Tree 与 #176 最终 CI 的真实合并候选 `682de9f` 一致。

设计冻结的 `3bfc090`、`1dcece1`、`69519dd` 是历史比较对象。对各自真实 merge-base 比较后，文件交集为六处。J 相对 `3bfc090` 的累计文本净差分为 +9,874/-1,163，包含继承的实现、测试及文档。首轮 IP00 证据交付到 `c62b051` 时生产代码净差分为零，F10 的实现修订从 `e9e7d6f` 开始。

以已留存的 `git show --remerge-diff 54e8021` 核对实际合成。三处冲突是 `selection.py`、`execution.py`、`guides/common-tasks.md`。Dagger 的 `main.py`、测试和属性规则也按交集逐一核对。[合成原件包](originals/git-synthesis-54e8021.zip)含 `accepted-merge-resolution.patch`、六路径差分、逐路径 `numstat`、原始 Git 对账和 `SHA256SUMS`。10 个既有 patch 与 numstat 的字节均与交接记录相符。

| 实际冲突 | J 上的保留位置和退出路径 |
| --- | --- |
| `selection.py` | [`run_tests`](../../../src/engineering_ci/selection.py#L4783) 同时保留 `source_checkout` 与 `source_overlay`，先验证并物化 Index 或 Tree，再由 [`_host_pytest_targets`](../../../src/engineering_ci/selection.py#L4755) 选出实际目标。pytest 转到绑定的 launcher，旧合成中的直接 `python -m pytest` 路径退出。 |
| `execution.py` | 有生成依赖边的 [`selection.run_tests` 调用](https://github.com/dymzz/engineering-ci/blob/e98e8ce263bd1ace4989eaf857b438756c6e4ddd/src/engineering_ci/execution.py#L7087)同时传入原检出和实际消费视图选项。J 上的 `_observe_test_source` 记录消费对象，`_record_test_execution` 保存原生退出和拒绝。`_finalize_report` 使用实际框架的实现来源，退出了给非 pytest 一律加 pytest launcher 摘要的分支。 |
| `guides/common-tasks.md` | [Tach 定向命令](../../../guides/common-tasks.md#本仓-tach-与受影响测试)保留 `select --validate-tach`、检查 Plan 再执行的流程。Selection 和 Execute 均从[受管 Python 入口](../../../src/engineering_ci/cli/__main__.py)进入，指南中依赖外部安装的 `uv run engineering-ci select` 与裸 `engineering-ci execute` 示例退出。 |

| 交集路径 | J 上的实际保留、退出和引用 |
| --- | --- |
| [selection.py](../../../src/engineering_ci/selection.py#L4783) | `run_tests` 拒绝不匹配的 Index/Tree，物化 Tree，再接入已验证的 Overlay。目标由 `pytest_target_identity` 和 `_host_pytest_targets` 从绑定 Source 解析。实际 cwd、Source、适用锁和映射后的导入路径交给 #175 launcher。早期 #176 的 Host 直启 `python -m pytest` 路径已退出，unittest 保持原生调用。 |
| [J 上的 execution.py](https://github.com/dymzz/engineering-ci/blob/e98e8ce263bd1ace4989eaf857b438756c6e4ddd/src/engineering_ci/execution.py#L7073) | 有/无依赖边的两处 `run_tests` 调用接入同一个 `_record_test_execution`。`_observe_test_source` 在清理前记录实际消费视图，`_finalize_report` 消费同次观察及生成输入引用。原生退出、拒绝、未确认完成各自归类。 |
| [Dagger main.py](../../../.dagger/src/engineering_ci_module/main.py#L1430) | `_run_pytest` 使用容器自己的 Source、uv 和原生选择参数。依据后续 F09 裁决，在容器中复用独立启动记录协议。Host 的 `run_pytest` 包装和路径仍归 Host。实现摘要包含实际调用的 `execution.py`。 |
| [test_selection.py](../../../tests/test_selection.py#L1829) | 合成保留受管工具就绪、独立消费者路径及 argv、忽略别名、合法生成目标及 cleanup 后报告交付。跨文件补充真正 pytest exit 4、工具拒绝、实际消费视图和 Dagger 实现摘要。 |
| [.gitattributes](../../../.gitattributes) | 壳入口强制 LF。Tach 原生配置和原始验证包分别绑定明示字节。实际 `git check-attr` 读到 `scripts/engineering-ci.sh` 为 LF，#176 的 Dagger 证据 tar.gz 为 `-text`。 |
| [common-tasks.md](../../../guides/common-tasks.md#engineering-verification-entry-and-selection) | 本仓 Windows/POSIX 命令统一进入 `python -I -S src/engineering_ci/cli`，保留 Linked Worktree Source、显式定向 Plan、原生 Lefthook 和实际 Verify。 |

§29.4 的 Dagger 实施以 F09 后续实测裁决为准，共享的是启动记录协议，Host 调度包装保留在 Host。原 v1.1.1 设计包按固定哈希引用。X02 对账实际实现身份与 Source kind，X18/X39 分开历史与现行版本，X70 分开六路径交集与三处实冲突。

## 实际验收

- J 上运行 `python -I -S src/engineering_ci/cli --environment <现有兼容依赖环境> verify --out .artifacts/ip00-verify`。Windows 宿主的 Lefthook 2.2.2 实际调度 lint、format、metadata 和 core-tests，四组通过。同次 Linux Dagger pytest 以 Python 3.14.8、pytest 9.0.3 选中 2,370 节点，原生和外层退出均为 0。
- [Windows 综合 Verify 原件](originals/windows-verify-b7dc9062.zip)包含调用 `verify-b7dc9062d562455ba2497a9c0141a2b6` 的封存 Receipt、两路原生 stdio、九个核心工件和同次 `verify report` 回读。原生 Gate 退出、核心 ReportLog、JUnit 和 Summary 可按机器记录中的 SHA-256 逐一核对。
- [Windows 定向原生回归原件](originals/windows-targeted-49b40b17.zip)包含调用 `20261205T034340-49b40b17` 的 Metadata、Summary、ReportLog 和 JUnit。12 个实际节点均通过。对应的[当次命令记录](originals/windows-targeted-49b40b17-command.json)保存完整命令、cwd、外层退出 0 和带同一调用 ID 的 stdout。pytest 原件记录实际 pytest argv、cwd 和 Python 3.14.3，命令记录另外给出请求绑定的环境路径。
- Selected Dagger 原生对照及 Index/Ref Receipt 沿用 [#176 固定原件](https://github.com/dymzz/engineering-ci/tree/3b7ab34bc5f27008dabc2e2658d8c37b9daedc2b/docs/verification/plan-result-sharing/pr-176)。复用 [CI 47406983038](https://github.com/dymzz/engineering-ci/actions/runs/47406983038) 的同 Tree 合并验收与 [核心原件](https://github.com/dymzz/engineering-ci/actions/runs/47406983038/artifacts/15879824599)。本次新增执行核对实际 J 的 Windows 入参与同次交付。

### 定向回归的 Source 归属

原来的 12 项按**行为回归**使用。原件的范围是 `process_local`，`source_observation=unknown`。当时的工作树 reflog 在调用前记录 J，下一条 HEAD 记录是交接文档提交，详见[机器记录](observations.json)。该次调用的 dirty 状态及实际 `sys.executable`、`sys.prefix` 仍缺同次观察。解释器请求、工作树时间线及进程内原件各自保留。

- J 的 Windows Verify Receipt 记录实际 HEAD、原生退出和同次交付的 Dagger 核心工件。该核心 ReportLog 的 12 个对应节点也全部通过，支持 J 上的实现行为和 Windows Verify 到 Dagger 核心结果的交接。
- [Windows Host Source 原件包](originals/windows-host-source-evidence.zip)的 `pr176-host-external/` 记录实际物化的仓内成员、argv、解释器和前缀。两次修改仓外依赖时成员摘要相同，pytest 原生退出分别为 0 和 1。该对照的 Host 测试实现摘要与当前 J 上的补证相同。
- 同一原件包的 `overlay-j/` 补 Windows Host 消费生成 Overlay 的归属。J 实施检出和消费夹具在 `before.json`、`after.json` 中各自保持同一 HEAD、Tree 和干净状态。原生报告记录 `materialized_git_tree_with_generated`、`verified_consumer_view`、实际解释器和消费成员。pytest 原生退出和 Execute 外层退出均为 0。首次自建夹具缺少 Hygiene 配置，pytest 原生通过且 Execute 退出 1。首次原件和补齐配置后的原件均已保留。

**证明范围。** `overlay-j/` 的 `scope_kind=source_members` 证明实际消费的仓内文件和已验证的生成 Overlay。报告同时记录 `source_limit=input_closure_not_proven`。完整工具、环境和外部依赖闭包仍需独立证明，严格 Expected 和跨次复用继续按 #66、#63 的证据要求核对。

### 已发布 ZIP 的独立读回

从 GitHub 的 `3b9c5be` 下载两份 ZIP，核对包和各成员的 SHA-256。[归档校验](originals/windows-archive-check-3b9c5be.json)和[原生读回](originals/windows-native-readback-3b9c5be.json)随交接提交。Verify 读回确认 J、封存 Receipt、两路 stdio、9 个核心工件和原生及外层退出 0。定向 pytest 读回确认同一 ID、12 个节点及会话退出 0，其 Source 观察保留为 `unknown`。

~~~text
python -I -S docs/verification/ip00/replay-originals.py .artifacts/ip00/f01-r1-public --published-ref 3b9c5be4c9ba9e3be5ee92e6ea14dbdfa622dc92
python -I -S src/engineering_ci/cli verify report --verify-dir .artifacts/ip00/f01-r1-public/verify-b7dc9062d562455ba2497a9c0141a2b6 --pytest-invocation .artifacts/ip00/f01-r1-public/20261205T034340-49b40b17 --out .artifacts/ip00/f01-r1-native-readback.json
~~~

第二条命令使用本仓标准入口选定的兼容依赖环境。需要显式选择时，在 `verify` 前传入 `--environment <现有环境目录>`。

### J、CI 和交付身份

| 对象 | Commit | Tree | 按顺序排列的父提交 |
| --- | --- | --- | --- |
| J 实施基线 | `e98e8ce` | `6d2d9fd` | `6e23eba`、`3b7ab34` |
| #176 核心 Job 实际检出 | `682de9f` | `6d2d9fd` | `6e23eba`、`3b7ab34` |
| #190 被审证据提交 | `3b9c5be` | `82380d9` | `568812c` |
| 最新回执锚点 | `c62b051` | `abdb4f7` | `3b9c5be` |
| F10 修复及 F01-R1 验证候选 | `e9e7d6f` | `4153eb5` | `c62b051` |

[Git 对象与 CI Attempt 对照](originals/ci-attempt-47406983038-1.json)保存完整标识、实际命令和核心 Job 的 checkout 日志片段。Run `47406983038` Attempt 1 的 API head 为 `3b7ab34`，核心 `sync-tool-tests` 实际检出 `682de9f`。五个 Job 的结论均为 success。J 与 `682de9f` 的相同 Tree 和父提交支持适用源码证据复用。Windows 本地 Verify、定向 pytest 和该 CI Attempt 各自保留自己的调用身份。

## 未合差分和后续责任

#147、#148、#149 的实际 Head 均未进入 J，路径及各自 merge-base 见机器记录。固定设计中的 #149 全 SHA 有转置，实际 `refs/pull/149/head` 为 `8b61c76836cb72f5bf3e9ee11875c1305c712098`。三个 PR 的 Release/Required 差分按 [#189](https://github.com/dymzz/engineering-ci/issues/189) 的领域责任接续。

X51 的现行 3.14 启动入口由本次实际调用验证。DNS 独立前置和目标 Python 3.13.5 的实际环境、锁与工具迁移由 #183 对应接口结算。严格 opt-in 测试 Hook 的 Source 成员证明与跨次闭包分别判定，实际兼容性证据随 #176 保留。IP01/IP05 在 [#184](https://github.com/dymzz/engineering-ci/issues/184) 接续既有目标成员与配置/工具锁的覆盖边界。IP00 的 Overlay 证据覆盖合成执行路径及实际观测的合法和损坏数据视图。
