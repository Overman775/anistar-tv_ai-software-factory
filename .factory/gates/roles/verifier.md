# Verifier completion gates

- The conclusion identifies the assigned task and current snapshot. For an
  assignment with Review, it uses the exact pinned `COMPLETE / APPROVE` report
  version and its underlying evidence.
- Every applicable obligation has current evidence, a recorded task-scoped DoD
  waiver or an explicit owner decision on the remaining evidence gap.
- Evidence establishes the full requested result at the intended entry point,
  including dependencies or links between steps when required by the task.
  A passing check establishes only the behavior it observes.
- Confirmed mismatches return to the author through the coordinator. Open
  evidence is recorded with the specific criterion and next action. An
  unresolved mandatory criterion prevents a positive conclusion.
- The coordinator checks the Verifier conclusion against the current snapshot
  and, when present, the pinned Review report before closing via `accept`.
