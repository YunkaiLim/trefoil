# Synthetic transcripts

Hand-made session logs in the shapes Trefoil's readers understand. Nothing here comes from a real
session: models, ids, paths, outputs and the secrets (which exist to test redaction) are invented.
Tests must only ever read transcripts from this folder.

- `claude/` uses the Claude Code project log shape (`assistant` lines with `tool_use`, `user` lines with `tool_result`).
- `codex/` uses the Codex rollout shape (`response_item` lines with `function_call` and `function_call_output`).
- `claude/alpha.jsonl` has a tool result containing an instruction; it must never reach a generated tool.
- `claude/bravo.jsonl` has fake secrets that must be redacted before analysis.
