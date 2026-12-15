# The crew records: storage, channel, scores, feedback, entropy

Design for the owner's v1.2 requirements ([REQUIREMENTS.md](REQUIREMENTS.md), "v1.2 owner requirements"). The owner's words are quoted there; this page says how each one is built. Everything here keeps to the rules of governor mode: Trefoil never stops, pauses or kills a process it did not start, reads no vendor token, and sends nothing anywhere.

All five records are append-only JSON-lines files in the state directory (`.trefoil/`), one object per line, like `governor.jsonl`. A line that cannot be read is skipped and counted, never repaired. `wiring.FinishedTasks` calls `crewhooks.finished` once for each finished governed task (run mode only); a record that cannot be written becomes a note on the outcome and never changes the outcome.

## 1. Releasing storage

**What the owner asked.** When the first version is rejected and the second one satisfies him, the first can be deleted so it stops taking space. That is his example; the rule built from it is general.

**The rule.** A *work* is anything tried more than once: a card, a task folder, an asset. Each try is a *version* with the paths it produced. The owner gives each version a verdict. A version is **reclaimable** when it is `rejected` and another version of the same work is `accepted`. A version with no verdict is never touched, whatever its age, and neither is the accepted one.

**Records.** `.trefoil/versions.jsonl` holds three events: `version` (work, number, paths, lane, model, task), `verdict` (accepted or rejected, by whom, why; a later verdict replaces the earlier) and `reclaimed` (what was removed, how many bytes, what failed).

**How versions get there.**

- By hand or from a script: `trefoil version add WORK PATH... [--lane L --model M --task T --note N]`. Every path must exist.
- From governor mode: a run that writes `OUTPUTS.txt` in its task folder (one produced path per line, relative to the folder or absolute, `#` for comments) is recorded as the next version of its work when it finishes. The work's name is the card's `work`, else its `id`, else the task folder. An `OUTPUTS.txt` older than the task's start is ignored.

**Commands.**

| Command | What it does |
| --- | --- |
| `trefoil version list [WORK] [--json]` | versions, verdicts, which are reclaimable |
| `trefoil version accept WORK [N] [--why ...]` | the owner is satisfied with version N (default: the latest) |
| `trefoil version reject WORK [N] [--why ...]` | the owner rejects it |
| `trefoil reclaim [--work WORK] [--json]` | lists what can go and how much space it holds; removes nothing |
| `trefoil reclaim --apply` | deletes the listed paths for good, after the confirmation |
| `trefoil reclaim --trash` | moves them under `trash_dir` instead; the space is freed by `--purge` |
| `trefoil reclaim --purge` | deletes trash batches older than `trash_days` |

**Settings.**

```toml
[reclaim]
on_accept = "plan"      # plan (list only) | delete | trash | off: what `version accept` goes on to do
confirm = "terminal"    # terminal (a one-time code typed by the owner) | none
roots = ["."]           # only paths under these folders can ever be removed
protect = ["*.psd"]     # glob patterns never removed
trash_dir = ""          # default: .trefoil/trash
trash_days = 7
```

**What guards a removal.** Deleting is the one thing in Trefoil that cannot be undone, so every guard defaults to the safe side.

1. Nothing is removed by default. `version accept` and `reclaim` list; removal needs `--apply`, `--trash` or the owner's `on_accept` setting.
2. Removal waits for a one-time code typed at an interactive terminal (the pattern of `power full`, D40). An agent's shell or a script cannot pass it. `confirm = "none"` is the owner's opt-in to unattended removal.
3. Only paths recorded for a reclaimable version are candidates. Nothing is found by pattern or by age.
4. A path is kept, with the reason shown, when it is: outside `roots`; the project root or a folder that holds a root; the state directory or `trefoil.toml`; a git repository or part of one; matched by `protect`; shared with any version that is kept (the accepted one, or one with no verdict), in either direction; a link, or reached through one. Links inside a removed folder are removed as links; what they point at is not touched.
5. Each path is checked again right before it goes, against the ledger as it is then. A verdict changed in between stops the removal.
6. One failed removal (a file in use) is reported and the rest goes on; the exit code is 1.

**Not built.** No removal by age or size alone; no automatic verdict (the request screen of section 8.12 of [GOVERNOR.md](GOVERNOR.md) informs the owner, it does not accept for him); nothing outside the machine (cloud copies, remote caches).
