# PR #175 Review 6127365657 证据索引

最终修订为 `fbee298c691a2e960e7c71870b47b0967e91699f`，源码 tree 为 `9a67384d5f3ede20dab284b7e4733b4c27a26184`。主线基线为 `ef9a377f18f5698a072c930a78c2dbd157568c3b`。GitHub Actions 实际检出联合提交 `923d44bda2ce3ced978015dce0c75e5de0571fa9`。[Review](https://github.com/dymzz/engineering-ci/pull/175#pullrequestreview-6127365657)

## Windows 的启动、工具身份与结果

- 前一份证据包含修复前的六项失败、初版 Windows PowerShell 的十三项定向通过、三条实际 CLI 的合法运行、普通 Check 与 DAG producer 的拒绝对账、MSYS PATH 前后对照和历史 Verify 原件。[先前证据](https://github.com/dymzz/engineering-ci/tree/c15ed1558c77fe7deea9757c0b373a767c113143/docs/verification/pr-175/8b9ad7a)
- 发行版精确匹配和 Git whitespace 回归修订后，Windows 薄入口执行的 42 项通过。本次有 native argv、metadata、JSONL、JUnit、summary 和独立入口退出。随后 PowerShell `--out` 和含空格参数转发两项通过。最终格式提交只重排回归用例一行。[Windows 原始调用](windows-followup-invocation/) · [薄入口日志](windows-followup-native.txt) · [PowerShell 反例](windows-powershell-verify-baseline.txt) · [PowerShell 复验](windows-powershell-verify-fixed.txt)
- 最终提交从 PowerShell 原生启动 pytest 9.0.3，解释器为所选共享 Python 3.14.3。测试目标放在检出外时，单传 `--rootdir` 仍触发 pytest 自己的配置发现，父进程加载主检出，子进程继承候选源码。指定候选 `-c pyproject.toml` 后父子均加载候选源，`LC_ALL=C` 和 `PYTHONUTF8=0` 下实际 UTF-8 模式为 1。两次都有真实独立原件与退出。[自动配置控制](windows-external-auto-invocation/) · [显式配置复验](windows-final-configured-invocation/) · [解释器和文件来源](windows-final-configured-identity.json)
- 早期扩展 Windows 诊断记录 411 通过、13 跳过、16 失败。其两项 pytest 工具拒绝经 42 项入口复验通过。短路径及 Git ceiling 的控制运行覆盖五项 Git 路径失败，共十项均通过。扩展示例中的九项原生 Hook 失败仍有独立宿主限制，日志记录了 MSYS `NtCreateDirectoryObject 0xC0000022` 与 fixture 环境就绪失败等实际输出。[扩展诊断](windows-affected.txt) · [Git 控制](windows-git-control.txt)

## 最终 Linux CI

五项作业均通过。核心 pytest 退出 0，2,544 通过、10 跳过，Python 3.14.8、pytest 9.0.3、reportlog 1.0.0。保留发布到 GitHub 的诊断投影原件及提取文件的 SHA-256。初版核心失败仍有其自己的退出与独立报告。[当前 Run](https://github.com/dymzz/engineering-ci/actions/runs/46612232533) · [当前 Artifact](https://github.com/dymzz/engineering-ci/actions/runs/46612232533/artifacts/15468763036) · [持久化报告](ci-final/) · [首版失败报告](ci-8b9ad7a/) · [GitHub 证据收据](final-ci-report.json)

## 本地 Verify

- 最终 Verify 的 PowerShell、Lefthook、核心 pytest 与 Gate 均退出 0，四项 Lefthook 作业全部通过。只读报告验证了两份原生流和全部子制品的 SHA-256，确认报告完整。该次调用观察到最终 HEAD，核心报告为 2,544 通过、10 跳过，耗时约 268 秒。[原始 Verify](final-verify/verify-dd4f5dc406e145a89fbb580599519d98/) · [只读核验收据](final-verify-validated.json) · [实际绑定](final-verify-binding.txt)
- 初次运行漏核对 Windows 非交互 Dagger 设置。已有 Engine 内部查询成功，同一个 Windows CLI 在缺少 `FORCE_DARK_MODE` 时连 `--help` 都没有输出。根据仓库导航读到配置并在进程内设置 `FORCE_DARK_MODE=1` 后，同一个 Windows CLI 在约 0.5 秒内连通同一个已有 Engine，随后完成完整 Verify。各次失败、超时与成功都保留原始范围和退出。[Dagger 配置](https://github.com/dymzz/engineering-ci/blob/fbee298c691a2e960e7c71870b47b0967e91699f/docs/configuration/dagger.md#现有模块的兼容调用) · [无主题设置的调用](pre-dark-mode-verify-consumer.json) · [未设置时的 CLI 对照](windows-dagger-help-control.json) · [设置后的同 Engine 版本查询](windows-engine-dark-mode-query.txt)

## 交接

#173 E1 拥有公共 pytest 启动、调用输入、reportlog 适用性和真实执行结果。#176 后续消费其公共合同，继续维护 Source、Target、Overlay 与报告生命周期。显式 pytest 文件目标的 Select 与 Execute 已验证。修改测试文件时自动转换为点分目标的反例与生成 Plan 的 Tach gate 仍由 #176 的既有边界跟进。#178 可直接复用本轮的确定性回归节点。当前提交更新既有责任的实现与证据，依赖和任务关系延续其原有归属。
