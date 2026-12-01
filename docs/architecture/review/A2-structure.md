# A2 — Structure

**Start:** Actual net/revision differences and changed definitions/configuration, not the A1 inventory or candidate impact list.

Compare old/new objects and structures. Independently trace forward/reverse references, unchanged consumers, dynamic relationships and non-code resources; distinguish declared from observed edges. Expand along actual effects, including source transformation and handoffs.

**Exit:** Account for actual searched definitions, readers, callers, consumers, scope and exclusions; record discrepancies, additional obligations and unobserved relationship classes. Feed newly discovered responsibilities back to A1.

Use the [common working method](../eci-review-requirements.md#common-method) and the rule operations below. At exit save the actual batch and unfinished work; use [delivery](delivery.md) and [result format](result-format.md) only for recording/validation. Shared facts do not limit independent discovery.

<a name="structure-rules"></a>

<a name="eci-t01"></a>

#### ECI-T01 — Changes and references

- **Discover:** Start from actual net and revision diffs (including deletions and replacements); discover all applicable object types, definitions, configurations and resources. Follow definitions to calls, reads, references and external consumers; independently search consumers back to changed providers in both revisions.
- **Challenge:** Challenge the candidate's impact list: find unchanged readers, indirect/dynamic references and broken relations from removed objects. Distinguish actual dependencies from concurrent PR file overlap. When a finding exposes a shared dependency mechanism, enumerate relevant providers and independently search actual consumers, including unchanged instances. Extend along observed effects; record the search universe, direction, results and unexamined relationship classes rather than stopping at the first example.
- **Record:** Record changed objects, forward/reverse search universe, observed added/removed edges, exclusions, breaks and unresolved relation classes; no static-only claim of dynamic completeness.

<a name="eci-t02"></a>

#### ECI-T02 — Modules and responsibilities

- **Discover:** Start with actual module, symbol and component relationships in existing and new structures. Compare declared graph with observed imports, calls and other edges; trace duplicated duties or forwarding back to common implementations and consumers.
- **Challenge:** Challenge direction, cycles, duplicated responsibility and adapter necessity; compare public reuse and native alternatives, not only syntactic resemblance. Distinguish tool-visible edges, manually expressed semantics and unobserved edges.
- **Record:** Record actual structure/edge changes, authority, duplicate or cyclic evidence, adapter rationale and graph limitations; send new ownership questions to S03/S04.

<a name="eci-t03"></a>

#### ECI-T03 — Build dependencies

- **Discover:** Start from actual manifests, lockfiles, build/generation/installation entries and runtime environments. Trace declaration → resolution/lock → environment → artifact → consumer, and reverse from actual imported/executed assets to their source and version.
- **Challenge:** Challenge missing locks, mismatched toolchains/configuration, stale artifacts and update propagation to new subprojects, remote and external consumers; a successful build elsewhere is not proof of this environment.
- **Record:** Record applicable dependency closures, provenance, versions, consumer paths, affected updates and unobserved environments or external consumers.

<a name="eci-t04"></a>

#### ECI-T04 — Source and Data

- **Discover:** Start from actual input sources and data objects, including new source/transform contracts. Trace selection/acquisition → validation → transformation/materialization → actual read/consumption; reverse from consumer bytes/members to source authority.
- **Challenge:** Challenge each edge for identity, version, content, members/paths/links, exclusions and prerequisites; check whether transformed or overlaid bytes still justify claimed identity. Distinguish target materialization from historical baseline proof; do not infer current content from a prior identity.
- **Record:** Record the relevant source/consumer bindings, transformations, verified scope and gaps, including observed versus asserted membership or content.

<a name="eci-t05"></a>

#### ECI-T05 — Selection and impact

- **Discover:** Start from actual changes and independently discovered direct/indirect, static/dynamic and non-code dependencies, including shared configuration, resources, fixtures, plugins and helpers. Trace consumers to required verification/work, then compare with actual selection; reverse from actual test and resource consumers to providers, not just declared mapping entries.
- **Challenge:** Challenge omitted and unjustified selected targets, exclusions, precedence, escalation and the mechanism's completeness within the searched universe. Repeated mapping omissions require evaluating relationship discovery and maintenance, not merely adding entries; distinguish observed from unknown edges.
- **Record:** Record actual dependency edges, selection rule and outcome, expected/observed obligations, search direction, scope, exclusions and unobserved relation classes. Preserve uncovered obligations; do not infer completeness from a passing selected suite.

<a name="eci-t06"></a>

#### ECI-T06 — Contract handoff

- **Discover:** Start with actual new/existing producer outputs and consumer inputs, including interfaces, data and artifacts. Trace each relevant handoff in both directions, including original references and derived consumption, replaced interfaces and migration paths.
- **Challenge:** Challenge field/path/name/version mismatches, identity changes, missing or failed output, incompatible assumptions and parallel contracts. Determine whether existing consumers actually migrate and whether producers fulfill their expectations. Trace public contracts in both directions across actual entries and consumers; include input interpretation, identity, materialization, implementation dependencies, version propagation, native results and downstream evidence where applicable. Check dependencies introduced by a repair as well as the original defect. Verify capability producer, consumer, available baseline interface and independent delivery boundary against actual calls and outputs. Distinguish missing prerequisites from later composition/acceptance and file overlap.
- **Record:** Record producer, consumer, specific contract/field and revision, compatibility, failure behavior, migration evidence and remaining edges.

<a name="eci-t07"></a>

#### ECI-T07 — Configuration and integration

- **Discover:** Start from actual configuration, rules, native defaults, versions and environments; follow parsing/normalization, rule origin, activation and downstream consumers, then trace actual invocations back to effective configuration.
- **Challenge:** Challenge default or override mismatches, incorrect source/consumer versions, stages and enablement conditions; check new integration compatibility with existing configuration. A registered option or installed tool is not activation.
- **Record:** Record effective values/provenance, version, activation conditions, actual entry/consumer links and configurations or environments not established.

<a name="eci-t08"></a>

#### ECI-T08 — Documentation and relationships

- **Discover:** Start from actual design, code, configuration, guides/AGENTS, Issues/PRs, defect records and current projections. Compare claims and links in both directions with original authority and actual state; distinguish historical from current records.
- **Challenge:** Challenge conflicting descriptions, stale task relations, broken navigation, path/secret exits and trust boundaries; do not treat an attractive projection or self-reported status as authority. Preserve pinned historical snapshots.
- **Record:** Record specific discrepancies, affected document or semantic relation, authoritative revision and owner, with remaining navigation/projection gaps.
