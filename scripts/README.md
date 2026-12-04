# 用户脚本入口

`scripts/` 保留两个业务 CLI；薄本地入口负责宿主环境前置后分派原生操作，业务实现位于 `src/engineering_ci/`。

| 脚本 | 职责 |
| --- | --- |
| `engineering-ci.sh` | 供 Windows 和 Linux 的 [Python 标准入口](../AGENTS.md#3-engineering-commands) 调用，解析共享环境、绑定候选源码并执行就绪检查 |
| `eci-env.sh` | 薄入口与 Git Hook 共享的环境解析、候选源码绑定与操作级前置。普通 Verify 绑定后由 Python CLI 校验宿主工具，Hook 继续按锁检查 |
| `verify-metadata.sh` | 运行 Verify 的 Dagger version、lock 检查。失败时在同一工作组记录独立版本和锁诊断，保留 Dagger 退出码 |
| `lefthook-arguments.sh` | Git Hook 原生参数交接与单次公共组成/cache/runtime/Lefthook 绑定前置（调用 `eci-env.sh`，直接执行已绑定原生 Lefthook，不再通过 `uv run` 重选环境；调度/高频优化归 #152/#66） |
| `eci-hook-exec.sh` | `lefthook.yml` 内部 Hook Job 的直接执行桥接：复用同次前置绑定的 `python` / `lefthook` 可执行文件，零 `uv run` 重解析，并避免 Windows Lefthook v2.2.2 剥离含空格路径双引号 |
| `verify-core-tests.sh` | `lefthook.yml` `verify -> core-tests` 的最小 Shell 辅助脚本：直接消费同次已绑定 Python 解释器执行导出 `ci.py gate`，并避免 Windows Lefthook v2.2.2 剥离内联 `run:` 双引号导致含空格路径失败 |
| `release.py` | 贯穿本地交付、审查合并与人工请求的正式发布；统一查询停点 |
| `download.py` | 查询、恢复和下载已有 Run，不能 Dispatch |

薄入口和 Hook 通过 `src/engineering_ci/git_source.py` 读取 Source 身份与路径归属。复制
Hook 脚本到独立项目时，可将同一助手文件复制为脚本旁的 `eci-source.py`，保留项目自己的源码树。

## 导航

- [入口维护约定](rules.md) — 用户 CLI、薄入口与 Workflow 内部调用的维护边界。
- [项目入口](../README.md) — 用户指南与技术文档入口。

Windows 和 Linux 通过 `src/engineering_ci/cli` 进入同一宿主前置，再使用绑定的解释器调用 `engineering_ci.cli` 或现有 pytest 启动器，也可直接调用所选环境的 Ruff。该接线落实 [#173 ENV-05/07](https://github.com/dymzz/engineering-ci/issues/173) 和 [#167 AC11](https://github.com/dymzz/engineering-ci/issues/167) 的本地入口关系。
