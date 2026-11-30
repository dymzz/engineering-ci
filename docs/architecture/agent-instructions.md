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

The Codex CLI guidance describes discovering and combining instructions from the global layer through the repository root to the current working directory, with later directories providing more specific instructions. Do not assume that specialized files exist or have been loaded for all descendants. Determine applicability from the current root instructions and actual files; the latest user instructions have explicit priority. Source: [OpenAI instruction-loading guidance](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide#using-agentsmd).

Child instructions supplement rules within their scope. Layer resolution does not silently expand human authorization, lower quality gates, or change project locations. Report concrete material conflicts and handle them under the current user instructions; historical traces or generated configuration do not substitute for authorization.

Maintain shared global rules once. The repository root retains necessary project boundaries and explicit authorization; specialized files reference existing technical contracts. Upstream observation uses only the global definition; the repository log is `.agent/upstream-observations.md`. Do not maintain separate Chinese and English copies of the rules.

<a name="规范与受检对象的版本分离"></a>

### Separate policy and subject revisions

When starting or resuming work, switching branches, or changing checkout, separately establish the applicable engineering work instructions and user instructions; the actual subject's source/configuration/tools/environment; and the applicable revisions of the current task, remote state, and existing evidence. An older candidate or one without the new policy must not cause a fallback to obsolete work instructions. Read project work instructions and applicable specialized instructions at their authoritative revisions, retaining user authorization and scope; reading policy does not require switching or changing the subject source. Examine candidate contracts and implementation at the actual subject revision. Do not substitute main's source, configuration, or execution results for candidate evidence.

When current remote state is required, query actual Git/GitHub authority independently. After fetch failure, a local tracking ref is only an existing snapshot. Prefer existing read-only entries such as `gh api` to confirm actual remote main, PR HEAD, and relevant state. If confirmation remains unavailable, mark it unknown without expanding permissions, accessing unauthorized directories, or creating substitute workspaces.

If the user requires conflicts to be reported first, report material conflicts before handling related changes under the user's instructions, not after implementation, commit, or push.

## Task continuity and evidence reuse

This section governs engineering knowledge navigation, relationship maintenance, evidence reuse, and task continuity for agents. Tool adoption, structured relationship extraction, reconstructible projections, and query capabilities are delivered incrementally by [#162 C](https://github.com/dymzz/engineering-ci/issues/162). This section defines neither runtime scheduling, trust roots, check contracts, nor a new task state system.

It covers architecture planning, implementation, review, and acceptance; current user authorization takes priority. Obtain required relationships from the existing authorities below. Do not treat historical snapshots, candidate designs, or self-reported completion as current facts.

Review follows the [ECI Review Requirements](eci-review-requirements.md) and its stage-local contracts; the consumer handles the ReviewResult schema at recording/validation. That direct policy owns review scope, independent discovery, claim evaluation, evidence reuse, and structured output. Repository agents navigate from AGENTS.md; ordinary Chat/GitHub Connector reads the main version of the policy directly without assuming automatic AGENTS.md loading. Use [A0](review/A0-baseline.md) for baseline and continuation, the entry for common authority and independent judgment, [stage navigation](eci-review-requirements.md#stage-navigation) for local work, [result format](review/result-format.md) and [delivery](review/delivery.md) for validation and disclosure, and the [review experiment records](../verification/review-experiment/README.md) for adoption acceptance. The following navigation and continuation procedure supplies authorities; it does not override the review policy's acquisition order or turn implementer claims into instructions.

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

Existing dependency graphs provide machine-readable relationships; documents, Issues, PRs, and Reviews provide definitions and actual task relationships. Follow original references into the relevant subgraph rather than scanning the entire repository every time. Where cross-resource indexing has a real query need, derive it from original authoritative relationships with revision and scope, rather than maintaining a second manual defect, task, evidence, or runtime-dependency register. Structured relationship representation, automatic derivation, and queries proceed under #162 C's actual adoption scope, prioritizing native Sphinx/MyST/Needs, CodeLinks, AutoAPI, and Test Reports. [Knowledge RDF interoperability](../../design/execution-graph/rdf-interop.md) is a proposed cross-repository contract, not a dependency of ordinary checks.

<a name="开始或接续任务"></a>

### Starting or resuming work

1. Identify the goal, applicable responsibility, current task, and acceptance scope; locate the existing Issue, PR, Review, defect ledger, and technical contract. For review, apply the direct policy's authority and independent discovery order: identify adopted requirements, original obligations, and actual engineering facts before relying on candidate problem framing, proposed fixes, or completion claims. Locate history without making its judgments the review boundary. Continue at the existing authority when ownership is established; explain distinct responsibility and actual value when a genuinely independent need exists. Do not force different responsibilities together to reduce task count.
2. Confirm actual main, subject HEAD, original record baseline, and net diff. Determine whether another implementation already resolves the current problem from actual source, interfaces, native evidence, and remaining unique differences, not merely titles, file overlap, or Git ancestry.
3. Trace relevant Producer/Consumer relationships to establish actual prerequisites. Distinguish interface/data/authorization dependencies, Git stack, file overlap, replacement, and same-root defects. Block only work that genuinely depends on unmet conditions. An unknown relationship is not proof of absence.
4. Before implementation, derive verification obligations from expected changes, affected relationships, contracts, and acceptance requirements. Before execution, update obligations against the actual net diff and follow [Engineering verification](../../guides/common-tasks.md#engineering-verification-entry-and-selection) for environment binding, entry selection, and evidence reconciliation. Reuse applicable native evidence by comparing Source, rules, tool/implementation, environment, Scope, and proof level; actual changes, contradictions, unknowns, or an explicit request trigger targeted verification. Component contracts, handoff contracts, source authentication, and production wiring are different levels. Update obligations when new effects or gaps are discovered. Without required evidence, do not reduce obligations, substitute proof levels, or declare completion from unrelated success. When existing evidence proves the same property and nothing relevant changed, do not reread the entire repository, run historical matrices, or submit equivalent Reviews.
5. After a stage, update the original task and necessary authoritative document/graph relationships, retaining the historical evidence's original scope. For review, preserve the existing stage MD and JSON artifacts and recover the exact applicable stage/rule text at continuation under [A0 continuation](review/A0-baseline.md); do not substitute the handoff summary for that contract. Reconcile known obligations and report actual unmet review work under [A5](review/A5-reconciliation.md) and [delivery](review/delivery.md); keep specific prior limitations or an evidenced disposition. Return new production proof to its original verification entry and defect dispositions to the original ledger. New records do not themselves establish implementation completion.

### Graph maintenance on every submission

Every submission (Git commit, PR creation/update, Review, or acceptance decision) must maintain affected engineering knowledge graph relationships and task handoff, not defer maintenance until the end of a stage. Determine impact from the actual net diff and current evidence before submission, and incrementally maintain affected relationships and original authoritative records in the same submission or an explicitly linked companion update:

- **Maintain semantic relationships alongside actual work.** For added, changed, invalidated, or replaced goal/requirement/design/implementation/Issue/PR/defect/evidence relationships, maintain type, direction, references, applicable revision, factual grounds, and outstanding conditions in original authorities. Distinguish actual engineering dependencies, Git stack, file overlap, and replacement; do not infer relationships from names.
- **Derive mechanical facts from native authorities and adopted tools.** Git/GitHub provides HEAD, Merge SHA, Issue/PR state, Run/Attempt/Artifact, and commit relationships. Prefer actual adopted native analysis and reporting capabilities for source/API/module and test-verification relationships. Query current facts rather than duplicating them manually. #162 C evaluates and adopts structured relationships such as Sphinx-Needs, CodeLinks/AutoAPI, Test Reports, needs.json, and applicable RDF capabilities; this instruction does not claim those capabilities are implemented.
- **Refresh current projections according to actual impact.** Incrementally refresh or rebuild available projections through their native entries. Preserve fixed historical snapshots (including #125); reference original nodes or edges through explicit new revisions or incremental relationships. Check projection origin, revision, scope, and freshness at query time. Return to the original authority when applicability cannot be established; a missing edge does not establish absent dependency.
- **Return handoff and dispositions to their original authority.** Update task state and review conclusions in the original Issue/PR/Review, defect dispositions in the original ledger, technical definitions in original designs, and native evidence through fixed references. Reference or derive existing authoritative relationships; do not require another manual record.
- Submission records must trace actual relationship deltas and handoff, including the next action and triggering condition. When no material relationship or evidence changed, briefly record the checked scope and grounds. Do not add graph edges, repeat reviews, or rerun applicable evidence for formality.
- When common projection tooling has not been adopted, directly use the original authorities and maintain traceable semantic relationships; continue maintaining available projections. Track missing derivation/query capabilities in the original #162 C task, rather than repeatedly claiming that synchronization is pending or claiming an ungenerated machine-readable projection has been updated. Adopt tools in independent batches; this rule applies now without requiring #162 C completion first.

This rule governs knowledge maintenance with each submission. It does not alter actual engineering quality gates, user authorization, or existing check/release processes. Scope graph checks and verification to actual impact; do not traverse the entire repository every time.

<a name="agent-工作交接handoff"></a>

### Agent work handoff

Use the applicable Issue/PR/Review or existing parent task record for handoff. Reference it directly if it already supports continuation; do not write a duplicate. The continuation entry must locate the goal/task and actual responsibility, current baseline, latest applicable decision, reusable original evidence and its scope, outstanding conditions, and next action and trigger. Preserve distinctions and original links when baselines differ or evidence conflicts. A cross-task stage summary can be indexed in the original parent task; do not copy historical workpapers into a new authoritative state.

For example, #159's [historical Review](https://github.com/dymzz/engineering-ci/pull/159#pullrequestreview-6061982053), [acceptance Review](https://github.com/dymzz/engineering-ci/pull/159#pullrequestreview-6062446789), [combined CI](https://github.com/dymzz/engineering-ci/actions/runs/45667215826), and [merge handoff](https://github.com/dymzz/engineering-ci/pull/159#issuecomment-7170199692) form a historical continuation chain. Follow the original defect to its applicable decision, then read the actual merge commit and current main. Distinguish the Source contract jointly accepted in #160 from #158 pre-upload adoption and subsequent #146 native parsing integration. Do not recopy all history or treat this fixed example as a future task's current state; review affected relationships when actual changes, new evidence, contradictions, or user instructions warrant it.

Agent work handoff differs from [Local → Actions Handoff](local-actions-handoff.md), Plan artifact delivery ([Plan dependency verification](../verification/plan-dependencies/README.md)), and Receiver production cutover ([CI/CD telemetry](cicd-telemetry.md)). It references work and evidence facts only, confers no Trusted/Required/Release authorization, and introduces neither a task scheduler nor a Handoff Store.

<a name="操作与执行的区分"></a>

## Distinction between operations and execution

After receiving automatic PR merge authorization for the current task, an agent may perform the actual operation using Git/gh. `release.py` only requests, queries, and waits for the Release Workflow; Git/PR operations use native commands. A formal Release remains a proactive human request; uncovered private Git sources remain subject to the security gate and do not gain exemptions through AGENTS.md edits. For backups, see [major-stage branch backup](../../guides/common-tasks.md#大阶段分支备份).

Documented plans must not be recorded as implemented capabilities.
