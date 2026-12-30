---
name: ams-judge
description: >-
  Run an Agent Management Science (AMS) independent cross-family judge and
  counterfactual verification pass after implementation, refactoring, bugfixing,
  or visual eyecheck. Keeps evaluation separate from generation, reruns decisive
  checks raw, and tests at least one counterfactual to prevent superstitious
  learning and symptom-overfitting.
---

# AMS Independent Judge & Counterfactual Audit

Grounded in Agent Management Science (Lattimer, Chong, Nandi, Shi et al., ASRI 2026):
78% of unchecked candidate edits fail re-evaluation because they overfit the observed
symptom; keeping an independent verifier separate from the builder and running a single
counterfactual cuts undetected wrong edits in half (52.5% → 27.5%).

## When to use
- After any multi-file `build` merge, subtle bugfix, refactor, or optimization.
- After visual/UI/shader work (`eyecheck`), using the model `cent-orc route eyecheck` gives (`--dense` for a dense screen) after `$0` `cent-orc sys1` pre-filtering.
- Never skip review and never let the builder self-judge its own work.

## Step 1: Pick the independent judge (cross-family & Neon-quota-safe)
Call `orchestrator_capabilities` once per thread when available. Then let the router pick a fresh judge, with its model, effort, access and quota fallback:

```bash
cent-orc route judge_static --author <families>   # reads the diff
cent-orc route judge_test --author <families>     # runs the tests
```

`<families>` is every model family that wrote part of the change, the lead's own edits included, with commas between them: `anthropic` (Claude), `openai` (GPT) or `gemini`. Without it the route is `BLOCKED`, because the judge could turn out to be the author's own model. If every other family is out, ask the owner about a judge from an author's family; once they agree, add `--allow-same-family`.

Pass the same families to `delegate_spawn` as `judge_of`. It asks the judge for a `VERDICT:` line, and stops after three reviews of one chat's work in a repo until the owner agrees to more (`confirm_review=true`). `none given` as a verdict is not a pass: read the answer.

**A judge from the author's family** is refused until the owner says yes to it (`confirm_same_family=true`, separate from `confirm_review` and good for that one judge). Say why you want it, such as the other families' quota. Its result is marked `same_family`: report it as a weaker check. Such a judge gets a fresh context and is asked to judge one criterion at a time, because that much has some support:
- Models from one company tend to make [the same mistakes](https://arxiv.org/abs/2506.07962), though strong models from different companies overlap too.
- Different personas on one model [still fail together](https://arxiv.org/abs/2608.00243), so don't count on a "skeptic" prompt.
- Judging one criterion at a time cut self-preference by [about a third](https://arxiv.org/abs/2604.22891) when comparing two answers. Nobody has shown this for finding bugs.
- A fresh session beat a second look in the same one, but [not reliably a first look](https://arxiv.org/abs/2603.12123).

What a model can't talk itself out of is a test that fails, so prefer `judge_test` here.

**Read first, run second.** Start with a `judge_static` review of the diff: it takes minutes. Fix what it finds, then spend one `judge_test` on the fixed version. In a trial on 2026-12-23 (8 bugs hidden in a 200-line change), one judge from each family, at `high`, found all 8 by reading, in about 80 seconds, plus real bugs nobody had planted. A game or a UI still needs the run: reading can't see how it plays.

> **Tern `access="read"` caveat:** In Tern, `access="read"` is for static/diff inspection only across every provider (`agy` plan mode aborts on non-git commands, Claude `dontAsk` denies test/shell runs, and Codex `read-only` blocks temp-file writes). For a test-verifying `ams-judge`, either commit the work and spawn what `cent-orc route judge_test` gives (`access="write", worktree=true`), or run the decisive checks on the host and supply the raw captured output inline in the prompt (or saved inside the delegate's `cwd`) to the read-only judge.

## Step 2: Brief the judge without anchoring
Every judge delegation brief (`delegate_spawn`) MUST:
1. Give the exact repo path, diff command (`git diff` or commit range), and exact verify/test command.
2. **Exclude the builder's self-congratulatory narrative and the team's `NOTES`.** Give only the objective goal, acceptance criteria, and owner taste rules. Spawn with `judge_of`, which also keeps the notes away.
3. Require the judge to:
   - **Read the raw diff** (or raw screenshots) directly,
   - **Rerun the decisive checks raw** (don't trust claimed test results). Start a slow suite once, in the background, and read the diff meanwhile; for counterfactuals run only the tests they touch,
   - **Design and test (or rigorously trace) at least ONE counterfactual:**
     *"Pick one passing case, flip one assumption/input/boundary while holding everything else fixed — does the fix still hold, or did it only accidentally satisfy the observed case?"*
   - Report findings by severity (`blocker` / `real-risk` / `nit`) and end with one verdict, as `VERDICT: ...` on its own line: **`PASS`**, **`REVISE`** (specific fixes), or **`BACKTRACK`** (approach is in a bad idea basin; name the broken assumption).

## Step 3: Act on the verdict
- **`PASS`**: summarize the counterfactual verified and hand back to the owner with how to see/hear the result.
- **`REVISE`**:
  - Route routine repairs with `cent-orc route build`. Escalate with `cent-orc route complex` for tricky slices, two failed slices, frontier bugs with an unknown cause, or an explicit owner request. Neon can fix a one- or two-line issue in a file it already owns.
  - Re-run checks; only re-judge with a **fresh** judge delegation (`delegate_spawn`) if the repair was substantial. To have small fixes checked, `delegate_send` to the same judge is quicker. Either counts as a review.
- **`BACKTRACK`**: revert to the last clean commit, explicitly challenge the named broken assumption, and re-enter exploration (`ams-debate`) or escalate to the Partner named in the dispatch header.
