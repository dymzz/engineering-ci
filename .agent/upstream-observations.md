# 上游库使用观察

## Tach 0.35.3 的 Map 配置回退

- 在同一个 Windows 验证目录内，配置项 `exact` 给出字符串时，原生解析失败。`tach map` 仍以默认配置在同一目录输出空图并退出 0，`tach check` 和 `tach check-external` 均退出 1。
- ECI 的受检 Map 复用原生解析和 Map 函数，直接交接解析成功的配置对象。有效配置下的依赖违规仍由独立 Check 判断。[锁定版解析](https://github.com/tach-org/tach/blob/v0.35.3/python/tach/parsing/config.py#L77-L99) · [#193 原生证据](../docs/verification/plan-dependencies/pr-193/review-6319885967.zip)

## Windows ProcessContainer：原生 Lefthook 的 MSYS 子进程启动失败

- 在 Windows 执行 #175 的原生 `git commit` 时，Lefthook 已进入 `pre-commit`，其
  `capture-index` 子 shell 在 MSYS 初始化时以 `NtCreateDirectoryObject`、`0xC0000022`
  退出。薄入口的完整 Verify 复验也出现相同签名。独立运行的候选身份和原生 pytest 用例可通过。
- 已有公开上游报告记录了相同初始化签名。本次观察限于当前受限的 Windows 执行环境。
  [Microsoft MXC #1061](https://github.com/microsoft/mxc/issues/1061) · [Codex #54449](https://github.com/openai/codex/issues/54449)

## Dagger beta.16：Windows linked worktree 的 Git 扩展警告

- 调用 `dagger --progress=plain api call repository-test-artifacts --help` 时，Windows 客户端报告 `core.repositoryformatversion does not support extension: worktreeconfig`。
- 同次调用连接到 beta.16 Engine、加载 linked worktree 模块，并列出该函数的参数与导出操作。此观察限于候选模块加载，未据此判断 Git 来源绑定或其他 Dagger 操作失败。

## Psycopg Binary：Windows free-threaded Python 3.14 分发限制

- 状态：已确认的兼容性限制；不是已确认的上游 Bug，也不是数据库配置或镜像错误。
- 正常使用场景：v0.6.0 PostgreSQL 归档预检，引入 `psycopg[binary]==3.3.6` 后安装可选依赖。
- 实际环境：Windows AMD64；现有 `.venv` 为 CPython 3.14.8 free-threading build。
- 复现：在该环境执行 `uv sync --locked --extra trace --group dev`。
- 可观察结果：`psycopg-binary==3.3.6` 没有适合当前平台的 source distribution 或 wheel，安装失败。
- 核对依据：官方 PyPI 的该版本 Windows Python 3.14 分发为
  `psycopg_binary-3.3.6-cp314-cp314-win_amd64.whl`，未提供 Windows `cp314t` wheel。
- 当前处理：用户授权使用已安装的普通 CPython 3.14.3，原 checkout 的 .venv 更新后安装和真实 PostgreSQL 预检通过；未改数据库。
- 范围：仅影响采用 binary 实现的此运行时组合；不据此推断普通 CPython 3.14、纯 Python 实现或其他平台均不可用。
- 未开展额外上游调查，未搜索或提交上游 Issue/PR，未修改第三方库。

## OpenTelemetry Python OTLP/HTTP：导出返回值不含部分接收信息

- 状态：已确认的 API 信息限制；未认定为上游 Bug。不是 Jaeger、Collector 或数据库配置错误。
- 正常使用场景：v0.5.6 可选 OTLP/HTTP 出口，对官方 exporter 1.45.1 进行真实本地 HTTP 协议验收。
- 复现：`uv run --locked --no-sync pytest -q tests/integration/trace_telemetry.py::test_actual_partial_rejection_is_not_sdk_full_success`。
- 服务端实际返回 HTTP 200 + 官方 Protobuf ExportTraceServiceResponse，partial_success.rejected_spans=1。
- 可观察结果：SDK SpanExportResult 为 SUCCESS；本项目解析实际服务响应后记录 partial、acknowledged_spans=0、rejected_spans=1，不重试该部分接收请求。
- 同文件还验证 401/403、307 不跳转及畸形正文；SDK 状态不作为后端持久化或业务成功证据。
- 当前处理：继续复用官方编码、HTTP 和有限重试；用官方 Protobuf 消息读取接收确认，不复制上游实现或修改库。
- 未搜索或提交上游 Issue/PR，未开展额外上游调查。

## OpenTelemetry Collector Contrib `githubreceiver@0.165.0`: `sem_conv_version: 1.43.0` and `workflow_job.id == 0` handling

- Status: confirmed upstream component behavior (`v0.165.0` / `v0.165.1`); no third-party code modified.
- Seen: 2026-11-24, Issue `#75` native integration verification against `ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib@sha256:e40d61f10c9a617cca1ffd1be4d7e2b3a4b0f0001798ff07e58cabe82e618cea`.
- Evidence:
  1. Upstream `metadata.yaml` declares `sem_conv_version: 1.43.0`. Unmodified `githubreceiver` `workflow_run`/`workflow_job` OTLP output audited against pinned SemConv `v1.45.0` via Weaver `0.28.0` yields 27 violations (`type_mismatch` on `cicd.pipeline.run.id`/`cicd.pipeline.task.run.id` int values, `required_attribute_not_present` on Span `cicd.pipeline.result`/`cicd.pipeline.task.*`, `missing_attribute` on `cicd.pipeline.run.status`/`cicd.pipeline.run.task.status`/`cicd.pipeline.worker.*`/`vcs.ref.head`, `illegal_namespace` on `vcs.ref.head.revision.author.*`).
  2. `Config.Validate()` requires at least one `scrapers` block even when receiving webhooks only.
  3. With default beta gate `receiver.githubreceiver.UseCheckRunID` enabled, sending a completed `workflow_job` webhook with `id: 0` logs `failed to derive job parent span ID` in `trace_event_handling.go:69`, then `trace_receiver.go:186` calls `td.SpanCount()` on an uninitialized `ptrace.Traces{}` and recovers an HTTP connection panic per request (closing the socket cleanly without emitting spans or crashing the collector).
- Workaround: configure official `otelcol-contrib` `transform/semconv_v1_45_0` + `filter/drop_raw_webhook_events` processors in `config/otel-collector-github-receiver.yaml` with `include_span_events: true` and valid `scrapers`; reject missing/zero `check_run_id` inputs at ECI boundaries as well. No upstream repository/PR modified.

## Propel / SQLx：Windows PostgreSQL 本地化错误无法解码

- 状态：用户实际桌面操作报告了协议错误，宿主配置已只读核实；未独立复现 SQLx 连接，未认定为新的上游 Bug。
- 场景：Propel Extraction Blueprint 连接已有宿主 PostgreSQL，尚未发现表。
- 用户错误：Postgres protocol error (reading ErrorResponse)，Postgres returned a non-UTF-8 string for its error message；其后改用同一 URI 报 pool timed out while waiting for an open connection。
- 宿主证据：server/client encoding=UTF8；lc_messages=Chinese (Simplified)_China.936；Psycopg 连接同一数据库成功；ssl=off，1 个客户端连接，max_connections=100，角色/数据库连接限额=-1。
- 分类：已观察到的错误诊断/本地化兼容性问题；真正的连接拒绝原因仍未知，不能从该错误认定密码错误、服务器连接耗尽或 Rust4PM 算法故障。
- 边界：当前应用角色不是管理员，pg_current_logfile() 被权限拒绝，未读取服务端认证日志；没有修改 PostgreSQL、凭据或第三方代码。
- 后续用户证据：Propel v0.3.1；pgAdmin4 使用 sslmode=prefer 可以登录，Propel 的 disable 尝试未解决问题。用户确认本次来源的 2026-10-13 15:56:39 CST 服务端日志仅为客户端强制断开；其他用户名/密码失败记录不作为该连接的归因依据。connection limit=-1 本身是正常的不限额设置。
- 源码观察：v0.3.1 的 Cargo.lock 锁定 dbcon 0.4.1 / SQLx PostgreSQL 0.9.0；官方 crate 仅在内存读取，SHA256=e8a30c7fecab2cccb75a38cf2fe1a75ab8e203f70277d086740881a92893b3ca 与锁文件一致。lib.rs 201–205、350–353 行在 on_a_runtime 中创建 PgPool，812–828 行的局部 Runtime 随临时线程退出，979–980 行发现表时另建 Runtime 使用原池。
- 待验证假设：原 Runtime 销毁后使用池内 I/O 的生命周期风险，与断开/池超时相符；Tokio 官方文档明确旧 Runtime 的未结束 I/O 无法继续使用。尚未执行相同版本最小复现，不把静态风险或 pgAdmin 登录成功当作已确认上游 Bug。
- 当前处理：当时的连接排障说明（原 guides/propel-postgresql.md，已随非 CI 职责删除，可查 Git 历史）提供 Source 别名语义与当前已验证的 prefer 配置，记录源码风险及直接 SQLx/dbcon 对照的下一步。不再推荐 disable 作为本例修复；是否调整消息语言由管理员决定。Propel 连接成功仍未验收。
- 未搜索或提交上游 Issue/PR，未扩大为第三方库修复。
- 用户已决定停止本次 Propel 排障，跳过该可选 UI；不继续开展复现、上游修复或 Issue 调查。上述源码风险仍保留未独立复现状态，不因用户判断而伪造验证完成。

## Dagger beta：Windows 非交互版本探测挂起

- 状态：本地终端集成行为观察，未独立定位为 Dagger 上游 Bug。
- 场景：本轮 Harness P0 验收，主 checkout 使用 Dagger 1.0.0-beta.16。
- 实际结果：直接运行 dagger version，未设置 FORCE_DARK_MODE，超过一分钟无输出；已用 Ctrl+C 停止该探测，没有终止正式检查。
- 当前对照：既有 dagger_checks.prepare 使用 FORCE_DARK_MODE=1 和 30 秒版本探测超时，同一二进制的版本/容器预检及五项 Linux 检查实际通过。
- 2026-10-15：新的任务观测 Dagger 传输复用现有子进程 FORCE_DARK_MODE=1；该设置仅作用于 Dagger 客户端环境，不修改第三方实现。
- 2026-10-15 建仓引导：同一终端的 `dagger check --help` 无输出挂起，已核对命令行后仅停止本次探测进程；真实消费者检查未因此认定通过。分类仍为 `unclear`。建仓子进程复用既有 FORCE_DARK_MODE 设置，版本探测限时 30 秒；不改宿主环境或第三方实现。
- 现有代码已记录 Windows 显示探测风险；本轮没有证明具体根因，也没有改变第三方实现、安装或工作区位置。
- 未搜索或提交上游 Issue/PR，未扩大为故障调查。
- 2026-11-12 #75：非交互 `dagger version` 再次无输出，已中断；使用 `FORCE_DARK_MODE=1` 的 PTY 原生 API 调用正常完成。该版本探测不计入任何 Weaver 验收。

## Dagger@1.0.0-beta.16: Python runtime SDK lacks workspace generation interface
- Status: unclear
- Seen: 2026-10-14 -> 2026-10-14, occurrences: 1
- Environment: Windows; Docker Linux Engine; CLI/Engine v1.0.0-beta.16; original module source .dagger
- Evidence: registering github.com/dagger/dagger/sdk/python/runtime@v1.0.0-beta.16 as a workspace SDK and running `dagger generate --auto-apply` failed: `required function findClientRoot is not implemented`. Native module API discovery succeeds with Engine-generated SDK files included.
- Reasoning: the runtime SDK contract differs from the workspace SDK interface; this may be an unsupported provider choice rather than an upstream defect. No claim that all Python workspace providers fail.
- Workaround: omit the unsupported workspace SDK registration; retain existing ModuleSource generated-context-directory API for SDK updates, documented in docs/configuration/dagger.md. No third-party changes or upstream tracker searches.

## Dagger@1.0.0-beta.16: generated Python client contains trailing whitespace
- Status: suspected-upstream
- Seen: 2026-10-14 -> 2026-10-14, occurrences: 1
- Environment: native Python module; SDK generated by the pinned Engine
- Evidence: `git diff --cached --check` reports 15 trailing-whitespace lines in `.dagger/sdk/src/dagger/client/gen.py`, which declares `Code generated by dagger. DO NOT EDIT.`
- Reasoning: whitespace is present in actual Engine output; runtime tests pass. No claim of a runtime defect.
- Workaround: none; retain generated output unchanged. Authored files are reviewed separately; existing Ruff gates remain enabled.


## pytest@9.0.3: nested fixture JUnit names inherit the outer repository root
- Status: likely-local
- Seen: 2026-10-14 -> 2026-10-15, occurrences: 4
- Environment: Windows; explicit repository-local --basetemp under engineering-ci.
- Evidence: the earlier full run had 1072 passed, 2 failed and 8 skipped. Two further cases under .test-tools/task-observation/temp inherited the outer pyproject.toml; JUnit test names included the enclosing fixture path instead of tests.test_optional::test_optional. The current full run had 1090 passed, 2 failed, 9 skipped and 103 passed subtests. After the fixture created its own pytest.ini and supplied -c explicitly, both unchanged result assertions passed in 2.26 seconds.
- Reasoning: local nested-fixture configuration selected the surrounding repository as its root; no pytest defect is asserted.
- Workaround: none in application or upstream code. The test fixture now declares its own root, preserving the original optional/required-skip assertions and keeping temporary data inside the authorized checkout.

## vesryn / vesryn-log@0.1.0: archive exception identity changes on storage migration
- Status: likely-local
- Seen: 2026-10-16 -> 2026-10-16, occurrences: 1
- Environment: Windows CPython 3.14.3; pinned Vesryn fb984d44f84e and vesryn-log 030c5a8edf82.
- Evidence: nine feedback pagination/budget regression cases initially raised vesryn.tracing.store.ArchiveError, which is a different type from the new logging package exception expected by host callers. The same suite passed 82 cases after translation at the host interpretation boundary.
- Reasoning: a consumer migration between independent exception types, not evidence of an upstream defect. Projection/query interpretation remains in the pinned Harness while physical archives move to the logging package.
- Workaround: tracing/_compat.py translates legacy interpretation errors without changing status or sqlstate; no third-party package is patched or replaced.


## OSV-Scanner@2.6.0: uv Git entries retain a PyPI output ecosystem
- Status: observed
- Seen: 2026-10-16 -> 2026-10-16, occurrences: 1
- Environment: official checksum-verified Windows amd64 scanner; osv-scalibr 0.5.2.
- Evidence: synthetic uv.lock with one Git source produced an all-packages record containing both ecosystem=PyPI and its full commit. The equivalent official custom-lockfile input produced ecosystem=GIT and the same commit. Actual outputs are .test-tools/public-delivery/native-uv-git-probe.json and git-scanner-probe.json.
- Reasoning: confirmed output-label mismatch for consumer source classification; no claim that upstream queried the wrong advisory records.
- Workaround: retain native uv extraction for public registry entries and send explicitly approved Git identities through the official custom-lockfile interface in the same scanner invocation. No upstream source is modified.

## Dagger@1.0.0-beta.16: ignored module sources produce a misleading initialization error
- Status: observed integration limitation; no upstream patch.
- Seen: 2026-10-21, ECI-003 installed Provider acceptance on Windows.
- Evidence: moduleSource.configExists=true, but contextDirectory.entries was empty for an asset bundle beneath the parent Git repository's ignored .test-tools directory. The Python runtime reported "no source to trust" and recommended generation. The same original bundle loaded outside that Git boundary using --load-module, without regenerating SDK files.
- 2026-11-12 #75: reproduced for a temporary copy of #74 `94996d6` under ignored `.test-tools/`. Creating a local Git snapshot made the unchanged module load; all 703 blob contents were verified against that commit, and the two executable-script index modes restored its exact tree `d9d9576e6dc4845b5c9038e1455f151ca97c0d78`. No SDK generation or product workaround was introduced. Windows `git archive` had applied CRLF conversion to 349 text blobs, so their original Git bytes were restored before the archived native validation; the official Registry was already protected by its `-text` attributes.
- Source: sdk/python/runtime/discovery.go and core/schema/modulesource.go at upstream tag v1.0.0-beta.16; local raw traces under .test-tools/eci003/final/.
- Assessment: upstream could distinguish filtered/missing source files from uninitialized generated bindings. Cache/bytecode filtering does not resolve the parent Git ignore boundary.
- Integration: use an explicitly approved, readable asset installation directory, retain native trust and committed SDK files, and explicitly select the module when there is no Git workspace discovery.


## Dagger@1.0.0-beta.16: native environment configuration limits
- Status: observed integration behavior; no upstream patch.
- Seen: 2026-10-21, ECI-SLIM-02.
- Evidence: environment module settings and local module aliases work; environment `check.skip` is rejected as an unknown field. A base module's skipped Checks remain excluded even when explicitly selected.
- Integration: keep root fixture exclusions on engineering-ci, use a native fixtures environment with a validation alias, `--module validation` and repeated exact `--check=NAME` flags. Wildcard and comma-separated name strings returned no matches in beta.16; an unscoped filter targets the entrypoint instead of the alias. `workspace config` array values use comma-separated strings; JSON array text is treated as invalid filter text.
- Assessment: version-specific CLI/configuration constraints; use actual beta.16 discovery instead of assuming current documentation's newer syntax.

## Dagger@1.0.0-beta.16: module-source environment and Check filters are distinct
- Status: confirmed local integration error, not an upstream defect.
- Seen: 2026-10-21, v0.7.0 Release Run 39608531178, complete-ci/checks job 119251153135.
- Evidence: exporting DAGGER_MODULE=validation made native Dagger resolve the nonexistent local source path validation before report export. The exact failure was reproduced with local `dagger --env fixtures check --module validation -l --format cli`; removing only that environment variable restored the configured validation alias.
- Integration: keep the public workflow input dagger_module as a Check filter, map it to the namespaced ECI_CHECK_MODULE shell variable, and pass `check --module` explicitly. Do not use Dagger's native source-selection environment variable for a different purpose.
- Regression: the existing Workflow subprocess test reads the actual environment binding from YAML; its Dagger substitute rejects a leaked native DAGGER_MODULE, while preserving all check and report failure assertions. Linux CI exercises that shell contract; native discovery provides separate real-Dagger evidence.

## Dagger@1.0.0-beta.16: managed worktree Git discovery warning
- Status: observed integration limitation; root cause unconfirmed.
- Seen: 2026-11-12, #86 A controlled Plan API acceptance on Windows.
- Evidence: native `dagger api call execute-plan` emitted `core.repositoryformatversion does not support extension: worktreeconfig` while opening this managed Git worktree. All eight controlled API calls still returned CLI exit 0 and their actual Report statuses. Captured tool-return chunks are in `docs/verification/plan-dependencies/cases/native-cli.json`.
- Assessment: a warning from repository discovery, not evidence that Plan consumers or native checks passed. Unsupported Plans still returned refused Reports; exported Source still lacked the original ODB. No specific upstream component or defect is asserted.
- Workaround: none; retain the warning and native Report separately. No Git configuration, Dagger binary or third-party source was modified, and no upstream tracker search was performed.

## Dagger Python SDK@1.0.0-beta.16: Check documentation return example
- Status: observed documentation ambiguity, not a runtime defect.
- Seen: 2026-11-12, #86 B interface research.
- Evidence: `.dagger/sdk/src/dagger/mod/_module.py` at lines 694–706 describes Check functions as returning void/error but its adjacent example declares `-> str`. The fixed upstream source is https://github.com/dagger/dagger/blob/v1.0.0-beta.16/sdk/python/src/dagger/mod/_module.py.
- Assessment: the wording and example differ; no inference that either return form fails at runtime. Existing root Check signatures remain unchanged. The new result Enforce uses `-> None` and raises on failed verdicts without adding a default Check.
- Workaround: none; no SDK source or upstream tracker was modified.

## Dagger@1.0.0-beta.16: Function cache policy and timestamp precision

- Status: observed native semantics; no upstream defect asserted.
- Seen: 2026-11-17, #86 D.1 controlled HTTP/Lychee verification.
- Evidence: the fixed generated SDK exposes `function(cache="never")` and
  `dag.current_timestamp()`. A real no-module API query returned
  `2026-11-17T04:59:47Z` for both timestamp aliases. The value is second-resolution
  despite being documented as never cached; it is insufficient by itself to
  distinguish observations within one second.
- Native observation: a cache-never fixture reused an unchanged Lychee Exec
  and its original successful process timestamps after HTTP status changed
  to 404. Function policy does not invalidate deterministic Exec layers.
  Separate online reads with actual nanosecond request time on that Exec saw
  200 then 404, while repeated offline scans retained their earlier result.
  Raw observations and complete bundles are under
  `docs/verification/dagger-input-cache/`.
- Integration: keep native Function and Exec policies distinct; scope the
  actual read-time input to network observation. No SDK/Engine patch, custom
  cache manager, upstream tracker write or Trace attribution was introduced.
- Documentation observation: the official
  [cache-control article](https://dagger.io/blog/cache-control-for-modules/)
  linked to `https://docs.dagger.io/extending/function-caching`, which returned
  404 during this review. The pinned SDK and native Engine observations were
  used to establish the supported behavior.

## Dagger CLI@1.0.0-beta.16: Windows stable-client-ID rename warning

- Status: observed integration warning; root cause unconfirmed.
- Seen: 2026-11-17, #119 mixed-Plan review verification on Windows.
- Evidence: native metadata queries emitted `failed to get stable ID,
  defaulting to random value` with a temporary stable-client-ID rename error
  saying the file was in use by another process. These queries still returned
  CLI 0 and the actual image digest. Raw native chunks are retained under
  `docs/verification/dagger-input-cache/mixed-plan/`.
- Assessment: no attribution to a specific upstream bug or competing process.
  This warning is not a tool result, cache-hit proof or fresh Origin identity.
  No Dagger binary, user profile file or third-party source was modified.

## Dagger CLI@1.0.0-beta.16: Windows File argument path

- Status: reproduced with the native Windows CLI against the matching Engine.
- Seen: 2026-11-22, #152/#153 Hook module and path verification.
- Evidence: `plan-execution --plan` with the absolute Windows path to the
  same test input returned CLI exit 1 and `failed to match includepatterns:
  syntax error in pattern`. The workspace-relative path reached the function
  and returned its native `plan_invalid` report for the intentionally invalid
  input. A valid Plan using relative inputs passed and exported its bundle.
- Integration: place the Plan and Source in one temporary Dagger workspace
  and use workspace-relative arguments. A Git-pinned module call also exposed
  `WinError 32` while removing its Windows temporary workspace after export.
  The process holding the handle was undetermined. Windows cleanup is
  best-effort after the verified bundle is retained.

## Lefthook 2.2.2: push file selection can skip a Ref event

- Status: reproduced with installed Windows Lefthook during #153 validation.
- Evidence: in a real ECI checkout whose branch was current with its upstream,
  `git push origin HEAD:main HEAD:refs/heads/feature/push-policy` updated both
  destination Refs. Lefthook reported `capture-refs (skip) no matching push files`,
  Git exited 0 and no Hook Invocation was recorded.
- The pinned [PushFiles implementation](https://github.com/evilmartians/lefthook/blob/v2.2.2/internal/git/wrapper/push_files.go)
  first compares the current HEAD with `@{push}`. That comparison can be empty
  during an explicit push to a different remote or target Ref.
- Integration: a nonempty `files` command alone still falls through to the push
  file check in the pinned [command builder](https://github.com/evilmartians/lefthook/blob/v2.2.2/internal/run/controller/command/build_command.go).
  Use the native [job-level files option](https://lefthook.dev/configuration/files/)
  with `{files}` to activate the capture Job from the Hook configuration path.
  Git's stdin supplies the Ref updates for Source binding and final reconciliation.

## Lefthook 2.2.2: inline command expansion in installed Hooks

- Status: reproduced in native Linux pre-commit and pre-push Hooks during
  #153/#154 validation.
- Evidence: the generated Hook interpolates the configured command into
  `test -n "..."`. With `"$@"` inside an inline `sh -c` body, the probe
  receives multiple arguments and reports `unexpected operator`. Git then
  uses Lefthook's fallback command, losing the custom Index options and
  pre-push input frame. Four installed-Hook tests reproduced this.
- Integration: keep the `lefthook:` command literal and put the argument
  handling in the script called by that command.
