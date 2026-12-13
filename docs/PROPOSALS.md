# Proposals

Ideas and suggested changes to the requirements go here, one per section, with the reason.

## P1. Assign outcomes, model profiles and domain packs to a milestone

**Observed.** "Core concepts" says v1 records outcomes per lane, role and task type (section 2), has model profiles (section 2), and "ships the pack mechanism and one example pack" (section 9). None of the three appears in the M1 to M4 list or in the v1 definition of done.

**What was done meanwhile.** Outcome recording is part of M1, because it is one table written by the runner. Model profiles and domain packs are not built; they are listed under "Not done" in `STATUS.md`.

**Proposal.** Add outcomes to M1 explicitly. Add model profiles to M2 (they are rules with a reason, a check and an expiry, which is what the hygiene check already reasons about). Add the pack mechanism and the example pack as M5, after the canary analyzer, since a pack bundles tools (M3) and canary tasks (M4).

## P2. Add `task_type` to the task card field list

**Observed.** Outcomes are recorded "per lane, role and task type", but the card has no task type.

**What was done meanwhile.** Cards accept an optional `task_type` (default `general`). See D9.

**Proposal.** List `task_type` in the card definition, and decide whether it is free text or a configured vocabulary (routing suggestions after v1 will work better with a fixed vocabulary).

## P3. Define the unit of a quota window

**Observed.** "Don't start a long job that is likely to hit the limit" needs a unit for the limit and a size for the job. Vendors count messages or tokens with changing rules, and no official CLI is known to print remaining quota in a documented non-interactive way.

**What was done meanwhile.** Windows are budgeted in minutes of agent wall-clock time that Trefoil itself spent (`budget_minutes`), and a card's `quota.max_minutes` is its size estimate. `AgentAdapter.read_usage()` exists for real figures and returns nothing in v1. See D6.

**Proposal.** Confirm minutes as the v1 unit, or name the official command per vendor that Trefoil may call to read usage. Until one is named, "where a vendor's official CLI exposes usage, read it that way" cannot be implemented without guessing at undocumented output.

## P4. Let a card state what a job needs

**Observed.** The hardware guard must predict whether starting a job "would push past configured thresholds", but a card only has a resource class.

**What was done meanwhile.** Config holds one estimate per resource class (`hardware.estimates`). See D5.

**Proposal.** Allow an optional `needs:` block on the card (`gpu_vram_mb`, `ram_mb`) that overrides the class estimate. A 4 GB image model and a 20 GB local LLM are both `gpu-heavy` but should not be admitted under the same assumption.

## P5. A Windows CI job as standing evidence

**Observed.** The definition of done says `uv run pytest` passes on Windows 11 with no GPU and no vendor CLIs. Development sessions for AI agents often run on Linux, so that claim cannot be checked there.

**What was done meanwhile.** Nothing was added to the repository; code avoids POSIX-only APIs and the tests avoid POSIX-only assumptions.

**Proposal.** Add a GitHub Actions workflow that runs `uv run pytest` on `windows-latest` (and `ubuntu-latest`). Hosted runners have no GPU and no vendor CLIs, which is exactly the condition in the definition of done. Not added because it is not in the requirements and it changes how the repository behaves on push.

## P6. Name the official CLI for the third lane

**Observed.** The requirements say "Gemini CLI or Antigravity CLI".

**What was done meanwhile.** The `gemini` adapter targets Gemini CLI (`gemini`), and any lane's command can be overridden in config.

**Proposal.** State which one is the default for v1, and whether Antigravity CLI should get its own adapter.

## P7. An explicit priority on task cards

**Observed.** "Fill leftover quota with low-priority jobs" implies a priority, but cards have no such field.

**What was done meanwhile.** `quota.window_policy: backfill` marks a job as leftover-filler. Other jobs run in submit order.

**Proposal.** Decide whether a general `priority` field is wanted, or whether `backfill` is enough for v1.

## P8. Say which thresholds stop which jobs

**Observed.** "Don't admit new jobs when VRAM, RAM or GPU temperature would go past configured thresholds" does not say whether a hot GPU should also stop a `light` job that never touches the GPU.

**What was done meanwhile.** The sentence is read literally: while any threshold is crossed, no new job of any class is admitted, and the hold reason names the reading.

**Proposal.** Decide whether VRAM and GPU temperature should only hold `gpu-heavy` jobs (and RAM hold everything), so a cooling GPU does not stop text-only work.

## P9. Define "no longer needed by newer models"

**Observed.** The registry should flag tools "no longer needed by newer models", but nothing says how a newer model is recognised or what counts as not needing a tool.

**What was done meanwhile.** `trefoil tools review` flags a tool as `superseded` when the model that first appears latest in the mined transcripts has at least `superseded_min_sessions` sessions (default 5) and never ran the tool's sequence. It only flags.

**Proposal.** Confirm this reading, or name the signal to use instead (for example a model release list in config, or the tool's own usage dropping after a model change).

## P10. Decide whether Trefoil should register its MCP server with the CLIs

**Observed.** The server must be "usable by all three CLIs", but each CLI keeps MCP servers in its own settings file and the requirements do not say whether Trefoil may edit those.

**What was done meanwhile.** `trefoil mcp config` prints the server entry; the user adds it to each CLI.

**Proposal.** If automatic registration is wanted, say so and name the supported way per CLI, so Trefoil only ever calls documented commands.

## P11. Let mined sequences include shell constructs and failed steps

**Observed.** Real sessions are full of `cd dir && command`, pipes into `head`, and test runs that fail before they pass. Tools run without a shell, so none of these are mined today.

**What was done meanwhile.** Such commands end the sequence they sit in (see D22).

**Proposal.** Decide whether v1.x should split simple `a && b` chains into steps and treat `cd` as a per-step working directory, and whether a sequence that ends in a failing test run should still become a tool.

## P12. Confirm the canary task set and where recorded settings come from

**Observed.** The requirements name one canary task as an example and ask to "record the model identifier and settings", but the official CLIs do not report sampling settings, and not always the exact model identifier.

**What was done meanwhile.** Two more tasks were added in the same style (see D29). `canary run` records the lane, the adapter, the sample count and the model identifier from `--model` or the lane's configured model (`unknown` otherwise); `canary score` records whatever `model` and `settings` the answers file states.

**Proposal.** Confirm or replace the two added tasks, and say whether the model identifier should be read from the CLI's own output where the CLI offers it.

