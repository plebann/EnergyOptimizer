# Evening Sell Copilot Follow-up Design

## Intent

Resolve the three new Copilot findings on PR #158 while preserving the approved
Evening Sell timing, Running From Grid price gate, and charge-completion SOC
ownership rules.

## Selected approach

Apply the smallest changes to the existing session and restore paths. The shared
restore operation will validate the captured executing-hour end under the same
per-entry lock that consumes the restore. A failed Running From Grid gate will use
the existing expiration-aware decision path instead of immediately stopping any
active sale. When an Evening Sell checkpoint is updated, remove only the legacy
`skip_prog_soc` flag; retain the explicit charge-completion ownership marker and the
current completion-time check.

## Alternatives considered

1. **Small changes to existing paths (selected):** retains current orchestration and
   lock ownership, adding only identity revalidation and the missing expiration-aware
   gate path. Lowest regression risk.
2. **Centralize all session termination in a new service operation:** offers one
   canonical lifecycle API, but changes more call sites and broadens the concurrency
   refactor beyond these findings.

## Required behavior

- An expiry-triggered restore must compare the expected `sell_window_end` against the
  current restore record while holding the shared per-entry lock. If another sell
  advanced the session, the stale expiry must not consume it or report it as restored.
- A Running From Grid price rejection during the active executing hour must return
  no-action without restoring inverter state. Once that hour has ended, the existing
  session restore path may restore the old settings.
- An updated Evening Sell record must not carry forward legacy `skip_prog_soc=True`.
  Preserve the existing `completion_owns_prog_soc` lifecycle: retain the marker when
  preserving that ownership, and clear it only when the existing rebase logic captures
  the completed SOC as the new baseline. Otherwise the restore handler uses the actual
  pending completion time to decide whether to write the Program SOC.

## Constraints and non-goals

- Keep all identity checks, due checks, and restore consumption inside one lock
  acquisition; do not broaden lock scope around unrelated sell evaluation.
- Preserve restore outcomes, inverter writes, checkpoint persistence order, and all
  Morning Sell/Running From Grid behavior.
- Do not suppress Copilot/Sonar findings or alter their review threads without the
  user's separate instruction.

## Verification

- Add regression tests for stale expiry after a concurrent session advance, a manual
  mid-hour Running From Grid rejection, and removing the legacy SOC-skip flag while
  preserving completion ownership.
- Run focused tests and `./scripts/check.sh`.
- Push the verified fix to PR #158 and inspect the resulting checks/review feedback.
