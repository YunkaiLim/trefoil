# Synthetic input for the status page snapshot

Generated once by a small script and edited by hand; no real queue, machine or log produced it. `tests/test_status_html.py` copies these into a temporary project and renders `trefoil gov status --html - --utc` at 2026-01-05 12:00 UTC.

- `trefoil.toml`: two lanes mapped from two queue groups, a quota window, an account cap, absolute hardware limits and a dated effort cap.
- `status.json`: `pueue status --json` with running, paused, stashed, queued and finished tasks, one task in an ungoverned group, and labels that need HTML escaping.
- `governor.jsonl`: decision-log rows (holds, a guard skip, an outcome, a `scale` event as lane scaling writes it, a lane hold).
- `hardware.jsonl`: seven hours of one-minute readings with a 30-minute stop and one unreadable line; the page shows the last six hours.
- `report_state.json`: when the last report was made.
- `expected.html`: the page. Regenerate it with `TREFOIL_UPDATE_SNAPSHOTS=1` and read the diff before committing it.
