# A3 — Behavior

**Start:** Actual entry points, events, execution paths, native tools, configuration and inputs, including existing, new and replaced entries.

Trace actual operation, scope, identity, prerequisites, native results, failure/absence, consumption, adoption and cost. Challenge untested material assumptions; distinguish source inference from native execution. Use targeted probes only where justified and authorized.

**Exit:** Account for entries/paths, properties and evidence levels; distinguish not executed, failed, missing result, inference and proven observation. Record unobserved paths and cost evidence; no benefit inferred merely from success.

Use the [common working method](../eci-review-requirements.md#common-method) and the rule operations below. At exit save the actual batch and unfinished work; use [delivery](delivery.md) and [result format](result-format.md) only for recording/validation. Shared facts do not limit independent discovery.

<a name="behavior-rules"></a>

<a name="eci-b01"></a>

#### ECI-B01 — Entries

- **Discover:** Start from actual execution/event entries, APIs, services, automation and external consumers, including added, replaced and removed entries. Trace each to actual behavior and reverse from shared implementation to other entry paths.
- **Challenge:** Challenge assumptions that one successful entry proves another, that a registered entry is used, or that removal has no caller. Examine distinct inputs, dispatch and behavior along affected entries. For multiple consumers of the same public input, compare interpretation, scope, failure behavior and reported identity on the same applicable input or Source. Determine whether the observable contract differs, including meaningful boundary cases.
- **Record:** Record entry, trigger/caller, actual path, behavior/evidence type and unexamined entries; share observations for common behavior without conflating distinct paths.

<a name="eci-b02"></a>

#### ECI-B02 — Selection and stages

- **Discover:** Start from actual triggers and independently required obligations. Follow selection, scheduling, execution, branches/combinations, stages and termination; reverse from skipped or run work to the obligation and decision reason.
- **Challenge:** Challenge lost scope, data/input prerequisites, incremental escalation, skips and non-applicability; examine new stages and branches themselves against actual pre/postconditions. Selection cannot silently remove independent obligations.
- **Record:** Record actual trigger, applicable obligations, decision and path, pre/postconditions, omissions and evidence of termination or non-applicability.

<a name="eci-b03"></a>

#### ECI-B03 — Inputs and native results

- **Discover:** Start with actual native invocation or source path for each applicable execution: arguments, environment, tool version, target identity, materialization/export, collection/reads, native inputs and outputs. Trace claimed target/result back to the actual inputs.
- **Challenge:** Challenge transformations, new input/output modes, option parsing and target substitutions that may produce plausible success for different work. Distinguish not started, failed, cancelled and missing result; source inference is not measured execution. Compare intended changes and legitimate baseline behavior on representative inputs, including native defaults. For isolated mechanism probes, identify differences from the supported public entry and reachability.
- **Record:** Record the actual binding, input/target and observed exit/result (or explicit inference), proof scope and any unavailable native observation.

<a name="eci-b04"></a>

#### ECI-B04 — Identity and timing

- **Discover:** Start from actual execution, event, resource and result identities and lifecycles, including new types. Follow correlation keys, parent/child and producer/consumer edges, timing, retries, concurrency, cancellation and legitimate multiple occurrences.
- **Challenge:** Challenge mismatched occurrence, stale or reordered results and conflicting identity boundaries; identical revision/Plan or latest file/time alone cannot prove same occurrence. Do not reject legitimate multiple occurrences.
- **Record:** Record actual correlation and lifecycle facts, missing links, ambiguity and any unobserved execution ordering.

<a name="eci-b05"></a>

#### ECI-B05 — Data/result closure

- **Discover:** Start from execution → same-occurrence native result → report/data/artifact → actual use and decision; trace each consumer back to the originating execution and data prerequisites, including new result/consumption mechanisms.
- **Challenge:** Challenge stale caches, failed/partial output, transport/recovery loss, substituted results and missing downstream artifacts. Reports do not recompute; native caching is not trusted admission, and trusted reuse must preserve required downstream artifacts.
- **Record:** Record actual producer/result/consumer chain, identity and failure behavior, cache/reuse basis and missing or unverified links.

<a name="eci-b06"></a>

#### ECI-B06 — Permissions and failure

- **Discover:** Start from actual execution and handoff boundaries; locate identity, permission, credential/secret, source validation and error propagation authorities, including new trust boundaries.
- **Challenge:** Challenge false success, swallowed error, unauthorized source or action and improper denial of legitimate consumers or independent executions. Diagnostics or format success grant neither required decisions nor publication rights. Judge failures by applicable obligation, trigger, consequence, scope and recovery, not synthetic outcome labels alone. Decisive source contradictions may suffice; mechanism probes establish their demonstrated conditions. Distinguish product violations, plausible risks and missing review proof.
- **Record:** Record boundary, authorized scope, actual success/failure propagation and source/credential evidence without exposing secrets, plus unresolved trust or failure behavior.

<a name="eci-b07"></a>

#### ECI-B07 — Actual adoption

- **Discover:** Start with actual existing and new capabilities, tools and rules; trace registration/installation → implementation/configuration → wiring/enablement → actual invocation/execution → evidence, then reverse claimed adoption to real use.
- **Challenge:** Challenge claims based on installation, configuration, help output, generated plans or another entry alone. Distinguish default, explicit and incremental adoption; do not impose unrelated performance prerequisites.
- **Record:** Record applicable entry and scope, actual adoption layer reached, direct evidence and remaining implementation, wiring, invocation or acceptance obligations.

<a name="eci-b08"></a>

#### ECI-B08 — Resource cost

- **Discover:** Start from actual resources and control/data paths: computation, I/O, process/concurrency, transfers, external calls and caches. Trace repeated work back to its purpose, inputs, consumers and proof obligations.
- **Challenge:** Challenge whether work can be avoided, reused or shared without losing unique proof, including new mechanisms and cumulative revision costs. Compare relevant alternatives; separate wall-clock, aggregate, stage and parallel time. Measurement wiring is not optimization.
- **Record:** Record observed operations, cost attribution and applicable comparable measurements; distinguish unmeasured estimates from benefits. Preserve obligations and identify cost unknowns, not gratuitous full runs.
