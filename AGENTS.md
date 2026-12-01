# Engineering CI — Agent Instructions

Engineering CI provides reusable Python CI/CD capabilities through Dagger and GitHub Actions. All access to other directories requires manual approval.

<a name="project-navigation"></a>

## 1. Start or resume work

Before implementation or engineering execution:

1. Identify the actual task, checkout, current revision and applicable authority. For local work run `git rev-parse --show-toplevel`, `git status --short --branch` and `git rev-parse HEAD` in the task checkout; for connector-only work identify the actual remote subject and revision. Resolve applicable local instructions, task history, dependencies and evidence through [task continuity](docs/architecture/agent-instructions.md#task-continuity-and-evidence-reuse). Re-establish affected bindings when resuming or switching subjects.
2. For local engineering commands, use the source entry below to bind the environment and candidate before execution. Initialize manually for direct native commands. Read-only connector work does not require a local Python environment; do not claim local verification from it.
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

ECI requires Python 3.14 and uv. Use one prepared dependency environment managed by the designated primary checkout (normally main). Linked worktrees share its interpreter and locked dependencies. Each operation binds the actual candidate Source.

**Prepare only when needed**, from the designated managing checkout:

```sh
uv sync --locked --no-install-project --inexact --group dev
```

Follow [environment management](guides/getting-started.md#统一环境的管理与更新边界) to migrate an older shared environment with an ECI installation. The distribution's `engineering-ci` console entry is available in an independent installation environment.

Run ordinary local operations through `scripts/engineering-ci.sh` or `pwsh -NoProfile -File scripts/engineering-ci.ps1` in the task checkout. The entry binds the selected interpreter and candidate and runs the readiness checks applicable to the operation. Use `--environment` for an explicitly selected compatible source environment.

For direct native commands, use a clean shell in the task checkout. Inspect `git worktree list --porcelain` to identify the managing checkout and select its absolute `.venv` path. Access to another directory requires manual approval. Remove stale ECI/consumer `UV_PROJECT`, `VIRTUAL_ENV` and PATH activation before rebinding. If previously activated, deactivate or use a fresh shell.

PowerShell (substitute the verified absolute environment path; run in the actual task checkout):

```powershell
$root = git rev-parse --show-toplevel
if ($LASTEXITCODE -ne 0) { throw "Cannot identify task checkout" }
Set-Location -LiteralPath $root -ErrorAction Stop
Remove-Item Env:UV_PROJECT, Env:VIRTUAL_ENV -ErrorAction SilentlyContinue
$env:UV_PROJECT_ENVIRONMENT = "<absolute managed .venv>"
$env:PYTHONPATH = Join-Path $root "src"
if (-not (Test-Path -LiteralPath (Join-Path $env:UV_PROJECT_ENVIRONMENT "pyvenv.cfg"))) { throw "Prepare the selected environment first" }
uv sync --locked --check --no-install-project --inexact --offline
if ($LASTEXITCODE -ne 0) { throw "Environment not ready" }
uv run --locked --no-sync python -P -c "import os, sys, engineering_ci; from pathlib import Path; print(sys.executable, sys.prefix, engineering_ci.__file__, sep='\n'); sys.exit(0 if Path(sys.prefix).samefile(os.environ['UV_PROJECT_ENVIRONMENT']) and Path(engineering_ci.__file__).resolve().is_relative_to((Path.cwd() / 'src').resolve()) else 'Wrong environment or candidate source')"
if ($LASTEXITCODE -ne 0) { throw "Environment or source binding failed" }
```

sh/bash:

```sh
root="$(git rev-parse --show-toplevel)" || exit 1
cd "$root" || exit 1
unset UV_PROJECT VIRTUAL_ENV
export UV_PROJECT_ENVIRONMENT="<absolute managed .venv>"
export PYTHONPATH="$root/src"
test -f "$UV_PROJECT_ENVIRONMENT/pyvenv.cfg" || exit 1
uv sync --locked --check --no-install-project --inexact --offline || exit 1
uv run --locked --no-sync python -P -c "import os, sys, engineering_ci; from pathlib import Path; print(sys.executable, sys.prefix, engineering_ci.__file__, sep='\n'); sys.exit(0 if Path(sys.prefix).samefile(os.environ['UV_PROJECT_ENVIRONMENT']) and Path(engineering_ci.__file__).resolve().is_relative_to((Path.cwd() / 'src').resolve()) else 'Wrong environment or candidate source')" || exit 1
```

The commands verify environment readiness before invoking Python and check the selected prefix and candidate package path, rather than relying on the displayed interpreter name. Stop on failure. For runtime-only work, use the applicable readiness check in [Getting started](guides/getting-started.md); do not require all dev tools for unrelated operations. If the shell already has legitimate additional import paths, retain them after the intended candidate `src` only after checking their applicability.

- Reuse established bindings; if tool calls start separate shells, supply the verified binding in each applicable command environment. Directory changes alone do not rebind inherited variables.
- For direct host commands through uv, use `uv run --locked --no-sync` with explicit Source binding when applicable. For missing compatible dependencies or incompatible locks, follow [environment management](guides/getting-started.md#统一环境的管理与更新边界).
- Native Git Hooks already bind their environment and candidate Source via the existing [Lefthook entry](guides/common-tasks.md#lefthook-本地入口); they do not replace direct-command initialization.
- For consumer repositories, follow [consumer environment handling](guides/common-tasks.md#consumer-environment). Host and consumer bindings must not leak into one another.
- Verify uses the existing Dagger/Docker environment; follow [Dagger configuration](docs/configuration/dagger.md) and [Windows noninteractive diagnostics](guides/common-tasks.md#显式本地综合验证) when applicable.

## 3. Engineering commands

Choose the entry by actual change, affected contracts and acceptance obligations. The [verification guide](guides/common-tasks.md#engineering-verification-entry-and-selection) defines selection and evidence reconciliation; the following are alternatives, not a mandatory command sequence.

On Windows use `pwsh -NoProfile -File scripts/engineering-ci.ps1` with the same arguments as the shell entry.

| Purpose | Standard command |
| --- | --- |
| Targeted pytest | `scripts/engineering-ci.sh pytest tests/<file>.py -q --tb=short` (or an explicit node/directory/filter) |
| Inspect selected targets | `scripts/engineering-ci.sh cli select --base origin/main --mode worktree --list` |
| Single Dagger Check | `dagger check --engineering-ci --check=lint` (select the actual Check) |
| Full local Verify when applicable | `scripts/engineering-ci.sh verify --out .artifacts/verify` |
| Read a previous Verify | `scripts/engineering-ci.sh verify report --verify-dir <invocation-dir>` |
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
