# Instructions for AI agents working on Trefoil

1. Read `docs/REQUIREMENTS.md` first. It is the source of truth. Then read `docs/STATUS.md` for where work stands.
2. Don't invent requirements or rules. If you think something is missing or wrong, add it to `docs/PROPOSALS.md` with your reasoning and keep going with the spec as written.
3. Tests must run offline: no network, no GPU and no vendor CLIs needed (use the fake backends and adapters). Run `uv run pytest` before every commit.
4. Never read real user transcripts or logs in tests. Use the synthetic fixtures in `tests/fixtures/`.
5. Never kill or change processes Trefoil did not start. Never reuse vendor OAuth tokens, scrape undocumented endpoints, or add telemetry.
6. Keep commits small and focused, with English commit messages.
7. At the end of every work session, rewrite `docs/STATUS.md` as a handoff packet with four parts: **Done**, **Evidence** (commands and their results), **Not done**, and **Pitfalls**.
