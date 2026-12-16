# Trefoil

**Three AIs, one calm crew.** Trefoil is a local-first toolkit for people who run several AI coding agents on one machine: Claude Code, Codex CLI and Gemini/Antigravity CLI.

- **Squeeze tokens without cutting corners.** Actions your agents repeat every day become lean, tested MCP tools, shared by all three agents.
- **Keep every agent in its lane.** Task cards give each vendor a clear role, and evidence decides "done", not the agent's own word.
- **Never fry your machine.** A scheduler watches GPU, CPU and RAM, runs heavy jobs one at a time, and plans work around each vendor's quota windows.
- **Keep context clean.** Handoff packets, a compact project map, and a hygiene check for instruction files, skills and workflows.
- **Catch a model having a bad day.** Hard canary tasks scored by local simulation, so checking costs almost no tokens.

> **Status: early, still being optimised.** Trefoil has only just started running against a real queue, in shadow mode, where it logs its decisions and releases nothing. The working code lives on the [`lead/import-1216`](https://github.com/YunkaiLim/trefoil/tree/lead/import-1216) branch until review. The field test results so far are in [FIELD_TESTS.md](https://github.com/YunkaiLim/trefoil/blob/lead/import-1216/docs/FIELD_TESTS.md). What we are building is in [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md).

Trefoil grows out of a real three-vendor workflow, including the weekly AI build-off in [Bug Night](https://github.com/YunkaiLim/bug-night), where Claude, GPT and Gemini build the same feature and players vote.

Windows 11 + NVIDIA comes first. Other platforms are welcome contributions.

MIT licensed.
