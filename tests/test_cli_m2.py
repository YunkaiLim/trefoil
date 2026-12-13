"""The handoff, map and hygiene commands, called in-process."""

import json

import pytest

from trefoil.adapters import FakeAdapter
from trefoil.cli import EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE, Services, main
from trefoil.handoff import REPORT_BEGIN, REPORT_END
from trefoil.hardware import FakeBackend
from trefoil.hardware.fake import IDLE

from conftest import Capture, ManualClock, card_text


def agent(request):
    (request.cwd / "out.txt").write_text("evidence", encoding="utf-8")
    return f"{REPORT_BEGIN}\n## Done\n- wrote out.txt\n## Not done\n- nothing\n## Pitfalls\n- none\n{REPORT_END}"


class Cli:
    def __init__(self, root, confirm=None):
        self.root = root
        self.adapters = {name: FakeAdapter(name, agent) for name in ("claude", "codex", "gemini")}
        self.questions = []
        self.answer = confirm

    def _confirm(self, question):
        self.questions.append(question)
        return bool(self.answer)

    def __call__(self, *argv):
        capture = Capture()
        services = Services(
            backend=lambda config: FakeBackend(IDLE),
            adapters=lambda config: self.adapters,
            clock=ManualClock(),
            out=capture.out,
            err=capture.err,
            confirm=self._confirm,
        )
        code = main(["--project", str(self.root), *argv], services)
        return code, capture.out.getvalue(), capture.err.getvalue()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return str(path)


@pytest.fixture
def cli(root):
    return Cli(root)


# -- handoff ------------------------------------------------------------------------


def test_handoff_show_prints_the_packet_of_a_finished_job(cli):
    cli("submit", cli.write("card.md", card_text(goal="Make out.txt")))
    job_id = json.loads(cli("status", "--json")[1])["jobs"][0]["id"]
    code, _, err = cli("handoff", "show", job_id)
    assert code == EXIT_PROBLEMS and "has no handoff packet yet" in err
    cli("run")
    code, out, _ = cli("handoff", "show", job_id[:4])
    assert code == EXIT_OK
    assert out.startswith("---\ntrefoil_handoff: 1\n") and "- wrote out.txt" in out and "- PASS: file exists" in out


def test_handoff_show_unknown_job(cli):
    code, _, err = cli("handoff", "show", "zzzz")
    assert code == EXIT_USAGE and "zzzz" in err


def test_handoff_check_accepts_a_written_packet_and_rejects_a_damaged_one(cli, root):
    cli("submit", cli.write("card.md", card_text()))
    cli("run")
    job_id = json.loads(cli("status", "--json")[1])["jobs"][0]["id"]
    packet = root / ".trefoil" / "jobs" / job_id / "handoff.md"
    code, out, _ = cli("handoff", "check", str(packet))
    assert code == EXIT_OK and out.startswith(f"valid handoff packet: job {job_id} (done)")
    damaged = cli.write("damaged.md", packet.read_text(encoding="utf-8").replace("## Pitfalls", "## Risks"))
    code, _, err = cli("handoff", "check", damaged)
    assert code == EXIT_PROBLEMS and "section `## Pitfalls` is missing" in err and "unexpected heading '## Risks'" in err


def test_submit_and_run_follow_a_handoff_chain(cli):
    cli.write("cards/review.md", card_text(goal="Review it", lane="codex"))
    first = cli.write("cards/build.md", card_text(goal="Build it", extra="handoff_to: review.md"))
    assert cli("submit", first)[0] == EXIT_OK
    code, out, _ = cli("run")
    assert code == EXIT_OK and "handed off to" in out and "Finished: 2 done" in out
    _, status, _ = cli("status")
    assert "; handed off to " in status
    jobs = json.loads(cli("status", "--json")[1])["jobs"]
    assert jobs[1]["handoff_from"] == jobs[0]["id"] and jobs[1]["card"] == "cards/review.md"


def test_submit_rejects_a_handoff_to_a_missing_or_invalid_card(cli):
    code, _, err = cli("submit", cli.write("a.md", card_text(extra="handoff_to: nowhere.md")))
    assert code == EXIT_USAGE and "handoff_to 'nowhere.md' is not a valid task card" in err and "nothing was queued" in err
    cli.write("bad.md", "---\ngoal: x\n---\n")
    assert "handoff_to 'bad.md' is not a valid task card" in cli("submit", cli.write("b.md", card_text(extra="handoff_to: bad.md")))[2]
    cli.write("alien.md", card_text(lane="mystery"))
    assert "unknown lane 'mystery'" in cli("submit", cli.write("c.md", card_text(extra="handoff_to: alien.md")))[2]


def test_submit_rejects_a_handoff_loop(cli):
    cli.write("ping.md", card_text(extra="handoff_to: pong.md"))
    cli.write("pong.md", card_text(extra="handoff_to: ping.md"))
    code, _, err = cli("submit", str(cli.root / "ping.md"))
    assert code == EXIT_USAGE and "handoff_to forms a loop" in err


# -- map ---------------------------------------------------------------------------------


def test_map_build_slice_verify_and_status(cli, root):
    cli.write("src/demo/engine.py", '"""Runs the loop."""\n')
    code, out, _ = cli("map", "build")
    assert code == EXIT_OK and out.startswith("wrote docs/PROJECT_MAP.md: added 4 section(s): architecture, module-src-demo, decisions, state")
    assert "nothing was changed" in cli("map", "build")[1]

    code, out, _ = cli("map", "slice", "modules")
    assert code == EXIT_OK and "- `engine.py`: Runs the loop." in out and "_(module-src-demo: last verified 2026-01-05" in out
    code, _, err = cli("map", "slice", "ghost")
    assert code == EXIT_USAGE and "no such section or layer: ghost" in err

    code, out, _ = cli("map", "status")  # this temp project is not a git repository
    assert code == EXIT_PROBLEMS and "unknown" in out and "4 section(s) need a look" in out

    assert cli("map", "verify")[0] == EXIT_USAGE
    code, out, _ = cli("map", "verify", "--all")
    assert code == EXIT_OK and out.strip() == "marked as verified today: architecture, module-src-demo, decisions, state"
    assert cli("map", "verify", "state")[1].strip() == "marked as verified today: state"


def test_map_commands_need_a_map(cli):
    for argv in (("map", "status"), ("map", "slice", "state"), ("map", "verify", "--all")):
        code, _, err = cli(*argv)
        assert code == EXIT_USAGE and "no project map at docs/PROJECT_MAP.md; create one with: trefoil map build" in err


def test_map_path_comes_from_config(cli, root):
    cli.write("trefoil.toml", '[map]\npath = "MAP.md"\n')
    cli.write("src/demo/x.py", "")
    assert cli("map", "build")[1].startswith("wrote MAP.md")
    assert (root / "MAP.md").is_file() and not (root / "docs").exists()


# -- hygiene ------------------------------------------------------------------------------

DIRTY = "- Keep commits small so that a revert stays cheap.\n- Keep commits small so that a revert stays cheap.\n- Never force push.\n"


def test_hygiene_check_reports_and_proposes_a_diff_without_writing(cli, root):
    cli.write("AGENTS.md", DIRTY)
    code, out, _ = cli("hygiene", "check")
    assert code == EXIT_PROBLEMS
    assert "Findings: 1 duplicate, 1 no-reason" in out
    assert "AGENTS.md:2: duplicate: says the same as AGENTS.md:1  [fix proposed]" in out
    assert "Proposed changes (nothing has been written; run `trefoil hygiene apply` to accept):" in out
    assert "--- a/AGENTS.md" in out
    assert (root / "AGENTS.md").read_text(encoding="utf-8") == DIRTY


def test_hygiene_check_json_and_clean_exit(cli):
    cli.write("AGENTS.md", "- Keep commits small so that a revert stays cheap.\n")
    code, out, _ = cli("hygiene", "check", "--json")
    assert code == EXIT_OK and json.loads(out) == {"files": ["AGENTS.md"], "findings": [], "diff": ""}


def test_hygiene_apply_asks_first_and_a_no_changes_nothing(root):
    cli = Cli(root, confirm=False)
    cli.write("AGENTS.md", DIRTY)
    code, out, _ = cli("hygiene", "apply")
    assert code == EXIT_OK and "Nothing was changed." in out and "--- a/AGENTS.md" in out
    assert cli.questions == ["Apply these changes to 1 file(s)?"]
    assert (root / "AGENTS.md").read_text(encoding="utf-8") == DIRTY


def test_hygiene_apply_writes_after_a_yes(root):
    cli = Cli(root, confirm=True)
    cli.write("AGENTS.md", DIRTY)
    code, out, _ = cli("hygiene", "apply")
    assert code == EXIT_OK and "updated: AGENTS.md" in out
    assert (root / "AGENTS.md").read_text(encoding="utf-8") == "- Keep commits small so that a revert stays cheap.\n- Never force push.\n"
    assert "Nothing to apply" in cli("hygiene", "apply")[1]


def test_hygiene_apply_yes_flag_skips_the_question(root):
    cli = Cli(root, confirm=False)
    cli.write("AGENTS.md", DIRTY)
    assert "updated: AGENTS.md" in cli("hygiene", "apply", "--yes")[1] and cli.questions == []


def test_hygiene_settings_come_from_config(cli):
    cli.write("trefoil.toml", "[hygiene]\nmax_lines = 1\n")
    cli.write("AGENTS.md", "- One, because.\n- Two, because.\n")
    assert "oversized: file is 2 lines (limit 1)" in cli("hygiene", "check")[1]
    cli.write("trefoil.toml", "[hygiene]\nmax_lines = 0\n")
    code, _, err = cli("hygiene", "check")
    assert code == EXIT_USAGE and "max_lines must be a whole number of 1 or more" in err
