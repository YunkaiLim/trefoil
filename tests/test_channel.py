"""The crew channel (REQUIREMENTS "v1.2 owner requirements" 2, CREW.md section 2): posts, the
board that sets each lane's word next to the governor's record, the phone page and the
read-only server. The server tests use loopback only."""

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import timedelta

import pytest

from trefoil import channel
from trefoil.cli import EXIT_OK, EXIT_USAGE
from trefoil.config import ConfigError, load_config
from trefoil.timeutil import to_iso

from test_cli_gov import CONFIG, Cli
from test_wiring import TIME_BOX, LoggingPueue, task_folder, wired, write_config


@pytest.fixture
def config(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    return load_config(root)


def say(config, clock, lane, state="busy", **fields):
    return channel.post(config.state_dir, at=clock(), lane=lane, state=state, **fields)


def release(at, task, lane, label=""):
    return {"at": to_iso(at), "mode": "run", "task": task, "decision": "release", "lane": lane, "taken": True,
            "label": label}


def outcome(at, task, lane, decision="finished", failure=""):
    return {"at": to_iso(at), "mode": "run", "event": "outcome", "task": task, "decision": decision, "lane": lane,
            "class": failure}


# -- posts -----------------------------------------------------------------------------------------


def test_posts_are_kept_in_order_and_read_back(config, clock):
    first = say(config, clock, "codex", task="12", progress=40, text="building the importer")
    clock.advance(minutes=1)
    ask = channel.post(config.state_dir, at=clock(), lane="claude", kind="ask", to="codex", text="which schema version?")
    clock.advance(minutes=1)
    channel.post(config.state_dir, at=clock(), lane="codex", kind="answer", to="claude", re=ask.id, text="version 3")
    posts, bad = channel.read(config.state_dir)
    assert bad == 0
    assert [(item.lane, item.kind) for item in posts] == [("codex", "status"), ("claude", "ask"), ("codex", "answer")]
    assert (posts[0].id, posts[0].progress, posts[0].task) == (first.id, 40, "12")
    assert [item.kind for item in channel.read(config.state_dir, lane="claude")[0]] == ["ask", "answer"]  # from or to
    assert [item.kind for item in channel.read(config.state_dir, limit=1)[0]] == ["answer"]


def test_a_post_that_makes_no_sense_is_refused_with_every_problem(config, clock):
    with pytest.raises(channel.ChannelError) as error:
        channel.post(config.state_dir, at=clock(), lane="", kind="status", state="napping", progress=140)
    text = " ".join(error.value.problems)
    assert "lane" in text and "state" in text and "progress" in text
    with pytest.raises(channel.ChannelError):
        channel.post(config.state_dir, at=clock(), lane="codex", kind="flag", text="wrong totals")  # about whom?
    with pytest.raises(channel.ChannelError):
        channel.post(config.state_dir, at=clock(), lane="codex", kind="ask")  # nothing asked
    assert not (config.state_dir / channel.CHANNEL_FILE).exists()


def test_secrets_never_reach_the_channel_and_text_is_one_bounded_line(config, clock):
    made = say(config, clock, "codex", text="using key sk-" + "a" * 40 + "\nnext line " + "x" * 900)
    assert "sk-aaaa" not in made.text and "REDACTED" in made.text
    assert "\n" not in made.text and len(made.text) <= channel.TEXT_LIMIT + 40
    assert "sk-aaaa" not in (config.state_dir / channel.CHANNEL_FILE).read_text(encoding="utf-8")


def test_lines_that_cannot_be_read_are_counted_not_fatal(config, clock):
    say(config, clock, "codex", text="ok")
    with (config.state_dir / channel.CHANNEL_FILE).open("a", encoding="utf-8") as handle:
        handle.write("not json\n" + json.dumps({"at": "yesterday", "lane": "x", "kind": "status"}) + "\n")
    posts, bad = channel.read(config.state_dir)
    assert len(posts) == 1 and bad == 2


# -- the governor's record -------------------------------------------------------------------------


def test_governor_facts_follow_release_and_outcome_and_ignore_shadow(clock):
    start = clock()
    rows = [release(start, 1, "codex", "importer"),
            {**release(start, 2, "codex"), "mode": "shadow"},
            {**release(start, 3, "claude"), "taken": False},
            {"at": to_iso(start), "mode": "run", "task": 4, "decision": "hold", "lane": "claude", "taken": False},
            outcome(start + timedelta(minutes=5), 1, "codex", "failed", "tests"),
            release(start + timedelta(minutes=9), 5, "claude")]
    facts = channel.governor_facts(rows)
    assert sorted(facts) == ["1", "5"]
    assert (facts["1"].outcome, facts["1"].failure, facts["1"].label) == ("failed", "tests", "importer")
    assert facts["5"].released_at and facts["5"].ended_at is None


# -- the board: each lane's word next to what was recorded ------------------------------------------


def test_a_lane_that_says_done_while_the_governor_recorded_a_failure_is_marked(config, clock):
    start = clock()
    facts = channel.governor_facts([release(start, 7, "codex"), outcome(start + timedelta(minutes=4), 7, "codex",
                                                                        "failed", "tests")])
    clock.advance(minutes=5)
    say(config, clock, "codex", "done", task="7", text="all green")
    found = channel.board(channel.read(config.state_dir)[0], facts, clock())
    [row] = found.lanes
    assert row.checks == ("says task 7 is done; the governor recorded it as failed (tests)",)
    assert found.checks == 1


def test_busy_claims_are_checked_against_the_end_of_the_task_and_against_silence(config, clock):
    start = clock()
    say(config, clock, "codex", task="7", text="still going")
    say(config, clock, "claude", task="8", text="reviewing")
    say(config, clock, "gemini", "idle")
    facts = channel.governor_facts([
        release(start, 7, "codex"), outcome(start + timedelta(minutes=3), 7, "codex"),
        release(start, 8, "claude"), release(start + timedelta(minutes=1), 9, "gemini")])
    clock.advance(minutes=45)
    found = channel.board(channel.read(config.state_dir)[0], facts, clock())
    checks = {row.lane: row.checks for row in found.lanes}
    assert any("which ended at" in text for text in checks["codex"])
    assert checks["claude"] == ("busy, and no word for 45 min",)
    assert checks["gemini"] == ("says it is idle; the governor released task 9 to it and recorded no end",)


def test_a_lane_that_agrees_with_the_record_has_no_check(config, clock):
    start = clock()
    facts = channel.governor_facts([release(start, 7, "codex"), outcome(start + timedelta(minutes=4), 7, "codex")])
    clock.advance(minutes=5)
    say(config, clock, "codex", "done", task="7", text="all green")
    say(config, clock, "claude", task="70", text="a task of mine the governor does not run")
    found = channel.board(channel.read(config.state_dir)[0], facts, clock(), lanes=["local"])
    assert [(row.lane, row.checks) for row in found.lanes] == [("local", ()), ("codex", ()), ("claude", ())]
    assert [row.state for row in found.lanes] == ["unknown", "done", "busy"]


def test_a_running_lane_that_never_posted_is_marked_after_the_stale_time(clock):
    start = clock()
    facts = channel.governor_facts([release(start, 3, "local", "render")])
    settings = channel.ChannelSettings(stale_minutes=10)
    assert channel.board([], facts, start + timedelta(minutes=5), settings=settings).lanes[0].checks == ()
    late = channel.board([], facts, start + timedelta(minutes=20), settings=settings)
    assert late.lanes[0].state == "busy" and late.lanes[0].checks == ("running for 20 min and has not posted",)


def test_flags_and_asks_stay_open_until_answered(config, clock):
    wrong = say(config, clock, "codex", "done", task="7", text="totals verified")
    flag = channel.post(config.state_dir, at=clock(), lane="claude", kind="flag", to="codex", re=wrong.id,
                        text="the totals skip refunds")
    ask = channel.post(config.state_dir, at=clock(), lane="gemini", kind="ask", text="who owns the schema?")
    found = channel.board(channel.read(config.state_dir)[0], {}, clock())
    assert [item.id for item in found.asks] == [ask.id]
    assert [item.id for row in found.lanes if row.lane == "codex" for item in row.flags] == [flag.id]

    channel.post(config.state_dir, at=clock(), lane="codex", kind="answer", re=flag.id, text="fixed, refunds included")
    channel.post(config.state_dir, at=clock(), lane=channel.OWNER, kind="answer", re=ask.id, text="claude does",
                 by=channel.OWNER)
    found = channel.board(channel.read(config.state_dir)[0], {}, clock())
    assert found.asks == () and all(row.flags == () for row in found.lanes)
    assert channel.OWNER not in [row.lane for row in found.lanes]  # the owner is not a lane on the board


# -- the page --------------------------------------------------------------------------------------


def test_the_page_is_self_contained_escaped_and_made_for_a_phone(config, clock):
    say(config, clock, "codex", task="7", progress=60, text='<script>alert("x")</script> & 进度过半')
    channel.post(config.state_dir, at=clock(), lane="claude", kind="ask", text="which <b>schema</b>?")
    facts = channel.governor_facts([release(clock(), 7, "codex", "importer <v2>")])
    clock.advance(minutes=50)
    page = channel.render_html(channel.board(channel.read(config.state_dir)[0], facts, clock()), project="demo")
    assert "<script" not in page and "&lt;script&gt;" in page and "进度过半" in page
    assert "which &lt;b&gt;schema&lt;/b&gt;?" in page and "importer &lt;v2&gt;" in page
    assert 'name="viewport"' in page and "prefers-color-scheme:dark" in page
    assert '<meta http-equiv="refresh" content="30">' in page
    assert 'style="width:60%"' in page and "Check: busy, and no word for 50 min" in page
    assert "http://" not in page and "https://" not in page and "src=" not in page  # nothing is fetched
    still = channel.render_html(channel.board([], {}, clock()), settings=channel.ChannelSettings(refresh_seconds=0))
    assert "http-equiv" not in still and "Nothing posted yet." in still


def test_channel_settings_are_validated(root):
    (root / "trefoil.toml").write_text(CONFIG + '\n[channel]\nstale_minutes = 0\nauto_post = "yes"\ncolour = 1\n',
                                       encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        channel.load_settings(load_config(root))
    text = " ".join(error.value.problems)
    assert "stale_minutes" in text and "auto_post" in text and "unknown key: colour" in text


# -- the server ------------------------------------------------------------------------------------


def fetch(url, method="GET"):
    request = urllib.request.Request(url, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode("utf-8")


def serving(server, requests):
    thread = threading.Thread(target=lambda: [server.handle_request() for _ in range(requests)], daemon=True)
    thread.start()
    return thread


def test_the_server_answers_the_page_and_the_board_and_nothing_else():
    server = channel.make_server("127.0.0.1", 0, lambda: "<p>page</p>", lambda: '{"lanes": []}')
    base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = serving(server, 4)
    try:
        status, headers, body = fetch(base + "/")
        assert (status, body) == (200, "<p>page</p>")
        assert headers["Cache-Control"] == "no-store" and "default-src 'none'" in headers["Content-Security-Policy"]
        assert fetch(base + "/board.json")[2] == '{"lanes": []}'
        assert fetch(base + "/../trefoil.toml")[0] == 404
        assert fetch(base + "/", method="POST")[0] == 501  # there is nothing to write to
    finally:
        thread.join(timeout=5)
        server.server_close()


def test_beyond_this_machine_the_server_needs_a_long_token():
    with pytest.raises(channel.ChannelError):
        channel.make_server("0.0.0.0", 0, lambda: "", lambda: "")
    with pytest.raises(channel.ChannelError):
        channel.make_server("0.0.0.0", 0, lambda: "", lambda: "", token="short")
    server = channel.make_server("127.0.0.1", 0, lambda: "secret page", lambda: "{}", token="t" * 20)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = serving(server, 3)
    try:
        assert fetch(base + "/")[0] == 403
        assert fetch(base + "/?t=wrong")[0] == 403
        assert fetch(base + "/?t=" + "t" * 20)[:3:2] == (200, "secret page")
    finally:
        thread.join(timeout=5)
        server.server_close()


# -- the commands ----------------------------------------------------------------------------------


@pytest.fixture
def cli(root):
    (root / "trefoil.toml").write_text(CONFIG, encoding="utf-8")
    return Cli(root)


def test_post_read_and_board_from_the_command_line(cli):
    code, out, err = cli("channel", "post", "--lane", "codex", "--state", "busy", "--task", "7", "--progress", "30",
                         "building", "the", "importer")
    assert code == EXIT_OK and out.startswith("posted ")
    code, out, err = cli("channel", "post", "--lane", "claude", "--kind", "flag", "--to", "codex", "totals skip refunds")
    assert code == EXIT_OK
    code, out, err = cli("channel", "post", "--lane", "codex", "--state", "asleep")
    assert code == EXIT_USAGE
    code, out, err = cli("channel", "post", "--lane", "codex", "--kind", "ask")
    assert code == EXIT_USAGE and "needs text" in err

    code, out, err = cli("channel", "read")
    assert "codex busy task 7 30%: building the importer" in out and "claude flag to codex: totals skip refunds" in out
    code, out, err = cli("channel", "read", "--json", "--kind", "flag")
    assert [item["lane"] for item in json.loads(out)["posts"]] == ["claude"]

    cli.clock.advance(minutes=40)
    code, out, err = cli("channel", "board")
    assert "codex: busy 30%" in out and "CHECK: busy, and no word for 40 min" in out
    assert "FLAG from claude" in out
    assert "claude: unknown" in out  # a configured lane that has not posted a status
    code, out, err = cli("channel", "board", "--json")
    assert {row["lane"] for row in json.loads(out)["lanes"]} >= {"codex", "claude"}  # every configured lane is listed


def test_the_page_is_written_whole_and_can_be_rewritten_on_a_timer(cli):
    cli("channel", "post", "--lane", "codex", "--state", "busy", "half way")
    target = cli.root / "site" / "crew.html"
    code, out, err = cli("channel", "html", str(target))
    assert code == EXIT_OK and "half way" in target.read_text(encoding="utf-8")
    assert not target.with_name("crew.html.part").exists()

    code, out, err = cli("channel", "html", str(target), "--watch", "20", "--times", "3")
    assert code == EXIT_OK and "3 time(s)" in out and cli.sleeps == [20, 20]
    code, out, err = cli("channel", "html", "-")
    assert out.startswith("<!doctype html>")
    code, out, err = cli("channel", "html", "-", "--watch", "5")
    assert code == EXIT_USAGE
    for bad in ("nan", "inf", "-inf"):  # argparse's float takes them; time.sleep does not
        assert cli("channel", "html", str(target), "--watch", bad)[0] == EXIT_USAGE


def test_serve_from_the_command_line_stays_on_this_machine_by_default(cli):
    cli("channel", "post", "--lane", "codex", "--state", "busy", "half way")
    result = {}
    port = free_port()
    thread = threading.Thread(
        target=lambda: result.update(answer=cli("channel", "serve", "--port", str(port), "--requests", "1")), daemon=True)
    thread.start()
    body = ""
    for _ in range(100):
        try:
            body = fetch(f"http://127.0.0.1:{port}/")[2]
            break
        except OSError:
            time.sleep(0.05)
    thread.join(timeout=5)
    assert "half way" in body
    code, out, err = result["answer"]
    assert code == EXIT_OK and f"http://127.0.0.1:{port}/" in out and "Only this machine" in out and "?t=" not in out


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# -- governed tasks --------------------------------------------------------------------------------


@pytest.fixture
def pueue(clock):
    return LoggingPueue(clock)


def test_the_governor_posts_what_it_saw_end_and_the_board_shows_both_sides(root, clock, pueue):
    config = write_config(root)
    pueue.add(1, folder=task_folder(root, "importer", f"Build it.\n{TIME_BOX}\n", "low"), root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")  # released
    clock.advance(minutes=2)
    channel.post(config.state_dir, at=clock(), lane="codex", state="done", task="1", text="finished, tests pass")
    pueue.logs[1] = "AssertionError: 3 tests failed\n"
    pueue.finish(1, {"Failed": 1})
    clock.advance(minutes=1)
    [result] = gov.tick("run").outcomes
    assert result.decision == "failed"

    posts, _ = channel.read(config.state_dir)
    assert [(item.by, item.state, item.task) for item in posts] == [("", "done", "1"), ("governor", "blocked", "1")]
    found = channel.build(config, clock())
    [row] = [item for item in found.lanes if item.lane == "codex"]
    assert row.said.text == "finished, tests pass"  # the lane's own word stays the lane's
    assert any(text.startswith("says task 1 is done; the governor recorded it as failed") for text in row.checks)


def test_auto_post_can_be_turned_off(root, clock, pueue):
    config = write_config(root, "[channel]\nauto_post = false\n")
    pueue.add(1, "Running", folder=task_folder(root, "a", f"A.\n{TIME_BOX}\n", "low", files=("RESULT.md",)),
              started=clock(), root=root)
    gov = wired(root, clock, pueue, config)
    gov.tick("run")
    clock.advance(minutes=1)
    pueue.finish(1)
    clock.advance(minutes=1)
    assert len(gov.tick("run").outcomes) == 1
    assert channel.read(config.state_dir)[0] == []
