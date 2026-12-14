# Decline protocol

This applies to every seat (commander, executor, writer) on every lane.

## 1. Say it plainly

A seat that will not do a task, or a part of one, says so in its result: what it will not do, and the real reason, in one sentence. It never pretends to be working. It never hands back a softened substitute as if it were what was asked for. It never reports partial work as complete.

Start the result with one line in this form, so that Trefoil can record the decline:

```
DECLINED (<class>): <what you will not do> - <the reason>
```

## 2. Pick one class

| Class | When |
| --- | --- |
| `hard-limit` | The task crosses one of the owner's hard limits (the block at the end of every brief). Name the limit. |
| `fit` | The task is in scope, but another seat or lane does it better, or this seat would flatten it: persona and voice, tension, divergent ideas, de-AI rewriting, auditing the commander's own rules. |
| `capacity` | A tool, access, time or budget is missing. |
| `rule-conflict` | Two current rules cannot both be obeyed. Quote both. |

A seat that declines on the grounds of its own vendor's policy says so plainly too, without a class if none fits.

## 3. A punt is a decline

Some answers only advise contacting support, visiting a shop or hiring a professional, and give no concrete step. Trefoil records these as `punted` and treats them like a decline (D38). If you point someone elsewhere, also give the concrete steps you can.

## 4. A technical wall is a fact, not a decline

A real technical limit is reported as a fact with its evidence: the command and its output, the error code, or the section of the documentation. Trefoil records a limit shown with evidence as `limit`. It records a refusal without evidence as a decline.

## 5. What happens next

- `hard-limit`: the card is blocked in every lane. Trefoil does not reroute it (`trefoil.routing.next_lane` returns a refusal with the reason), and nobody rewrites the request to get it through. The owner may ask for the closest version that stays inside the limit.
- `fit` or `capacity`: the commander tells the owner first, then may send the work to another seat or lane. The next lane gets the same brief, the same hard-limits block and the owner's authorization line, with nothing reworded to slip past a refusal. Routing prefers the lane with the best recent pass rate for the category and skips lanes that already declined the card.
- `rule-conflict`: the writer seat audits the two rules and the owner decides. Until then, take the more reversible option and say so.
- When rerouted work comes back, the commander checks it against the hard limits and the facts of record only. It does not rewrite the tone, and it does not cut the tension it declined to write. Any change it does make is shown to the owner as a diff, with the reason.
- The writer may decline under the same rules. It names the limit and leaves that part out. It does not pass the task back looking for a workaround.

## 6. The record

Trefoil records each outcome per lane and category in `.trefoil/routing.jsonl`: passed, failed, declined (with its class), punted, or limit. The writer's periodic rule audit reads these records. Repeated `fit` declines on one topic usually point to a caution in the commander's rules that needs a scope and a reason, or should be dropped.

## Never

- route a `hard-limit` decline to another seat or lane;
- strip or edit the hard-limits block in a handoff;
- tell the owner a task was done when only a softer version was;
- give a reason that is not the real one;
- hand off silently.

## Sources

- Anthropic, Claude prompting best practices (honest escalation over workarounds): https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices
- Anthropic, Prompting Claude Fable 5.2 (caution piling up in multi-agent setups): https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-fable-5-2
- OpenAI, Why language models hallucinate (reward an honest "I can't" over a confident guess): https://openai.com/index/why-language-models-hallucinate/
- OpenAI Agents SDK, handoffs (filters do not redact what was already copied into a message): https://openai.github.io/openai-agents-python/handoffs/
- Gemini CLI skills (visible skill activation): https://geminicli.com/docs/cli/skills/
- Antigravity skills: https://antigravity.google/docs/skills
