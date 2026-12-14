# #193 原生影响图与 Plan 复验

## 复审 6338754582

本轮在基线 `05fea2c9cf95cc02eb3b159d5fc824cae61d2b04`（Tree `e8be4ced679656f76dbd8feae736e36a5cdb4f12`）上完成剩余全部 3 项发现（两组阻塞 P2：`F03-R8-R1` 深层验证分支、`F03-R9-R2` 报告归属/参数解耦/`unknown` 消费；一项非阻塞 P3：`M4-V07-N1` 共享双模块准备）的结构性收口与原生验收。[复审原文](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6338754582)

- **`F03-R8-R1`（单 Source 统一强验证、浅克隆完整决策重放、未知删除/缺图确定义务与混合 multi-ref 逐 Ref 事实保留）**：
  - **单 Source 统一重构**（`src/engineering_ci/planning/verification.py`）：废除局部简化版 `_verify_escalated_inventory` 与 `narrowed` 状态白名单，新增共享公共投影辅助 `_base_prerequisites_for_declared_tests`（`L2600–2644`）、`_verify_dependency_projection`（`L2647–2675`）、`_verify_declared_obligations`（`L2678–2769`）、`_bind_replay_policies`（`L2772–2804`）与 `_verify_partial_target_decision`（`L2967–3081`），重构 `_verify_replayed_decision`（`L2807–2920`）与 `_verify_single_source_decision`（`L3084–3290`）：
    - *§2.1 + §2.2（实际比较不可得，如真实浅克隆缺 baseline）*：不再受 `declared.complete` 门控；只要目标 Tree 与绑定 Config 本地可读，全量/升级 Plan 均复用公共 `planning_scope.select` + `evaluate_scope` + `_verify_dependency_projection` 完整核对全量 `tests`、`CheckScope`、有效前置、现代 `[[dependency_edges]]`（DATA/PASS）与 `prerequisite_actions`（即使旧式 `[prerequisites]` 为空）；非升级 Plan 同样核对配置绑定、非生成测试清册归属以及对已声明 `tests`/`check_scope` 必然激活的 DATA/PASS 边与 actions。
    - *§2.3（真实路径完整、收缩 `tests` 与 `status`/双标志组合）*：取消状态白名单并在 `_verify_declared_obligations` 统一执行状态与升级标志不变量检查（拒绝 `status="escalated"` 且双标志 `False`、`status="unknown"`、`status="blocked"` 带非空测试等组合，即使同时伪造 `check_scope[0]` 仍被强拒绝）；同时精确保留单 Ref 删除推送（`ref_action="delete"`、`status="not_applicable"`、`tests=[]`）、无 Git 仓库的历史合成 v2 `worktree` Plan（`origin=None`）、git-free `with_baseline=False`、non-ODB、合法显式 `explicit`、历史 `graph_only` 与活态 `worktree` 边界。
    - *§2.4（实际删除可读但声明 `deleted_scope_status="unknown"` 缺失 `deleted_paths`）*：不再跳过 `_verify_replayed_decision`，始终基于已取得的真实 `comparison`（含真实删除集）完成完整决策重放；重放全部通过后仍诚实保留 `unverifiable / deleted_paths_unverifiable`。
    - *§2.5（Tach 图未绑定 `native_graph_not_bound` 或 `A3-N01` 工具不可用，及 `hygiene`/`sources`/`effective_profile` 缺失）*：不强制拿保守全量测试覆盖原 targeted 测试（保留 `A3-N01` 与合法降级），但在返回 `unverifiable` 前必经 `_verify_declared_obligations` 验证不依赖反向图的 `CheckScope`（策略齐备时）与全部必需 DATA/PASS 边及 `prerequisite_actions`。同步将 `tests/test_pre_execution_source_proof.py:638–785` 中原先手工注入未声明 `codegen` 边的测试改由真实 `ci-selection.toml` 原生生成。
  - **multi-ref 混合可得逐 Ref 保留（§2.6）**：`src/engineering_ci/planning/verification.py` 新增 `_RefComparisonObservation`（`L342–345`），重构 `_observe_ref_comparison`（`L348–482`）与 `_replay_odb_ref_selections`（`L485–595`）。每个实际比较成功的 Ref 均核对已观察身份与路径（不再因声明缺 `deleted_paths` 或伪报 `complete=False` 而 `continue` 跳过），混合可得/不可得场景保留已取得 Ref 的真实重放并校验可确定 `aggregate` 决策与必要 DATA/PASS 边，同时整体 `git_comparison` 诚实保持 `unverifiable`（`per_ref_comparison_unverifiable`）。
- **`F03-R9-R2`（同次报告归属、`source_checkout` 与 `report_root` 解耦及 `unknown` 统一消费）**：
  - *§3.1 报告同次归属*：`src/engineering_ci/selection.py` 的 `run_tests`（`L1323–1585`）在启动 `run_pytest` 前检查目标目录尚未存在（`not pre_existing_report_dir`，精确匹配 `tests/_eci_pytest_report.py:557` 的 `exist_ok=False` 契约），完成后同时要求 `launch.status == "completed"`、`f"dir={resolved_report_dir}" in stdout` 与 `summary.json`/`metadata.json` 存在，才归属 `pytest_report_directory`（`junit_written` 同步要求 `launch.status == "completed"`），杜绝历史目录误归属。
  - *§3.2 `source_checkout` 与 `report_root` 解耦*：`src/engineering_ci/execution.py` 的 `_execute_with_dependencies`（`L6557`）与 `execute`（`L7266`）新增独立可选参数 `source_checkout=None`（默认 `root.resolve()`），`report_root` 仅决定持久化报告根，绝不覆盖 `source_checkout`（避免非 Git `report_root` 跳过 `pytest_tool._filter_checkout_paths` 的 `.git` 过滤）；`selection.py` 的 `_run_multi_ref_selection`（`L1775–2255`）与 `main`（`L2258–2494`）显式传递独立 `source_checkout` 与 `report_root`。
  - *§3.3 `unknown` 三态统一投影*：`src/engineering_ci/selection.py` 新增共享辅助 `_project_ref_test_execution`（`L1693–1733`）供 `plan_executor` 与直接 `run_tests` 分支共用，`_multi_ref_entry`（`L1736–1772`）支持 `executed: bool | None` 与 `tests_executed: bool | None`；当 `tests_status == "unknown"`（如 `pytest_completion_unobserved`）时两分支统一输出 `tests_executed=None`（无前置/Check 执行时 `executed=None`）、不归属报告且保持非零退出码。
- **`M4-V07-N1` 与原生/Bundle 验收**：在 `tests/test_stage02_plan_target_host.py` 抽取共享双模块准备 `_init_dual_module_ab_repo`（`L3797–3874`）、`_write_pinned_plan_bundle`（`L3877–3891`）与托管 pytest 准备 `_init_managed_eci_pytest_repo`（`L5068–5125`），供原 `F03-R8`、`F03-R8-R1/R2`（补齐全部 8 类规避组合的 `read_ci_plan_bundle(verify_plan=True)` 实测）、`F03-R9-R1/R2/T02` 及两项新增深层测试复用：`test_f03_r8_r1_deep_verification_shallow_edges_states_deleted_graph_and_multi`（`L5719–6203`）与 `test_f03_r9_r2_report_ownership_source_checkout_and_unknown_launch`（`L6206–6465`），完整覆盖 §2.8、§3.4 与 §5 全部正反例。
- **定向验证与证据复用**：本轮生产 3 文件净差量 `+769/-274`、测试 2 文件净差量 `+944/-187`。锁定 Ruff 检查与格式检查、Pyright `1.1.414`（0 errors）与 `tach check --exact` 均退出 0。Windows 封存定向 pytest 覆盖 18 个测试模块（全部最终 `report_sealed=true`、0 失败）：`test_stage02_plan_target_host.py`（`20261215T045305-12a99f59`，`junit.xml` SHA-256 `934e4755...`，**58/58 通过、0 跳过**）、最终边界微调后 `test_plan_contract.py` + Stage 02 核心 8 项（`20261215T050442-dc5954b9`，`junit.xml` SHA-256 `8e4a027a...`，**147/147 通过、0 跳过**）、`test_pre_execution_source_proof.py` + `test_link_check.py`（`20261215T050802-82f378d3`，`junit.xml` SHA-256 `e0924036...`，**29/29 通过、0 跳过**）、`test_execution.py::test_execution_refuses_missing_target_tree_and_deleted_push_ref`（`20261215T050417-9d23a57b`，`junit.xml` SHA-256 `6a92f0d6...`，1/1 通过，配对同轮扩展回归 `test_execution.py` + `test_workflow_*` + `test_generated_producer_resolution.py` 其余 206 通过 / 27 跳过、`test_selection.py` + `test_expected_checks.py` + `test_unified_cli.py` + `test_eci_pytest_report.py` 264 通过 / 2 跳过、`test_ci_applicability.py` + `test_plan_result.py` + `test_local_actions_handoff.py` + `test_config_binding.py` + `test_git_source_members.py` + `test_d_f02_interop.py` 262 通过 / 0 跳过）。继续复用 [review-0f0a103-a0-a5.zip](review-0f0a103-a0-a5.zip) 等既有有效原件，不新增大型 ZIP；`#187` 仍承接托管 selected Job。[#184](https://github.com/dymzz/engineering-ci/issues/184) · [#187](https://github.com/dymzz/engineering-ci/issues/187)


## 复审 6335967733

本轮在基线 `5f0f1f1a80dd9b43e4cd925cbea5c8c0e5871854`（Tree `3ad5895b407026b3a485bfe7abb0169b5383c9bd`）上按三组工程职责完成全部 5 项审阅发现（三项阻塞 P2：`F03-R8-R1`、`F03-R9-R1`、`F03-R9-R2`；两项非阻塞 P3：`F03-R8-R2`、`T02-R9`）的修订、消费者核查与原生验收。[复审原文](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6335967733)

- **`F03-R8-R1` 与 `F03-R8-R2`（独立强验证不依赖自报完整度、升级清册复验与非法枚举类型拒绝）**：
  - **独立强验证修订**：`src/engineering_ci/planning/verification.py` 的 `_verify_single_source_decision`（`L2692–2844`）不再以 Plan 自报的 `declared.complete`（`comparison_status`、`comparison_reason`、`baseline_status`、`escalated`、`full_tests`）作为独立观察前置门控，总是先执行 `_observe_plan_comparison(declared)`；当真实 Git 比较可取得且与声明矛盾（含 `incomplete + escalated`、`incomplete + full_tests`、删去 `comparison_status`、`complete + 非空 comparison_reason`、`complete + baseline_status="unknown"` 等 8 类规避变体）时统一抛出 `comparison_scope_mismatch`。新增 `_verify_escalated_inventory`（`L2631–2689`），当实际比较不可取得且非显式自动 Plan 声明 `escalated` / `full_tests`（非 `blocked`）且目标 Tree 与本地 Config 可读时，复用既有 `planning_scope.select(..., _preview_dependencies=False)` 重算真实全量测试清册，拒绝截断测试范围的伪升级 Plan（`tach_selection_mismatch` / `dependency_activation_mismatch`）。完整保留 git-free `with_baseline=False`、non-ODB、合法完整升级、合法显式 standalone、历史 `graph_only`、alternate/unborn Index 与活态 `worktree` 边界。Host（`execution.py:7288`）、具备 ODB 的 Dagger（`.dagger/src/engineering_ci_module/plan_execution.py:2006`）与 Bundle 读回（`cli/dispatch.py:579,645`）继续复用同一 `planning_verification.validate_plan` 强验证合同，在启动任何 native invocation 前统一拒绝。
  - **非法枚举类型修订**：`verify_per_ref_source_handoff`（`L556–797`）与 `_validate_consumer_fields`（`L1836–2026`）在集合成员校验前补充 `isinstance(..., str)` 守卫，对 `decision_origin`、`comparison_status`、`deleted_scope_status` 传入不可哈希 `list`/`dict` 或 `int`/`bool` 时稳定抛出既有 `PlanError` / `ExpectedError` 合同错误而非 `TypeError`。
  - **原生验收**：新增 `tests/test_stage02_plan_target_host.py:4767–5060`（`test_f03_r8_r1_r2_self_declared_incomplete_bypass_and_invalid_enum_types`），在真实双模块 Git 仓库验证全部 8 类收缩/伪升级规避组合在 `plan_contract.validate`、`verify_plan_projection`、`cli_dispatch.read_ci_plan_bundle(verify_plan=True)` 与 `execution.execute` 均于 pytest 启动前拒绝（0 次启动 pytest），合法完整升级 Plan 执行并捕获真实 `test_b` 失败，non-ODB 边界与非法枚举类型在三大公共验证入口均按合同拒绝。
- **`F03-R9-R1` 与 `T02-R9`（每 Ref 目标提交配置解析新 Ref baseline 与单次 Scope/Activation 求值）**：
  - **目标 Ref baseline 一致性**：`src/engineering_ci/selection.py` 新增 `_resolve_target_ref_config_for_baseline`（`L1625–1650`，经 `git show <head>:<rel_cfg>` 读取目标提交自身 `ci-selection.toml`，或读取仓库外显式 `--config`）与 `_attach_per_ref_new_baselines`（`L1653–1685`）；`main`（`L2215–2448`）移除前置 checkout `load_config`，在 `--mode multi`（覆盖 `--run`、`--json`、`--list`）与 `--mode push` 新 Ref 路径中按目标 Ref 自身策略解析 baseline，保留 `--new-ref-baseline` 覆盖优先级与普通 update/force-update 真实 `before`，且与 `src/engineering_ci/hook_checks.py:352–370` 保持同一策略语义、不引入第二套解释器。当前 checkout 缺失或损坏 `ci-selection.toml` 不再阻断 `--mode multi --run` 的有效独立目标 Ref；目标 Ref 自身缺配置/坏配置且无显式 override 时仍严格 fail-closed（退出 `4`）。
  - **消除复合入口重复求值**：`_run_multi_ref_selection`（`L1727–2212`）以及 `main` 中构建 Plan 的复合路径（`--json` 或含活跃 `dependency_edges`/`prerequisite_actions` 的单 Ref `--run`）复用已有 `_preview_dependencies=False`（同 `hook_checks.py:2362–2368`），保证单次 Ref Plan 生产仅执行 0 次 preview `_active_check_names`、1 次 `evaluate_scope` 与 1 次 `activate_edges`，同时保留独立 `select()` 的默认 preview 与独立 verifier 的真实重放。
- **`F03-R9-R2`（真实执行事实消费、持久化 managed pytest 报告与隔离 JUnit/目录归属）**：
  - `src/engineering_ci/execution.py`：`execute`（`L7265–7565`）与 `_execute_with_dependencies`（`L6557–6989`）新增可选 `report_root`、`pytest_report_directory` 参数并透传至两处 `_run_reported_tests` 调用点，使 `source_checkout` 与报告锚点稳定绑定至外层持久仓库根。
  - `src/engineering_ci/selection.py`：`run_tests`（`L1323–1574`）增加 `report_root`/`report_directory` 持久化支持（识别 `checkout/tests/_eci_pytest_report.py`）、在启动 `run_pytest` 前清理旧 `junit_path`，并仅在非拒绝启动且实际落盘后写入 `capture["junit_written"]` 与 `capture["pytest_report_directory"]`；新增 `_ref_scope_tag`（`L1581–1595`）、`_ref_junit_path`（`L1598–1608`）、`_ref_report_directory`（`L1611–1622`，当显式设置 `ECI_PYTEST_REPORT_DIRECTORY` 时为每 Ref 派生独立子目录，避免 `tests/_eci_pytest_report.py` 的 `exist_ok=False` 碰撞）与 `_multi_ref_entry`（`L1688–1724`），拆清 `executed`、`tests_executed`、`tests_status`、`tests_exit_code`、`prerequisites_executed`、`execution_ref`、`pytest_report_directory` 与 `junit_path`，在 `_run_multi_ref_selection` 中如实消费 `report["status"]`/`prerequisites`/`tests` 与 `source_refusal`/`tool_refusal`/`launch`，绝不凭 `ref_junit.is_file()` 归属历史 XML。
  - **原生验收**：补强 `tests/test_stage02_plan_target_host.py:4715–4749` 中 PASS 失败用例的真实执行事实与 `junit_path=None` 断言，并新增 `test_f03_r9_r1_r2_t02_per_ref_baseline_execution_facts_reports_and_single_eval`（`L5063–5697`），覆盖 §3.4 全部 7 项 `F03-R9-R1` 场景、§4.7 全部 `F03-R9-R2` 场景（含真实 managed ECI pytest 报告在 `mat_root` 清理后仍可读、多 Ref 显式 `ECI_PYTEST_REPORT_DIRECTORY` 无碰撞、同 Ref 二次 PASS 失败不归属首次旧 XML、Plan 执行前拒绝与直接 `source_refusal`）及 `T02-R9` 调用计数对照。
- **定向验证与证据复用**：本轮生产 3 文件净差量 `+633/-201`、测试 1 文件净差量 `+950/-2`。Windows 封存定向 pytest 覆盖 18 个测试模块（全部 `report_sealed=true`、`exitstatus=0`、0 失败，共 **957 通过、29 跳过**）：`test_stage02_plan_target_host.py`（`20261215T024022-7cfcb44c`，`junit.xml` SHA-256 `29d2c51d...`，**56/56 通过、0 跳过**；Pyright 收窄后定向复验 `test_f03_r9`：`20261215T030227-df429a59`，`junit.xml` SHA-256 `11a30e96...`，2/2 通过）、`test_selection.py` + `test_expected_checks.py` + `test_plan_contract.py` + `test_unified_cli.py`（`20261215T022503-1496548c`，`junit.xml` SHA-256 `2e917216...`，361 通过、2 跳过）、`test_eci_pytest_report.py`（`20261215T022601-b39ebcb5`，`junit.xml` SHA-256 `4a80beba...`，42 通过、0 跳过）、`test_execution.py` + `test_workflow_security_checks.py` + `test_workflow_target_sources.py` + `test_generated_producer_resolution.py`（`20261215T023119-e1da389e`，`junit.xml` SHA-256 `9122ac1f...`，207 通过、27 跳过）、`test_ci_applicability.py` + `test_pre_execution_source_proof.py`（`20261215T024156-a5559afe`，`junit.xml` SHA-256 `acaff500...`，87 通过、0 跳过）、`test_plan_result.py` + `test_local_actions_handoff.py` + `test_config_binding.py` + `test_git_source_members.py` + `test_d_f02_interop.py`（`20261215T024443-d672392e`，`junit.xml` SHA-256 `43be9767...`，188 通过、0 跳过）、`test_link_check.py`（`20261215T024901-ecb1be29`，16 通过、0 跳过）。锁定 Ruff 检查与格式检查、Pyright `1.1.414`（0 errors）与 `tach check --exact` 均退出 0。继续复用 [review-0f0a103-a0-a5.zip](review-0f0a103-a0-a5.zip) 等既有有效原件，不新增大型 ZIP；`#187` 仍承接托管 selected Job。[#184](https://github.com/dymzz/engineering-ci/issues/184) · [#187](https://github.com/dymzz/engineering-ci/issues/187)


## 复审 6331177246

本轮在基线 `2489d3f4ac9057a8b3936587065977c181e8fa37`（Tree `9901b67103672c52e337f1ece6d10d4d308ef153`）上完成两项阻塞 P2（`F03-R8`、`F03-R9`，其中 `F03-R9` 采用已批准的方案 A）的实施、关联边界调查与原生验收。[复审原文](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6331177246)

- **`F03-R8`（单 Source 独立强验证、实际比较对象与消费者语义一致）**：
  - **修复前原生复现**：真实 Git 仓库双模块变更（`src/pkg/a.py` 与破坏 `test_b` 的 `src/pkg/b.py`），原 producer 从收缩后的 `ChangeSet(paths=("src/pkg/a.py",))` 生成自动 Plan（仅含 `tests.test_a`）。在 `2489d3f4` 上：`plan_contract.validate` 未抛错（`None`），`verify_plan_projection` 仅降级返回 `unverifiable / comparison_scope_mismatch`，`execution.execute` 继续启动原生 Check 与 `pytest`（仅执行 `tests.test_a`）。
  - **修订实现**：
    - `src/engineering_ci/planning/verification.py`：`verify_per_ref_source_handoff`（`L556–797`）与 `_validate_consumer_fields`（`L1836–2024`）统一校验 `decision_origin`（`{"automatic", "explicit"}` → `decision_origin_unsupported`）、`comparison_status`（`{"complete", "incomplete", "deleted"}` → `plan_git_comparison_status_unsupported`）与 `deleted_scope_status`（`{"resolved", "unknown"}` → `git_deleted_paths_invalid`）；`_observe_plan_comparison`（`L2300–2336`）向 `git_source.changeset` 传入 `index_file=declared.index_file` 并支持 `unborn Index`（`base_tree` / `baseline_status="unborn"`）；新增 `_check_declared_comparison`（`L2339–2380`）并在 `_verify_single_source_decision`（`L2629–2760`）单次复验实际 Git 比较，对所有 Tree 锚定快照（`commit`、`push`、`pr_merge`、`index`，含 alternate/unborn Index）的真实比较矛盾（`base_commit`/`base_tree`/`head_commit`/`execution_tree`/`paths` 及非 `explicit` 的已解析 `deleted_paths`）抛出 `comparison_scope_mismatch`，并拦截非升级收缩 Plan 将 `comparison_status` 降为 `incomplete` 绕过复验。
    - `src/engineering_ci/cli/dispatch.py`：`read_ci_plan_bundle`（`L579`）收紧 `plan_mode == "selected"` 必须满足 `plan_sel.get("decision_origin") == "automatic"`，拒绝 `explicit`、缺失及未知 `decision_origin`。
  - **§2.3 关联调查与边界**：
    - *活态 `worktree` vs Tree 锚定快照*：Tree 锚定快照具备不可变 `execution_tree`，真实比较矛盾必抛 `comparison_scope_mismatch`；活态 `worktree` 无 `execution_tree`，测试生成 `__pycache__` 或创建 Plan 后编辑 Plan 外文件会改变活态 `git diff`（`tests/test_execution.py:3741,3992,4949,5043` 依赖 Plan 路径范围隔离与 `worktree_content_binding` 漂移门禁），因此活态 `worktree` 比较差异返回 `unverifiable / comparison_scope_mismatch`（绝不返回 `verified`），同时保留 `worktree_snapshot_stale` 漂移拒绝。
    - *`decision_origin`、显式与历史保留*：未知 `decision_origin` 在三大强验证入口均抛 `decision_origin_unsupported`；删除或篡改为 `explicit` 均无法绕过 Tree 锚定快照的 `changed_paths`/`execution_tree` 比较强验证；真实比较一致的合法 `explicit` Plan 保留 `unverifiable / explicit_selection_unbound` 与独立执行（含 `forwarding` 对伪造 `deleted_paths` 的 Git 对象纵深校验 `tests/test_execution.py:530,653`），但被 Bundle `plan_mode="selected"` 拒绝；无基线 git-free 物化目录交接（`base_commit=None` 且 `comparison_status != "incomplete"`）不被误判为 `comparison_status="incomplete"` 降级；缺 `decision_origin` 的历史 `graph_only`、non-ODB、缺证据及 `A3-N01` 工具探测失败继续保留原有 `unverifiable` 语义。
    - *删除范围区分*：已解析或非空 `deleted_paths` 与真实 Git 删除集合矛盾时抛 `comparison_scope_mismatch`；`deleted_scope_status="unknown"` 且未声明 `deleted_paths` 时保留 `unverifiable / deleted_paths_unverifiable`。
    - *Host / Dagger / Bundle 一致性*：Host（`src/engineering_ci/execution.py:7288`）、具备 ODB 的 Dagger（`.dagger/src/engineering_ci_module/plan_execution.py:2006`）、Bundle 读写器（`src/engineering_ci/cli/dispatch.py:579,645`）与强验证门面共用同一 `planning_verification.validate_plan`，在启动任何 native invocation 前统一拒绝真实比较矛盾；无 ODB 的纯导出 Dagger 继续执行 `source_tree_id` + `validate_consumer_config` + 结构校验。
  - **修复后原生复现与测试**：同一收缩 Plan 在 `plan_contract.validate`、`verify_plan_projection`、`cli_dispatch.compose_ci_plan`、`read_ci_plan_bundle(verify_plan=True)` 均抛出 `comparison_scope_mismatch`，`execution.execute` 返回 `status="not_executed"`、`exit_code=2`、`reason="comparison_scope_mismatch"` 且 0 次启动 pytest。升级现有 `tests/test_stage02_plan_target_host.py:1868`（`incomplete` 收缩 Plan 断言强拒绝与 `execution.execute` 不执行）及 `L2292`（`unsupported` 提前拒绝为 `decision_origin_unsupported`），新增 `test_f03_r8_single_source_strong_verification_index_unborn_origin_deleted`（`L3796–4296`）完整覆盖 §2.5 全部正反例；并同步修正 `tests/test_workflow_security_checks.py`、`tests/test_workflow_target_sources.py`、`tests/test_generated_producer_resolution.py` 中旧测试辅助使用失真 `base_commit == head_commit` 构造非空 `changed_paths` 的基线问题，改用真实两段提交基线 `HEAD~1..HEAD`。
- **`F03-R9`（直接 `select --mode multi --run` 按每 Ref 物化 Tree 与 DATA/PASS 语义执行，方案 A）**：
  - **修复前原生复现**：两 Ref 同名测试 `tests.test_a`，Ref A（`A=999`）失败、Ref B（`A=1`）通过，当前 checkout 位于 Ref B。在 `2489d3f4` 上直接执行 `select --mode multi --refs base:head_a,base:head_b --run` 仅在当前 checkout 运行 1 次 `test_a` 并错误退出 **`0`（`1 passed`）**，完全漏执行 Ref A。
  - **修订实现**：
    - `src/engineering_ci/selection.py`：`run_tests`（`L1322–1541`）增加 `_already_materialized` 避免双次物化并保留 `source_checkout` 报告锚点；新增 `_ref_junit_path`（`L1548–1571`，基于 `index` 与 Ref/before/after/tree 摘要生成每 Ref 唯一 XML 路径，防止同 Tree 不同 baseline 覆盖）与 `_run_multi_ref_selection`（`L1574–1902`），复用既有 `git_source.ref_changeset`、`git_source.materialized_tree`、每 Ref 自身 `ci-selection.toml`、`selection.select`、`selection.plan` 与 `selection.run_tests`（修复 `pytest` 与 `unittest` 物化执行），对含活跃 `prerequisites` 或 `dependency_contract.edges` 的 Ref 通过 `plan_executor` 走完整 `execution.execute` DATA/PASS 派发（无 `plan_executor` 时 fail-closed 退出 `4`）；`main`（`L1905–2118`）在 `--mode multi --run` 直接进入 `_run_multi_ref_selection`（避免冗余 aggregate `select()` 且不依赖当前 checkout 配置文件），单 Ref `--run` 存在活跃前置/依赖边时同样经由 `plan_executor` 派发；全删 / 坏 Ref / `blocked` / `unknown` / 空目标严格 fail-closed（仅全部 `no_changes`/`no_tests` 且显式 `--allow-empty` 返回 `0`），向 stderr 输出每 Ref `multi_ref_summary` 并保留任意失败 Ref 的非零退出码。
    - `src/engineering_ci/cli/__init__.py`：`main`（`L84–90`）在 `select` 子命令经签名兼容检查注入 `plan_executor=execution.execute`（`tach.toml` 中 `engineering_ci.cli` 已合法依赖 `selection` 与 `execution`，0 处 K01 环依赖，同时兼容 `test_unified_cli_preserves_exit_status` 单参数 monkeypatch）。
  - **修复后原生复现与测试**：同一反例直接 CLI 退出 **`1`**，检出 Ref A `assert 999 == 1`、同时执行 Ref B 并写入 2 份独立 JUnit XML（`multi-00-*.xml`、`multi-01-*.xml`）；Hook `pre-push`（`src/engineering_ci/hook_checks.py:163,2350,2412`）与直接 CLI 共用同一组 Source/Selection/Execution 原语、未新增第二套 runner。新增 `tests/test_stage02_plan_target_host.py:4299–4749`（`test_f03_r9_multi_ref_cli_per_ref_materialized_execution_and_prerequisites`）覆盖 §3.5 全部九类场景。
- **定向验证与证据复用**：本轮生产 4 文件净差量 `+534/-29`、测试 4 文件净差量 `+1028/-28`。Windows 封存定向 pytest 覆盖 18 个测试模块（全部 `report_sealed=true`、`exitstatus=0`、0 失败，共 **1,044 通过、30 跳过**）：`test_unified_cli.py` + `test_stage02_plan_target_host.py`（`20261214T223437-80e9ad86`，`junit.xml` SHA-256 `8ec359a9...`，81 通过、2 跳过；Stage 02 54/54 通过、0 跳过；修订后定向复验 `test_f03_r8`/`test_f03_r9`：`20261214T234343-e22be5f4`，`junit.xml` SHA-256 `8edabf16...`，2/2 通过）、`test_selection.py` + `test_expected_checks.py` + `test_plan_contract.py` + `test_execution.py`（`20261214T223504-5ddb74bb`，`junit.xml` SHA-256 `3f430893...`，449 通过、12 跳过）、`test_ci_applicability.py` + `test_plan_result.py` + `test_local_actions_handoff.py` + `test_pre_execution_source_proof.py`（`20261214T223722-4267899e`，`junit.xml` SHA-256 `f171cab9...`，228 通过、0 跳过）、`test_d_f02_interop.py` + `test_config_binding.py` + `test_git_source_members.py`（`20261214T224235-953bf378`，`junit.xml` SHA-256 `3694a77a...`，47 通过、0 跳过）、`test_hygiene.py` + `test_reconciliation.py` + `test_source_inventory.py` + `test_phase_obligation_projection.py`（`20261214T224340-7423f945`，`junit.xml` SHA-256 `88d2ede4...`，129 通过、1 跳过）、`test_link_check.py`（`20261214T223758-ccb4e5cc`，16 通过、0 跳过）、`test_workflow_security_checks.py` + `test_workflow_target_sources.py` + `test_generated_producer_resolution.py`（`20261214T234332-86966873`，`junit.xml` SHA-256 `e3ba3cef...`，92 通过、15 跳过）。锁定 Ruff 检查与格式检查通过；`tach check --exact` 退出 0。按复审约定继续复用 [review-0f0a103-a0-a5.zip](review-0f0a103-a0-a5.zip) 等既有有效原件，不新增大型 ZIP；`#187` 仍承接托管 selected Job。[#184](https://github.com/dymzz/engineering-ci/issues/184) · [#187](https://github.com/dymzz/engineering-ci/issues/187)


## 复审 6328513058

本轮在基线 `6ed872537d2b77a5581cbac27dc456189cd86ad8` 上以单次小规模提交完成两项非阻塞 P3（`A3-N01`、`T07-R1`）的定向修订。[复审原文](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6328513058)

- **`A3-N01`（Tach 版本探测原始事实与消费者语义）**：修订 `src/engineering_ci/planning/scope.py`（`_TachVersionProbe`、`L863–969` `_probe_tach_version`、`L1092–1155` `_invoke_in`），统一兼容 `str`/`bytes` 与 1024 字节 stderr 截断，区分 5 类探测失败与正常路径：缺失可执行文件（`unavailable`/`tach_cli_unavailable`，`exit_code=None`）、启动 `OSError`（`unavailable`/`tach_cli_error`，`exit_code=None`）、`--version` 非零退出（`unavailable`/`tach_version_probe_exit_<rc>`，保留真实退出码与诊断）、退出 0 无可解析版本（`version_mismatch`/`tach_version_unparseable`，`exit_code=0`）、非锁定版本（`version_mismatch`/`tach_version_mismatch`，保留实际版本号与 `exit_code=0`）；所有探测失败均记录实际 `(*cmd_prefix, "--version")`、不启动 Map、不重复探测；正常路径一次 probe + 一次 Map，成功后字段仍反映真实 Map。`_verify_observed_graph` 无需放宽 `"failed"`，因此探测环境失败在 `verify_plan_projection` 与 `cli_dispatch.read_ci_plan_bundle` 中投影为 `unverifiable`，而真实 Map 失败（`exit1`/`invalid_json`）与图摘要不符仍严格抛出 `tach_graph_observation_mismatch` / `tach_graph_digest_mismatch`。新增测试 `tests/test_stage02_plan_target_host.py:3453`（`test_a3_n01_tach_version_probe_facts_and_consumer_semantics`）覆盖全部 6 种探测路径、Plan 失败投影及两大公共验证入口；Windows 实机复测缺失二进制（`tach_cli_unavailable` + `unverifiable`）、嵌套 `uv run` 缓存锁 `rc=2`（`tach_version_probe_exit_2` + `unverifiable` + 真实 stderr）与锁定 Tach 0.35.3（`verified`）均与预期一致。
- **`T07-R1`（M4-T07 共同 two-ref 准备迁移与 A4 对账口径修正）**：在 `tests/test_expected_checks.py:1991` 抽取轻量局部辅助函数 `_prepare_two_ref_push_plan`，将原两处嵌套配置 two-ref 测试（原 `L2361–2461` → 现 `L2387` `test_p1_nested_config_real_odb_two_ref_target_trees`；原 `L2464–2570` → 现 `L2469` `test_p1_inaccessible_odb_or_missing_target_object_requires_materialized_handoff_or_refuses`）及同构 non-ODB 测试（原 `L1991–2103` → 现 `L2034` `test_p1_3_non_odb_consumer_verifies_bound_per_ref_source_snapshot`）迁移至共享准备，完整保留各自的独有 Profile/unittest 义务、新增测试、`root=nested_dir` 拒绝、空 ODB、删 `.git` 与物化互换/篡改断言。关联调查的另外两处明确保留原样：`test_multi_ref_per_ref_identities_distinguish_baselines_on_same_tree`（`L718–773`，无 Profile、核心语义为同一目标提交的不同 baseline，强行并入会掩盖该性质）与 `test_group_a_multi_ref_distinct_trees_independent_odb_and_materialized_replay`（`tests/test_stage02_plan_target_host.py:2109`，独立 `_init_git_repo`、三模块 `tach.toml` 与 `_make_tach_runner` 模拟两棵 Tree 不同 `file_reverse`，跨文件合并会演变为多开关通用工厂）。同步修正 A4/M4-T07 对账口径：函数数量、断言总数、0 重名与 0 skip 不能证明同义 fixture/准备已退出，M4-T07 验收以共享准备实际调用、同义准备退出及独有断言不退化为准。
- **定向验证与证据复用**：Windows 定向 pytest（`tests/test_stage02_plan_target_host.py`、`tests/test_expected_checks.py`、`tests/test_plan_contract.py`，调用目录 `20261214T190107-64502e60`，`report_sealed=true`，`exitstatus=0`，`junit.xml` SHA-256 `7672c4be...`）**253 项通过、0 项跳过**；锁定 Ruff 检查与格式检查通过；`tach check --exact` 退出 0。按复审约定不新增大型 ZIP、不重做全量 A0–A5 或 214 文件重扫，有效历史原件（[review-0f0a103-a0-a5.zip](review-0f0a103-a0-a5.zip) 等）继续复用；`#187` 仍承接托管 selected Job。[#184](https://github.com/dymzz/engineering-ci/issues/184) · [#187](https://github.com/dymzz/engineering-ci/issues/187)


## 0f0a103 全量 A0–A5 机审、93 历史定位对账与本轮原件

在基线提交 `0f0a103ca6e84ab4f1886842f7d6bc5ac1a3324d`（Tree `ecb34d73f0b1cefd39efd155eedea7e3895483ad`；PR 比较基线 `74c45de163cbaab6659b2511a19d87860bb4215d`；固定策略版本 `origin/main` `b08dd96783f92a89e0f363db205334f05d5ecd90`）上完成全量本地 A0–A5 机器校验、93 个历史退出定位独立语义对账，并归档本轮 Windows pytest、原生 Lefthook Hook 与 GitHub Actions Run `49237996975` 核验原件。[原件 ZIP](review-0f0a103-a0-a5.zip)（`1,015,614 B`，59 成员含 `manifest-sha256.tsv`，SHA-256 `19cf8b968d7cb237c90318515f1d1b754b01eab247d039cb1fb37e125a608c32`）

| 核验维度 | 实际结果与原件依据 |
| --- | --- |
| 策略与 A0–A5 机审 | 固定导出 `origin/main`（`b08dd967`）LF 策略副本（`requirements_sha256=beda04ec...`，`schema_sha256=c042c6bd...`，`policy-manifest=8d6d50cb...`），逐阶段保存并校验 `A1-specification.json`、`A2-structure.json`、`A3-behavior.json`、`A4-verification.json`，合并生成 `review-result.json`（`result_kind="partial_batch"`，`result_sha256=a12e5322...`）并附带全部 `--stage` 与 `--review-md` 经 `validate.py` 校验返回 `exit 0` / `valid: true` / `errors: []`，覆盖 `32/32` 规则族并输出 `review-disclosure.md`。 |
| 39 项操作与 93 历史定位 | 对照固定设计原件 `ECI_architecture_v1.1.1_resolution_reconciliation.zip`（SHA-256 `2b954ba5...`）逐条提取 `blob_sha` 与行号范围并全量 AST 扫描 214 个 Python 文件（116 生产 + 98 测试）：38/39 主归属操作具备公开实现（1 项已合法退役 `parse_and_activate_edges`）；0 处 K01 上行导入（含惰性导入）；0 处悬空公开符号引用；`tach check --exact` 退出 0；93/93 历史定位语义对账完成（19 退役移除、31 委派门面、20 已迁移消费者、15 就地更新规范所有者、7 合法独立职责保留、1 移交 `#187` 即 `exit:source:0065`、**0 处未退役重复实现**），详单见包内 `reconciliation/reconciliation-93-locators.json`。 |
| A3 实测与新发现 `A3-N01` | Windows 实测 `ci-applicability --use-native-tach` 产出 Bundle 并由 `read_ci_plan_bundle(verify_plan=True)` 在 13s 内独立重验 `plan_verification=verified` / `tach_graph_verification=verified`；Tach 0.35.3 `file_graph_digest`（`sha256:bb1adbb9...`）与远端 Linux CI 逐字节一致；篡改 `plan.json` 或 `head_sha` 均 fail-closed 拒绝。实测新发现 1 项非阻塞 P3 缺陷 **`A3-N01`**（`src/engineering_ci/planning/scope.py:862-890,1020-1053`）：`_probe_tach_version` 在可执行文件缺失或 `--version` 非零退出（如嵌套 `uv run` 的缓存锁 `rc=2`）时返回 `None`，被统一误报为 `tach_version_mismatch` 且丢失 `native_exit_code`/`native_stderr`（且 `tests/` 尚缺对应负例测试），但 fail-closed 安全边界未受破坏（仍返回 `native_tach_failed` / `unverifiable`）。 |
| Windows pytest 与 Hook 原件 | 归档 `0f0a103` 的 Windows 定向 pytest 封存原件 `windows-pytest-20261214T143809-bdceee0c/`（`report_sealed=true`，`exitstatus=0`，252/252 通过，0 跳过，含全部 51 项 Stage 02 及两项 H01 测试），以及原生 Lefthook `pre-commit`（`368c01b3d86341a5b10861106b5483e2`，13 文件，`status=matched`）与 `pre-push`（`620ee830b365416496c66a3cc6c4eef4`，11 文件，`receipts[0].status=matched`）全部原件，均精确绑定 Tree `ecb34d73f0b1cefd39efd155eedea7e3895483ad`。 |
| 远端 CI Run `49237996975` 核验 | 独立下载并校验 [Run 49237996975](https://github.com/dymzz/engineering-ci/actions/runs/49237996975)（5/5 Job 通过，合并提交 `ffa8d573...`）的 `ci-applicability`（`16728116537`）与 `core-test-report`（`16727384566`）：`read_ci_plan_bundle(verify_plan=False)` 校验清单与 Plan 摘要一致，封存 JUnit 共 2,616 项（2,608 通过、0 失败、8 项无关可选环境跳过；Stage 02 51/51 及两项 H01 测试全部通过）。 |

**披露边界与未竟事项**：1）PR #193 历史 13 轮复审（`6236590201`–`6324585222`）均为 GitHub 散文评论、无历史 ReviewResult 2.0/2.1 JSON，故按 `result-format.md` 采用 `partial_batch` 交付并在 `review.md` 与检查项中保留散文对账；2）本轮审阅执行者同时是 `0f0a103` 的作者，属于**已披露的非盲审本地核验**，不替代外部盲审；3）0 阻塞项（P0/P1/P2=0），`H01` 已闭环，`A3-N01`（P3 非阻塞）与 `M4-T08` 托管 selected Job（移交 `#187`）按各自归属承接；4）`validate.py` 退出 0 与本归档不构成 PR 合并或正式发布授权。[#181](https://github.com/dymzz/engineering-ci/issues/181) · [#184](https://github.com/dymzz/engineering-ci/issues/184) · [#187](https://github.com/dymzz/engineering-ci/issues/187)


## 复审 6324585222

H01 及关联组件证明修订（H01.1–H01.6）涉及 #184 的 IP05.C3，基线为 `9c3bc6a46347d66310ec53d9aac9aae7505c10e8`。[复审原文](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6324585222)

- **H01.1**：ODB 可达但缺 `sel_cfg` 且含非删除 Ref 时，`verify_per_ref_source_handoff` 不再把未观察的 `tree_membership`、`content_binding`、`inventory_status` 标为 `verified`，改为 `unverified`；保留 `status="unknown"`、`reason="selection_config_unverifiable"` 与 `internal_snapshot_status="consistent"`，不新增 Tree 扫描、物化或 Tach 调用。反例 A（错误 `source_tree_id`）与反例 B（`tests_modules` 注入不存在测试）在无文件变更的非删除 Ref 上两入口均返 `unknown` + 3 轴 `unverified`；含 pytest 选定目标的 Ref 在 `verify_plan_projection` 的 `_validate_per_ref`（`recompute_ref_projection`）已因缺少 Selection 配置而以 `expected_per_ref_input_mismatch` 拒绝。恢复配置后正例通过、两反例均被拒绝。
- **H01.2**：`_replay_odb_ref_selections` 在 Git 比较成功但 `Effective Profile` 不可取得（`effective_profile_unavailable`）跳过聚合回放时，`projection_replay` 改为 `unverifiable`（保留真实的 `git_comparison="verified"` 与 4 个 Source 轴）。
- **H01.3 / H01.4 / H01.6**：全删除 Ref 在 ODB 有/无配置与非 ODB 路径统一将 4 个 Source 轴表达为 `ref_deleted`。ODB delete-only 无配置时运行一次既有 `_observe_ref_comparison` 得出真实 `git_comparison`（篡改 `raw_after` 拒绝）并保持 `status="unknown"` / `projection_replay="unverifiable"`。抽取 `_non_odb_handoff_result` 统一 `verify_per_ref_source_handoff` 与 `_validate_per_ref` 的非 ODB 投影；非 ODB delete-only 设 `git_comparison="unverifiable"` 与 `projection_replay="unverifiable"`，有配置时保留 `origin="ref_deleted_only"` 部分证明并由 `verify_plan_projection` 降级为 `unverifiable`（`per_ref_comparison_unverifiable`），无配置时两入口均返回 `unknown`（`selection_config_unverifiable`）。已对照 `cli_dispatch.read_ci_plan_bundle` 在 ODB 与非 ODB 下的返回值。
- **H01.5**：空 `refs == []` 遵循 `git_source.py` 的 `multi_ref_incomplete` 合同：真实 Producer 省略 `per_ref` 继续在验证边界拒绝，显式构造的空 `per_ref=[]` 在 ODB 与非 ODB 下均返回 `status="unknown"`、`reason="multi_ref_incomplete"` 及 6 轴 `unverifiable`，不再冒充 `ref_deleted_only` 或 `verified`。

本轮按约定不新增大型 ZIP 原件。Windows 定向 pytest（`test_stage02_plan_target_host.py`、`test_expected_checks.py`、`test_plan_contract.py`）252 项通过、0 项跳过，锁定 Ruff 检查与格式检查通过。既有 F03-R6/R5、F01-R3、F04-R2 原件继续复用；93 个历史定位与独立 A0–A5 对账按既定路径并行推进，托管 selected Job 仍由 #187 承接。[#184](https://github.com/dymzz/engineering-ci/issues/184) · [#187](https://github.com/dymzz/engineering-ci/issues/187)


## 复审 6323801045

F03-R6 涉及 #184 的 IP05.C1/C3。基线 `2a9d3c69dcc253a94df24200fbbed843c141f54a` 的两个验证入口都允许 `decision_origin` 取消聚合复验。现在，只要实际 Git 比较可用，共享的 `_replay_odb_ref_selections` 就会根据各 Ref 重算聚合决策，并通过 `_verify_decision_projection` 校验测试、Check 范围、依赖边和前置动作。[复审原文](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6323801045) · [原件 ZIP](review-6323801045.zip)

复用上轮两条真实 Git 引用，分别对两个验证入口试验 `automatic`、字段缺省、`explicit` 和未支持值。完整输入 8 次均通过，遗漏目标、遗漏前置或收缩 Check 的 24 次均被拒绝。修复前有 15 次错误返回 `verified`。旧版的完整 Plan 验证在其中 3 次收缩 Check 的对照中已通过 Expected 层拒绝。每次的前后结果见包内 `comparison.tsv`，原始返回值见 `before.json`、`after.json`。

缺省字段时，创建、删除和强制更新照常验证。未知基线保持 `unknown`，仅物化目标时内容验证通过、整体决策为 `unverifiable`。单 Source 显式选择由既有回归覆盖。Windows 定向 pytest 共 43 项通过、0 项跳过，Ruff 与格式检查通过。生产源码新增 3 行、删除 1 行，测试新增 24 行、删除 12 行。

上轮 ZIP 的 516 项摘要和受检 Git 差分均已重验。其余已核销事项沿用既有原件。托管 selected Job 的接线仍由 #187 承接。[#184](https://github.com/dymzz/engineering-ci/issues/184) · [原验收证据](review-6319885967.zip)


## 复审 6319885967

在固定基线 `7c056708bdf94327b0d149713ec79fa22b49d6f1` 上实测三个反例，受检差分、命令、原生报告与逐项对账随本次提交。[复审原文](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6319885967) · [原件 ZIP](review-6319885967.zip)

| 事项 | 实际结果 |
| --- | --- |
| F03-R5 | Git 实际列出一个 Ref 的两条路径。原候选在该 Ref 的声明漏掉一条路径时仍让两个入口返回 verified。两条复验现在共用原生 Git 比较，漏报于 Map 启动前被拒绝。真实创建、删除与强制更新通过复验。未知基线和物化目录保留其内容与声明重放证据，无法取得真实比较时决策没有完整证明 |
| F01-R3 | 原生 parser 拒绝无效 `[tool.tach]` 后，锁定版原始 Map 仍可返回默认图。ECI 现把同一原生解析成功的对象交给现有 Map。失败留存原生诊断和退出 65，合法配置、无配置的纯原生 Map 与独立 Check 违规各有对照 |
| F04-R2 | 首次失败、再次成功的旧例在升级决策上曾写成功图。修订后一 Ref 的生产过程各运行一次 Map，原决策的失败保留为快照依据。独立复验仍重新取得自己的观察 |

Windows 扩展验证 468 项通过、1 项跳过，另一次定向运行完成 8 项。Ruff、格式检查和 Tach exact 通过。生产新增 304 行、删除 131 行，测试新增 192 行、删除 6 行。

原件对账 39 项操作和 93 个历史定位，并复核已交付原件的 489 个摘要和精确受检差分。仓库外动态消费者与全量 A0–A5 独立验收仍按其原职责推进。托管 selected Job 由 #187 承接。


## 复审 6318346702

固定复现基线为 `b8df6c9d2b3e35e469d25d62faf3286fd5dbe10d`。原件包含实际命令、退出码、原始报告、选中节点和受检 Git 差分，已与本次提交一起入库。[复审](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6318346702) · [本轮原件](review-6318346702.zip)

| 事项 | 实际结果 |
| --- | --- |
| F03-R3 | 旧版删去 `normalized` 后仍把错误导入根判为 verified，Host 实际导入 alternate。最终 Host、Dagger 和 Bundle 拒绝相同替代根，合法部分声明保留 primary。逐 Ref 的本地真实配置可用时重放通过，配置不可得时仍保留未验证状态 |
| F01-R2 | Map、Host Hygiene、External Check、Dagger 与显式 Check 使用共同的本地发现合同。根 `tach.toml` 优先，单独的 `[tool.tach]` 受支持。旧版双配置拿到 0 的 Host/Dagger 对照现在于工具启动前拒绝，合法严格配置保留实际 native exit 1 |
| F03-R4 | 顶层状态报告决策证明，Tach 组件报告实际图证明。full/no-work 携带诊断图仍可验证决策，独立复验的 Map 次数为零。targeted 与历史 graph-only 各重放一次，后者仍没有完整决策证明 |
| T01–T03、M3T3 | Source export、PlanView、Expected identity、Dependency 及 docs 用共用 fixture 和矩阵接续独有断言。迁移对照从 28 个节点变为 26 个，两侧均通过。精确节点与各自实测耗时可在包内查阅 |
| M4-T06–T08、M5-T06 | 同一 Plan 实测 Host/Dagger 源码导入与生成测试，两个原生报告均只含预期节点。绑定 Bundle 的真配置／错误配置、逐 Ref Git ODB 与物化、Required 入口均有相应原件或现行测试证据 |

本轮生产代码新增 162 行、删除 177 行，测试新增 469 行、删除 402 行。Windows 扩展回归的 733 个通过节点及实际 Config 缺失的最终定向节点已按唯一测试差量核对，另有 9 个执行与 Required 节点通过。Ruff、Tach exact、Schema 和合同测试通过。

原件在同一责任上链接 39 项操作、93 个历史 Git 定位。已从这个未合并的候选退出只有定义的 `parse_and_activate_edges`，真实 Config 解析与 Scope 激活继续分别复用公共能力。五个实际生产输入保留声明与原生选择，先前两条人工映射的删除继续有效。外部动态消费者清册及独立 A0–A5 的完整验收仍按原任务核对。托管 selected Job 由 #187 承接。


## 复审 6317300319

本轮以 `267ac427b2b63f3ff8c1a46aa3eb05b11a8af029` 为基线。Windows 在已准备的 #193 工作树和共享 uv 环境中用标准入口执行。原件包括修改前后 Plan、实际 argv 与原生退出、Dagger JUnit、定向 pytest 报告，以及逐项 Git 差分。[复审原文](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6317300319) · [本轮原件](review-6317300319.zip)

| 事项 | 实测结果 |
| --- | --- |
| F03-R1 | 只改 `escalated` 的遗漏 PASS Plan 从独立证明 `verified`、Host pytest 退出 0，变为 `tach_selection_mismatch` 且 pytest 未启动。合法自动升级及完整清册、仅 Check、无工作均通过。截断的全量清册被拒绝。历史 graph-only 保留图证明，完整决策仍为 `unverifiable` |
| F03-R2 | Host 与 Dagger 的实际 pytest 都从自定义根导入 `primary`。同一 Tree 内替代根在 pytest 启动前被拒绝。带真实 Git Context 的 Dagger 正例全部通过。无 Git Context 的另一个正例中 pytest 成功，whitespace 返回 `git_diff_failed`，对应原件分别记录 |
| F01-R | 默认 `check` 与 `check-external` 复用锁定 Tach。相同 tracked 和 Overlay 导入违反声明时，Tach 都实际退出 1 并指向具体文件。生成用例记录 Overlay 摘要。显式缺失的工具返回 127。standalone 仍绑定自己的 Source |
| F04-R 与 IP05.C1/C4 | 稳定的 live 选择复用一次 Map，传回旧 Selection 和旧图时重新观察并选中新增测试。双 ref 控制中公开 preview 2 次，内部 preview 0 次，最终 per-ref 2 次，另有独立 aggregate |
| F02/F05 与 IP12.C1 | 五个真实生产路径的原生及声明模式对照支持退出两条重复人工映射，现有实际目标均保留。Host 与 Dagger 通过共享 PASS 与报告投影记录已经执行的 Check 及交付失败。保留两侧独立的物化和 Overlay 过程 |

受影响的代码、配置和测试共 13 个文件，新增 456 行、删除 313 行。Windows 定向 pytest 940 项通过、14 项跳过，锁定 Ruff 和 Tach exact 通过。原件包共 188 个成员。上一轮两份原件共 232 个成员已复算 SHA-256，两份受检差分与对应历史提交逐字节一致。

原件中的对账索引覆盖 8 个实施包、39 项操作及 93 个有效定位，记录 Git blob、调用位置、现行处置与验证。仓库外调用者清册和全量 A0–A5 独立审阅仍缺证据。托管 selected Job 的接线继续由 #187 承接。[原实施职责](https://github.com/dymzz/engineering-ci/issues/184) · [历史审阅](https://github.com/dymzz/engineering-ci/pull/193#pullrequestreview-6264150467) · [托管消费](https://github.com/dymzz/engineering-ci/issues/187)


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
