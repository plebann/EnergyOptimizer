# SonarCloud Issues Cleanup Design

## Intent

Resolve the four open SonarCloud issues on PR #158 without changing Evening Sell,
restore, scheduler, or inverter-control behavior.

## Goals

- Reduce the cognitive complexity of `ActionScheduler.stop`,
  `_async_handle_sell_restore_locked`, and
  `async_reconcile_sell_restore_checkpoint` below Sonar's configured threshold.
- Remove the no-op `async` warning from the default declined-sell hook while
  retaining the asynchronous Evening Sell override.
- Preserve restore ordering, per-entry lock scope, stale-work guards, and listener
  cancellation semantics.

## Non-goals

- Changing the Sonar quality profile or suppressing the reported rules.
- Changing user-visible behavior or the Evening Sell decision rules.
- Posting review replies, resolving threads, committing, or pushing without separate
  authorization.

## Approaches

1. **Behavior-preserving extraction (selected):** extract focused private helpers for
   scheduler cleanup and restore/checkpoint branches. Represent the default declined
   hook as a synchronous method returning `None | Awaitable[DecisionOutcome | None]`;
   the Evening Sell override remains async, and the shared caller awaits only when a
   result is present. This addresses all four issues without artificial awaits.
2. Keep the default hook async and mark the Sonar issue as intentional. This minimizes
   changes but leaves one issue open.
3. Suppress or weaken Sonar rules. This hides the findings instead of reducing the
   complexity and is not selected.

## Constraints

- Keep the shared per-entry lock around checkpoint validation, persistence, and due
  restore execution.
- Preserve generation and executing-hour checks before mutating a checkpoint.
- Preserve restore step ordering and behavior for both regulator kinds and legacy
  restore payloads.
- Preserve cancellation of every registered listener and task during scheduler stop.
- Use existing tests and add focused tests where the changed hook or extracted helper
  introduces an uncovered contract.

## Verification

- Run targeted tests for sell restoration, scheduled actions, and declined-sell paths.
- Run `./scripts/check.sh` in WSL.
- Confirm a fresh SonarCloud PR analysis reports zero open issues; a passing quality
  gate alone is not sufficient.
