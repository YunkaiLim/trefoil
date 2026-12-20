# Brief lint rules

`trefoil.brieflint.lint(brief_text, folder_listing, config)` checks a brief before it is submitted and returns every issue it finds. Do not submit a brief that has an `error`. A `warn` is worth reading, but it does not block submission.

A brief rendered with `trefoil.seats.render` starts with front matter (`seat`, `lane`, `task_type`, `kind`, `subject`, `origin`, `siblings`, `time_box_minutes`, `limits`). Lint reads that front matter, the Markdown headings, `<tag>` sections and `Label: text` lines. Arguments passed to `lint` (`seat=`, `task_type=`, `fields=`) take precedence over the front matter.

Projects can switch rules off or change their severity:

```toml
[seats.lint]
disabled = ["BL23"]
severity = { BL24 = "error" }
allowlist_width = 20   # TF09; 0 turns it off
```

The write list for TF08 and TF09 is `allowed_writes` in the brief's front matter, or else the `allowed_writes=` argument. `trefoil lint <brief>` passes the lines of `ALLOWED_WRITES.txt` next to the brief when that file exists, and `trefoil quick` passes the list it is about to write. The governor applies the TF08 rule again at admission (`brief-scope-vs-allowed-writes` in `docs/GUARDS.md`).

## Rules checked in code

Rules whose id starts with BL follow the prompting research cited below. Rules whose id starts with TF come from failures recorded while running Trefoil.

| Id | Severity | Check | Why |
| --- | --- | --- | --- |
| BL01 | error | The front matter parses. The seat is commander, executor or writer, and `time_box_minutes` is a positive whole number. | Every other check reads these fields. |
| BL02 | error | Goal, Why and Done when are present. A missing Context, Constraints or Report section for the seat is a warning. | Multi-agent failures trace mostly to missing specification, termination and verification parts. |
| BL03 | error | The hard-limits block is attached, holds every limit from `[policy] hard_limits`, and its `sha256` marker matches the current limits. | Hard limits travel unchanged with every brief, including handoffs and reroutes (D39). |
| BL05 | error | Every Done item has something another person can check: a command in backticks, a path, a number with a comparator, `exit 0`, `0 errors`, or a `reference:` / `fixed:` label. | A runnable check is the strongest acceptance criterion. Every highly rated brief in the review had one. |
| BL06 | error | Done has no score target ("8/10", "score >= 9", "by the lead's eye", "to your best"). | Briefs with a score target scored lower than briefs that named the defects to fix. |
| BL07 | error | A time box exists, as `time_box_minutes` or a Time box section. It contains no clock time, date, "tonight" or "from now". Not saying "from the run's start" is a warning. | A clock cutoff that has passed before the run starts voids the whole run. Durations measured from the start worked. |
| BL08 | warn | The time box says what to deliver when it runs out (`at the box`, `partial`). | Without a partial-delivery rule, a time box ends in a silent stop or an overrun. |
| BL09 | error | No UPDATE / ADDENDUM / OVERRIDE block, and no "supersedes" or "ignore the above". | An override that leaves the old Done list in place predicted rework. Issue a new version with Done rewritten. |
| BL10 | error | The brief does not ask for a self-score while also saying "no self-score". | This is a contradiction seen in many real briefs. |
| BL11 | warn | An executor brief says the seat does not push. | Merges stay with the commander, so every change is reviewed. |
| BL13 | error | Executor and writer briefs name a blocker exit (`NEEDS_LEAD.md`, `blocked: <why>`). | Honest escalation has to be a named path that counts as accepted work. |
| BL14 | error | Your call lists what the seat decides alone. For the executor it also lists what to ask first. | Decision boundaries replace blanket "always ask" rules and leave room for the model's own judgment. |
| BL15 | error | Codex/GPT executor briefs do not ask for a preamble, status updates, or a plan before starting. | Prompting Codex for an upfront plan can make it stop before the work is done. The written `PREFLIGHT.md` covers this instead. |
| BL18 | error | Gemini briefs set no `temperature`, `top_p` or `top_k`. | Google advises leaving sampling at its defaults on current Gemini models. Creativity comes from the prompt. |
| BL19 | error | A Gemini `<persona>` or `<role>` comes with a `<precedence>` that starts with the hard limits. | A persona can otherwise override other instructions. |
| BL21 | error | Writer briefs of kind copy, store, release, support or promo name a facts source (`Facts of record:`). | Copy briefs written without a facts source shipped factual errors. |
| BL22 | error | No API keys, tokens or private keys appear in the brief. | Briefs are copied into prompts and logs exactly as written. |
| BL23 | warn | No more than three shouted words, and no "!!". | Current models over-apply emphasized rules. |
| BL24 | warn | A bullet with never, always, must not, 不要, 禁止 or 绝不 outside the hard-limits block gives its reason. | Models treat a bare "never" as absolute. A reason lets them generalize correctly. |
| BL25 | warn | No blanket ask rules ("always ask", "ask before every"). | They hold back routine work. |
| BL26 | warn | No maximal-thoroughness wording ("be thorough", "exhaustive", "don't stop until"). | It causes over-gathering and, in practice, early stops. |
| BL27 | warn | A Goal that says every, all or whole is bounded by a number, a path or an item list. It is an error for persistent or continuous work. | Unbounded scope spread thin changes over many items. |
| BL28 | warn | Why carries evidence: a number, a path, a quote, failing output or an issue id. | Evidence lets the seat fix the cause rather than one instance. |
| BL29 | warn | Aesthetic Done items ("polished", "high quality") name a reference or the defects to fix. | A taste bar does not carry over from the author to the executor. |
| BL31 | warn | Every sibling brief listed in the front matter is named in Context. | Naming the other slices prevents collisions and duplicated work. |
| BL32 | warn | Report asks for the fixed handoff shape. For the executor: what changed, where, verified by or not verified, risks, open questions. For writer copy: the final text, a change log and flags. | A fixed shape makes the claims auditable. |
| BL33 | warn | An executor brief states what is out of scope, or says "exactly and only". | Explicit scope keeps the executor from quietly narrowing or widening the task. |
| BL34 | warn | A Gemini brief uses one delimiter style and ends with a `<task>` that starts "Based on the information above". | Context goes first and the task last. Constraints placed early in a long prompt can be dropped. |
| BL35 | warn | A Gemini brief does not ask for visible step-by-step reasoning. | The model reasons internally. A closing check against a named checklist works better. |
| BL37 | warn | Research work, or a Goal that says latest, current, recent or today, has a "Today's date:" line. | Models can be wrong about the current year. |
| BL38 | warn | The brief does not contain both sides of a known conflicting pair: concise vs exhaustive, don't ask vs always ask, don't stop vs a time box. | Conflicting brevity and completeness rules make answers both verbose and hesitant. |
| BL39 | warn | A numbered list of more than five steps gives most steps a checkable end state. | Whether each step could be checked predicted the outcome. The number of steps did not. |
| BL40 | warn | A rule audit allows "no conflict found", asks to "quote both" rules and to list files the writer "did not open". | These guard an audit against sycophancy and invented findings. |
| TF01 | error | Paths the brief reads from exist in the folder listing. Outputs, Done, Report and Time box lines, the protocol files and write targets are not checked. Paths outside the folder are listed as a warning. | Briefs written from memory pointed at files that did not exist or had moved. |
| TF02 | error | The brief cites a source matching every glob that `[seats.context_rules]` gives its task type. `{field}` placeholders such as `{subject}` are filled from the brief. Lint suggests matching files it finds in the folder. | Work that depends on earlier approvals (approved references, an agreed method, existing assets, a research note) was briefed without them and redone. |
| TF03 | error | No two rules in the brief say opposite things about the same subject. This is the same check `trefoil hygiene` runs on instruction files. | A seat that gets two opposite rules has to guess which one wins. |
| TF04 | error | A brief made from an owner request (`origin: owner`) carries the request verbatim. | Misreading a request cannot be caught automatically. With the verbatim text next to the goal, a reviewer can see any drift. |
| TF05 | warn | Reference images are tagged as inspiration or as spec to copy. | References meant as inspiration were copied as a specification. |
| TF06 | warn | Conditional skips and fallbacks ("if X, skip Y") cite the decision they come from. It uses the same detection as the `unsourced-conditional-rules` guard. | Skip rules nobody had decided were used to skip required steps. |
| TF07 | error | No `{placeholder}` is left unfilled. | A template field that was never filled reaches the model as literal braces. |
| TF08 | error | Every file the brief writes (a Files / Output / Proof / Done-when line or section, or a path after a write verb) and every file a `done_when` check in the front matter needs (`file_exists`, `file_matches`, `test_report`, `screenshot`) is inside the task's write list or the task folder. The message names the path. Skipped when the task has no write list. | A brief listed the files a job had to change, the write list granted whole folders and left out one folder the done criteria needed. The job could not finish that part, and nobody noticed until review. |
| TF09 | warn | The write list covers at most `allowlist_width` (default 20) times as many files in the folder listing as the brief names. Files in the task's own folder are not counted on either side. Skipped without a write list, without a folder listing, or when the brief names no single file outside the task folder. | The same incident: a write list of whole folders hid that it did not match the brief's file list. A list far wider than the brief is worth a second look before the job runs. |
| OW01 | error | The brief's `Owner's request, verbatim:` line matches, word for word, a request the owner sealed with `trefoil seal` (and the one its `owner_words` front matter names). `trefoil lint` reports it; the governor runs the same check before every release (GOVERNOR.md 8.13). | TF04 only shows that the line is there; a reworded line looked just as verbatim. |
| OW02 | error | The `Owner's request, verbatim:` line is the first thing in the brief (only the owner's `Owner authorization:` line may stand above it), followed right away by one `## Analysis from <lane>` section, with text, for each lane in `[governor] analysis_from`. The governor checks the same at every release (GOVERNOR.md 8.14). | A lane that reads the owner's words below someone else's summary, or without the agreed breakdown, does not produce the same result as the next lane. |

## Rules left to review

These rules from the research need information that is not in the brief or its folder listing. The commander or reviewer checks them:

- BL04: the brief references the current house-rules version. This needs the rule files and their hash.
- BL12: the brief's write lock overlaps no other brief's lock. This needs the lock registry. `trefoil.locks` and `trefoil.resources` cover running jobs.
- BL16 and BL17: the `codex exec` dispatch line uses a workspace-write sandbox and an output schema. This needs the dispatch command, which lives in the lane configuration.
- BL20: a handoff after a decline keeps the original request verbatim, says why the first seat did not write it, says what the owner was told, and carries the same limits hash. `trefoil.routing` enforces the part that matters in code: it never reroutes a hard-limit decline, and it keeps the hard-limits block current.
- BL30: inline copies of house rules are under 1,500 bytes. This needs the rule files.
- BL36: a writer's avoid list has 30 items or fewer, and at most three labelled exemplars. Both are judgment calls about the list's content.

## Sources

- OpenAI, Codex best practices: https://learn.chatgpt.com/guides/best-practices.md
- OpenAI, Codex prompting: https://learn.chatgpt.com/docs/prompting
- OpenAI, Codex non-interactive mode (`codex exec`, sandbox, `--output-schema`): https://developers.openai.com/codex/noninteractive.md
- OpenAI, AGENTS.md guide: https://developers.openai.com/codex/guides/agents-md
- OpenAI, GPT-5.5 prompt guidance: https://developers.openai.com/api/docs/guides/prompt-guidance?model=gpt-5.5
- OpenAI cookbook, GPT-5, GPT-5.1 and GPT-5.2 prompting guides: https://developers.openai.com/cookbook/examples/gpt-5/gpt-5_prompting_guide.md, https://developers.openai.com/cookbook/examples/gpt-5/gpt-5-1_prompting_guide, https://developers.openai.com/cookbook/examples/gpt-5/gpt-5-2_prompting_guide
- OpenAI cookbook, Codex prompting guide: https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide
- OpenAI, A practical guide to building with GPT-6: https://openai.com/index/practical-guide-building-gpt-6/
- OpenAI Agents SDK, handoffs: https://openai.github.io/openai-agents-python/handoffs/
- Anthropic, Claude prompting best practices: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices
- Anthropic, Prompting Claude Fable 5.2: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-fable-5-2
- Anthropic, Claude Code best practices: https://code.claude.com/docs/en/best-practices
- Anthropic, How we built our multi-agent research system: https://www.anthropic.com/engineering/multi-agent-research-system
- Cognition, Don't build multi-agents: https://cognition.com/blog/dont-build-multi-agents
- Why do multi-agent LLM systems fail? (MAST, arXiv 2503.13657): https://arxiv.org/html/2503.13657v3
- Google, Gemini prompting strategies: https://aistudio.google.com/docs/prompting-strategies
- Google, Gemini 3 API updates (sampling parameters): https://developers.googleblog.com/new-gemini-api-updates-for-gemini-3/
- Antislop (arXiv 2510.15061): https://arxiv.org/abs/2510.15061
- Cross-document contradiction detection (arXiv 2510.03418): https://arxiv.org/html/2510.03418v2
- An in-house review of about 200 dispatched briefs, with their reviews, blocker notes and done files. It covers one week of runs. Scores are confounded with task type, so these are patterns, not measured causes.
