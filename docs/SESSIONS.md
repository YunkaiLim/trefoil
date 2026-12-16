# Session histories: a daily compaction

> trefoil 我需要你帮我增加一个 功能就是每日定期压缩codex/claude和antigravity的会话历史功能可以吗？
>
> (The owner, 2026-12-16. "For Trefoil I need you to add a feature: compress the session histories of Codex, Claude and Antigravity regularly, every day.")

`trefoil sessions` does this. Once a day it puts every session that has gone quiet into one compressed archive, checks each copy byte for byte, and (only if the owner turns it on) removes the originals to free their space. Requirement: [REQUIREMENTS.md](REQUIREMENTS.md), "v1.5". Decisions D73 to D76, proposals P40 to P42.

## 1. Where the three tools keep their history

None of this was checked on a real machine; it comes from the tools' public documentation and from users' reports, and every path can be changed in `[sessions.<tool>] paths`.

| Tool | Default folder | One session is | Format |
|---|---|---|---|
| Claude Code | `~/.claude/projects/<launch folder, slashes as dashes>/` | `<session id>.jsonl` (sub-agents may add more `.jsonl` files beside it) | JSON lines, plain text. Claude Code itself **deletes** session files older than `cleanupPeriodDays` (30 by default) when it starts. |
| Codex CLI | `~/.codex/sessions/YYYY/MM/DD/` | `rollout-<time>-<uuid>.jsonl` | JSON lines (`session_meta`, `response_item`, `event_msg`, ...). `~/.codex/history.jsonl` is a live index of every prompt and is **not** touched. |
| Antigravity | `~/.gemini/antigravity/conversations/` and `~/.gemini/antigravity/brain/<id>/` | `<conversation id>.pb`, plus the plans and walkthroughs it wrote in `brain/` | `.pb` is protobuf, not documented and possibly encrypted; `brain/` is Markdown. The sidebar's list of conversations lives in the IDE's own `state.vscdb`, not beside the files, and users report histories lost after crashes and updates. |

## 2. What "compress" means here

The default reading is **compressed copies on disk**, which keeps every session usable:

- Each file is copied whole into `<archive>/<tool>/<folder>-<hash>/<path inside it>.gz` (gzip by default, `format = "xz"` packs JSON tighter and is slower). Nothing inside a session is cut, merged or rewritten, so any copy can be put back and opened by its own tool again.
- Session logs are JSON text and pack to a fraction of their size. Antigravity's `.pb` may not shrink at all if it is encrypted; it is copied anyway, as a backup.
- The alternative reading, a model writing a short summary of each old session (what Claude Code's `/compact` does inside one conversation), is not built: it costs tokens every day, sends whole transcripts to a model and cannot be undone if the original is dropped. It is P40. What is built instead is a small **digest** per session with no model involved (section 5).

## 3. What happens to the originals

This is the owner's choice, in `[sessions] mode`:

| mode | The originals | Space freed | Undo |
|---|---|---|---|
| `copy` (default) | Not touched at all: not moved, not renamed, not opened for writing, not even given a new time. | None; the archive takes extra space (a fraction of the originals). | Nothing to undo. Delete the archive folder to drop it. |
| `move` | Claude Code's and Codex's: removed after the copy is verified. Antigravity's stay unless `[sessions.antigravity] allow_move = true`. | All of what was removed. | `trefoil sessions restore` writes the exact bytes back where they were. |
| `plan` | Not touched. | None. | Nothing to undo. |

Why `copy` is the default: removing the tools' own files is the one step here that changes what the tools show (a moved session no longer appears in `claude --resume` or Codex's resume list until it is restored), so it waits for the owner to ask for it (D74). Even `copy` already helps: Claude Code's own 30-day clean-up and an Antigravity history that disappears no longer take the session with them.

**The guards**, in every mode:

- Only regular files under the configured folders whose names match the tool's patterns (`*.jsonl`, `rollout-*.jsonl`, `*.pb`/`*.md`/`*.json`). Links are not followed. The archive is skipped if it sits inside a tool's folder.
- A file changed in the last `idle_minutes` (120) belongs to a running session and is left alone; one changed in the last `keep_days` (14) too.
- A copy is written beside its final place, read back and hashed; only a copy whose SHA-256 equals the original's goes in. If the original changed while it was read, nothing is kept and the next run tries again.
- `move` removes an original only if it still has the size, time and SHA-256 that were copied, and the archived copy still reads back to that hash. Otherwise the original stays and the index says `kept`.
- A new file that appears where a moved one was is left alone and the moved file's copy is never overwritten by it (`clash` in `plan`).
- One run at a time per archive (a lock file; one older than six hours counts as left by a run that died).
- Trefoil never deletes the archive. Nothing is sent anywhere; nothing starts, stops or signals a process.

**Restore.** `trefoil sessions restore --all`, or one path from `trefoil sessions list --moved`, or `--vendor claude`. A file already at the original place is never overwritten (if it is the same bytes, it is just marked restored). The restored file gets the current time, because Claude Code deletes files older than `cleanupPeriodDays` when it starts; `--keep-time` gives it its old time instead. A restored session is left as it is by later runs until it changes.

## 4. Turning it on

```toml
# trefoil.toml
[sessions]
mode = "copy"                     # copy | move | plan
keep_days = 14                    # sessions quiet for fewer days are left alone
idle_minutes = 120                # never touch a file written this recently
archive_dir = "~/.trefoil/sessions"
format = "gzip"                   # gzip | xz
at = "04:30"                      # local time for `trefoil sessions schedule`
digests = true

[sessions.antigravity]
allow_move = false                # its originals stay even in move mode, unless true

# [sessions.claude] / [sessions.codex] / [sessions.antigravity] also take
# enabled = true, paths = [...], patterns = [...]
```

Then, once:

```
trefoil sessions plan                 # what would happen; changes nothing
trefoil sessions compact              # the first run
trefoil sessions schedule             # prints the daily line for this computer
```

`schedule` prints, and installs nothing: a `crontab` line (Linux), `--for systemd` a user timer, `--for mac` a launchd file, `--for windows` a `schtasks` command. Each runs `trefoil --project <this project> sessions compact --if-due`; `--if-due` makes a run do nothing if another finished in the last 20 hours, so a scheduler that fires twice, or a laptop that wakes late, does no harm. Installing the line is the owner's step.

`trefoil sessions list` shows what the archive holds and whether each original is still in place. Exit code 1 from `compact` means a file was skipped; the reason is printed and the next run tries again.

## 5. Keeping the history usable by Trefoil

- **The crystallizer** (`trefoil crystallize mine`) now reads `.jsonl.gz` and `.jsonl.xz` too. With a `[sessions]` table it also reads the archive's Claude Code and Codex folders, so a moved session still counts. A session found twice (original and copy) counts once.
- **Digests.** Each Claude Code or Codex session copied gets one line in `<archive>/digests/<tool>.jsonl`: the session id, model, start, the first request (160 characters), the number of shell commands and the first eight. Secrets are redacted before anything is parsed, by the crystallizer's own redaction. Antigravity gets none: its format is not documented.
- **Research before a run** (`[governor.research] log_dirs`, D51) reads the folders the owner lists. Add `~/.trefoil/sessions/digests` there for a cheap index of old work; the research lane's own command decides what it opens (P42).

## 6. Pitfalls

- After `restore --keep-time`, a Claude Code session older than `cleanupPeriodDays` is deleted again by Claude Code at its next start. The archived copy stays.
- In `move` mode a session moved out cannot be resumed by its tool until it is restored. Raise `keep_days` for sessions you come back to.
- On Windows a file the tool still holds open cannot be removed; it is reported, kept, and tried again the next day.
- `copy` mode makes the total on disk grow (the archive comes on top). If space is the point, `move` is the mode that frees it.
- Antigravity's sidebar is built from its own index, not from the files; that is why its originals stay by default. If `allow_move` is turned on and conversations vanish from the sidebar, restore them and quit and reopen the IDE.
- The archive is a folder of the owner's own transcripts with whatever secrets they hold: the digests are redacted, the copies are not. Keep it out of synced or shared folders unless that is intended.
