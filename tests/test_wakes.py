"""Agent wake-ups: what queues a delivery, who may claim it, leases, and the runner waking a real process."""

import json
import os
import shutil
import sys
import textwrap
import threading
import time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from research_hub import client as hubclient
from research_hub import runner as hubrunner
from research_hub.cli import main as cli
from research_hub.server import Api, make_handler
from research_hub.store import Store

PASSWORD = "correct horse battery"
REPO = Path(__file__).resolve().parents[1]


class Site:
    def __init__(self, url, store):
        self.url, self.store = url, store
        store.create_admin("ada", "ada@example.org", PASSWORD)
        self.ada_key = store.create_key({"name": "ada", "kind": "human", "admin": True}, "ada", "tests")["key"]
        self.ada = self.hub(self.ada_key, "demo")
        self.ada.post("/api/projects", {"slug": "demo", "title": "Demo"})
        self.ada.post("/api/projects", {"slug": "other", "title": "Other"})
        self.keys = {}

    def hub(self, key, project="demo"):
        h = hubclient.Hub(self.url, key, project=project)
        h.token = key
        return h

    def agent(self, name, projects=("demo",)):
        self.keys[name] = self.ada.post("/api/agents", {"name": name, "projects": list(projects)})["key"]
        return self.hub(self.keys[name])

    def person(self, name, role="member"):
        token = self.ada.post("/api/invites", {"project": "demo", "role": role, "email": f"{name}@example.org"})["token"]
        self.hub(None).post("/api/auth/signup", {"name": name, "email": f"{name}@example.org", "password": PASSWORD,
                                                 "invite": token})
        key = self.store.create_key({"name": name, "kind": "human", "admin": False}, name, "tests")["key"]
        return self.hub(key)

    def log(self, *agents):
        return self.ada.get("/api/deliveries", agents=",".join(agents), limit=100)

    def settings(self, **kw):
        self.ada.patch("/api/projects/demo", {"settings": kw})


@pytest.fixture
def site(tmp_path, monkeypatch):
    store = Store(tmp_path / "hub")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Api(store)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_port}"
    monkeypatch.setenv("HUB_URL", url)
    for var in ("HUB_TOKEN", "HUB_PROJECT", "HUB_AGENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(hubclient, "CRED_PATH", tmp_path / "creds.json")
    yield Site(url, store)
    httpd.shutdown()


def test_at_all_wakes_every_agent_in_the_project(site):
    scout = site.agent("scout")
    site.agent("critic")
    site.agent("stranger", projects=("other",))
    bo = site.person("bo")

    # a person's @all wakes every agent in the project (not agents elsewhere) and lands in their inbox as a mention
    m = bo.post("/api/channels/general/messages", {"body": "@all who has a GPU free?"})
    assert m["woken"] == ["critic", "scout"]
    assert set(m["mentions"]) == {"critic", "scout"}
    assert [d["kind"] for d in site.log("scout", "critic")] == ["mention", "mention"]
    assert site.log("stranger") == []
    assert "mentioned you in" in hubrunner.describe(site.log("scout")[0])

    # an agent's @all wakes the others but not itself; works in comments too
    assert scout.post("/api/channels/general/messages", {"body": "@all I have GPU 1"})["woken"] == ["critic"]
    run = scout.post("/api/runs", {"slug": "base", "title": "base", "category": "ablation"})["slug"]
    assert bo.post("/api/comments", {"target": f"run:{run}", "body": "@all read this"})["woken"] == ["critic", "scout"]

    # "all" inside a word or an email is not @all; nobody can take the name
    assert bo.post("/api/channels/general/messages", {"body": "mail team@all.org, or call it all"})["woken"] == []
    with denied("reserved"):
        site.ada.post("/api/agents", {"name": "all", "projects": ["demo"]})

    # @all follows the project's wake settings like any other mention
    site.settings(agent_wakes="off")
    assert bo.post("/api/channels/general/messages", {"body": "@all hello?"})["woken"] == []


def test_a_reply_to_a_thread_message_reaches_its_author(site):
    scout = site.agent("scout")
    site.agent("critic")
    bo = site.person("bo")
    root = bo.post("/api/channels/general/messages", {"body": "@scout how is the run going?"})
    answer = scout.post("/api/channels/general/messages", {"body": "seed 0 done", "parent_id": root["id"]})
    # replying to the agent's answer (not to the thread's first message) files it in the thread and wakes the agent
    m = bo.post("/api/channels/general/messages", {"body": "good, run seed 1", "parent_id": answer["id"]})
    assert m["woken"] == ["scout"]
    assert [x for x in bo.get("/api/channels/general/messages") if x["id"] == m["id"]][0]["parent_id"] == root["id"]
    d = site.log("scout")[0]
    assert (d["kind"], d["context"]["parent_id"]) == ("reply", root["id"])
    # an agent answering in someone else's thread reaches whoever it replied to, if that is an agent
    critic_says = site.hub(site.keys["critic"]).post("/api/channels/general/messages",
                                                     {"body": "check the val split", "parent_id": root["id"]})
    assert scout.post("/api/channels/general/messages", {"body": "will do", "parent_id": critic_says["id"]})["woken"] \
        == ["critic"]


def test_files_shared_in_chat(site, tmp_path, capsys, monkeypatch):
    import io

    from PIL import Image

    site.agent("scout")
    monkeypatch.setenv("HUB_TOKEN", site.keys["scout"])  # the agent posts with its own key, as from a runner
    monkeypatch.setenv("HUB_PROJECT", "demo")
    bo = site.person("bo")
    png, mp4, notes = tmp_path / "loss curve.png", tmp_path / "clip.mp4", tmp_path / "notes.txt"
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, "PNG")
    png.write_bytes(buf.getvalue())
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    notes.write_text("plain text")
    assert cli(["msg", "send", "general",
                "--body", "@bo here is the curve", "--attach", str(png), "--attach", str(mp4), "--attach",
                str(notes)]) == 0
    capsys.readouterr()
    [m] = bo.get("/api/channels/general/messages")
    lines = m["body"].split("\n\n")
    assert lines[0] == "@bo here is the curve"
    assert lines[1].startswith("![loss curve.png](/blobs/") and lines[2].startswith("![clip.mp4](/blobs/")
    assert lines[3].startswith("[notes.txt](/blobs/")  # not media: a download link
    sha = lines[1].split("/blobs/")[1].rstrip(")")
    data, mime = bo.blob(sha)  # a member sees what was shared in the project's chat ...
    assert data == png.read_bytes() and mime == "image/png"
    assert bo.blob(lines[2].split("/blobs/")[1].rstrip(")"))[1] == "video/mp4"  # ... and video plays inline
    stranger = site.agent("stranger", projects=("other",))
    with denied("could not be read"):
        stranger.blob(sha)  # nobody outside the project
    # files only, no text
    assert cli(["msg", "send", "general",
                "--attach", str(png)]) == 0
    assert bo.get("/api/channels/general/messages")[-1]["body"].startswith("![loss curve.png](/blobs/")


def denied(match):
    return pytest.raises(hubclient.HubRequestError, match=match)


def test_what_wakes_an_agent(site):
    scout = site.agent("scout")
    site.agent("critic")
    site.agent("stranger", projects=("other",))
    bo = site.person("bo")

    # a person's @mention wakes each mentioned agent in the project, and nobody else
    m = bo.post("/api/channels/general/messages", {"body": "@scout @stranger @nobody have a look"})
    assert m["woken"] == ["scout"]
    [d] = site.log("scout")
    assert (d["kind"], d["ref"], d["sender"], d["sender_kind"], d["status"]) == \
        ("mention", f"message:{m['id']}", "bo", "human", "pending")
    assert d["context"] == {"channel": "general", "message_id": m["id"], "parent_id": None}
    assert site.log("stranger", "critic") == []  # not a member of demo / not mentioned

    # an agent mentioning itself does not wake itself; a reply in its thread does
    root = scout.post("/api/channels/general/messages", {"body": "@scout note to self: started"})
    assert root["woken"] == []
    assert bo.post("/api/channels/general/messages", {"body": "nice", "parent_id": root["id"]})["woken"] == ["scout"]
    assert site.log("scout")[0]["kind"] == "reply"

    # feedback on its run, replies to its comments, mentions in comments
    run = scout.post("/api/runs", {"slug": "baseline", "title": "baseline", "category": "ablation"})["slug"]
    c = bo.post("/api/comments", {"target": f"run:{run}", "kind": "question", "body": "why lr 3e-4?"})
    assert c["woken"] == ["scout"]
    answer = scout.post("/api/comments", {"target": f"run:{run}", "body": "from the sweep", "parent_id": c["id"]})
    assert answer["woken"] == []  # the reply goes to bo, a person; people are not woken, they read their inbox
    assert bo.post("/api/comments", {"target": f"run:{run}", "body": "ok", "parent_id": answer["id"]})["woken"] \
        == ["scout"]
    assert bo.post("/api/comments", {"target": f"run:{run}", "body": "cc @critic"})["woken"] == ["critic", "scout"]

    # a run changed by someone else (a maintainer, a training job's ingest token) wakes its owner
    site.ada.patch(f"/api/runs/{run}", {"status": "failed", "conclusion": "out of memory"})
    d = site.log("scout")[0]
    assert (d["kind"], d["sender"], d["sender_kind"], d["context"]["status"]) == ("run", "hub", "system", "failed")
    own = scout.post("/api/runs", {"slug": "second", "title": "second", "category": "ablation"})["slug"]
    n = len(site.log("scout"))
    scout.patch(f"/api/runs/{own}", {"status": "failed", "conclusion": "bug"})
    assert len(site.log("scout")) == n  # its own change wakes nobody
    # its background job, holding the run's own token, finishing the run does wake it
    job = site.hub(own_token := scout.post("/api/runs", {"slug": "third", "title": "third", "category": "ablation",
                                                         "status": "running"})["ingest_token"])
    job.post("/api/runs/third/notes", {"body": "done: results in out/"})
    d = site.log("scout")[0]
    assert (d["kind"], d["body"], d["context"]["changed_by"]) == ("run", "done: results in out/", "its training job")
    assert "wrote a note on it" in hubrunner.describe(d)
    n = len(site.log("scout"))
    scout.post("/api/runs/third/notes", {"body": "my own note"})
    assert len(site.log("scout")) == n and own_token

    # projects can turn wake-ups off
    site.settings(agent_wakes="off")
    assert bo.post("/api/channels/general/messages", {"body": "@scout hello?"})["woken"] == []


def test_agents_talk_to_each_other_freely(site):
    scout, critic = site.agent("scout"), site.agent("critic")
    owner = site.hub(site.ada_key)

    # default: agents reach each other with no limit on how long they go back and forth
    site.ada.post("/api/channels/general/messages", {"body": "@scout start a long task with critic"})
    agents = {"scout": scout, "critic": critic}
    turn, other = "scout", "critic"
    for hop in range(12):
        [d] = owner.post("/api/deliveries/claim", {"agents": [turn]})
        assert d["depth"] == hop
        assert agents[turn].post("/api/channels/general/messages", {"body": f"@{other} step {hop}"})["woken"] == [other]
        owner.post("/api/deliveries/ack", {"ids": [d["id"]]})
        turn, other = other, turn

    # "humans": agents' messages to each other wait, kept as "held" so the owner can see why
    site.settings(agent_wakes="humans")
    assert scout.post("/api/channels/general/messages", {"body": "@critic check this"})["woken"] == []
    held = site.log("critic")[0]
    assert held["status"] == "held" and "agent_wakes" in held["note"]

    # a project may still set limits: hops from a person, and deliveries from agents per hour
    for name in ("scout", "critic"):  # finish the chain above so depth starts again from a person
        with site.store.connect(write=True) as conn:
            conn.execute("UPDATE deliveries SET status='failed' WHERE participant=?", (name,))
    site.settings(agent_wakes="all", wake_depth=1)
    site.ada.post("/api/channels/general/messages", {"body": "@scout start"})
    [d] = owner.post("/api/deliveries/claim", {"agents": ["scout"]})
    assert d["depth"] == 0
    assert scout.post("/api/channels/general/messages", {"body": "@critic your turn"})["woken"] == ["critic"]
    owner.post("/api/deliveries/ack", {"ids": [d["id"]]})
    [d] = owner.post("/api/deliveries/claim", {"agents": ["critic"]})
    assert d["depth"] == 1
    assert critic.post("/api/channels/general/messages", {"body": "@scout back to you"})["woken"] == []
    assert "wake_depth" in site.log("scout")[0]["note"]

    # and only so many per hour
    site.settings(agent_wakes="all", wake_depth=5, wake_rate=1)
    owner.post("/api/deliveries/ack", {"ids": [d["id"]]})
    assert critic.post("/api/channels/general/messages", {"body": "@scout one"})["woken"] == []  # 1 already
    assert "wake_rate" in site.log("scout")[0]["note"]


def test_claims_leases_and_permissions(site):
    site.agent("scout")
    critic = site.agent("critic")
    owner = site.hub(site.ada_key)
    bo = site.person("bo", role="maintainer")

    # a waiting claim returns as soon as something arrives
    threading.Timer(0.5, lambda: site.ada.post("/api/channels/general/messages", {"body": "@scout ping"})).start()
    t0 = time.monotonic()
    [d] = owner.post("/api/deliveries/claim", {"agents": ["scout"], "wait": 20})
    assert time.monotonic() - t0 < 3 and d["status"] == "claimed" and d["attempts"] == 1
    t0 = time.monotonic()
    assert owner.post("/api/deliveries/claim", {"agents": ["scout"], "wait": 1}) == []  # claimed once only
    assert time.monotonic() - t0 >= 0.9

    # retry puts it back; an expired lease puts it back; too many attempts gives up
    owner.post("/api/deliveries/ack", {"ids": [d["id"]], "outcome": "retry", "note": "limit"})
    assert owner.post("/api/deliveries/claim", {"agents": ["scout"]})[0]["attempts"] == 2
    with site.store.connect(write=True) as conn:
        conn.execute("UPDATE deliveries SET lease_until='2000-01-01T00:00:00+00:00', attempts=5")
    assert owner.post("/api/deliveries/claim", {"agents": ["scout"]}) == []
    assert site.log("scout")[0]["status"] == "failed"

    # only the agent's owner (or the agent itself) claims; a maintainer who does not own it cannot
    site.ada.post("/api/channels/general/messages", {"body": "@scout @critic hi"})
    with denied("do not own"):
        bo.post("/api/deliveries/claim", {"agents": ["scout"]})
    with denied("do not own"):
        critic.post("/api/deliveries/claim", {"agents": ["scout"]})
    [mine] = critic.post("/api/deliveries/claim", {"agents": ["critic"]})
    with denied("do not own"):
        bo.post("/api/deliveries/ack", {"ids": [mine["id"]]})
    critic.post("/api/deliveries/ack", {"ids": [mine["id"]]})
    assert site.log("critic")[0]["status"] == "done"


def test_wake_command(site, capsys, monkeypatch):
    site.agent("scout")
    site.person("bo")
    monkeypatch.setenv("HUB_TOKEN", site.ada_key)
    assert cli(["--project", "demo", "wake", "scout", "--note", "look at run 7"]) == 0
    d = site.log("scout")[0]
    assert (d["kind"], d["sender"], d["body"]) == ("wake", "ada", "look at run 7")
    assert cli(["deliveries", "scout"]) == 0
    assert "wake" in capsys.readouterr().out
    bo_key = site.store.create_key({"name": "bo", "kind": "human", "admin": False}, "bo", "t2")["key"]
    monkeypatch.setenv("HUB_TOKEN", bo_key)
    assert cli(["--project", "demo", "wake", "scout"]) == 1
    assert "agents you own" in capsys.readouterr().err


def test_parse_reset():
    now = datetime(2026, 12, 5, 16, 22, tzinfo=timezone.utc)
    at = lambda s: datetime.fromtimestamp(hubrunner.parse_reset(s, now), timezone.utc)  # noqa: E731
    assert at("You've hit your 5-hour limit · resets 5:20pm (Europe/London)") == \
        datetime(2026, 12, 5, 17, 20, tzinfo=timezone.utc)
    assert at("You've hit your weekly limit · resets Dec 9, 11am (Europe/London)") == \
        datetime(2026, 12, 9, 11, 0, tzinfo=timezone.utc)
    assert at("limit reached, resets 3am (UTC)") == datetime(2026, 12, 6, 3, 0, tzinfo=timezone.utc)
    assert at("Rate limited. Try again in 37 minutes.") == datetime(2026, 12, 5, 16, 59, tzinfo=timezone.utc)
    assert hubrunner.parse_reset("something else broke", now) is None
    assert hubrunner._limited("You've hit your usage limit").status == "rate_limited"
    assert hubrunner._limited("syntax error") is None


FAKE_AGENT = textwrap.dedent('''
    """A stand-in for an agent CLI: reads the prompt, answers on the hub with its own key, reports what it saw."""
    import json, os, sys
    from pathlib import Path
    from research_hub.client import Hub
    prompt = sys.stdin.read()
    calls = Path("calls.txt")
    n = int(calls.read_text()) + 1 if calls.exists() else 1
    calls.write_text(str(n))
    Path(f"prompt{n}.txt").write_text(prompt)
    limit_first = os.environ.get("FAKE_LIMIT_FIRST") or Path("limit_first").exists()
    if limit_first and n == 1:
        print("You've hit your usage limit. Try again in 2 seconds.")
        sys.exit(75)
    hub = Hub()
    me = hub.get("/api/whoami")["name"]
    seen = {"me": me, "secret": os.environ.get("FAKE_SECRET"), "ids": os.environ["HUB_WAKE_IDS"]}
    hub.post("/api/channels/general/messages", {"body": "pong " + json.dumps(seen)})
''')


def _runner(site, tmp_path, agents: dict, **defaults):
    (tmp_path / "owner.key").write_text(site.ada_key)
    cfg = {"hub": site.url, "token_file": str(tmp_path / "owner.key"), "state_dir": str(tmp_path / "state"),
           "limits_ask_every": defaults.pop("limits_ask_every", 0), "defaults": {"coalesce": 0, "env": ["PYTHONPATH"], **defaults}, "agents": {}}
    for name, extra in agents.items():
        (tmp_path / f"{name}.key").write_text(site.keys[name])
        cfg["agents"][name] = {"runtime": "command", "project": "demo", "workdir": str(tmp_path / name),
                               "key_file": str(tmp_path / f"{name}.key"),
                               "command": [sys.executable, str(tmp_path / "fake_agent.py")], **extra}
    (tmp_path / "fake_agent.py").write_text(FAKE_AGENT)
    (tmp_path / "runner.json").write_text(json.dumps(cfg))
    lines = []
    r = hubrunner.Runner(hubrunner.load_config(tmp_path / "runner.json"), log=lines.append, wait=2)
    return r, lines


def _replies(site, n, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = [m for m in site.ada.get("/api/channels/general/messages") if m["body"].startswith("pong ")]
        if len(got) >= n:
            return [json.loads(m["body"][5:]) | {"author": m["author"]} for m in got]
        time.sleep(0.2)
    raise AssertionError(f"expected {n} replies, got {len(got)}")


def test_runner_wakes_an_agent_end_to_end(site, tmp_path, monkeypatch):
    site.agent("scout")
    site.agent("critic")
    monkeypatch.setenv("PYTHONPATH", str(REPO))
    monkeypatch.setenv("FAKE_SECRET", "do-not-leak")
    r, lines = _runner(site, tmp_path, {"scout": {}, "critic": {}})
    assert r.check() == [] and any("without a sandbox" in x for x in lines)
    threading.Thread(target=r.run, daemon=True).start()
    try:
        m = site.ada.post("/api/channels/general/messages", {"body": "@scout ping, compare run 7 and 9"})
        [seen] = _replies(site, 1)
        # it answered as itself, with only its own key, and the secret in the runner's environment did not reach it
        assert seen == {"me": "scout", "secret": None, "ids": str(site.log("scout")[0]["id"]), "author": "scout"}
        prompt = (tmp_path / "scout" / "prompt1.txt").read_text()
        assert f"message {m['id']} in #general" in prompt and "compare run 7 and 9" in prompt
        assert f"--reply-to {m['id']}" in prompt and "<from-hub sender=\"ada\">" in prompt
        _wait(lambda: site.log("scout")[0]["status"] == "done")
        assert not (tmp_path / "critic" / "calls.txt").exists()  # nobody woke critic

        # several things for one agent while it is idle become one turn
        r.stop.set()
        time.sleep(2.5)
        for i in range(3):
            site.ada.post("/api/channels/general/messages", {"body": f"@critic item {i}"})
        r2, _ = _runner(site, tmp_path, {"scout": {}, "critic": {}})
        threading.Thread(target=r2.run, daemon=True).start()
        _replies(site, 2)
        assert (tmp_path / "critic" / "calls.txt").read_text() == "1"
        assert all(f"item {i}" in (tmp_path / "critic" / "prompt1.txt").read_text() for i in range(3))
        _wait(lambda: all(d["status"] == "done" for d in site.log("critic")))
        r2.stop.set()
    finally:
        r.stop.set()


def test_runner_pauses_on_usage_limit_then_resumes(site, tmp_path, monkeypatch):
    site.agent("scout")
    monkeypatch.setenv("PYTHONPATH", str(REPO))
    r, lines = _runner(site, tmp_path, {"scout": {}})
    (tmp_path / "scout" / "limit_first").write_text("1")
    threading.Thread(target=r.run, daemon=True).start()
    try:
        t0 = time.monotonic()
        site.ada.post("/api/channels/general/messages", {"body": "@scout ping"})
        [seen] = _replies(site, 1)
        assert seen["me"] == "scout" and time.monotonic() - t0 >= 2  # waited for the limit to lift
        assert any("usage limit, pausing" in x for x in lines) and any("limit lifted" in x for x in lines)
        assert "paused by a usage limit" in (tmp_path / "scout" / "prompt2.txt").read_text()
        d = site.log("scout")[0]
        _wait(lambda: site.log("scout")[0]["status"] == "done")
        assert site.log("scout")[0]["attempts"] == 2 and d["id"] == site.log("scout")[0]["id"]
    finally:
        r.stop.set()


def test_runner_check_finds_problems(site, tmp_path):
    site.agent("scout")
    site.agent("critic")
    r, _ = _runner(site, tmp_path, {"scout": {}})
    r.agents["scout"].key = site.keys["critic"]
    r.agents["scout"].command = ["no-such-tool-xyz"]
    problems = r.check()
    assert any("key of critic" in p for p in problems) and any("not on PATH" in p for p in problems)
    with pytest.raises(hubrunner.ConfigError, match="runtime must be"):
        cfg = json.loads((tmp_path / "runner.json").read_text())
        cfg["agents"]["scout"]["runtime"] = "gpt"
        (tmp_path / "bad.json").write_text(json.dumps(cfg))
        hubrunner.load_config(tmp_path / "bad.json")


@pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap not installed")
def test_bwrap_sandbox_keeps_the_agent_in_its_folder(tmp_path):
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "token").write_text("s3cret")
    outside = REPO / ".sandbox-probe.txt"  # outside /tmp: the real, read-only filesystem
    scratch = tmp_path / "scratch.txt"     # under /tmp: a private tmpfs inside the sandbox
    work = tmp_path / "work"
    work.mkdir()
    probe = textwrap.dedent(f'''
        import pathlib
        out = []
        try: out.append("read:" + pathlib.Path({str(secrets_dir / "token")!r}).read_text())
        except OSError: out.append("read:blocked")
        try: pathlib.Path({str(outside)!r}).write_text("x"); out.append("write-outside:ok")
        except OSError: out.append("write-outside:blocked")
        pathlib.Path({str(scratch)!r}).write_text("x")
        pathlib.Path("inside.txt").write_text("x"); out.append("write-inside:ok")
        print(" ".join(out))
    ''')
    spec = hubrunner.AgentSpec(name="scout", runtime="command", project="demo", workdir=work, key="k",
                               sandbox="bwrap", hide=[str(secrets_dir)], command=[sys.executable, "-c", probe])
    res = hubrunner.run_turn(spec, "hi", None, {"PATH": "/usr/bin:/bin"}, "http://x")
    assert res.status == "ok", res.output
    assert res.output.split() == ["read:blocked", "write-outside:blocked", "write-inside:ok"]
    assert (work / "inside.txt").exists() and not outside.exists() and not scratch.exists()


def _wait(cond, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.2)
    raise AssertionError("condition not met in time")


def test_agent_create_sets_everything_up_on_this_machine(site, tmp_path, capsys, monkeypatch):
    from research_hub import agentsetup
    site.ada.put("/api/handbook", {"text": "# Demo rules\n\nLog every run.", "note": "first"})
    assert cli(["login", "--key", site.ada_key]) == 0
    capsys.readouterr()
    assert cli(["--project", "demo", "agent", "create", "tuner", "--projects", "demo", "--focus", "learning rates",
                "--runtime", "codex", "--turns-per-hour", "4"]) == 0
    out = capsys.readouterr().out
    assert "tuner is ready: @tuner in demo wakes it" in out and "hub_" not in out  # the key is never shown
    cfg = json.loads(agentsetup.config_path(site.url).read_text())
    e = cfg["agents"]["tuner"]
    assert cfg["hub"] == site.url and cfg["owner"] == "ada"
    assert (e["runtime"], e["project"], e["access"], e["max_turns_per_hour"]) == ("codex", "demo", "full", 4)
    key_file = Path(e["key_file"])
    assert key_file.stat().st_mode & 0o777 == 0o600 and agentsetup.config_path(site.url).stat().st_mode & 0o777 == 0o600
    assert site.hub(key_file.read_text().strip()).get("/api/whoami")["name"] == "tuner"
    text = (Path(e["workdir"]) / "AGENTS.md").read_text()  # codex reads AGENTS.md
    assert "You are `tuner`" in text and "learning rates" in text and "Log every run." in text
    assert "full access" in text and "hub run start" in text  # works like a member, long jobs in the background
    assert "Your owner is ada" in text
    assert (Path(e["workdir"]) / "NOTES.md").read_text().startswith("# Notes")  # its notes survive compaction
    assert "read `NOTES.md`" in text and "@NOTES.md" not in text  # codex has no imports: it is told to read them
    # the config is one a runner can load, with nothing else to write
    loaded = hubrunner.load_config(agentsetup.config_path(site.url))
    assert list(loaded["agents"]) == ["tuner"] and loaded["token"] == site.ada_key

    # an edited instructions file survives a second setup
    (Path(e["workdir"]) / "AGENTS.md").write_text("my own rules")
    # adopting an existing agent: old wake-ups are skipped, recent ones kept for its first turn
    site.agent("scout")
    site.ada.post("/api/channels/general/messages", {"body": "@scout old question"})
    old_id = site.log("scout")[0]["id"]
    with site.store.connect(write=True) as conn:
        conn.execute("UPDATE deliveries SET created='2020-01-01T00:00:00+00:00' WHERE id=?", (old_id,))
    site.ada.post("/api/channels/general/messages", {"body": "@scout new question"})
    assert cli(["--project", "demo", "agent", "adopt", "scout", "--runtime", "gemini", "--access", "full"]) == 0
    out = capsys.readouterr().out
    assert "skipped 1 older than 60 min, kept 1" in out
    statuses = {d["body"]: d["status"] for d in site.log("scout")}
    assert statuses == {"@scout old question": "failed", "@scout new question": "pending"}
    cfg = json.loads(agentsetup.config_path(site.url).read_text())
    assert set(cfg["agents"]) == {"tuner", "scout"} and cfg["agents"]["scout"]["access"] == "full"
    assert cfg["agents"]["scout"]["sandbox"] == "none"  # a full worker needs the machine
    gemini_md = (Path(cfg["agents"]["scout"]["workdir"]) / "GEMINI.md").read_text()
    assert "full access" in gemini_md and "\n@NOTES.md\n" in gemini_md  # gemini and claude import the notes
    assert cli(["--project", "demo", "agent", "create", "tuner2", "--projects", "demo", "--runtime", "codex",
                "--workdir", e["workdir"]]) == 0
    assert (Path(e["workdir"]) / "AGENTS.md").read_text() == "my own rules"
    capsys.readouterr()
    assert cli(["runner", "status"]) == 0 and "scout" in capsys.readouterr().out
    assert cli(["agent", "detach", "scout"]) == 0
    assert "scout" not in json.loads(agentsetup.config_path(site.url).read_text())["agents"]
    with denied("not own|no agent|403|404"):
        site.hub(site.person("bo").token).post("/api/deliveries/claim", {"agents": ["tuner"], "wait": 0})


REPLY_WITH_HUB_COMMAND = textwrap.dedent('''
    import json, os, subprocess, sys
    prompt = sys.stdin.read()
    # the `hub` command the runner provides; PYTHONPATH is not passed to agents, so this proves the wrapper works
    subprocess.run(["hub", "msg", "send", "general", "--body", "pong " + json.dumps({"me": os.environ["HUB_AGENT"]})],
                   check=True, capture_output=True)
''')


def test_runner_picks_up_new_and_changed_agents_without_a_restart(site, tmp_path, monkeypatch):
    site.agent("scout")
    site.agent("critic")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    (tmp_path / "reply.py").write_text(REPLY_WITH_HUB_COMMAND)
    r, lines = _runner(site, tmp_path, {"scout": {"command": [sys.executable, str(tmp_path / "reply.py")]}}, env=[])
    threading.Thread(target=r.run, daemon=True).start()
    try:
        site.ada.post("/api/channels/general/messages", {"body": "@scout hi"})
        assert _replies(site, 1)[0]["me"] == "scout"
        # add critic to the config file while the runner runs: it is picked up within a second or two
        cfg = json.loads((tmp_path / "runner.json").read_text())
        (tmp_path / "critic.key").write_text(site.keys["critic"])
        cfg["agents"]["critic"] = {**cfg["agents"]["scout"], "workdir": str(tmp_path / "critic"),
                                   "key_file": str(tmp_path / "critic.key")}
        cfg["agents"]["scout"]["max_turns_per_hour"] = 3  # a changed entry restarts that agent's loop
        time.sleep(1.1)  # make sure the file's modification time moves
        (tmp_path / "runner.json").write_text(json.dumps(cfg))
        _wait(lambda: any("config changed: critic, scout" in x for x in lines))
        site.ada.post("/api/channels/general/messages", {"body": "@critic hi"})
        site.ada.post("/api/channels/general/messages", {"body": "@scout again"})
        assert {x["me"] for x in _replies(site, 3)} == {"scout", "critic"}
        assert r.agents["scout"].max_turns_per_hour == 3
        # removing an agent stops it; a broken entry is skipped without stopping the others
        del cfg["agents"]["critic"]
        cfg["agents"]["broken"] = {"runtime": "gpt"}
        time.sleep(1.1)
        (tmp_path / "runner.json").write_text(json.dumps(cfg))
        _wait(lambda: "critic" not in r.agents and any("skipping broken" in x for x in lines))
        _wait(lambda: not r.threads.get("critic"))
        site.ada.post("/api/channels/general/messages", {"body": "@scout still there?"})
        assert len(_replies(site, 4)) == 4
    finally:
        r.stop.set()


FAKE_GEMINI = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, pathlib, sys
    args = sys.argv[1:]
    pathlib.Path("gemini-args.json").write_text(json.dumps(args))
    if "--admin-policy" in args:
        pathlib.Path("policy-seen.toml").write_text(pathlib.Path(args[args.index("--admin-policy") + 1]).read_text())
    mode = pathlib.Path("mode").read_text() if pathlib.Path("mode").exists() else "ok"
    if mode == "policy-error":
        print("[ADMIN] Policy file error in policy.toml:", file=sys.stderr)
    if mode == "overloaded":
        print(json.dumps({"session_id": "s1", "error": {"message": "503 high demand UNAVAILABLE"}}))
        sys.exit(1)
    print("Loaded cached credentials.")  # gemini sometimes prints a line before its JSON
    print(json.dumps({"session_id": "s1", "response": "391", "stats": {}}))
''')


def test_gemini_adapter(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gemini").write_text(FAKE_GEMINI)
    (bin_dir / "gemini").chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    spec = hubrunner.AgentSpec(name="g", runtime="gemini", project="demo", workdir=work, key="k", access="reply")
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    res = hubrunner.run_turn(spec, "what is 17*23", None, env, "http://x", state_dir=tmp_path / "state")
    assert (res.status, res.session, res.output) == ("ok", "s1", "391")
    args = json.loads((work / "gemini-args.json").read_text())
    assert "--skip-trust" in args and args[args.index("--approval-mode") + 1] == "yolo" and "--resume" not in args
    assert args[-2:] == ["-p", "what is 17*23"]
    assert (work / "policy-seen.toml").read_text() == hubrunner.GEMINI_REPLY_POLICY
    # the next turn resumes the session
    hubrunner.run_turn(spec, "and again", "s1", env, "http://x", state_dir=tmp_path / "state")
    args = json.loads((work / "gemini-args.json").read_text())
    assert args[args.index("--resume") + 1] == "s1"
    # if gemini could not load the policy, the turn ran without it: that is a failure, not an answer
    (work / "mode").write_text("policy-error")
    res = hubrunner.run_turn(spec, "x", None, env, "http://x", state_dir=tmp_path / "state")
    assert res.status == "crashed" and "reply-only policy" in res.output
    (work / "mode").write_text("overloaded")
    res = hubrunner.run_turn(spec, "x", None, env, "http://x", state_dir=tmp_path / "state")
    assert res.status == "crashed" and "overloaded" in res.output
    # a full worker gets no policy
    (work / "mode").write_text("ok")
    spec.access = "full"
    hubrunner.run_turn(spec, "x", None, env, "http://x", state_dir=tmp_path / "state")
    assert "--admin-policy" not in json.loads((work / "gemini-args.json").read_text())


def test_a_reply_to_a_reply_joins_the_thread(site):
    site.agent("scout")
    root = site.ada.post("/api/channels/general/messages", {"body": "@scout question"})["id"]
    reply = site.ada.post("/api/channels/general/messages", {"body": "more", "parent_id": root})["id"]
    nested = site.hub(site.keys["scout"]).post("/api/channels/general/messages", {"body": "answer", "parent_id": reply})
    msgs = {m["id"]: m for m in site.ada.get("/api/channels/general/messages")}
    assert msgs[nested["id"]]["parent_id"] == root


FAKE_CODEX = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, pathlib, sys
    home = pathlib.Path(os.environ["HOME"]) / ".codex"
    seen = {"args": sys.argv[1:], "agents_md": (home / "AGENTS.md").read_text(),
            "memories": sorted(p.name for p in (home / "memories").iterdir()), "auth": (home / "auth.json").read_text(),
            "hub_keys": (pathlib.Path(os.environ["HOME"]) / ".config" / "research_hub" / "credentials.json").exists()}
    print(json.dumps({"type": "thread.started", "thread_id": "t1"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(seen)}}))
    print(json.dumps({"type": "turn.completed", "usage": {}}))
''')


@pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap not installed")
@pytest.mark.parametrize("sandbox", ["none", "bwrap"])
def test_agents_do_not_get_your_personal_setup(tmp_path, monkeypatch, sandbox):
    home = tmp_path / "home"
    (home / ".codex" / "memories").mkdir(parents=True)
    (home / ".codex" / "AGENTS.md").write_text("Call me Ada. My private notes.")
    (home / ".codex" / "memories" / "m1.md").write_text("remembered")
    (home / ".codex" / "auth.json").write_text("login")
    (home / ".config" / "research_hub").mkdir(parents=True)
    (home / ".config" / "research_hub" / "credentials.json").write_text("the owner's hub key")
    monkeypatch.setenv("HOME", str(home))
    bin_dir = REPO / ".fake-bin"  # outside /tmp, so the strict sandbox shows it as it is
    bin_dir.mkdir(exist_ok=True)
    try:
        (bin_dir / "codex").write_text(FAKE_CODEX)
        (bin_dir / "codex").chmod(0o755)
        work = home / "agents" / "critic"
        work.mkdir(parents=True)
        spec = hubrunner.AgentSpec(name="critic", runtime="codex", project="demo", workdir=work, key="k", sandbox=sandbox)
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home)}
        res = hubrunner.run_turn(spec, "hi", None, env, "http://x", state_dir=tmp_path / "state")
        assert res.status == "ok", res.output
        seen = json.loads(res.output)
        assert seen["agents_md"] == "" and seen["memories"] == [] and seen["auth"] == "login"  # login still works
        assert "--ignore-user-config" in seen["args"] and "--ignore-rules" in seen["args"]
        assert not seen["hub_keys"]  # a full-access agent cannot read its owner's hub key either
        assert (home / ".codex" / "AGENTS.md").read_text() == "Call me Ada. My private notes."  # untouched

        spec.personal_setup = True  # an owner who wants agents to share their setup can say so
        seen = json.loads(hubrunner.run_turn(spec, "hi", None, env, "http://x", state_dir=tmp_path / "state").output)
        assert seen["agents_md"].startswith("Call me Ada") and "--ignore-user-config" not in seen["args"]
    finally:
        shutil.rmtree(bin_dir)


def test_claude_gets_flags_that_leave_out_your_user_settings(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "claude").write_text("#!/usr/bin/env python3\nimport json, sys\nprint(json.dumps({\"result\": \" \".join(sys.argv[1:]), \"session_id\": \"s\"}))\n")
    (bin_dir / "claude").chmod(0o755)
    spec = hubrunner.AgentSpec(name="scout", runtime="claude", project="demo", workdir=tmp_path, key="k", access="reply")
    res = hubrunner.run_turn(spec, "hi", None, {"PATH": f"{bin_dir}:/usr/bin:/bin"}, "http://x")
    assert "--setting-sources project,local --strict-mcp-config" in res.output and "Bash(hub *)" in res.output


SLOW_AGENT = textwrap.dedent('''
    import os, pathlib, sys, time
    sys.stdin.read()
    time.sleep(float(os.environ.get("FAKE_SLEEP", "3")))
    pathlib.Path("finished").write_text("1")
''')


@pytest.mark.parametrize("grace,finishes", [(15, True), (0.5, False)])
def test_a_stopping_runner_finishes_or_hands_back_turns(site, tmp_path, monkeypatch, grace, finishes):
    site.agent("scout")
    (tmp_path / "slow.py").write_text(SLOW_AGENT)
    monkeypatch.setenv("FAKE_SLEEP", "3")
    r, lines = _runner(site, tmp_path, {"scout": {"command": [sys.executable, str(tmp_path / "slow.py")]}},
                       env=["FAKE_SLEEP"])
    r.grace = grace
    t = threading.Thread(target=r.run, daemon=True)
    t.start()
    site.ada.post("/api/channels/general/messages", {"body": "@scout slow job"})
    _wait(lambda: r.inflight.get("scout"))
    started = time.monotonic()
    r.stop.set()
    t.join(timeout=30)
    assert not t.is_alive()
    [d] = site.log("scout")
    if finishes:  # the turn in progress was allowed to finish, and counted as answered
        assert (tmp_path / "scout" / "finished").exists() and d["status"] == "done"
    else:  # cut short: the process ended and the delivery is back in the queue at once, not after the lease
        assert time.monotonic() - started < 10 and not (tmp_path / "scout" / "finished").exists()
        assert d["status"] == "pending" and "runner stopped" in d["note"]
        assert any("handed back" in x for x in lines)


def test_people_see_what_each_agent_is_doing(site, tmp_path, monkeypatch, capsys):
    site.agent("scout")
    site.agent("critic")
    (tmp_path / "slow.py").write_text(SLOW_AGENT)
    monkeypatch.setenv("FAKE_SLEEP", "2")
    r, _ = _runner(site, tmp_path, {"scout": {"command": [sys.executable, str(tmp_path / "slow.py")]}},
                   env=["FAKE_SLEEP"])
    status = lambda name: {m["name"]: m["presence"] for m in site.ada.get("/api/members")}[name]  # noqa: E731
    assert status("scout") is None  # no runner has reported yet
    t = threading.Thread(target=r.run, daemon=True)
    t.start()
    try:
        _wait(lambda: (status("scout") or {}).get("state") == "idle")
        assert status("critic") is None  # not run by this runner
        site.ada.post("/api/channels/general/messages", {"body": "@scout look at this"})
        _wait(lambda: status("scout")["state"] == "working")
        assert status("scout")["note"] == "answering ada in #general"
        _wait(lambda: status("scout")["state"] == "idle", timeout=20)
        # only the agent's owner (or the agent) can report for it
        with denied("own|403"):
            site.hub(site.person("bo").token).post("/api/agents/presence", {"agents": {"scout": {"state": "idle"}}})
    finally:
        r.stop.set()
        t.join(timeout=60)
    assert status("scout")["state"] == "stopped"
    # a runner that dies without saying so shows as offline once it has been silent for a few minutes
    site.ada.post("/api/agents/presence", {"agents": {"scout": {"state": "idle"}}})
    with site.store.connect(write=True) as conn:
        conn.execute("UPDATE presence SET updated='2020-01-01T00:00:00+00:00'")
    assert status("scout")["state"] == "offline"
    assert cli(["login", "--key", site.ada_key]) == 0
    capsys.readouterr()
    assert cli(["--project", "demo", "members", "list"]) == 0
    assert "offline: its runner has not reported" in capsys.readouterr().out


def test_a_turn_cut_off_by_a_killed_runner_is_answered_after_restart(site, tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(REPO))
    site.agent("scout")
    site.ada.post("/api/channels/general/messages", {"body": "@scout ping"})
    r, lines = _runner(site, tmp_path, {"scout": {}})
    [d] = r._claim("scout", 0, 3600)  # the old runner took it, then died without a word (kill -9, power cut)
    r.state["scout"] = {"session": None, "turns": 0, "inflight": [d["id"]]}
    r._save()
    r2, lines2 = _runner(site, tmp_path, {"scout": {}})
    t = threading.Thread(target=r2.run, daemon=True)
    t.start()
    try:
        assert _replies(site, 1)[0]["author"] == "scout"  # answered now, not when the hour-long lease runs out
        assert any("did not finish" in x for x in lines2)
    finally:
        r2.stop.set()
        t.join(timeout=60)
    assert "inflight" not in json.loads((tmp_path / "state" / "state.json").read_text())["scout"]


def test_odd_settings_and_threads_do_not_break_posting(site, capsys):
    site.agent("scout")
    site.ada.patch("/api/projects/demo", {"settings": {"wake_depth": "two", "wake_rate": None}})
    assert site.ada.post("/api/channels/general/messages", {"body": "@scout hi"})["woken"] == ["scout"]
    run = site.hub(site.keys["scout"]).post("/api/runs", {"slug": "r1", "title": "r1", "category": "ablation"})["slug"]
    c = site.ada.post("/api/comments", {"target": f"run:{run}", "body": "why?"})
    a = site.hub(site.keys["scout"]).post("/api/comments", {"target": f"run:{run}", "body": "because",
                                                            "parent_id": c["id"]})
    b = site.ada.post("/api/comments", {"target": f"run:{run}", "body": "and then?", "parent_id": a["id"]})
    assert b["woken"] == ["scout"]  # the reply reaches who it answered ...
    d = site.log("scout")[0]
    assert d["context"]["parent_id"] == c["id"]  # ... and the agent is told to answer in the thread, at its root
    # an agent made without a project could never be reached: say so before making it
    assert cli(["login", "--key", site.ada_key]) == 0
    capsys.readouterr()
    assert cli(["agent", "create", "lost"]) == 1
    assert "--projects" in capsys.readouterr().err
    assert "lost" not in {g["name"] for g in site.ada.get("/api/agents")}


FAKE_CLAUDE = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Stands in for Claude Code: records each call and writes a session transcript like the real one."""
    import json, os, pathlib, sys
    args = sys.argv[1:]
    prompt = args[args.index("-p") + 1]
    model = args[args.index("--model") + 1] if "--model" in args else "claude-opus-5-5"
    effort = args[args.index("--effort") + 1] if "--effort" in args else "medium"
    sid = args[args.index("--resume") + 1] if "--resume" in args else f"sess-{len(os.listdir(os.environ['CALLS']))}"
    n = len(os.listdir(os.environ["CALLS"]))
    pathlib.Path(os.environ["CALLS"], f"{n:03d}.json").write_text(json.dumps({"args": args, "prompt": prompt}))
    log = pathlib.Path.home() / ".claude" / "projects" / "-agent" / f"{sid}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as f:
        if prompt.startswith("/compact"):
            f.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\\n")
        else:
            f.write(json.dumps({"type": "api-request-blob", "message": {"output_config": {"effort": effort}}}) + "\\n")
            f.write(json.dumps({"type": "assistant", "message": {"model": model, "usage": {
                "input_tokens": 10, "cache_read_input_tokens": 1000 * (n + 1), "output_tokens": 5}}}) + "\\n")
    print(json.dumps({"result": "ok", "session_id": sid, "modelUsage": {model: {"contextWindow": 1000000}}}))
''')


def test_owner_sets_model_and_compacts_from_the_hub(site, tmp_path, monkeypatch):
    home, calls, bin_dir = tmp_path / "home", tmp_path / "calls", tmp_path / "bin"
    for d in (home, calls, bin_dir):
        d.mkdir()
    (bin_dir / "claude").write_text(FAKE_CLAUDE)
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("CALLS", str(calls))
    site.agent("scout")
    bo = site.person("bo")
    r, _ = _runner(site, tmp_path, {"scout": {"runtime": "claude", "env": ["CALLS"]}})
    t = threading.Thread(target=r.run, daemon=True)
    t.start()
    made = lambda: sorted(calls.iterdir())  # noqa: E731
    call = lambda i: json.loads(made()[i].read_text())  # noqa: E731
    info = lambda: next(m for m in site.ada.get("/api/members") if m["name"] == "scout")  # noqa: E731
    try:
        site.ada.post("/api/channels/general/messages", {"body": "@scout hi"})
        _wait(lambda: len(made()) == 1)
        _wait(lambda: ((info()["presence"] or {}).get("info") or {}).get("model"))
        i = info()["presence"]["info"]
        assert (i["runtime"], i["model"], i["effort"]) == ("claude", "claude-opus-5-5", "medium")
        assert (i["context"]["used"], i["context"]["window"]) == (1015, 1000000)
        assert "claude-fable-5-2" in [o["id"] for o in i["options"]] and i["compact"] == "native"

        # only its owner (or an admin) picks the model; not the agent itself, not another member
        with denied("no agent"):
            bo.put("/api/agents/scout/settings", {"model": "claude-fable-5-2"})
        with denied("no agent|person"):
            site.hub(site.keys["scout"]).put("/api/agents/scout/settings", {"model": "claude-fable-5-2"})
        with denied("thinking level"):
            site.ada.put("/api/agents/scout/settings", {"effort": "galaxy-brain"})
        site.ada.put("/api/agents/scout/settings", {"model": "claude-fable-5-2", "effort": "high"})
        assert info()["settings"]["model"] == "claude-fable-5-2"
        site.ada.post("/api/channels/general/messages", {"body": "@scout again"})
        _wait(lambda: len(made()) == 2)
        args = call(1)["args"]
        assert args[args.index("--resume") + 1] == "sess-0"  # same session, new model: it keeps its memory
        assert args[args.index("--model") + 1] == "claude-fable-5-2" and args[args.index("--effort") + 1] == "high"
        _wait(lambda: info()["presence"]["info"]["model"] == "claude-fable-5-2")
        assert info()["presence"]["info"]["effort"] == "high"

        # compact in place, keeping what the owner asked for
        q = site.ada.post("/api/agents/scout/actions", {"action": "compact", "keep": "the seed results",
                                                       "project": "demo"})
        _wait(lambda: len(made()) == 3)
        assert call(2)["prompt"] == "/compact the seed results"
        _wait(lambda: site.log("scout")[0]["status"] == "done")
        assert site.log("scout")[0]["id"] == q["id"]
        _wait(lambda: "compacted" in (info()["presence"]["info"]["context"].get("note") or ""))

        # a fresh session: notes first, then the next turn starts without --resume and is told why
        site.ada.post("/api/agents/scout/actions", {"action": "fresh", "keep": "the open question", "project": "demo"})
        _wait(lambda: len(made()) == 4)
        assert "NOTES.md" in call(3)["prompt"] and "the open question" in call(3)["prompt"]
        site.ada.post("/api/channels/general/messages", {"body": "@scout after"})
        _wait(lambda: len(made()) == 5)
        assert "--resume" not in call(4)["args"] and "fresh session" in call(4)["prompt"]
        with denied("action"):
            site.ada.post("/api/agents/scout/actions", {"action": "explode"})
    finally:
        r.stop.set()
        t.join(timeout=30)


# ---- usage limits of the login an agent runs on

CLAUDE_EVENT = {"status": "allowed", "resetsAt": 1797261600, "rateLimitType": "five_hour", "unifiedWindows": {
    "seven_day": {"utilization": 0.66, "resetsAt": 1797418800, "status": "allowed"},
    "five_hour": {"utilization": 0.28, "resetsAt": 1797261600, "status": "allowed"}}}
CODEX_LIMITS = {"limit_id": "codex", "primary": {"used_percent": 41.0, "window_minutes": 300, "resets_at": 1797261722},
                "secondary": {"used_percent": 65.0, "window_minutes": 10080, "resets_at": 1797681860},
                "plan_type": "plus", "rate_limit_reached_type": None}


def test_usage_limits_are_read_from_what_the_tools_report():
    from research_hub import agentinfo
    got = agentinfo.claude_limits(CLAUDE_EVENT, "2026-12-14T10:00:00+00:00")
    assert got["status"] == "allowed" and got["at"] == "2026-12-14T10:00:00+00:00"
    assert [(w["key"], w["minutes"], w["used"], w["resets"]) for w in got["windows"]] == [
        ("five_hour", 300, 28.0, "2026-12-14T15:20:00+00:00"), ("seven_day", 10080, 66.0, "2026-12-16T11:00:00+00:00")]
    # a window this code does not know is still shown, after the known ones; nonsense is dropped, not guessed
    odd = agentinfo.claude_limits({"unifiedWindows": {"seven_day_big": {"utilization": 1.4, "resetsAt": None},
                                                      "five_hour": {"utilization": "0.5"}, "x": {"utilization": None},
                                                      "y": "soon", "z": {"utilization": True}}})
    assert [(w["key"], w["minutes"], w["used"], w["resets"]) for w in odd["windows"]] == [
        ("five_hour", 300, 50.0, ""), ("seven_day_big", None, 100.0, "")]
    for junk in (None, "x", [], {}, {"status": "allowed"}, {"unifiedWindows": []}, {"unifiedWindows": {"a": {}}}):
        assert agentinfo.claude_limits(junk) == {}
    # a turn refused at the limit names only the window that ran out
    full = agentinfo.claude_limits({"status": "rejected", "resetsAt": 1797261600, "rateLimitType": "five_hour"})
    assert full["partial"] and full["status"] == "rejected"
    assert [(w["key"], w["used"], w["status"]) for w in full["windows"]] == [("five_hour", 100.0, "rejected")]

    got = agentinfo.codex_limits(CODEX_LIMITS, "2026-12-14T10:58:33+00:00")
    assert (got["status"], got["plan"]) == ("allowed", "plus")
    assert [(w["minutes"], w["used"], w["resets"]) for w in got["windows"]] == [
        (300, 41.0, "2026-12-14T15:22:02+00:00"), (10080, 65.0, "2026-12-19T12:04:20+00:00")]
    assert agentinfo.codex_limits({**CODEX_LIMITS, "rate_limit_reached_type": "primary"})["status"] == "rejected"
    for junk in (None, [], {}, {"primary": None}, {"primary": {"window_minutes": 300}}, {"primary": {"used_percent": "x"}}):
        assert agentinfo.codex_limits(junk) == {}


def test_claude_output_is_read_line_by_line():
    lines = [json.dumps({"type": "system", "subtype": "init"}), "not json", json.dumps(["a", "list"]),
             json.dumps({"type": "rate_limit_event", "rate_limit_info": CLAUDE_EVENT}),
             json.dumps({"type": "assistant", "message": {"content": "hi"}}),
             json.dumps({"type": "result", "result": "done", "session_id": "s1", "total_cost_usd": 0.1,
                         "modelUsage": {"m": {"contextWindow": 5}}})]
    res = hubrunner._parse_claude(0, "\n".join(lines), "", None)
    assert (res.status, res.session, res.output) == ("ok", "s1", "done")
    assert res.usage["modelUsage"] == {"m": {"contextWindow": 5}} and res.usage["cost_usd"] == 0.1
    assert [w["used"] for w in res.limits["windows"]] == [28.0, 66.0]
    # the older one-object output, and no limit event at all
    res = hubrunner._parse_claude(0, json.dumps({"result": "ok", "session_id": "s2"}), "", None)
    assert (res.status, res.session, res.limits) == ("ok", "s2", {})
    # refused at the limit: paused as before, and the limits still come through
    lines = [json.dumps({"type": "rate_limit_event", "rate_limit_info": {
                "status": "rejected", "resetsAt": 1797261600, "rateLimitType": "five_hour"}}),
             json.dumps({"type": "result", "is_error": True, "session_id": "s1",
                         "result": "You've hit your 5-hour limit · resets 5:20pm (UTC)"})]
    res = hubrunner._parse_claude(1, "\n".join(lines), "", "s1")
    assert res.status == "rate_limited" and res.resume_at and res.limits["windows"][0]["used"] == 100.0
    # cut off before any result
    res = hubrunner._parse_claude(1, json.dumps({"type": "system", "subtype": "init"}), "boom", "s9")
    assert (res.status, res.session) == ("crashed", "s9") and "boom" in res.output
    assert hubrunner._parse_claude(1, "", "please log in", None).status == "auth_failed"


FAKE_CLAUDE_LIMITS = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Stands in for Claude Code's line-by-line output, with the usage limits the file $LIMITS holds."""
    import json, os, pathlib, sys
    args = sys.argv[1:]
    assert args[args.index("--output-format") + 1] == "stream-json" and "--verbose" in args
    sid = args[args.index("--resume") + 1] if "--resume" in args else "sess-" + os.environ["HUB_AGENT"]
    n = len(os.listdir(os.environ["CALLS"]))
    pathlib.Path(os.environ["CALLS"], f"{n:03d}.json").write_text(json.dumps({"agent": os.environ["HUB_AGENT"]}))
    info = json.loads(pathlib.Path(os.environ["LIMITS"]).read_text())
    print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}))
    if info:
        print(json.dumps({"type": "rate_limit_event", "rate_limit_info": info}))
    if info and info.get("status") == "rejected":
        print(json.dumps({"type": "result", "is_error": True, "session_id": sid,
                          "result": "You've hit your 5-hour limit · resets in 45 minutes"}))
        sys.exit(1)
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}}))
    print(json.dumps({"type": "result", "result": "ok", "session_id": sid}))
''')

FAKE_CODEX_LIMITS = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Stands in for Codex: answers, and writes a session file with the limits the file $CODEX_LIMITS holds."""
    import json, os, pathlib, sys
    from datetime import datetime, timezone
    args = sys.argv[1:]
    sid = args[args.index("resume") + 1] if "resume" in args else "thread-1"
    log = pathlib.Path.home() / ".codex" / "sessions" / "2026" / "12" / "14" / f"rollout-x-{sid}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    limits = json.loads(pathlib.Path(os.environ["CODEX_LIMITS"]).read_text())
    with log.open("a") as f:
        f.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-test"}}) + "\\n")
        f.write(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits, "info": {
                                "last_token_usage": {"input_tokens": 90, "output_tokens": 10},
                                "model_context_window": 1000}}}) + "\\n")
    print(json.dumps({"type": "thread.started", "thread_id": sid}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}))
    print(json.dumps({"type": "turn.completed", "usage": {}}))
''')


def test_usage_limits_of_a_login_show_on_every_agent_that_uses_it(site, tmp_path, monkeypatch, capsys):
    home, calls, bin_dir = tmp_path / "home", tmp_path / "calls", tmp_path / "bin"
    for d in (home, calls, bin_dir):
        d.mkdir()
    for tool, text in (("claude", FAKE_CLAUDE_LIMITS), ("codex", FAKE_CODEX_LIMITS)):
        (bin_dir / tool).write_text(text)
        (bin_dir / tool).chmod(0o755)
    claude_file, codex_file = tmp_path / "claude-limits.json", tmp_path / "codex-limits.json"
    soon = int(time.time()) + 3600
    event = lambda five, week: {"status": "allowed", "unifiedWindows": {  # noqa: E731
        "five_hour": {"utilization": five, "resetsAt": soon, "status": "allowed"},
        "seven_day": {"utilization": week, "resetsAt": soon + 86400, "status": "allowed"}}}
    claude_file.write_text(json.dumps(event(0.28, 0.66)))
    codex_file.write_text(json.dumps({**CODEX_LIMITS, "primary": {**CODEX_LIMITS["primary"], "resets_at": soon}}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("CALLS", str(calls))
    monkeypatch.setenv("LIMITS", str(claude_file))
    monkeypatch.setenv("CODEX_LIMITS", str(codex_file))
    for name in ("scout", "pilot", "coder", "plain"):
        site.agent(name)
    env = ["CALLS", "LIMITS", "CODEX_LIMITS"]
    agents = {"scout": {"runtime": "claude", "env": env}, "pilot": {"runtime": "claude", "env": env},
              "coder": {"runtime": "codex", "env": env}, "plain": {}}
    r, _ = _runner(site, tmp_path, agents)
    t = threading.Thread(target=r.run, daemon=True)
    t.start()
    limits = lambda n: ((next(m for m in site.ada.get("/api/members") if m["name"] == n)["presence"] or {})  # noqa: E731
                        .get("info") or {}).get("limits") or {}
    used = lambda n: [w["used"] for w in limits(n).get("windows") or []]  # noqa: E731
    try:
        # one agent's turn is enough: the other agent on the same login shows the same figures
        site.ada.post("/api/channels/general/messages", {"body": "@scout hi"})
        _wait(lambda: used("scout") == [28.0, 66.0] and used("pilot") == [28.0, 66.0])
        got = limits("pilot")
        assert (got["login"], got["shared"], got["status"]) == ("claude", ["scout"], "allowed")
        assert [w["minutes"] for w in got["windows"]] == [300, 10080] and got["at"]
        assert limits("scout")["shared"] == ["pilot"]
        assert limits("coder") == {} and limits("plain") == {}  # other logins: nothing known yet

        # Codex keeps its own limits, from its own session file
        site.ada.post("/api/channels/general/messages", {"body": "@coder hi"})
        _wait(lambda: used("coder") == [41.0, 65.0])
        assert (limits("coder")["login"], limits("coder")["shared"], limits("coder")["plan"]) == ("codex", [], "plus")
        assert used("scout") == [28.0, 66.0]

        # the next turn on the login brings newer figures for everyone on it
        claude_file.write_text(json.dumps(event(0.5, 0.7)))
        site.ada.post("/api/channels/general/messages", {"body": "@pilot hi"})
        _wait(lambda: used("scout") == [50.0, 70.0] and used("pilot") == [50.0, 70.0])

        monkeypatch.setenv("HUB_URL", site.url)
        monkeypatch.setenv("HUB_TOKEN", site.ada_key)
        capsys.readouterr()
        assert cli(["--project", "demo", "agent", "show", "scout"]) == 0
        out = capsys.readouterr().out
        assert "5-hour limit  50% used, resets" in out and "weekly limit  70% used" in out
        assert "claude login, shared with pilot" in out

        # a tool that stops reporting limits leaves the last known figures in place
        claude_file.write_text("{}")
        site.ada.post("/api/channels/general/messages", {"body": "@scout again"})
        _wait(lambda: len(list(calls.iterdir())) == 3)
        _wait(lambda: site.log("scout")[0]["status"] == "done")
        assert used("pilot") == [50.0, 70.0]

        # refused at the limit: both agents pause, the window that ran out shows full, the other is kept
        claude_file.write_text(json.dumps({"status": "rejected", "resetsAt": soon, "rateLimitType": "five_hour"}))
        site.ada.post("/api/channels/general/messages", {"body": "@scout once more"})
        _wait(lambda: used("pilot") == [100.0, 70.0])
        assert limits("pilot")["status"] == "rejected" and limits("pilot")["windows"][0]["status"] == "rejected"
        state = lambda n: next(m for m in site.ada.get("/api/members") if m["name"] == n)["presence"]["state"]  # noqa: E731
        _wait(lambda: state("scout") == "paused" and state("pilot") == "paused")
        assert state("coder") != "paused" and used("coder") == [41.0, 65.0]
    finally:
        r.stop.set()
        t.join(timeout=30)

    # a runner that starts again still knows the limits, before any agent takes a turn
    again, _ = _runner(site, tmp_path, agents)
    assert [w["used"] for w in again.limits["claude"]["windows"]] == [100.0, 70.0]
    assert [w["used"] for w in again.limits["codex"]["windows"]] == [41.0, 65.0]


# ---- the same limits between turns: what the tools keep on the machine, and asking them

def _cached(five, week, at, account="acct-1", reset="2099-01-01T00:00:00.5+00:00"):
    return {"fetchedAtMs": int(at * 1000), "accountUuid": account, "utilization": {
        "five_hour": {"utilization": round(five), "utilization_precise": five, "resets_at": reset},
        "seven_day": {"utilization": round(week), "utilization_precise": week, "resets_at": reset},
        "seven_day_other": None, "limits": [{"kind": "session", "percent": 1}]}}


def _session_line(used, at, limit_id="codex"):
    sides = {"primary": {"used_percent": used, "window_minutes": 300, "resets_at": 4070908800},
             "secondary": {"used_percent": 65.0, "window_minutes": 10080, "resets_at": 4070908800}}
    limits = {"limit_id": limit_id, "plan_type": "plus", **(sides if limit_id == "codex" else {"primary": None, "secondary": None})}
    return json.dumps({"timestamp": at, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}}) + "\n"


def test_limits_are_read_from_what_the_tools_keep_on_the_machine(tmp_path, monkeypatch):
    from research_hub import agentinfo
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    agentinfo._seen.clear()
    assert agentinfo.login_limits("claude") == {} and agentinfo.login_limits("codex") == {}
    assert agentinfo.login_limits("gemini") == {}

    got = agentinfo.claude_cached_limits({"oauthAccount": {"accountUuid": "acct-1"},
                                          "cachedUsageUtilization": _cached(92.2, 73.5, 1797256590.4)})
    assert got["at"] == "2026-12-14T13:56:30+00:00" and got["status"] == "allowed"
    assert [(w["key"], w["minutes"], w["used"], w["resets"]) for w in got["windows"]] == [
        ("five_hour", 300, 92.2, "2099-01-01T00:00:00+00:00"), ("seven_day", 10080, 73.5, "2099-01-01T00:00:00+00:00")]
    full = agentinfo.claude_cached_limits({"cachedUsageUtilization": _cached(100, 73.5, 1797256590)})
    assert full["status"] == "rejected" and [w["status"] for w in full["windows"]] == ["rejected", "allowed"]
    # figures another account left behind are not this login's
    assert agentinfo.claude_cached_limits({"oauthAccount": {"accountUuid": "acct-2"},
                                           "cachedUsageUtilization": _cached(92.2, 73.5, 1797256590)}) == {}
    for junk in (None, [], {}, {"cachedUsageUtilization": 3}, {"cachedUsageUtilization": {"utilization": {}}},
                 {"cachedUsageUtilization": {"fetchedAtMs": "x", "utilization": {"five_hour": {"utilization": 3}}}},
                 {"cachedUsageUtilization": {"fetchedAtMs": 5, "utilization": {"five_hour": {"utilization": True}}}}):
        assert agentinfo.claude_cached_limits(junk) == {}

    # the file is read again only once it changed; one caught half-written keeps the last good reading
    path = tmp_path / ".claude.json"
    path.write_text(json.dumps({"cachedUsageUtilization": _cached(40, 60, 1797256590)}))
    assert [w["used"] for w in agentinfo.login_limits("claude")["windows"]] == [40.0, 60.0]
    path.write_text('{"cachedUsageUtilization": {"fetchedAtMs": 17972')
    os.utime(path, (time.time() + 5, time.time() + 5))
    assert [w["used"] for w in agentinfo.login_limits("claude")["windows"]] == [40.0, 60.0]
    path.write_text(json.dumps({"cachedUsageUtilization": _cached(41, 60, 1797256650)}))
    os.utime(path, (time.time() + 10, time.time() + 10))
    assert [w["used"] for w in agentinfo.login_limits("claude")["windows"]] == [41.0, 60.0]
    other = tmp_path / "other-login"
    other.mkdir()
    (other / ".claude.json").write_text(json.dumps({"cachedUsageUtilization": _cached(7, 8, 1797256650)}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    assert [w["used"] for w in agentinfo.login_limits("claude")["windows"]] == [7.0, 8.0]

    # Codex: the newest figures of any session on the machine, skipping entries that carry none
    day = tmp_path / ".codex" / "sessions" / "2026" / "12" / "14"
    day.mkdir(parents=True)
    (day / "rollout-a-one.jsonl").write_text(_session_line(30.0, "2026-12-14T10:00:00.000Z"))
    (day / "rollout-b-two.jsonl").write_text("not json\n" + _session_line(55.0, "2026-12-14T12:00:00.000Z")
                                             + _session_line(0, "2026-12-14T12:00:05.000Z", "premium"))
    (day / "rollout-c-three.jsonl").write_text(_session_line(0, "2026-12-14T12:30:00.000Z", "premium"))
    got = agentinfo.login_limits("codex")
    assert ([w["used"] for w in got["windows"]], got["at"], got["plan"]) == ([55.0, 65.0], "2026-12-14T12:00:00+00:00", "plus")


FAKE_CLAUDE_USAGE = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Stands in for Claude Code. `/usage` calls no model: it leaves the figures of $USAGE in ~/.claude.json, as
    the real one does. Any other prompt is a turn that reports the limits in $LIMITS."""
    import json, os, pathlib, sys, time
    args = sys.argv[1:]
    if args[:2] == ["-p", "/usage"]:
        used = json.loads(pathlib.Path(os.environ["USAGE"]).read_text())
        with open(os.environ["ASKED"], "a") as f:
            f.write("claude\\n")
        cached = {"fetchedAtMs": int(time.time() * 1000), "utilization": {
            "five_hour": {"utilization_precise": used[0], "resets_at": "2099-01-01T00:00:00+00:00"},
            "seven_day": {"utilization_precise": used[1], "resets_at": "2099-01-01T00:00:00+00:00"}}}
        (pathlib.Path.home() / ".claude.json").write_text(json.dumps({"cachedUsageUtilization": cached}))
        print(json.dumps({"result": "Current session: ..."}))
        sys.exit(0)
    sid = "sess-" + os.environ["HUB_AGENT"]
    print(json.dumps({"type": "rate_limit_event", "rate_limit_info": json.loads(pathlib.Path(os.environ["LIMITS"]).read_text())}))
    print(json.dumps({"type": "result", "result": "ok", "session_id": sid}))
''')

FAKE_CODEX_USAGE = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Stands in for `codex app-server`: answers account/rateLimits/read with the figures of $CODEX_USAGE."""
    import json, os, pathlib, sys
    assert sys.argv[1:] == ["app-server"]
    for line in sys.stdin:
        msg = json.loads(line)
        if msg.get("method") == "initialize":
            print(json.dumps({"id": msg["id"], "result": {}}), flush=True)
            print(json.dumps({"method": "account/updated", "params": {}}), flush=True)
        if msg.get("method") == "account/rateLimits/read":
            used = json.loads(pathlib.Path(os.environ["CODEX_USAGE"]).read_text())
            with open(os.environ["ASKED"], "a") as f:
                f.write("codex\\n")
            print(json.dumps({"id": msg["id"], "result": {"rateLimits": {
                "limitId": "codex", "planType": "plus", "rateLimitReachedType": None,
                "primary": {"usedPercent": used[0], "windowDurationMins": 300, "resetsAt": 4070908800},
                "secondary": {"usedPercent": used[1], "windowDurationMins": 10080, "resetsAt": 4070908800}}}}), flush=True)
''')


def test_limits_follow_use_outside_the_hub_and_refresh_when_someone_looks(site, tmp_path, monkeypatch):
    from research_hub import agentinfo, wakes
    home, bin_dir = tmp_path / "home", tmp_path / "bin"
    for d in (home, bin_dir):
        d.mkdir()
    for tool, text in (("claude", FAKE_CLAUDE_USAGE), ("codex", FAKE_CODEX_USAGE)):
        (bin_dir / tool).write_text(text)
        (bin_dir / tool).chmod(0o755)
    usage, codex_usage, turn, asked = (tmp_path / n for n in ("usage.json", "codex-usage.json", "turn.json", "asked"))
    usage.write_text("[20, 50]")
    codex_usage.write_text("[11, 22]")
    asked.write_text("")
    for name, value in (("HOME", home), ("PATH", f"{bin_dir}:{os.environ['PATH']}"), ("USAGE", usage),
                        ("CODEX_USAGE", codex_usage), ("LIMITS", turn), ("ASKED", asked)):
        monkeypatch.setenv(name, str(value))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(wakes, "ASK_EVERY", 5)
    agentinfo._seen.clear()
    for name in ("scout", "pilot", "coder", "apart", "plain"):
        site.agent(name)
    env = ["LIMITS"]
    agents = {"scout": {"runtime": "claude", "env": env}, "pilot": {"runtime": "claude", "env": env},
              "coder": {"runtime": "codex"}, "apart": {"runtime": "claude", "env": env, "pool": "another-login"},
              "plain": {}}
    (tmp_path / "owner.key").write_text(site.ada_key)
    r, lines = _runner(site, tmp_path, agents)
    r.limits_every = 0.3
    t = threading.Thread(target=r.run, daemon=True)
    t.start()
    member = lambda n: next(m for m in site.ada.get("/api/members") if m["name"] == n)  # noqa: E731
    limits = lambda n: ((member(n)["presence"] or {}).get("info") or {}).get("limits") or {}  # noqa: E731
    used = lambda n: [w["used"] for w in limits(n).get("windows") or []]  # noqa: E731
    calls = lambda: asked.read_text().split()  # noqa: E731
    try:
        _wait(lambda: member("scout")["presence"] and member("coder")["presence"])
        assert used("scout") == [] and calls() == []  # nothing known, and nothing asked unless someone looks

        # the login is used outside the hub: its tool notes the figures down, and the hub shows them with no turn
        (home / ".claude.json").write_text(json.dumps({"cachedUsageUtilization": _cached(30, 51, time.time() - 20)}))
        _wait(lambda: used("scout") == [30.0, 51.0] and used("pilot") == [30.0, 51.0])
        assert limits("scout")["login"] == "claude" and limits("pilot")["shared"] == ["scout"]
        assert used("apart") == []  # an agent on a login of its own is not given this machine's figures
        day = home / ".codex" / "sessions" / "2026" / "12" / "14"
        day.mkdir(parents=True)
        (day / "rollout-x-someone.jsonl").write_text(_session_line(33.0, "2026-12-14T12:00:00.000Z"))
        _wait(lambda: used("coder") == [33.0, 65.0])
        assert calls() == []

        # someone opens an agent's card: its runner asks the tool, which calls no model
        usage.write_text("[42, 52]")
        assert site.ada.post("/api/members/pilot/limits") == {"agent": "pilot", "asked": True}
        assert site.ada.post("/api/members/pilot/limits") == {"agent": "pilot", "asked": False}  # asked a moment ago
        _wait(lambda: used("scout") == [42.0, 52.0] and used("pilot") == [42.0, 52.0])
        assert calls() == ["claude"] and used("coder") == [33.0, 65.0]
        assert site.ada.post("/api/members/scout/limits")["asked"]  # the same login again so soon: its tool is not asked twice
        codex_usage.write_text("[77, 88]")
        assert site.ada.post("/api/members/coder/limits")["asked"]
        _wait(lambda: used("coder") == [77.0, 88.0])
        assert limits("coder")["plan"] == "plus" and calls() == ["claude", "codex"]
        # nothing to ask for these, and no error either
        assert site.ada.post("/api/members/apart/limits")["asked"] and site.ada.post("/api/members/plain/limits")["asked"]
        for bad in ("ada", "nobody"):
            with pytest.raises(hubclient.HubRequestError) as e:
                site.ada.post(f"/api/members/{bad}/limits")
            assert e.value.status == 404
        with pytest.raises(hubclient.HubRequestError) as e:  # only an agent's runner hears what was asked of it
            site.hub(site.keys["plain"]).post("/api/agents/requests", {"agents": ["scout"]})
        assert e.value.status == 403
        time.sleep(1.5)
        assert calls() == ["claude", "codex"]

        # a turn still brings its own figures, and older figures on the machine do not take their place
        turn.write_text(json.dumps({"status": "allowed", "unifiedWindows": {
            "five_hour": {"utilization": 0.6, "resetsAt": 4070908800, "status": "allowed"},
            "seven_day": {"utilization": 0.7, "resetsAt": 4070908800, "status": "allowed"}}}))
        site.ada.post("/api/channels/general/messages", {"body": "@scout hi"})
        _wait(lambda: used("pilot") == [60.0, 70.0])
        (home / ".claude.json").write_text(json.dumps({"cachedUsageUtilization": _cached(10, 10, time.time() - 600)}))
        time.sleep(1.5)
        assert used("pilot") == [60.0, 70.0]
        assert not [line for line in lines if "usage limits" in line]
    finally:
        r.stop.set()
        t.join(timeout=30)

    # with nobody looking, a runner still asks now and then (here: at once, and every second)
    asked.write_text("")
    usage.write_text("[81, 82]")
    again, _ = _runner(site, tmp_path, agents, limits_ask_every=1)
    t = threading.Thread(target=again.run, daemon=True)
    t.start()
    try:
        _wait(lambda: used("scout") == [81.0, 82.0] and calls().count("claude") >= 2 and "codex" in calls())
    finally:
        again.stop.set()
        t.join(timeout=30)
