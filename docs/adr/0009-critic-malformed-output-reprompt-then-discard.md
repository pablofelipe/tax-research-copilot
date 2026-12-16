# ADR-0009: Critic Conflict Detection — Re-prompt Once, Then Discard Invalid Groups

## Status

Accepted

## Context

ADR-0008 left one class of failure out of its retry layer on purpose: malformed LLM output (`PlannerError`, `ResearcherError`, `CriticError`). It tracked re-prompting as an open question, with a specific concern: a re-prompt is a full billable call, it is non-deterministic, and it can hide a prompt defect behind a later lucky success.

The question is no longer hypothetical. A local end-to-end run on 2026-12-16 (Llama 3.1 8B on CPU, LC 214/2025 indexed as 847 chunks) went through `plan` and `research` and then failed in `critique` after 724 s. The whole run was lost, and no audit record was written, because ADR-0004 does not record aborted runs:

```
CriticError: critic LLM conflict group is invalid:
{'topic': 'Serviços incluídos na base de cálculo do IBS', 'indices': [2], 'resolution_note': None}
```

The model returned a "conflict" with one position. `DisputedPosition` rightly rejects that, because a disagreement needs at least two sides. `Critic.detect_conflicts` then raises for the whole response, so one bad group discards every valid group next to it and the run's research is thrown away with them.

Three things make this specific to conflict detection, as opposed to every LLM call in the graph:

- **The conflict list is a secondary result.** The sub-answers, which carry the citations, already exist when `critique` runs. A missing conflict group lowers how trustworthy the report is, but leaves it a valid report. A missing plan or a missing sub-answer is a different case: there is nothing to report without them.
- **The output is a list of independent groups.** One invalid group can be separated from the valid ones, which is not true of a single verdict object.
- **Silently dropping a conflict contradicts this project's thesis.** Detecting disagreement between sources, rather than picking one quietly, is why the graph exists (ADR-0001). Any "discard" has to stay visible and must not reduce scrutiny.

The prompt also contributes to the defect. `_CONFLICT_SYSTEM_INSTRUCTION` asks for `"indices": [int, ...]` without saying that a group needs at least two distinct sub-answers.

## Decision

### 1. Fix the prompt first

`_CONFLICT_SYSTEM_INSTRUCTION` states that each group must reference at least two distinct sub-answer indices that disagree with each other, and that a topic with one position is not a conflict. This is the zero-cost rung: it addresses the cause, while the rest of this decision handles what still gets through.

### 2. Validate each group independently, with explicit rules

A conflict group is invalid if any of the following holds:

- it is not an object with `topic` and `indices`;
- `indices` contains a non-integer or an out-of-range index;
- `indices` has fewer than two **distinct** values (`[2]` and `[2, 2]` are both rejected; today `[2, 2]` passes because only the list length is checked);
- `DisputedPosition` construction fails.

Validation produces a list of valid `DisputedPosition` objects and a list of rejections, each with the group's topic (when present) and the reason. It never raises for a single bad group.

### 3. Re-prompt once, with the validation errors

If the response is not a JSON array, or if any group is invalid, the Critic makes **one** more call. It uses the same system instruction, and the prompt adds the previous response and the list of rejection reasons, asking for a corrected full array. `LLMPort.generate(system, prompt)` stays single-turn; no port change is needed.

- At most one re-prompt (two calls in total), because each call on local CPU inference takes minutes, and a model that fails twice on the same input is unlikely to do better on a third attempt.
- Each call goes through `RetryingLLM` as usual, so transport retries and the per-call deadline from ADR-0008 apply to each of the two calls independently. In the worst case, conflict detection therefore takes two call deadlines.

### 4. Then discard, but visibly and conservatively

After the re-prompt:

- **Valid groups are kept**, invalid ones are discarded with their reasons.
- **If the response is still not a JSON array**, every group is discarded: `disputed_positions` is empty and one discard is recorded for the whole response.
- **A discard always forces human review.** The Evaluator already forces review when `disputed_positions` is non-empty (ADR-0002); it now also forces review when the Critic discarded anything. A report whose conflict check is incomplete is never delivered automatically. This answers ADR-0008's concern directly: a defect can no longer pass as a clean, high-confidence result, because the worst outcome of discarding is a human looking at the run.
- A successful re-prompt with no discards does **not** force review. The output that is finally used passed every validation rule, and the re-prompt itself stays visible (below).

### 5. Visibility: state, trace, and audit

- `GraphState` gains `critic_discards: list[CriticDiscard]` (`topic: str | None`, `reason: str`) and `critic_reprompted: bool`. The human-review interrupt payload includes both, so the reviewer sees what was dropped and why.
- The `critique` node span gets a `critic.reprompt` event when the second call happens, and one `critic.discard` event per discarded group (ADR-0005).
- The audit record (ADR-0004) gains `critic_reprompted` and `critic_discards`, through a new migration `0003` adding `critic_reprompted BOOLEAN NOT NULL DEFAULT FALSE` and `critic_discards JSONB NOT NULL DEFAULT '[]'` to `audit_log`. Because runs that previously crashed now complete, these runs reach the audit trail for the first time, and how often the Critic needed correction becomes queryable instead of anecdotal.

### Scope

Only `Critic.detect_conflicts`. The other malformed-output errors stay as they are:

- `PlannerError` and `ResearcherError`: discarding is not a meaningful fallback (no plan, or a sub-question with no answer), so this decision does not transfer. Re-prompting alone could, but it should be decided against its own failure evidence.
- `Critic.verify`: not called anywhere in the graph today, so changing it would be speculative.

## Consequences

**Positive**

- One malformed group no longer throws away a run of more than ten minutes along with its valid conflict groups.
- The cheapest fix (the prompt) is applied first, and each later step is bounded: one extra call, then a discard that forces human review.
- Correction becomes measurable: re-prompt and discard counts are in the trace and in the audit trail, so a prompt regression shows up as a rising rate instead of as an occasional lucky success.
- Distinct-index validation closes a gap where `[i, i]` was accepted as a disagreement of a sub-answer with itself.

**Negative**

- Up to one extra billable LLM call per run, and up to twice the conflict-detection latency, when the first response is invalid.
- More runs go to human review: every run with a discard does, including ones where the discarded group was simply noise (a "conflict" with one side). That is the intended trade-off — false escalation is cheaper than a hidden disagreement — but it adds reviewer load.
- `GraphState`, the interrupt payload, `AuditRecord`, and `audit_log` all change shape. Existing checkpoints and audit rows remain readable (new fields have defaults), but the audit table needs migration `0003` applied.

## Alternatives Considered

- **Discard without re-prompting:** cheaper, but gives up a correction that is likely to work for this kind of error (a clear, mechanical rule violation that can be described in the follow-up prompt), and sends every such run straight to human review.
- **Re-prompt without discarding (raise after the second failure):** keeps the current behavior of losing the entire run, valid groups included, whenever the model fails twice.
- **Repair the group locally** (e.g., treat `[2]` as "no conflict" and drop it without recording anything): silent, and it decides on the model's behalf that the conflict was not real. That is exactly the kind of quiet choice this project exists to avoid.
- **LangGraph node-level `RetryPolicy` on `critique`:** re-runs the node with the same prompt and no feedback about what was wrong, and cannot keep the valid groups from the first attempt. ADR-0008 already reserved node-level retry for a future correction loop.
- **Structured output / JSON-schema-constrained decoding** (Ollama `format`, Groq JSON mode): would remove "not valid JSON" failures, but cannot express "at least two distinct indices that disagree", which is the failure actually observed. Worth adopting separately as a cost-free rung for syntax errors; it does not replace this decision.

## Open Questions Tracked for Future ADRs

- Measuring the effect on the evaluation dataset: re-prompt rate, discard rate, and whether groundedness changes. Today the evidence is one observed failure; the audit columns added here are what make that measurement possible.
- Re-prompting for `PlannerError` and `ResearcherError`, decided against their own observed failures.
- Constrained JSON decoding at the adapter level, for both providers.
