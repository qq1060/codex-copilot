# Lane A — Read-Only Code & Plan Review

Use Codex as an adversarial reviewer while keeping **all code authoring and final architectural judgment** with yourself.

## 1. Invocation Patterns

Always lock Codex into read-only mode so it can never modify repository files.

### Custom Scoped Review (Preferred — enforces anti-overengineering contract)

Write the review prompt to a temporary file and run `--mode exec` with `-s read-only`:

```bash
python3 scripts/codex_runner.py \
  --mode exec \
  --cwd /absolute/path/to/repo \
  --prompt-file /tmp/codex-review-prompt.txt \
  --output-last-message /tmp/codex-review-findings.txt \
  -- \
  -s read-only \
  -c model_reasoning_effort='"high"'
```

### Native Diff Review (Quick uncommitted / branch check)

```bash
python3 scripts/codex_runner.py \
  --mode review \
  --cwd /absolute/path/to/repo \
  -- \
  --uncommitted \
  -c sandbox_mode='"read-only"'
```

## 2. Anti-Overengineering Review Prompt Template

Adapt this template when writing `/tmp/codex-review-prompt.txt` so Codex focuses on real failure modes instead of proposing bloat:

```text
Review <DIFF_SCOPE_OR_PLAN_PATH> in this repository strictly in read-only mode.
Do not edit files, commit, push, or start services.

Report ONLY concrete, reproducible engineering issues in these categories:
1. Logic, state-machine, or numerical correctness bugs
2. Concurrency, memory, lifecycle, or resource-leak hazards
3. API/CLI contract breaks or silent behavior regressions
4. Real performance regressions on hot paths
5. Critical missing test coverage for changed behavior

Explicitly DO NOT suggest:
- Speculative abstractions, interfaces, factories, or generalization for hypothetical future use cases
- Redundant defensive checks, null guards, or broad try/except fallbacks for invariants already guaranteed by callers
- Cosmetic naming/style preferences that match existing project conventions

For each finding, return:
- [Severity: P0/P1/P2] `path/to/file:line`
- Concrete trigger scenario (exact inputs/state that cause failure)
- Minimal fix (fewest lines/concepts needed)

If no actionable issues exist, state `NO_FINDINGS` and list any unverified runtime assumptions in 1-3 bullets.
```

## 3. Primary Agent Triage & Adjudication Protocol

Never blindly apply Codex's suggestions. Verify every finding against the actual codebase or runtime and classify each item into one of three buckets:

1. **Accept**: Verified real bug or missing guard on an untrusted boundary. Implement the clean fix yourself.
2. **Simplify**: The underlying bug/risk is real, but Codex's proposed fix introduces unnecessary abstraction or defensive clutter. Fix the root issue using the simplest idiom matching the repo.
3. **Reject**: False positive contradicted by source/runtime facts, or overengineering / redundant defensive coding violating YAGNI. Keep the code clean and note the one-line code evidence for rejection.

When reporting back to the user after a Codex review, present a concise adjudication summary (Accepted / Simplified / Rejected with brief reasons) rather than dumping Codex's raw prose.

## 4. Convergence Rule

- Run targeted tests yourself after applying Accepted/Simplified fixes.
- Use `--mode resume --session-id <THREAD_ID>` at most **once** for non-trivial fixes to verify the updated diff; explicitly tell Codex which prior suggestions were intentionally rejected so it does not repeat them.
