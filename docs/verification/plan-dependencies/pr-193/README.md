# #193 原生影响图与 Plan 复验

## 复审 6315123909

托管 Attempt 1 的唯一失败是 Source 边界测试。它原先要求公开 Tach 方法直接写出过滤调用。断言现沿 Tach 入口、共享 runner 和容器构造器检查同一 Source 边界。已本地复现旧失败并跑完该模块的 57 项测试。本次补提只调整测试与验收记录，原生行为仍由 460c026 的同一实现提供。[首次失败报告](https://github.com/dymzz/engineering-ci/actions/runs/49037423443/artifacts/16643727691) · [定向复现和修正原件](review-6315123909-source-boundary.zip)

本轮以 `6a7a4788ba8a642008b0d2343837a748d976a43f` 为基线，修复 #184 的 F01、F03 和 F04。Windows 使用 #193 原工作树、共享 uv 环境及固定 Dagger Engine。原件包含实际 Git 差分、命令、原始输出、Plan、独立证明和测试报告。[复审](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6315123909) · [原件 ZIP](review-6315123909.zip)

| 事项 | 实际对照 |
| --- | --- |
| F01 原生前置 | 修订前 Host 的 Tach 退出 0，pytest 仍因 `tach_graph_unvalidated` 跳过。修订后同一个字节绑定的 Commit Plan 在 Host 与 Dagger 中均按 typed PASS 边执行。前置通过时 pytest 退出 0，前置失败时测试被阻断，合法并列失败仍执行 pytest。带旧字段的 Plan 在 typed 边存在时也通过 |
| F01 Dagger Tool | 容器 Source 已验证后复现模块进程找不到 Tach 的原生 127。Plan 改用已有锁定版容器工具入口，报告记录 Dagger 来源和 Tach 0.35.3 的原生退出。现行 Hook 免去规划时的单独 Check，显式 `--validate-tach` 与历史无 typed 边的门禁继续拥有各自用途 |
| F03 义务复验 | 原先遗漏一个非 Tach PASS 边仍为 `verified` 的同一 Plan 现被拒绝。新实测拒绝遗漏 PASS、DATA 和适用 Check。正常及合法 scope-only 均独立通过。实际配置 override 和 Target Tree 由定向回归覆盖 |
| F04 测试清册 | 在自定义目录复现 Map 前新增测试及 Tach 排除目录新增测试。修订前两例各漏一项，修订后每例两项均进入 Plan。稳定事实复用一次 Map，变化后重新观察 |

定向 pytest 共 399 项完成，锁定 Ruff 和 Tach exact 通过。F02/F05 补证使用真实项目 Git 变更，显式映射的生产路径选出 4 个目标，未覆盖的 Dagger Runtime 路径实测升级。原生闭包命中现行人工清册中的 5 项。逐项复核上一轮 66 个原件及受检差分与基线提交完全一致。[原 A2 义务](https://github.com/dymzz/engineering-ci/issues/162#issuecomment-7279747448) · [C2 义务](https://github.com/dymzz/engineering-ci/issues/178)

本轮将 Plan 中的 Check Scope、PASS/DATA 与前置清册对账接到同一 RefDecision，内部组合退出仅供中间预览的 activation。历史 API 和真实 override 继续走既有合同。后续仍有跨根、动态消费的覆盖对账及历史 locator 的完整验证。#187 承接托管 selected Job 的实际消费。[#184](https://github.com/dymzz/engineering-ci/issues/184) · [#187](https://github.com/dymzz/engineering-ci/issues/187)


本轮承接 [#184](https://github.com/dymzz/engineering-ci/issues/184) 和 [Review 6267323718](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6267323718)。提交前 HEAD 为 `01a9be1fb8a7ecc6a84b74ef64b3f4cb50fa485d`，核对的主线为 `b08dd96783f92a89e0f363db205334f05d5ecd90`。原件包保存受检差分和命令的双向 Git 快照。[下载原件](review-6267323718.zip)

| 复审事项 | 原生结果 |
| --- | --- |
| R1 原生采用 | Tach 0.35.3 观察 `src`、`tests`、`.dagger/src`。#176 清册的 38 条边逐一核对当前导入和原生输出，全部命中。四条重复的测试导入规则退出，fixture 和非静态消费规则仍由已有配置承担 |
| R1 实际 Plan | 单改 `tests/test_dependency_security.py` 选中两个测试文件，Host 原生 pytest 和外层均退出 0，JUnit 共 85 项。单改 `tests/test_release_manifest.py` 选中 12 个测试文件。两个 Bundle 均为 `selected` |
| R2 比较及证明 | 验证器使用原生 Git ChangeSet 和实际配置复验。两个 Bundle 按独立 Git base、head、tree 读回均为 `verified`。支持 Git 的原始路径语义与仓库已有的配置换行比对。内部一致但遗漏真实变更的 Plan 降为 `unverifiable`，显式声明无法代替独立证明 |
| R3 观察有效期 | 复用候选的有效 roots、配置与测试目录。在原生 Map 前后核对工作区身份。自定义测试目录在 Map 期间变化时保留原始退出 0，报告该图不可用 |

实际 Host 报告的 `source_binding_verified` 为 `unknown`。独立的 Bundle 读回另有目标 Git 对比与原生图证明。两项原件各自保留。锁定 Ruff、Tach `check --exact` 与 Windows 定向 pytest 391 项通过。

本轮复用 `01a9be1` 已交付的 Tach 前置边投影及 Dagger DATA 阻断投影。独立原件用于 #184 的 Git 比较、图观测、目标和 Plan 消费合同。GitHub 托管 selected Job 接线由 #187 按独立消费验收。R4 的历史门禁语义和预览到最终决策的重复 activation 仍按其实际消费者对账。[历史 #176 清册](https://github.com/dymzz/engineering-ci/pull/176#pullrequestreview-6112080878) · [#162 A2 交接](https://github.com/dymzz/engineering-ci/issues/162#issuecomment-7279747448) · [#187](https://github.com/dymzz/engineering-ci/issues/187)
