# IP00 联合候选和验收

[#182](https://github.com/dymzz/engineering-ci/issues/182) 交付供 [#183](https://github.com/dymzz/engineering-ci/issues/183) 使用的实际候选 J。固定设计输入见 [#181](https://github.com/dymzz/engineering-ci/issues/181) 的 v1.1.1 原包，SHA-256 为 `2b954ba59e0e5df38093e952cb4bd29bcf6285373a455f5ec870cd742bd9c448`。按 §29.4 和 `metadata.v111.effective.ip00_design_handoff` 对账。实际 Git 引用、净差分和证据摘要见 [observations.json](observations.json)。

## 实际候选

J 是隔离 worktree `codex/eci-182-ip00` 检出的 [e98e8ce](https://github.com/dymzz/engineering-ci/commit/e98e8ce263bd1ace4989eaf857b438756c6e4ddd)，Tree 为 `6d2d9fdeb295e388ddbf8237f968029dc82c8864`。该提交合入已验收的 #176，两个父提交分别是 `6e23eba` 和 `3b7ab34`。#175 的实际合并提交 `4ccc55f` 已在祖先链中。J 的父提交和 Tree 与 #176 最终 CI 的真实合并候选 `682de9f` 一致。

设计冻结的 `3bfc090`、`1dcece1`、`69519dd` 是历史比较对象。对各自真实 merge-base 比较后，文件交集为六处。J 相对 `3bfc090` 的累计文本净差分为 +9,874/-1,163，包含继承的实现、测试及文档。IP00 本次的交付差分为候选证据与交接，生产代码净差分为零。

以 `git show --remerge-diff 54e8021` 重放实际合成。三处冲突是 `selection.py`、`execution.py`、`guides/common-tasks.md`。Dagger 的 `main.py`、测试和属性规则也按交集逐一核对。原始 patch 与逐路径 `numstat` 保存在该 worktree 的 `.artifacts/ip00/`，关键文件的 SHA-256 已记录。

| 交集路径 | J 上的实际保留、退出和引用 |
| --- | --- |
| [selection.py](../../../src/engineering_ci/selection.py#L4783) | `run_tests` 拒绝不匹配的 Index/Tree，物化 Tree，再接入已验证的 Overlay。目标由 `pytest_target_identity` 和 `_host_pytest_targets` 从绑定 Source 解析。实际 cwd、Source、适用锁和映射后的导入路径交给 #175 launcher。早期 #176 的 Host 直启 `python -m pytest` 路径已退出，unittest 保持原生调用。 |
| [execution.py](../../../src/engineering_ci/execution.py#L7073) | 有/无依赖边的两处 `run_tests` 调用接入同一个 `_record_test_execution`。[`_observe_test_source`](../../../src/engineering_ci/execution.py#L6632) 在清理前记录实际消费视图，[`_finalize_report`](../../../src/engineering_ci/execution.py#L7243) 消费同次观察及生成输入引用。原生退出、拒绝、未确认完成各自归类。 |
| [Dagger main.py](../../../.dagger/src/engineering_ci_module/main.py#L1430) | `_run_pytest` 使用容器自己的 Source、uv 和原生选择参数。依据后续 F09 裁决，在容器中复用独立启动记录协议。Host 的 `run_pytest` 包装和路径仍归 Host。实现摘要包含实际调用的 `execution.py`。 |
| [test_selection.py](../../../tests/test_selection.py#L1829) | 合成保留受管工具就绪、独立消费者路径及 argv、忽略别名、合法生成目标及 cleanup 后报告交付。跨文件补充真正 pytest exit 4、工具拒绝、实际消费视图和 Dagger 实现摘要。 |
| [.gitattributes](../../../.gitattributes) | 壳入口强制 LF。Tach 原生配置和原始验证包分别绑定明示字节。实际 `git check-attr` 读到 `scripts/engineering-ci.sh` 为 LF，#176 的 Dagger 证据 tar.gz 为 `-text`。 |
| [common-tasks.md](../../../guides/common-tasks.md#engineering-verification-entry-and-selection) | 本仓 Windows/POSIX 命令统一进入 `python -I -S src/engineering_ci/cli`，保留 Linked Worktree Source、显式定向 Plan、原生 Lefthook 和实际 Verify。 |

§29.4 的 Dagger 实施以 F09 后续实测裁决为准，共享的是启动记录协议，Host 调度包装保留在 Host。原 v1.1.1 设计包按固定哈希引用。X02 对账实际实现身份与 Source kind，X18/X39 分开历史与现行版本，X70 分开六路径交集与三处实冲突。

## 实际验收

- J 上运行 `python -I -S src/engineering_ci/cli --environment <现有兼容依赖环境> verify --out .artifacts/ip00-verify`。Windows 宿主的 Lefthook 2.2.2 实际调度 lint、format、metadata 和 core-tests，四组通过。同次 Linux Dagger pytest 以 Python 3.14.8、pytest 9.0.3 选中 2,370 节点，原生和外层退出均为 0。
- [Windows 综合 Verify 原件](originals/windows-verify-b7dc9062.zip)包含调用 `verify-b7dc9062d562455ba2497a9c0141a2b6` 的封存 Receipt、两路原生 stdio、九个核心工件和同次 `verify report` 回读。原生 Gate 退出、核心 ReportLog、JUnit 和 Summary 可按机器记录中的 SHA-256 逐一核对。
- [Windows 定向原生回归原件](originals/windows-targeted-49b40b17.zip)包含调用 `20261205T034340-49b40b17` 的 Metadata、Summary、ReportLog 和 JUnit。12 个实际完成的节点见 [机器记录](observations.json) 的 `windows_targeted.completed_node_ids`。ReportLog 中 12 个节点均通过，会话退出码为 0。覆盖原 Tree、合法生成目标、坏 Overlay 拒绝、生命周期、真正 exit 4、工具拒绝和实现摘要，以及外部依赖变化引起的原生退出变化。pytest 报告的绑定范围为 `process_local`，`source_observation` 为 `unknown`。J 的归属沿用当时的工作树和调用记录。
- Selected Dagger 原生对照及 Index/Ref Receipt 沿用 [#176 固定原件](https://github.com/dymzz/engineering-ci/tree/3b7ab34bc5f27008dabc2e2658d8c37b9daedc2b/docs/verification/plan-result-sharing/pr-176)。复用 [CI 47406983038](https://github.com/dymzz/engineering-ci/actions/runs/47406983038) 的同 Tree 合并验收与 [核心原件](https://github.com/dymzz/engineering-ci/actions/runs/47406983038/artifacts/15879824599)。本次新增执行核对实际 J 的 Windows 入参与同次交付。

## 未合差分和后续责任

#147、#148、#149 的实际 Head 均未进入 J，路径及各自 merge-base 见机器记录。固定设计中的 #149 全 SHA 有转置，实际 `refs/pull/149/head` 为 `8b61c76836cb72f5bf3e9ee11875c1305c712098`。三个 PR 的 Release/Required 差分按 [#189](https://github.com/dymzz/engineering-ci/issues/189) 的领域责任接续。

X51 的现行 3.14 启动入口由本次实际调用验证。DNS 独立前置和目标 Python 3.13.5 的实际环境、锁与工具迁移由 #183 对应接口结算。严格 opt-in 测试 Hook 的 Source 成员证明与跨次闭包分别判定，实际兼容性证据随 #176 保留。IP01/IP05 在 [#184](https://github.com/dymzz/engineering-ci/issues/184) 接续既有目标成员与配置/工具锁的覆盖边界。IP00 的 Overlay 证据覆盖合成执行路径及实际观测的合法和损坏数据视图。
