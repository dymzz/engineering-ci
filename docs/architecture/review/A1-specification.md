# A1 — Specification

**Start:** Original goals, adopted decisions, public responsibilities/contracts, native capabilities and acceptance criteria.

Derive expected properties and ownership before candidate explanations. Compare actual old/new responsibilities, interfaces, scope and evolution; challenge wrong premises, proposed contracts and feasible alternatives.

**Exit:** Account for goals, authorities, responsibilities, alternatives, properties and verification obligations examined; distinguish unresolved claims and missing discovery from engineering defects.

Use the [common working method](../eci-review-requirements.md#common-method) and the rule operations below. At exit save the actual batch and unfinished work; use [delivery](delivery.md) and [result format](result-format.md) only for recording/validation. Shared facts do not limit independent discovery.

<a name="specification-rules"></a>

<a name="eci-s01"></a>

#### ECI-S01 — Goals and scope

- **Discover:** Start with adopted goals, requirements, decisions and acceptance criteria, not the candidate summary. Trace each through design, implementation and acceptance, then trace changed or removed work back to a justified goal.
- **Challenge:** Challenge both omissions and unjustified expansion or contraction. Does the change deliver the original value, or merely solve a problem defined by the implementation? Reassess changed goals rather than treating them as authorized.
- **Record:** Record each affected goal, its authority, supporting implementation and acceptance relation, value/basis of scope changes, and undelivered or unexamined parts.

<a name="eci-s02"></a>

#### ECI-S02 — Authoritative contracts

- **Discover:** Start with adopted interfaces, decisions and actual consumers; compare the proposed upstream/downstream contracts and constraints. Trace consumer requirements back to providers and each provider change to affected consumers.
- **Challenge:** Challenge the claimed necessity of new contracts, incompatibilities and prerequisites. Distinguish actual interface/data/authorization dependencies from parallel tasks, Git stacks, file overlap and replacement; do not block without grounds. Identify the missing or existing capability, provider, consumer, independently deliverable slice and acceptance owner. Separate implementation prerequisites from later integration, shared evidence and merge order. Reassess interface and ownership when dependencies appear reciprocal.
- **Record:** Record the relevant authority and revision, conflict or compatibility, required migration and necessary versus incidental prerequisites, with remaining relationships.

<a name="eci-s03"></a>

#### ECI-S03 — Responsibility and reuse

- **Discover:** Start from each changed responsibility, independently locate its existing owner, public implementation, mature native capability and actual consumers. Compare baseline and candidate responsibility → component → interface → consumer, including moved and overlapping duties.
- **Challenge:** Compare the actual obligation and the candidate with viable new implementation, reuse, extension, restructuring and replacement. Evaluate functionality, cohesion, boundaries, integration, cost, benefits and migration by the same criteria. Establish concrete duplication, missing capability or other consequences with evidence rather than presupposing an architectural preference. Repeated same-root failures warrant reassessing the mechanism, not just its next patch.
- **Record:** Record the concrete public entry, its limitations, affected consumers, chosen alternative and evidence of necessity or duplication. Leave unlocated authority explicit.

<a name="eci-s04"></a>

#### ECI-S04 — Component boundaries

- **Discover:** Start with the actual components, interfaces and dependency edges in both revisions; trace providers to consumers and consumers to providers, including transitive edges and replacements. Compare with [current project architecture constraints](../../../AGENTS.md#architecture-and-ownership) and the original applicable contracts.
- **Challenge:** Challenge wrong ownership, reversed or indirect dependencies and adapters that hide a forbidden dependency. ECI owns CI/CD engineering verification, evidence and delivery; respect adopted native-tool responsibilities and forbid direct/transitive Vesryn/Workflow dependencies. Review proposed boundary changes independently and require formal adoption, not mere candidate text.
- **Record:** Record owners, authority, interface and direction for affected edges, actual conflicts, proposed changes and unobserved dependency scope.

<a name="eci-s05"></a>

#### ECI-S05 — Semantics and invariants

- **Discover:** Start with applicable existing and proposed contracts and derive their properties, preconditions, postconditions and invariants. Trace them to actual data/state transitions and observed behavior back to the governing property, including modified and new contracts. Establish the affected behavioral baseline: legitimate behavior to retain, existing defects to correct, and justified new or changed behavior. Include interactions with native defaults and other consumers. Preserve legitimate properties, not accidental implementation details or known defects.
- **Challenge:** Challenge consistency, completeness and verifiability with allowed and disallowed cases, conflicting requirements or missing semantics. Selection must not reduce independent required obligations; diagnostics/native computation do not constitute authorization/trusted reuse.
- **Record:** Record property, normative source, scope, expected and actual behavior, contradictions and gaps; distinguish a proposed requirement from an adopted one.

<a name="eci-s06"></a>

#### ECI-S06 — Tools and selection

- **Discover:** Start with the actual problem, constraints and pinned native tools; locate their documented or observed capabilities, version, limitations and existing integrations. Compare native reuse, justified extension and suitable alternatives against the same obligations.
- **Challenge:** Compare the candidate and feasible alternatives against actual native capabilities, constraints, functionality, cost and engineering benefit. Identify demonstrated needs and limitations, including existing mechanisms that no longer meet the goal. Reconsider the mechanism when repeated fixes or cost growth undermine its value. Do not defer reasonable design in the name of defense or equate minimal code with optimal design. Substantiate consequential repair recommendations (including earlier reviewer advice) against actual tool/version, interfaces and preserved properties through existing implementations, native capabilities or proportionate comparison/probes. A demonstrated defect does not prove a particular repair works; identify untested assumptions and recommend supported outcomes or feasible options.
- **Record:** Record native capability and version evidence, unmet requirements, feasible options, trade-offs and applicable measured benefit or unmeasured cost.

<a name="eci-s07"></a>

#### ECI-S07 — Delivery and acceptance

- **Discover:** Start with original and added properties and derive acceptance obligations and verification methods independently of submitted test lists. Trace property → obligation → actual delivery and claimed delivery back to its obligation.
- **Challenge:** Challenge whether implementation is wired, verified, adopted, authorized and beneficial; treat each separately. Find unique positive, negative and boundary proof, and unproven deliveries; passing old tests do not settle new properties.
- **Record:** Record acceptance criteria, actual state and evidence at each applicable layer, reuse basis, missing proof and owner; do not require unimplemented runtime evidence for design review.

<a name="eci-s08"></a>

#### ECI-S08 — History and safety

- **Discover:** Start with original problem, adopted decisions, previous Finding identities and actual revision history. Trace problem → revision/replacement → current contract, and resolution/severity claims back to changes and evidence.
- **Challenge:** Challenge stale versions, misleading navigation, altered normative strength, permission or secret exposure and trust changes. A prior decision is not current authority unless applicable; do not discard a known unresolved obligation or reopen a proved resolution without grounds.
- **Record:** Record source versions, safety/trust boundaries, historical Finding IDs, disposition and specific basis for severity changes, including new impacts and unknowns.
