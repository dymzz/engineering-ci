# Agent Instruction Scope and Responsibilities

AGENTS.md organizes development instructions by applicable scope. Existing design documents and code define technical contracts; TOML/YAML and other configuration define execution settings; task or PR delivery records retain current progress and evidence.

<a name="分层"></a>

## Layers

| Location | Responsibility | Content boundary |
| --- | --- | --- |
| User-global `~/.codex/AGENTS.md` | Cross-project development conventions | Authorization scope, Git/verification discipline, major-stage backups, and upstream observations; not project versions, temporary state, or business architecture. |
| [Repository-root AGENTS.md](../../AGENTS.md) | Project goals, dependency boundaries, and development entry | CI/CD responsibilities and external boundaries, current repository operation authorization, verification/release boundaries, and navigation to specialized instructions. |
| `.github/AGENTS.md` (if present) | Specialized constraints for Actions files | Remote DAG, permissions, reusable interfaces, evidence correlation, and secret passing; not a duplicate of all Job/Step definitions. |
| [.dagger/AGENTS.md](../../.dagger/AGENTS.md) | Specialized constraints for Dagger files | Container execution, SDK/Engine, original failures, single pytest execution, and secret lifecycle; not the development lifecycle. |

<a name="加载与冲突"></a>

## Loading and conflicts

Resolve global, repository and applicable local instructions from their actual authoritative files. Codex discovers a project instruction chain from the root to its working directory; linked documents and deeper local instructions are not assumed loaded. See [current Codex AGENTS.md documentation](https://developers.openai.com/codex/guides/agents-md) and [loading implementation](https://github.com/openai/codex/blob/main/codex-rs/core/src/agents_md.rs).

The root [startup procedure](../../AGENTS.md#1-start-or-resume-work) names the required task entries. Child instructions supplement their scope; they do not expand human authorization, weaken gates or change project locations. Resolve material conflicts under the current user instructions; when requested, report conflicts before acting. Maintain shared rules once; technical details belong to their actual owners. Upstream observation uses the global definition and repository log `.agent/upstream-observations.md`. Do not maintain separate Chinese/English copies.

<a name="规范与受检对象的版本分离"></a>

### Separate policy and subject revisions

Separately establish the applicable policy revision, actual subject source/configuration/tools/environment, task and evidence revisions. An older candidate must not cause fallback to obsolete work instructions. Read policy without changing subject checkout; examine candidate contracts and implementations at the subject revision, never substitute main's source or results. For current remote facts query Git/GitHub directly (e.g. `gh api`); a failed fetch leaves a local tracking ref only as a snapshot. Report unconfirmed facts without inventing a workspace or expanding authorization.

## Task continuity and evidence reuse

This section owns task/relationship navigation, evidence reuse and continuity. [#162 C](https://github.com/dymzz/engineering-ci/issues/162) owns tool adoption, derived relationships and query capabilities; the rules below operate using existing authorities.

Independent review follows the [sole review entry](eci-review-requirements.md) and its stage-local contracts. Chat/Connector reads the authoritative main policy directly; repository agents enter through AGENTS.md. Review scope, discovery, continuation, records and delivery belong to that policy, not this general procedure.

<a name="关系导航"></a>

### Relationship navigation

| Question | Existing entry / authority | Boundary to preserve |
| --- | --- | --- |
| Engineering goals, responsibilities, and actual entries | [Repository overview](repository-overview.md#目标与职责), [architecture index](README.md), existing Issues | Distinguish design direction from delivered capabilities; Issues hold requirements and remaining scope. Distinguish adopted requirements from status claims. |
| Design, execution, and cross-repository relationships | [Execution Graph](../../design/execution-graph/README.md), actual Plan/Workflow/Dagger interfaces | Draft design is not implementation; Dagger, Lefthook, and Actions own their respective execution. |
| Producer/Validator/Consumer dependencies and evidence | [#125 authorization dependency review](../verification/authorization-closure/README.md), including dependency-map, source-index, and Coverage/Gap | Fixed historical revision; reference edge ID, direction, source, and evidence level together. An interface relationship is not necessarily a direct call. |
| Known defects, owner, and repair entry | [Verification index](../verification/README.md), original defect ledger, applicable Issue/PR | Preserve original Finding ID and single owner; distinguish actual repair from candidate. |
| Current task, implementation status, and net diff | [Issues](https://github.com/dymzz/engineering-ci/issues), [Pull requests](https://github.com/dymzz/engineering-ci/pulls), current source and Reviews | Read current facts; Git stack, file overlap, replacement, and engineering dependencies are not equivalent. Narrative status is a claim, not an established fact. |
| Completed verification and original results | [Verification index](../verification/README.md), applicable Review, Run/Attempt/Artifact, and tests | Preserve original Source, Rule, Tool, Environment, Scope, and proof level; do not infer all authorization from CI success. |
| Current relationship projections and tool adoption | [#162 C](https://github.com/dymzz/engineering-ci/issues/162), [technology inventory](technology.md), actually adopted configuration and output | Query existing authorities or current derived results; candidate tools are not enabled capabilities. |

Follow original references into the relevant subgraph. Derive cross-resource indexes from original authoritative relationships with revision and scope instead of maintaining a second defect, task, evidence or runtime-dependency register. [#162 C](https://github.com/dymzz/engineering-ci/issues/162) prioritizes native Sphinx/MyST/Needs, CodeLinks, AutoAPI and Test Reports; [RDF interoperability](../../design/execution-graph/rdf-interop.md) is a proposed cross-repository contract, not an ordinary-check dependency.

<a name="开始或接续任务"></a>

### Starting or resuming work

1. Locate the original goal, responsibility, acceptance scope, Issue/PR/Review, defect ledger and technical contract. Continue at the existing owner; separate tasks only when their responsibilities and actual value differ.
2. Confirm main, subject HEAD, original record baseline and net diff when relevant. Determine whether another implementation actually resolves the problem from source, interfaces and native evidence, not titles or file overlap.
3. Trace actual Producer/Consumer prerequisites; distinguish interface/data/authorization dependencies, Git stack, file overlap, replacement and same-root defects. Block only genuine unmet prerequisites. Unknown relationships are not absent.
4. Determine verification obligations before implementation and update them against the actual delta before execution. Follow [Engineering verification](../../guides/common-tasks.md#engineering-verification-entry-and-selection) for environment, selection, evidence applicability and reconciliation. Reuse valid evidence rather than reread the repository, rerun historical matrices or submit equivalent Reviews.
5. Return stage results and outstanding work to the original task, evidence and defect authorities through the submission/handoff procedure below. Review-specific continuation and reconciliation follow the independent review contract.

### Graph maintenance on every submission

For every Git commit, PR creation/update, Review or acceptance, assess actual relationship changes before submission and maintain original authorities in the same submission or a linked companion update:

- Record affected goal/requirement/design/implementation/task/defect/evidence relationships, type, direction, revision, factual basis and outstanding conditions. Preserve original Finding identities.
- Derive mechanical facts from Git/GitHub and adopted native analysis/reporting tools. [#162 C](https://github.com/dymzz/engineering-ci/issues/162) evaluates Sphinx-Needs, CodeLinks/AutoAPI, Test Reports, needs.json and RDF; do not claim unadopted tools or ungenerated projections.
- Refresh available current projections according to actual impact. Preserve fixed historical graphs (including #125); check origin, revision, scope and freshness; return to original authority when applicability is not established. A missing edge is not proof of absent dependency.
- Maintain task/review disposition in the original Issue/PR/Review, defects in their ledger, definitions in designs and native evidence via fixed references. Directly use these authorities when projection tooling is unavailable; track tooling gaps in #162 C.
- Record actual relationship delta, next action and trigger. When no material relationship/evidence changes, record the checked scope and grounds; do not create artificial edges or repeat valid verification.

<a name="agent-工作交接handoff"></a>

### Agent work handoff

Use the applicable Issue/PR/Review or existing parent task record for handoff. Reference it directly if it already supports continuation; do not write a duplicate. The continuation entry must locate the goal/task and actual responsibility, current baseline, latest applicable decision, reusable original evidence and its scope, outstanding conditions, and next action and trigger. Preserve distinctions and original links when baselines differ or evidence conflicts. A cross-task stage summary can be indexed in the original parent task; do not copy historical workpapers into a new authoritative state.

Historical example: [#159 Review](https://github.com/dymzz/engineering-ci/pull/159#pullrequestreview-6061982053), [acceptance](https://github.com/dymzz/engineering-ci/pull/159#pullrequestreview-6062446789), [combined CI](https://github.com/dymzz/engineering-ci/actions/runs/45667215826), [merge handoff](https://github.com/dymzz/engineering-ci/pull/159#issuecomment-7170199692). Follow original defect decisions and actual merge revisions; #160 Source acceptance differs from #158 pre-upload adoption and #146 native parsing integration. Do not treat historical snapshots as current facts.

Agent work handoff differs from [Local → Actions Handoff](local-actions-handoff.md), Plan artifact delivery ([Plan dependency verification](../verification/plan-dependencies/README.md)), and Receiver production cutover ([CI/CD telemetry](cicd-telemetry.md)). It references work and evidence facts only, confers no Trusted/Required/Release authorization, and introduces neither a task scheduler nor a Handoff Store.

<a name="操作与执行的区分"></a>

## Distinction between operations and execution

Operation authorization is owned by [AGENTS.md submission and delivery](../../AGENTS.md#5-submission-and-delivery); native commands and backups are in [common tasks](../../guides/common-tasks.md#大阶段分支备份). Uncovered private Git sources remain subject to the security gate; AGENTS.md edits do not grant exemptions.

Documented plans must not be recorded as implemented capabilities.
