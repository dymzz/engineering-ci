# Engineering CI — Agent Instructions

Engineering CI provides reusable Python CI/CD capabilities through Dagger and GitHub Actions. All access to other directories requires manual approval.

<a name="project-navigation"></a>

## 1. Start or resume work

Before implementation or engineering execution:

1. Identify the actual task, checkout, current revision and applicable authority. For local work run `git rev-parse --show-toplevel`, `git status --short --branch` and `git rev-parse HEAD` in the task checkout; for connector-only work identify the actual remote subject and revision. Resolve applicable local instructions, task history, dependencies and evidence through [task continuity](docs/architecture/agent-instructions.md#task-continuity-and-evidence-reuse). Re-establish affected bindings when resuming or switching subjects.
2. Bind the local environment and candidate as described below. Use the same Python entry on Windows and Linux. Read-only connector work does not require a local Python environment; do not claim local verification from it.
3. Open the applicable documents in the following table before the corresponding work. A link is navigation, not evidence that its target has been read.

| Work | Required entry |
| --- | --- |
| Environment preparation, shared uv or worktree changes | [Getting started](guides/getting-started.md) |
| Any engineering verification, including targeted tests and CI evidence | [Engineering verification](guides/common-tasks.md#engineering-verification-entry-and-selection) |
| Design, implementation across modules, ownership or dependency changes | [Repository overview](docs/architecture/repository-overview.md), then the actual interface/design in [architecture](docs/architecture/README.md) |
| Tool selection, adoption or version changes | [Technology inventory](docs/architecture/technology.md) |
| Task start/resume and submission | [Task continuity](docs/architecture/agent-instructions.md#task-continuity-and-evidence-reuse); [graph maintenance](docs/architecture/agent-instructions.md#graph-maintenance-on-every-submission) |
| Formal Release preparation | [Release Readiness](docs/delivery/release-readiness.md) |

Use the [documentation index](docs/README.md) for other topics. The [authorization dependency review](docs/verification/authorization-closure/README.md) is pinned historical evidence, not current execution or authorization state. Read applicable policy at its authoritative revision and examine source/evidence at the actual subject revision.

<a name="environment-initialization"></a>

## 2. Initialize the execution environment

Do not create or run PowerShell scripts, including `.ps1` files and inline script blocks, for repository work. Use the existing Python entry points for verification, diagnostics, and automation on Windows and Linux. Invoke native Git, uv, Ruff, Docker, and Dagger commands directly for the operations they own.

ECI requires Python 3.14 and uv. Use one prepared dependency environment managed by the designated primary checkout (normally main). Linked worktrees share its interpreter and locked dependencies. Each operation binds the actual candidate Source.

**Prepare only when needed**, from the designated managing checkout:

```sh
uv sync --locked --no-install-project --inexact --group dev
```

Follow [environment management](guides/getting-started.md#统一环境的管理与更新边界) to migrate an older shared environment with an ECI installation. The distribution's `engineering-ci` console entry is available in an independent installation environment.

1. Use `git worktree list --porcelain` to identify the managing checkout. Select its prepared environment or an explicitly chosen compatible environment. Start from the task checkout with stale `UV_PROJECT`, `VIRTUAL_ENV`, and PATH activation cleared.
2. Set `UV_PROJECT_ENVIRONMENT` to the selected absolute environment path. Select the interpreter from that environment's `Scripts/python.exe` on Windows or `bin/python` on Linux. Verify that the environment has `pyvenv.cfg` and that the interpreter's `sys.prefix` identifies it. For CLI commands, put the task checkout's absolute `src` first on `PYTHONPATH` and verify that `engineering_ci.__file__` resolves there. For direct pytest, leave `PYTHONPATH` unset at launcher startup. Pass any applicable inherited test import paths through `ECI_PYTEST_SESSION_PYTHONPATH`. The launcher binds the candidate source for the pytest session.
3. Where the operation requires locked dependencies, use the applicable [readiness check](guides/getting-started.md#统一环境的管理与更新边界). For development dependencies use `uv sync --locked --check --no-install-project --inexact --offline`. Use the applicable groups for runtime-only work. Stop the operation if its identity or readiness check fails. Verify uses the selected interpreter and its required tools directly so metadata diagnostics still run when the candidate lock is stale.

- Reuse established bindings; if tool calls start separate shells, supply the verified binding in each applicable command environment. Directory changes alone do not rebind inherited variables.
- For direct host commands through uv, use `uv run --locked --no-sync` with explicit Source binding when applicable. For missing compatible dependencies or incompatible locks, follow [environment management](guides/getting-started.md#统一环境的管理与更新边界).
- Native Git Hooks already bind their environment and candidate Source via the existing [Lefthook entry](guides/common-tasks.md#lefthook-本地入口); they do not replace direct-command initialization.
- For consumer repositories, follow [consumer environment handling](guides/common-tasks.md#consumer-environment). Host and consumer bindings must not leak into one another.
- Verify uses the existing Dagger/Docker environment. Follow [Dagger configuration](docs/configuration/dagger.md) and [Windows noninteractive diagnostics](guides/common-tasks.md#显式本地综合验证) when applicable. When Docker or Dagger fails, read the repository entry and relevant upstream documentation before running a targeted diagnostic. Test the endpoint from the process or container where the failure occurred.

## 3. Engineering commands

Choose the entry by actual change, affected contracts and acceptance obligations. The [verification guide](guides/common-tasks.md#engineering-verification-entry-and-selection) defines selection and evidence reconciliation; the following are alternatives, not a mandatory command sequence.

In these commands, `python` is the interpreter selected above. Apply the source binding for the selected operation.

| Purpose | Standard command |
| --- | --- |
| Targeted pytest | `python -X utf8 -P src/engineering_ci/pytest_tool.py src uv.lock "" . tests/<file>.py -q --tb=short` (or an explicit node/directory/filter) |
| Inspect selected targets | `python -P -m engineering_ci.cli select --base origin/main --mode worktree --list` |
| Single Dagger Check | `dagger check --engineering-ci --check=lint` (select the actual Check) |
| Full local Verify when applicable | `python -P -m engineering_ci.cli verify --out .artifacts/verify` |
| Read a previous Verify | `python -P -m engineering_ci.cli verify report --verify-dir <invocation-dir>` |
| Index / Ref validation | Native `git commit` / `git push` through Lefthook |

Do not run unscoped pytest by default; intentional full-suite runs use the existing explicit guard option `--full-suite`. Read [pytest invocation reports](guides/common-tasks.md#本仓-pytest-调用报告) for actual selected nodes, native exit and report delivery. Direct native tools are legitimate; do not invent a common Runner. Reuse applicable evidence; only repeat verification for changed inputs, contradictions, unresolved obligations or explicit requests.

<a name="architecture-and-ownership"></a>
<a name="package-apis-and-cross-repository-execution"></a>

## 4. Architecture and ownership

- ECI owns CI/CD quality policy, release evidence and delivery. Agent Harness, mining and generic Workflow execution are outside this repository; do not add forwarding or compatibility layers for them.
- ECI may depend on vesryn-log for CI event recording and vesryn-tool-runtime for actual CI tool contracts/invocation. ECI must not depend directly or transitively on vesryn or vesryn-workflow, including through Log or Tool Runtime. Those components may consume ECI. Generic log storage, archiving and querying belong to Log; keep ECI instrumentation minimal.
- Native Dagger Checks define repository checks; standard Ruff settings and locked tools live in pyproject.toml. Dagger owns internal execution graphs, containers and caching; Lefthook owns native local Hook dispatch; GitHub Actions owns remote orchestration, permissions and release gates.
- Use native Git/gh for Git/PR operations and selected Run downloads. Release CLI requests, inspects and waits for the Workflow. Do not recreate a generic scheduler, input-hash receipt, check registry, FSM, StateStore, download backend or host delivery lifecycle. Preserve concrete dispatch uncertainty and release evidence safeguards.
- Installed Python packages expose reusable APIs directly; cross-repository tool execution uses Dagger interfaces and declared observation boundaries. If a forbidden dependency appears necessary, reassess responsibility rather than adding a compatibility layer.

<a name="delivery"></a>

## 5. Submission and delivery

- Maintain affected engineering knowledge graph relationships and task handoff on **every submission** (commit, PR update, Review or acceptance), in the original authorities or a linked companion update. Follow [graph maintenance](docs/architecture/agent-instructions.md#graph-maintenance-on-every-submission); preserve pinned history and reuse original evidence.
- PR merging is authorized for this repository after task acceptance, code review and required CI checks on the current head. Follow [review and merge operations](guides/common-tasks.md#审查与合并). Formal Release requires an explicit human request; readiness assessment is not publication authorization.
- Use the applicable [verification entry](guides/common-tasks.md#engineering-verification-entry-and-selection) and [delivery procedure](guides/common-tasks.md#提交与交付). Report actual results, remaining obligations and original references; do not treat plans or candidate claims as delivered capabilities.
