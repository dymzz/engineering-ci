# 本仓原生 Dagger Checks

在 engineering-ci 当前 checkout 执行。Windows 和 Linux 使用同一组 Dagger Functions、
Linux 容器和锁定依赖。需要 Docker Linux Engine 与 `dagger-module.toml` 声明的
Dagger 1.0.0-beta.16；安装见[Dagger 配置](../configuration/dagger.md)。

```sh
dagger check -l --format cli
dagger check
dagger check --engineering-ci --check=lint
dagger check --engineering-ci --check=format-check
dagger check --engineering-ci --check=pyright-contracts --progress=logs
dagger check --engineering-ci --check=vulture --progress=logs
dagger check --engineering-ci --check=deptry --progress=logs
dagger check --engineering-ci --check=tach --progress=logs
dagger check --engineering-ci --check=local-links --progress=logs
dagger check --engineering-ci --check=tests
dagger check --engineering-ci --check=version --check=lock
```

默认检查针对根仓实际源码，覆盖 Ruff Lint、Ruff Format、公共合同类型、Vulture、
deptry、Tach、离线本地链接、核心 pytest、
第一方版本一致性（含模块共享依赖）和两份 uv.lock 完整性。单项筛选使用 Dagger 原生选择器，不存在宿主 `checks` 命令、
Profile 注册表、`--reuse` 或历史 passed JSON 准入。

## 定义与输入

`.dagger/src/engineering_ci_module/main.py` 的 `@check` 声明检查；`repository.py` 只构造共享容器。
Dagger 自行管理依赖图、并发、目录输入和执行缓存，不在宿主复制调度或计算内容指纹。
未提交和未跟踪的源码属于当前目录输入；修改后下次调用由 Dagger 重新计算对应节点。
执行过程中继续编辑时，应在编辑完成后重新调用检查；先前快照的成功不证明后续内容通过。
正式发布始终要求真实 Workflow 的 Commit SHA、Run Attempt 和发布证据，不使用本地历史记录放行。

根 `pyproject.toml` 保存标准 Ruff 配置和锁定开发依赖。Ruff 和 pytest 先按候选锁准备依赖，
再加入源码。version 和 lock 在基础镜像中直接读取候选文件。如果过期的模块锁让 Dagger
在发现 Check 前就退出，Verify 的 metadata 工作组会保留 Dagger 失败并补充版本和锁诊断。
`.git`、虚拟环境、机器下载配置、认证目录和本地输出不进入检查容器。
只有 pytest 分支安装 Git 与 gh，用于原生命令及本地模拟 Release API 测试；
测试不会触发真实 Workflow。其他检查分支不安装这些工具，下载不再依赖 aria2。

## 原始退出与报告

检查失败通过 Dagger 的非零退出传播。报告可成功生成一份失败结果，不能将检查变绿。
需要 Coverage 与 JUnit 时显式使用原生 release 环境：

```sh
dagger --env release check --engineering-ci --check=tests
dagger --env release api call repository-test-artifacts export --path .test-tools/core-evidence
```

严格 `tests` 与报告导出引用同一个 pytest 容器节点；输入和设置相同时复用 Dagger 执行缓存，
不为 JSON、Coverage 或 Summary 再运行 pytest。失败时也可单独导出 bundle，
`exit-code.txt` 保留原退出码，`ci.py gate` 可核验导出的原始事实。
`core-junit.xml`、`core-coverage.xml`、`core-coverage.json` 保留 Release Artifact 名称；
Coverage 是显式开关，根仓没有额外增加覆盖率阈值。

发布用 fixture 单独放在 `dagger.toml` 的 `fixtures` 环境，通过
`dagger --env fixtures check --module validation --check=fixture-test` 等明确检查名 选择；默认根仓检查不运行它们。
静态分析 fixture 使用 `--check=fixture-static-analysis`，其原生退出语义见
[Python 静态分析](testing/python-static-analysis.md)。
公共消费者继续调用既有 `python-*` Functions，见[公共接口](../delivery/public-components.md)。

PR CI 的四个现有 Job 调用各自已接入的原生检查，并按 [CI 检查适用性](ci-applicability.md)
从实际累积变更集决定是否执行对应 Check；不适用时只记录 `not_applicable`，不伪造原生
结果。YAML 管远端依赖与权限，Python 不再镜像整份 Workflow。
依赖安全扫描、Python Matrix 和公共静态分析函数由相应策略显式调用。本仓
`pyright-contracts` 的扫描范围和测试重复代码审阅入口见[项目采用](testing/python-static-analysis.md#engineering-ci-project-adoption)。
