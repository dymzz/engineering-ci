# #193 原生影响图与 Plan 复验

本轮承接 [#184](https://github.com/dymzz/engineering-ci/issues/184) 和 [Review 6267323718](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6267323718)。提交前 HEAD 为 `01a9be1fb8a7ecc6a84b74ef64b3f4cb50fa485d`，核对的主线为 `b08dd96783f92a89e0f363db205334f05d5ecd90`。原件包保存受检差分和命令的双向 Git 快照。[下载原件](review-6267323718.zip)

| 复审事项 | 原生结果 |
| --- | --- |
| R1 原生采用 | Tach 0.35.3 观察 `src`、`tests`、`.dagger/src`。#176 清册的 38 条边逐一核对当前导入和原生输出，全部命中。四条重复的测试导入规则退出，fixture 和非静态消费规则仍由已有配置承担 |
| R1 实际 Plan | 单改 `tests/test_dependency_security.py` 选中两个测试文件，Host 原生 pytest 和外层均退出 0，JUnit 共 85 项。单改 `tests/test_release_manifest.py` 选中 12 个测试文件。两个 Bundle 均为 `selected` |
| R2 比较及证明 | 验证器使用原生 Git ChangeSet 和实际配置复验。两个 Bundle 按独立 Git base、head、tree 读回均为 `verified`。支持 Git 的原始路径语义与仓库已有的配置换行比对。内部一致但遗漏真实变更的 Plan 降为 `unverifiable`，显式声明无法代替独立证明 |
| R3 观察有效期 | 复用候选的有效 roots、配置与测试目录。在原生 Map 前后核对工作区身份。自定义测试目录在 Map 期间变化时保留原始退出 0，报告该图不可用 |

实际 Host 报告的 `source_binding_verified` 为 `unknown`。独立的 Bundle 读回另有目标 Git 对比与原生图证明。两项原件各自保留。锁定 Ruff、Tach `check --exact` 与 Windows 定向 pytest 391 项通过。

本轮复用 `01a9be1` 已交付的 Tach 前置边投影及 Dagger DATA 阻断投影。独立原件用于 #184 的 Git 比较、图观测、目标和 Plan 消费合同。GitHub 托管 selected Job 接线由 #187 按独立消费验收。R4 的历史门禁语义和预览到最终决策的重复 activation 仍按其实际消费者对账。[历史 #176 清册](https://github.com/dymzz/engineering-ci/pull/176#pullrequestreview-6112080878) · [#162 A2 交接](https://github.com/dymzz/engineering-ci/issues/162#issuecomment-7279747448) · [#187](https://github.com/dymzz/engineering-ci/issues/187)
