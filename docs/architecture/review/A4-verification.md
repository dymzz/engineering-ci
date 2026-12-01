# A4 — Verification

**Start:** Applicable properties, original/new acceptance obligations, risks and actual evidence, not submitted test lists.

Derive required proof before comparing actual tests, helpers, configuration, collection, assertions and native records. Trace obligations to proof and proof to unique obligations; distinguish positive/negative proof, duplicate low-value work, wrong scope and missing proof.

**Exit:** Account for proven, contradicted, unknown, unperformed and evidenced N/A obligations, actual coverage, unique proof, risk, cost and original reports; passing counts cannot establish independent obligation coverage. Feed new facts back to affected perspectives.

Use the [common working method](../eci-review-requirements.md#common-method) and the rule operations below. At exit save the actual batch and unfinished work; use [delivery](delivery.md) and [result format](result-format.md) only for recording/validation. Shared facts do not limit independent discovery.

<a name="verification-rules"></a>

<a name="eci-v01"></a>

#### ECI-V01 — Obligation coverage

- **Discover:** Start with existing and new goals, contracts, invariants and risks; derive verification obligations independently. Trace property ↔ tests/Checks/acceptance criteria ↔ actual verification, including unique positive, negative, failure and boundary cases.
- **Challenge:** Challenge unproved properties despite green CI, irrelevant or duplicate proof and mismatched risk. Which necessary property lacks a test or appropriate evidence, and which existing evidence already proves it? Test count/format success is not coverage. Separate proof needed to establish the present defect or current candidate behavior from proof of a proposed repair. For the latter, specify the property, actual entry/input, expected observation, evidence and responsible role for the next implementation submission. Reuse relevant original positive and negative evidence without repeating it absent an applicability reason. Maintain cumulative regression coverage for affected shared contracts: intended corrections, legitimate preserved behavior and relevant interactions. Derive expected outcomes from authority and native behavior, not candidate output. Identify suitable durable automated constraints, actual adoption and cost for material recurring properties.
- **Record:** Record obligation, property and actual proof/contradiction or missing proof, evidence applicability and unexamined properties.

<a name="eci-v02"></a>

#### ECI-V02 — Test collection and value

- **Discover:** Start from actual existing, added, changed, removed and replaced test functions within affected verification systems, fixtures, helpers, parameters, doubles, assertions and configuration in each verification system, not the implementation's test list. Trace actual discovery/collection, selection, execution/skips, setup/teardown, multiple instances, concurrency, isolation and mappings; reverse each case to its unique proof and resources.
- **Challenge:** Challenge missed cases, redundant assertions/setup and repeated low-value verification: what unique property or boundary would be lost by removing, combining or sharing work? Distinguish proof of a distinct property from a duplicate scenario; use actual cost evidence when needed, preserve unique proof and don't infer waste from size alone. Challenge test oracles themselves; an assertion may enforce an incorrect contract. Combine representative native integration with appropriate deterministic, property-based or static checks rather than duplicate expensive executions.
- **Record:** Record actual test/fixture/consumer scope, assertion-to-property relation, observed collection or inference, redundancy candidates and evidence, omitted or unexamined cases and necessary targeted checks.

<a name="eci-v03"></a>

#### ECI-V03 — Native authenticity

- **Discover:** Start with actual entry, inputs, configuration, version, environment and scope → native exit/result, including new verification systems and methods. Trace the claimed proof back to these facts.
- **Challenge:** Challenge substitutes: doubles, source reasoning and isolated probes cannot establish real locked candidate execution or a different entry. Select native verification according to actual changes and risk; reuse applicable observations, rather than re-run for form.
- **Record:** Record native invocation/result reference or explicit proof type, binding and scope, exceptions and unverified behavior. Review-record checks establish only their actual data-consistency properties; they are not tests of reviewed engineering behavior. Assess additional verification by the unique property it proves and actual effort.

<a name="eci-v04"></a>

#### ECI-V04 — Evidence applicability

- **Discover:** Start with a specific proposition and its original evidence or counterevidence. Locate the actual candidate, execution identity, artifacts, origin/time/scope and new evidence types; trace references both ways.
- **Challenge:** Challenge stale or contradictory evidence, different scope/environment, unverifiable source and invalid reuse; evidence existence alone is not proof of the claim. Distinguish direct reading, native measurement, reuse, inference, unknown and counterevidence.
- **Record:** Record exact evidence reference, proposition, applicability and reuse basis, limits or missing/contradictory evidence.

<a name="eci-v05"></a>

#### ECI-V05 — Admission and Required

- **Discover:** Start from independently required obligations and actual existing/new admission and authorization contracts. Trace origin/eligibility, inputs, rules, actual execution, coverage, admission, aggregation, decision and applicable postconditions.
- **Challenge:** Challenge skipped obligations, source/qualification mismatch and inflated proof: selection, caching, telemetry, Schema PASS and native success are not trusted admission. Check actual scenarios, including legitimate independent requirements and postconditions.
- **Record:** Record required set, evidence qualification, actual decision chain, missing or conflicting conditions and authorization limits; never equate diagnostic success with permission.

<a name="eci-v06"></a>

#### ECI-V06 — Report delivery

- **Discover:** Start from original result/report/evidence artifact and actual same-occurrence exit, then trace actual consumers and decisions back to that invocation, including existing and new delivery mechanisms.
- **Challenge:** Challenge incompleteness, interruption, absence, sealing failure, mismatched coverage and ambiguous multiple executions; preserve legitimate multiple executions. Do not rescan needlessly or substitute diagnostics for native exit.
- **Record:** Record original artifact/exit reference, delivery completeness, consumer and scope, failure/missing cases and remaining links.

<a name="eci-v07"></a>

#### ECI-V07 — Historical re-verification

- **Discover:** Start from actual original Finding, revision delta and previously applicable evidence, not a claimed resolution. Trace change → evidence of the original property → disposition; reverse each severity or status change to its basis.
- **Challenge:** Challenge recurring same-root defects, adjacent regressions, unsupported closure or disappearance, and needless repeated probes. Preserve identity and valid resolutions; explain actual change, contradiction or unique value for re-verification or regrading. Trace successive repairs against accumulated properties and actual regression coverage; verify changed and adjacent preserved behavior, not merely disappearance of the latest symptom.
- **Record:** Record carried/resolved/transferred obligations and actual basis, evidence applicability, new impacts and unclosed issues; reassess the mechanism when recurring defects warrant it.

<a name="eci-v08"></a>

#### ECI-V08 — Acceptance risk

- **Discover:** Start with actual current candidate, applicable verification, acceptance criteria, new properties and migration risk. Independently reconcile blockers, nonblocking handoffs and unknown scope; trace each proposed acceptance conclusion to evidence and authorization.
- **Challenge:** Challenge green CI as an acceptance shortcut, incomplete discovery, incomparable cost evidence and claims of adoption or permission. Where cumulative expansion or same-root failures undermine viability, compare continued revision with reuse/replacement or renewed implementation; distinguish recommendation from authorization.
- **Record:** Record actual coverage, engineering assessments, verified and missing proof, comparable cost facts, risk/owner and recommendation without deciding user-controlled actions.
