# #176 复审原件

本目录对应 [Review 6194958290](https://github.com/dymzz/engineering-ci/pull/176#pullrequestreview-6194958290)。
原 Dagger 验收绑定 [b169e18](https://github.com/dymzz/engineering-ci/commit/b169e18aa9cee4e12e655639d5903bb6c6ed84f0)。
到复审候选 [8a8f795](https://github.com/dymzz/engineering-ci/compare/b169e18aa9cee4e12e655639d5903bb6c6ed84f0...8a8f795f2eadbc8b2c3faafd0a69f1a10602c629) 的增量涉及测试和合同说明。
归档中的实现校验记录绑定原生结果与该候选的 Git blob。

[证据索引](evidence-index.json) 提供各用例的执行版本、Source、退出观察和归档成员路径。
[原始工件](originals.tar.gz) 保存输入 Plan、实际 Source 成员、命令记录与结果。
[SHA-256 校验](SHA256SUMS) 覆盖归档和索引，归档内的 `SHA256SUMS` 覆盖各原始成员。
原候选的完整核心测试另见 [Actions Run 47397209839](https://github.com/dymzz/engineering-ci/actions/runs/47397209839)。

## F08-R1、F09 与 F05-R1

使用固定的 Dagger Engine `v1.0.0-beta.16` 和 `fixture-plan-execution`。
`dagger/<case>/` 下按 Python 版本保存原生 Report、同一 Result 的 Enforce 观察、实际 pytest 标准输出和标准错误、launch record（在可读时）及两个退出码（在可证时）。
最外层 CLI 导出命令的退出另见 `dagger.command.json`。

| 用例 | 外层进程退出 | pytest 原生退出 | Plan Gate |
| --- | ---: | ---: | ---: |
| 同一 Runtime Plan，Python 3.14 / 3.13 | 0 / 1 | 0 / 1 | 0 / 1 |
| 工具拒绝 | 4 | 未启动 | 5 |
| 真实 pytest 目标错误 | 4 | 4 | 4 |
| 完成未观测 / 记录读取不可用 | 17 / 18 | 未确认 | 5 |
| uv 同步前置失败 | uv 退出 1 | 未启动 | 5 |
| 混合模块和文件目标 | 0 | 0 | 0 |

Runtime 对照的声明 Tree 和实际 Source 成员摘要相同。
原 3.13 导出命令旁证被同名文件覆盖，其 pytest argv、launch record、退出和原始 Report 保留。
在 [F05-R1 实现提交 0a154f3](https://github.com/dymzz/engineering-ci/commit/0a154f37835f7f0a176dc37b384e62cc861ea312) 上，补跑同一份 3.13 Plan。
新用例的导出命令完整保留，Native Result 的实现摘要包含实际调用的 `execution.py`，Source 及原生结果与原 3.13 用例一致。
现有 Selection 和 launcher 实现来源继续由同一个实现摘要构造器登记。

## F04 实际采用

`adoption/` 归档保存原 `select`、`execute` 命令、两个 Plan、Tach 退出、
执行报告与同次 pytest 的 ReportLog、JUnit 和 Summary。
样本从 `4956fc6` 的 Git 归档建立隔离 Git 历史。实际基线成员、对象标识、与发布提交的检出差异，以及定向和升级样本的 Git 增量均已保留。
`dependency_security → tools.security → workflow_actions` 的反向义务实际选中 6 个文件，完成 210 个 pytest 节点，退出 0。
改变未登记模块时升级到 70 个文件，两份 Plan 的 Tach 验证均退出 0。
[操作指南](../../../../guides/common-tasks.md#本仓-tach-与受影响测试) 的显式 Plan 示例使用这条已执行路径。

## F08-R2 当前边界

`receipts/strict-index-receipt.json` 保存 opt-in 严格测试 Hook 的实际兼容性场景。
Receipt 记录已通过的原生 unittest，严格 Expected 的资格为 `unknown/expected_source_unproven`，因此该 Receipt 为 `partial`，Hook 退出 1。
这条边界保留在 [Check 合同](../../../architecture/check-contract.md#native-producer-observations-and-handoff) 和 Index 回归中。
[本仓 Index/Push 策略](../../../../ci-selection.toml) 默认使用 `select_tests = false`。
适用于同次运行的本地义务与跨次复用的资格区分，由 [#66](https://github.com/dymzz/engineering-ci/issues/66)、
[Hook 合同 #72](https://github.com/dymzz/engineering-ci/pull/72) 和
[#52](https://github.com/dymzz/engineering-ci/issues/52) 的现有权威协调。
[#63](https://github.com/dymzz/engineering-ci/issues/63) 消费闭合输入和独立的信任证明。
