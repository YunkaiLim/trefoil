# Executor preflight

The executor writes `PREFLIGHT.md` in the task folder after reading the brief and before its first edit. It is a record for the reviewer, not a plan waiting for approval. When the verdict is `go`, the executor starts the work in the same run.

## When and how long

- Write it after reading the brief. Until the file exists, use read-only actions only.
- Spend about 5% of the time box on it, or about ten tool calls, whichever is less. Stop gathering once you can name the files you will change and the checks you will run.
- Keep it to 20 lines or fewer.

## Format

```markdown
# Preflight
Brief: <id and version, if the brief has them>
## Understood
<The goal in your own words. The Done checks you will run, with the result you expect and what they show now.>
## Risks
- "<quoted line from the brief>" vs <evidence: file:line, or a command and its output> -> my reading: <...>
## Missing
- <a missing input, access or tool>, or none
## Plan
1. <step>
2. <step>
## Verdict
go
```

The verdict is `go` or `blocked: <trigger>: <why>`. You can also write each part as a `Label: text` line, for example `Verdict: go`. Write `none` under Risks or Missing when there is nothing to report. `trefoil.preflight.parse_preflight` reads the file and lists every part that is missing or empty.

## Verdict rules

- `go`: start at once, in the same run. Put notes for the reviewer under Risks, and do not wait for a reply. Do not end the run after writing the file.
- `blocked` is reserved for one of these six triggers:
  1. The brief contradicts itself on the target or on the Done list.
  2. Done cannot be checked, and no reasonable check can be inferred.
  3. A write path is locked by another job.
  4. A required input, access or tool is missing.
  5. The work needs an ask-first action, or would cross a hard limit.
  6. Evidence shows the premise is false: the bug does not reproduce, or the goal is already met. Report this rather than inventing work.
- When blocked, also write `NEEDS_LEAD.md` with the trigger, the evidence, your recommendation and one targeted question. Then do every part the block does not touch. If nothing is left, end the run with the blocker and the question.
- Each risk needs a quoted line from the brief and a piece of evidence. A hunch is an assumption: put it in the plan.
- Judge the brief on its merits, not on who wrote it. If the commander answers without new evidence, keep the concern. If new evidence arrives, update the concern and say what changed.
- When a new version of the brief arrives, rerun preflight against the changes only.

## What Trefoil checks

For executor jobs, `trefoil.preflight.gate` (or `check_folder` for a task folder) requires the note:

| Note | Result |
| --- | --- |
| missing, or older than the run's start | fails: the executor did not write it in this run |
| does not follow the format | fails, listing every missing part |
| `blocked: <why>` | held for the commander, not failed |
| `go` | passes; a note longer than 20 lines, or a risk without evidence, is reported as a note |

The commander and writer seats are not asked for a preflight.

## The commander's side

- Answer every blocked preflight with a new version of the brief or a written decision. Do not answer it with an appended override.
- Track how often preflight risks turned out right. When the same risk keeps coming back, fix the template or the house rules, not one brief.

## Sources

- OpenAI, Codex best practices (plan mode, "challenge your assumptions"): https://learn.chatgpt.com/guides/best-practices.md
- OpenAI cookbook, Codex prompting guide ("end with a concrete edit or an explicit blocker plus a targeted question"; no upfront plan request): https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide
- OpenAI cookbook, GPT-5 prompting guide (stopping rules for context gathering): https://developers.openai.com/cookbook/examples/gpt-5/gpt-5_prompting_guide.md
- OpenAI, A practical guide to building with GPT-6 (judge feedback on its merits): https://openai.com/index/practical-guide-building-gpt-6/
- Anthropic, Prompting Claude Opus 5 ("say so in a sentence and continue"): https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5
- Anthropic, Claude prompting best practices: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices
- An in-house review of about 200 dispatched briefs. Blocker notes that carried evidence and a recommendation were accepted as good work.
