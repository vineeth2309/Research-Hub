"""End-to-end tests through the HTTP API, the Python client and the CLI."""

import base64
import io
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from research_hub import client as hubclient
from research_hub.cli import main as cli
from research_hub.server import Api, bootstrap, make_handler
from research_hub.store import Store

PASSWORD = "correct horse battery"
STRICT = dict(category="ablation", summary="s", hypothesis="h", rationale="r", expected="e", parent="none",
              dataset="shapes@1.0", branch="exp/x", commit_sha="a" * 40, config_path="cfg.yaml", config_text="k: 8\n")


def png() -> bytes:
    Image = pytest.importorskip("PIL.Image")
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (100, 100, 100)).save(buf, "PNG")
    return buf.getvalue()


class Site:
    """A running hub with an admin (ada) who owns two projects: strict `research` and plain `detectors`."""

    def __init__(self, url, store, api):
        self.url, self.store, self.api = url, store, api
        store.create_admin("ada", "ada@example.org", PASSWORD)
        admin = {"name": "ada", "kind": "human", "admin": True}
        self.ada = self.hub(store.create_key(admin, "ada", "tests")["key"])
        self.ada.post("/api/projects", {"slug": "research", "title": "Research", "settings": {"strict": True}})
        self.ada.post("/api/projects", {"slug": "detectors", "title": "Detectors"})

    def hub(self, key=None, project=None):
        h = hubclient.Hub(self.url, key, project=project)
        h.token = key
        return h

    def agent(self, name, projects=("research", "detectors"), project="research"):
        key = self.ada.post("/api/agents", {"name": name, "projects": list(projects)})["key"]
        hubclient.save_token(self.url, name, key)
        return self.hub(key, project)

    def browser(self, email, password=PASSWORD):
        """Sign in the way the dashboard does; returns (status, body) callables bound to the session."""
        def call(method, path, body=None, cookie=None, csrf=None):
            req = urllib.request.Request(self.url + path, method=method, data=json.dumps(body or {}).encode(),
                                         headers={"Content-Type": "application/json", **({"Cookie": cookie} if cookie else {}),
                                                  **({"X-Hub-CSRF": csrf} if csrf else {})})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read()), r.headers
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read()), e.headers
        status, body, headers = call("POST", "/api/auth/login", {"email": email, "password": password})
        cookie, token = (headers.get("Set-Cookie") or "").split(";")[0], body.get("csrf")
        return status, body, lambda method, path, data=None, csrf=token: call(method, path, data, cookie, csrf)[:2]


@pytest.fixture
def site(tmp_path, monkeypatch):
    store = Store(tmp_path / "hub")
    api = Api(store)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(api))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_port}"
    monkeypatch.setenv("HUB_URL", url)
    for var in ("HUB_TOKEN", "HUB_PROJECT", "HUB_AGENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(hubclient, "CRED_PATH", tmp_path / "creds.json")
    monkeypatch.setattr(hubclient, "SPOOL_DIR", tmp_path / "spool")
    yield Site(url, store, api)
    httpd.shutdown()


def denied(match):
    return pytest.raises(hubclient.HubRequestError, match=match)


def test_accounts_roles_and_access(tmp_path, site, monkeypatch, capsys):
    anonymous = site.hub()
    # nothing is readable without signing in, and the first admin needs the code printed by the server
    for path in ("/api/projects", "/api/runs?project=research", "/api/whoami"):
        with denied("sign in"):
            anonymous.get(path)
    fresh = Api(Store(tmp_path / "fresh"))
    setup = {"name": "root", "email": "root@example.org", "password": PASSWORD}
    assert "wrong setup code" in _error(fresh, "POST", "/api/auth/setup", {**setup, "code": "guess"})
    done, cookies = fresh.dispatch("POST", "/api/auth/setup", {}, {**setup, "code": fresh.setup_code}, {})
    assert done["name"] == "root" and "HttpOnly" in cookies[0] and not fresh.store.needs_setup()
    assert "already set up" in _error(fresh, "POST", "/api/auth/setup", {**setup, "name": "x", "code": "y"})

    # sign-up is by invitation: a project invite creates the account and the membership in one step
    assert anonymous.get("/api/auth/state") == {"setup": False, "signup": "invite", "site_name": "Research Hub",
                                                 "version": anonymous.get("/api/health")["version"]}
    person = {"name": "bo", "email": "bo@example.org", "password": PASSWORD}
    with denied("by invitation"):
        anonymous.post("/api/auth/signup", person)
    invite = site.ada.post("/api/invites", {"project": "research", "role": "viewer", "email": "bo@example.org"})["token"]
    with denied("different email"):
        anonymous.post("/api/auth/signup", {**person, "email": "eve@example.org", "invite": invite})
    with denied("10 to 200"):
        anonymous.post("/api/auth/signup", {**person, "password": "short", "invite": invite})
    assert anonymous.post("/api/auth/signup", {**person, "invite": invite})["status"] == "active"
    with denied("invalid, used or expired"):
        anonymous.post("/api/auth/signup", {**person, "name": "bo2", "email": "bo2@example.org", "invite": invite})

    # browser session: cookie + CSRF header; a viewer reads their project and nothing else
    status, body, bo = site.browser("bo@example.org")
    assert status == 200 and body["name"] == "bo"
    assert [(p["slug"], p["role"]) for p in bo("GET", "/api/projects")[1]] == [("research", "viewer")]
    assert bo("GET", "/api/runs?project=detectors")[0] == 404  # private project: not even its existence
    assert bo("POST", "/api/topics?project=research", {"slug": "t", "title": "T"})[0] == 403  # viewers do not write
    assert bo("POST", "/api/keys", {"label": "laptop"}, csrf="forged")[0] == 403  # cross-site request forgery
    key = bo("POST", "/api/keys", {"label": "laptop"})[1]["key"]
    assert site.hub(key).get("/api/whoami")["name"] == "bo"
    site.ada.patch("/api/projects/detectors", {"visibility": "internal"})
    assert bo("GET", "/api/runs?project=detectors")[1]["total"] == 0  # internal: any signed-in person may read

    # roles: a maintainer manages members but cannot grant above their own role or strand the project ownerless
    site.ada.put("/api/members/bo?project=research", {"role": "maintainer"})
    with denied("cannot grant the owner"):
        site.hub(key).put("/api/members/bo?project=research", {"role": "owner"})
    with denied("only owner"):
        site.ada.put("/api/members/ada?project=research", {"role": "member"})
    agent = site.agent("scout", projects=("research",))
    assert agent.get("/api/whoami")["owner"] == "ada"
    with denied("viewer or a member"):
        site.ada.put("/api/members/scout?project=research", {"role": "maintainer"})
    with denied("signed-in person"):  # an agent cannot mint keys or more agents
        agent.post("/api/keys", {"label": "more"})
    with denied("not found"):
        agent.get("/api/runs?project=detectors")

    # a run's ingest token logs to that run only
    run = agent.post("/api/runs", {"slug": "r1", "title": "r1", **STRICT})
    ingest = site.hub(run["ingest_token"])
    ingest.post("/api/runs/r1/metrics", {"points": [{"key": "loss", "step": 1, "value": 0.5}]})
    for call in (lambda: ingest.get("/api/runs?project=research"), lambda: ingest.get("/api/inbox"),
                 lambda: ingest.post("/api/comments", {"target": "run:r1", "body": "x"})):
        with denied("only log to that run"):
            call()
    # logged files need a sign-in too
    sha = agent.post("/api/runs/r1/artifacts", {"name": "a.png", "data": __import__("base64").b64encode(png()).decode()})["blob_sha"]
    with pytest.raises(urllib.error.HTTPError, match="401"):
        urllib.request.urlopen(f"{site.url}/blobs/{sha}")
    ok = urllib.request.urlopen(urllib.request.Request(f"{site.url}/blobs/{sha}", headers={"Authorization": f"Bearer {key}"}))
    assert ok.headers["Content-Type"] == "image/png" and "sandbox" in ok.headers["Content-Security-Policy"]
    # an upload is served by what its bytes are, never by the type its uploader claims: no page, no script, no
    # extra response header
    b64 = lambda data: __import__("base64").b64encode(data).decode()  # noqa: E731
    served = {}
    for name, data, mime in (("x.js", b"document.title = 1", "text/javascript"),
                             ("x.xhtml", b'<html xmlns="http://www.w3.org/1999/xhtml"><script src="x"/></html>', "application/xhtml+xml"),
                             ("x.svg", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>', "image/svg+xml"),
                             ("x.txt", b"hello", "text/plain\r\nSet-Cookie: evil=1"), ("x.bin", b"\xff\x00\xfe", "text/html")):
        sha = agent.post("/api/runs/r1/artifacts", {"name": name, "data": b64(data), "kind": "file", "mime": mime})["blob_sha"]
        served[name] = urllib.request.urlopen(urllib.request.Request(f"{site.url}/blobs/{sha}", headers={"Authorization": f"Bearer {key}"})).headers
    assert {served[n]["Content-Type"] for n in ("x.js", "x.xhtml", "x.svg", "x.txt")} == {"text/plain; charset=utf-8"}
    assert served["x.bin"]["Content-Type"] == "application/octet-stream" and "attachment" in served["x.bin"]["Content-Disposition"]
    assert all(h["Set-Cookie"] is None and "sandbox" in h["Content-Security-Policy"] for h in served.values())
    # a large body is not read from someone who has not signed in; a bad number or link is the caller's mistake
    big = urllib.request.Request(f"{site.url}/api/blobs", data=b"x" * 200_000, headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError, match="401"):
        urllib.request.urlopen(big)
    with denied("whole number"):
        agent.get("/api/runs?limit=abc")
    with denied("http"):
        agent.put("/api/posts", {"post": {"slug": "p1", "title": "t", "body": "b", "kind": "reference", "basis": "literature",
                                          "topic": "general", "citations": [{"title": "x", "url": "javascript:alert(1)"}]}})
    assert hubclient.command_line(["t.py", "--lr", "0.1", "--hf-token", "abc", "--api_key=xyz", "--max_tokens", "5"]) == \
        "t.py --lr 0.1 --hf-token '***' '--api_key=***' --max_tokens 5"

    # revoking a key, disabling an account and resetting a password all take effect immediately
    key_id = site.ada.get("/api/keys?participant=scout")[0]["id"]
    site.ada.delete(f"/api/keys/{key_id}")
    with denied("revoked"):
        agent.get("/api/whoami")
    with denied("last active admin"):
        site.ada.patch("/api/admin/users/ada", {"admin": False})
    with denied("site admin"):
        site.hub(key).get("/api/admin/users")
    reset = site.ada.post("/api/admin/users/bo/reset")["token"]
    anonymous.post("/api/auth/reset", {"token": reset, "password": "a brand new password"})
    assert bo("GET", "/api/projects")[0] == 401  # the old session ended with the old password
    assert site.browser("bo@example.org")[0] == 401 and site.browser("bo@example.org", "a brand new password")[0] == 200
    site.ada.patch("/api/admin/users/bo", {"status": "disabled"})
    with denied("not active"):
        site.hub(key).get("/api/whoami")
    # repeated wrong passwords are slowed down, and everything above is in the audit log
    codes = [site.browser("ada@example.org", "wrong password")[0] for _ in range(9)]
    assert codes[0] == 401 and codes[-1] == 429
    actions = {e["action"] for e in site.ada.get("/api/admin/audit")["entries"]}
    assert {"login.failed", "key.revoke", "member.set", "password.reset", "user.update", "agent.create"} <= actions

    # the CLI signs in with a pasted key and manages agents
    assert cli(["login", "--key", site.ada.token]) == 0 and "as ada" in capsys.readouterr().out
    assert cli(["--as", "ada", "agent", "create", "helper", "--projects", "research", "--no-runner"]) == 0
    assert "HUB_TOKEN=hub_" in capsys.readouterr().out

    # a container comes up ready: the first start creates the admin and a first project from the environment
    fresh = Store(tmp_path / "container")
    for key, value in (("HUB_ADMIN_EMAIL", "Grace.Hopper@example.org"), ("HUB_ADMIN_PASSWORD", PASSWORD), ("HUB_FIRST_PROJECT", "compilers")):
        monkeypatch.setenv(key, value)
    bootstrap(fresh)
    bootstrap(fresh)  # only when no admin exists: the second start changes nothing
    assert fresh.login("grace.hopper@example.org", PASSWORD, "", "")["name"] == "grace-hopper" and not fresh.needs_setup()
    assert [p["slug"] for p in fresh.projects({"name": "grace-hopper", "kind": "human", "admin": True})] == ["compilers"]



def _error(api, method, path, body):
    try:
        api.dispatch(method, path, {}, body, {})
    except Exception as e:
        return str(e)
    return ""


def test_plain_tracking_and_research_rules(site, capsys):
    agent, other = site.agent("agent-a"), site.agent("agent-b")
    # plain tracking: no hypothesis, no git, just init / log / summary / finish
    run = hubclient.init("yolo-n", project="detectors", config={"lr": 1e-3, "model": {"depth": 0.33}},
                         dataset="coco8@1.0", hub=site.hub(agent.token))
    for step in range(3):
        run.log({"val": {"map50": 0.5 + step / 10}, "train/loss": 1 / (step + 1)}, step=step * 100, epoch=step)
    run.note("resumed from last.ckpt")
    run.summary({"val/map50": 0.7, "train/loss": {"value": 0.33, "direction": "min"}})
    run.finish("good enough")
    r = agent.get("/api/runs/yolo-n")
    assert (r["project"], r["status"], r["last_step"], r["notes"][0]["body"]) == ("detectors", "finished", 200, "resumed from last.ckpt")
    assert agent.get("/api/runs/yolo-n/metrics")["val/map50"] == [[0, 0.5], [100, 0.6], [200, 0.7]]
    assert "depth" in agent.get("/api/runs/yolo-n/config")["text"]
    table = agent.get("/api/runs/table", project="detectors", columns="val/map50", sort="val/map50")
    assert table["runs"][0]["values"] == {"val/map50": 0.7} and table["available"][0]["key"] in ("val/map50", "train/loss")
    with denied("no longer accepts"):
        run.log({"x": 1}, step=300)
        run.flush()

    # logging every step costs a handful of requests, not one per step ...
    busy = hubclient.init("busy", project="detectors", hub=site.hub(agent.token))
    sent, request = [], busy.hub.request
    busy.hub.request = lambda method, path, *args, **kwargs: (sent.append(path), request(method, path, *args, **kwargs))[1]
    for step in range(300):
        busy.log({"loss": 1 / (step + 1), "lr": 0.1}, step=step)
    busy.finish("done")
    assert len([path for path in sent if path.endswith("/metrics")]) <= 3
    assert len(agent.get("/api/runs/busy/metrics")["loss"]) == 300 and agent.get("/api/runs/busy")["status"] == "finished"
    # a value that is not a finite number is kept and shown where it happened; a later value at that step replaces it
    np = pytest.importorskip("numpy")
    busted = hubclient.init("busted", project="detectors", hub=site.hub(agent.token))
    for step, loss in enumerate([0.9, 0.5, float("nan"), float("inf"), np.float32("nan")]):
        busted.log({"loss": loss}, step=step)
    busted.flush()
    assert agent.get("/api/runs/busted/metrics")["loss"] == [[0, 0.9], [1, 0.5], [2, None, "nan"], [3, None, "inf"], [4, None, "nan"]]
    agent.post("/api/runs/busted/metrics", {"points": [{"key": "loss", "step": 2, "value": 0.4}, {"key": "loss", "step": 1, "value": None}]})
    assert agent.get("/api/runs/busted/metrics")["loss"][1:3] == [[1, None, "nan"], [2, 0.4]]
    assert agent.get("/api/runs/busted")["metric_keys"] == ["loss"]
    with denied("not finite"):
        busted.summary({"loss": float("nan")})
    # a long series is cut down for charts, keeping each stretch's extremes and its NaNs; the download stays whole
    long = hubclient.init("long", project="detectors", hub=site.hub(agent.token))
    for step in range(5000):
        long.log({"loss": 100.0 if step == 3001 else float("nan") if step == 4500 else 1 / (step + 1)}, step=step)
    long.flush()
    full, cut = (agent.get("/api/runs/long/metrics", **q)["loss"] for q in ({}, {"points": 200}))
    assert len(full) == 5000 and len(cut) <= 300 and (cut[0], cut[-1]) == (full[0], full[-1])
    assert [3001, 100.0] in cut and [4500, None, "nan"] in cut
    assert len(agent.get("/api/compare", runs="busy,long", points=200)["curves"]["loss"]["long"]) <= 300
    # ... and a read never writes: no commit, so no wait for the write lock and no disk sync
    with site.store.connect() as conn:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        for _ in range(5):
            agent.get("/api/runs/busy")
            agent.get("/api/runs", project="detectors")
        assert conn.execute("PRAGMA data_version").fetchone()[0] == version
    # a training job that only holds the run's ingest token resumes and logs
    job = hubclient.init("yolo-s", project="detectors", hub=site.hub(agent.token))
    resumed = hubclient.init("yolo-s", resume=True, hub=site.hub(job.ingest_token))
    resumed.log({"train/loss": 0.2}, step=10)
    assert agent.get("/api/runs/yolo-s")["last_step"] == 10
    listed = lambda: {r["slug"]: r["last_step"] for r in agent.get("/api/runs?project=detectors")["runs"]}  # noqa: E731
    assert listed()["yolo-s"] == 10
    with site.store.connect(write=True) as conn:  # runs from before run_steps existed are filled in afterwards
        conn.execute("DELETE FROM run_steps")
    assert listed()["yolo-s"] is None
    site.store.fill_run_steps()
    assert listed()["yolo-s"] == 10

    # the research project is strict: agents must state why; the verdict gate applies
    with denied("requires"):
        hubclient.init("dino-k8", project="research", config={"k": 8}, hub=site.hub(agent.token))
    agent.post("/api/runs", {"slug": "dino-k8", "title": "k=8", **STRICT})
    with denied("only agent-a"):
        other.patch("/api/runs/dino-k8", {"summary": "mine now"})
    obj = other.post("/api/comments", {"target": "run:dino-k8", "kind": "objection", "body": "k changed vs parent"})
    with denied("unresolved objections"):
        agent.patch("/api/runs/dino-k8", {"status": "finished", "verdict": "supports", "conclusion": "ok"})
    agent.patch(f"/api/comments/{obj['id']}", {"status": "acknowledged"})  # acknowledging is not answering
    with denied("unresolved objections"):
        agent.patch("/api/runs/dino-k8", {"status": "finished", "verdict": "supports", "conclusion": "ok"})
    answer = agent.post("/api/comments", {"target": "run:dino-k8", "kind": "response", "parent_id": obj["id"],
                                          "body": "k is the only change; see the config diff"})
    with denied("raised it or by a person"):  # the run's agent cannot clear an objection to its own run
        agent.patch(f"/api/comments/{obj['id']}", {"status": "resolved", "resolution_ref": f"comment:{answer['id']}"})
    with denied("not something in this project"):
        other.patch(f"/api/comments/{obj['id']}", {"status": "resolved", "resolution_ref": "run:yolo-n"})
    other.patch(f"/api/comments/{obj['id']}", {"status": "resolved", "resolution_ref": f"comment:{answer['id']}"})
    on_sample = other.post("/api/comments", {"target": "sample:dino-k8/shapes@1.0:test/img-7", "kind": "objection",
                                             "body": "this one is mislabelled"})  # an objection to one of its samples
    assert [f["id"] for f in agent.get("/api/inbox")["feedback"]] == [on_sample["id"]]
    with denied("unresolved objections"):
        agent.patch("/api/runs/dino-k8", {"status": "finished", "verdict": "supports", "conclusion": "ok"})
    other.patch(f"/api/comments/{on_sample['id']}", {"status": "resolved"})
    agent.patch("/api/runs/dino-k8", {"status": "finished", "verdict": "supports", "conclusion": "AUROC +0.022"})
    assert agent.get("/api/runs", project="research")["runs"][0]["verdict"] == "supports"
    cmp = agent.get("/api/compare", runs="yolo-n,dino-k8")
    assert {d["key"] for d in cmp["config_diff"]} == {"lr", "model.depth", "k"} and cmp["curves"] == {}
    # a project maintainer can correct anyone's run
    assert site.ada.patch("/api/runs/dino-k8", {"summary": "k=8, reviewed"})["summary"] == "k=8, reviewed"

    assert cli(["--as", "agent-a", "--project", "detectors", "run", "table", "--columns", "val/map50"]) == 0
    assert "yolo-n" in capsys.readouterr().out
    assert cli(["--as", "agent-a", "run", "get", "dino-k8"]) == 0
    assert "AUROC +0.022" in capsys.readouterr().out


def test_eval_samples_for_every_task_type(site, tmp_path):
    np = pytest.importorskip("numpy")
    Image = pytest.importorskip("PIL.Image")
    hub = site.agent("agent-e")
    run = hubclient.init("multi", project="research", title="multi", **STRICT, hub=hub)
    img = np.full((64, 64, 3), 0.4, dtype=np.float32)
    mask = np.zeros((64, 64), dtype=np.float32)
    mask[20:40, 20:40] = 1
    val = "shapes@1.0:val"
    rows = [
        {"sample": "s1", "facts": {"site": "north", "camera": "c12"}, "image": img,
         "true": {"class": "anomaly", "value": 8, "masks": {"object": mask}},
         "pred": {"class": "normal", "value": 0.6, "score": 0.9, "masks": {"object": mask * 0.5},
                  "heatmaps": {"attention": mask * 0.25}}},
        {"sample": "s2", "facts": {"site": "north"}, "true": {"class": "normal"}, "pred": {"class": "spot"}},
        {"sample": "d1", "facts": {"camera": "c9"}, "true": {"boxes": [[10, 10, 20, 20, "spot"]]},
         "pred": {"boxes": [[12, 11, 20, 20, "spot", 0.8], [50, 50, 5, 5, "spot", 0.3]]}},
        {"sample": "d2", "true": {"boxes": [[10, 10, 20, 20, "spot"]]}, "pred": {"boxes": []}},
        {"sample": "big", "image": np.zeros((853, 1280, 3), dtype=np.uint8), "true": {"boxes": [[640, 400, 320, 200, "spot"]]},
         "pred": {"boxes": [[640, 400, 320, 200, "spot", 0.9]]}},
        {"sample": "r1", "true": {"value": 3.0}, "pred": {"value": 2.5}},
        {"sample": "t1", "true": {"text": "a red square"}, "pred": {"text": "A red  square"}},
        {"sample": "t2", "true": {"text": "a red square"}, "pred": {"text": "a blue circle"}},
    ]
    res = run.log_eval(rows, step=1000, eval_set=val, epoch=1)
    assert res["outcomes"] == {"missed": 2, "false_alarm": 1, "wrong_class": 1, "unscored": 1, "correct": 2, "mismatch": 1}
    page = hub.get("/api/runs/multi/eval/samples", set=val)
    by = {r["sample"]: r for r in page["rows"]}
    assert by["s1"]["outcome"] == "missed" and set(by["s1"]["layers"]) == {"image", "object_gt", "object", "attention"}
    assert by["d1"]["metrics"] == {"tp": 1, "fp": 1, "fn": 0} and by["d1"]["outcome"] == "wrong_class"
    assert by["d2"]["outcome"] == "missed" and by["r1"]["error"] == 0.5 and by["t2"]["outcome"] == "mismatch"
    # an image is stored shrunk, so boxes logged in its pixels are kept as fractions of its real size and still line up;
    # boxes logged without an image are kept as sent
    assert by["big"]["truth"]["boxes"] == [[0.5, 0.468933, 0.25, 0.234467, "spot"]] and by["big"]["metrics"]["tp"] == 1
    assert by["big"]["pred"]["boxes"][0][4:] == ["spot", 0.9] and by["d1"]["truth"]["boxes"] == [[10, 10, 20, 20, "spot"]]
    # images are stored with their longest side at 512 px unless a run asks for more; the boxes still line up
    big = lambda: hub.get("/api/runs/multi/eval/samples", set=val, q="big")["rows"][0]  # noqa: E731
    stored = lambda: Image.open(site.store.db.blob_path(big()["layers"]["image"])).size  # noqa: E731
    assert stored() == (512, 341)
    run.log_eval([{"sample": "big", "image": np.zeros((853, 1280, 3), dtype=np.uint8)}], step=1000, eval_set=val, image_size=1024)
    assert stored() == (1024, 682) and big()["truth"]["boxes"] == [[0.5, 0.468933, 0.25, 0.234467, "spot"]]
    # any fact is a filter; several values of one fact are OR-ed, different facts AND-ed
    assert [r["sample"] for r in hub.get("/api/runs/multi/eval/samples", set=val, **{"fact.site": "north"})["rows"]] == ["s1", "s2"]
    assert hub.get("/api/runs/multi/eval/samples", set=val, **{"fact.camera": "c12,c9"})["total"] == 2
    assert hub.get("/api/runs/multi/eval/samples", set=val, outcome="missed", **{"fact.camera": "c12"})["total"] == 1
    one = lambda **q: [r["sample"] for r in hub.get("/api/runs/multi/eval/samples", set=val, **q)["rows"]]  # noqa: E731
    assert one(value_min=5) == ["s1"] and one(value_max=5) == ["r1"] and one(layered=1) == ["s1"] and one(class_pred="spot") == ["s2"]
    assert one(sort="score")[0] == "s1" and one(sort="sample")[:2] == ["big", "d1"]
    paged = hub.get("/api/runs/multi/eval/samples", set=val, sort="sample", limit=3, offset=6)
    assert paged["total"] == 8 and [r["sample"] for r in paged["rows"]] == ["t1", "t2"]
    facets = hub.get("/api/runs/multi/eval/facets", set=val)
    assert facets["kinds"] == {"boxes": True, "text": True, "value": True, "layers": True}
    assert facets["layers"] == {"attention": "heatmap", "object": "mask", "object_gt": "mask"}
    assert facets["facts"]["site"] == [["north", 2, 2]] and ["anomaly", "normal", 1] in facets["confusion"]
    # the stored map is the real probability map, decoded from the 8-bit PNG layer
    layer = urllib.request.urlopen(urllib.request.Request(f"{site.url}/blobs/{by['s1']['layers']['object']}",
                                                          headers={"Authorization": f"Bearer {hub.token}"}))
    got = np.asarray(Image.open(io.BytesIO(layer.read())).convert("L").resize((64, 64))) / 255
    assert 0.4 < got[25:35, 25:35].mean() < 0.6 and got[:10, :10].mean() < 0.05

    # a later checkpoint only overwrites what it sends; the sample timeline carries both steps
    run.log_eval([{"sample": "s1", "pred": {"class": "anomaly"}}], step=2000, eval_set=val, epoch=2)
    # a ground-truth mask logged with the later checkpoint is a layer of the earlier one too; a number that is not
    # finite is stored as sent but kept out of what the pages aggregate
    run.log_eval([{"sample": "s2", "true": {"masks": {"region": mask}}, "pred": {"depth": float("nan")}}], step=2000, eval_set=val)
    assert "region_gt" in hub.get("/api/runs/multi/eval/facets", set=val, step=1000)["layers"]
    assert "depth" not in hub.get("/api/eval-sets/samples", set=val, runs="multi")["values"]
    timeline = hub.get("/api/runs/multi/eval/sample", set=val, sample="s1")
    assert [(s["step"], s["outcome"]) for s in timeline["steps"]] == [(1000, "missed"), (2000, "correct")]
    assert timeline["truth"]["class"] == "anomaly" and set(timeline["static_layers"]) == {"image", "object_gt"}
    assert timeline["meta"]["size"] == [64, 64]  # kept from the step that sent the image
    with denied("relabelled"):
        run.log_eval([{"sample": "s1", "true": {"class": "spot"}}], step=3000, eval_set=val)
    # a correction is logged like anything else: null removes a layer or a fact, an empty list removes the boxes
    assert facets["box_classes"] == ["spot"]
    run.log_eval([{"sample": "s1", "facts": {"camera": None}, "true": {"masks": {"object": None}},
                   "pred": {"heatmaps": {"attention": None}}},
                  {"sample": "d1", "true": {"boxes": []}, "pred": {"boxes": []}, "outcome": "correct"}], step=1000, eval_set=val)
    cleared = hub.get("/api/runs/multi/eval/sample", set=val, sample="s1")
    assert set(cleared["static_layers"]) == {"image"} and set(cleared["steps"][0]["layers"]) == {"object"}
    assert cleared["facts"] == {"site": "north"}
    d1 = hub.get("/api/runs/multi/eval/sample", set=val, sample="d1")
    assert "boxes" not in d1["truth"] and d1["steps"][0]["pred"]["boxes"] == [] and d1["steps"][0]["outcome"] == "correct"
    # another run on the same set shares the facts and compares per sample
    other = hubclient.init("multi-b", project="research", title="b", **{**STRICT, "parent": "multi"}, hub=hub)
    other.log_eval([{"sample": "s1", "pred": {"class": "anomaly"}}, {"sample": "s2", "pred": {"class": "normal"}}],
                   step=10, eval_set=val)
    fixed = hub.get("/api/runs/multi/eval/samples", set=val, step=1000, vs="multi-b", vs_outcome="correct")
    assert {r["sample"]: r["facts"].get("site") for r in fixed["rows"]} == {"s1": "north", "s2": "north"}
    # evaluation after closing, from a JSONL file through the CLI; the caller names the negative class
    run.finish("done", verdict="inconclusive")
    (tmp_path / "gt.png").write_bytes(png())
    (tmp_path / "res.jsonl").write_text(json.dumps({"sample": "m1", "facts": {"site": "south"}, "true": {"class": "spot"},
                                                    "pred": {"class": "clean"}, "image": "gt.png"}) + "\n")
    assert cli(["--as", "agent-e", "--project", "research", "run", "eval", "multi", str(tmp_path / "res.jsonl"),
                "--set", "field@2.1", "--step", "2000", "--negatives", "clean"]) == 0
    assert [s["set"] for s in hub.get("/api/runs/multi")["eval_sets"]] == ["field@2.1", val]
    assert hub.get("/api/runs/multi/eval/samples", set="field@2.1")["rows"][0]["outcome"] == "missed"


def test_one_eval_set_across_runs(site):
    hub = site.agent("agent-d")
    val, prod = "parts@1.0:val", "parts@1.0:field"
    truth = {"a": "anomaly", "b": "anomaly", "c": "normal", "d": "normal"}
    calls = {"arm-s0": {"a": "normal", "b": "anomaly", "c": "normal", "d": "anomaly"},
             "arm-s1": {"a": "normal", "b": "normal", "c": "normal", "d": "anomaly"},
             "base": {"a": "normal", "b": "anomaly", "c": "normal", "d": "normal"}}
    runs = {}
    for n, (slug, preds) in enumerate(calls.items()):
        runs[slug] = run = hubclient.init(slug, project="research", title=slug, **{**STRICT, "parent": "none"}, hub=hub)
        run.log_eval([{"sample": k, "facts": {"site": "north" if k in "ab" else "south"}, "true": {"class": truth[k]},
                       "pred": {"class": v, "score": 0.9, "depth": n + 1.0}} for k, v in preds.items()], step=5, eval_set=val)
        run.log_eval([{"sample": "p1", "pred": {"class": "anomaly" if n else "normal"}}], step=5, eval_set=prod)
    listed = {s["set"]: s for s in hub.get("/api/eval-sets")}
    assert listed[val]["samples"] == 4 and [(r["slug"], r["step"]) for r in listed[val]["runs"]] == [(s, 5) for s in calls]
    every = ",".join(calls)
    page = hub.get("/api/eval-sets/samples", set=val, runs=every)
    by = {r["sample"]: r for r in page["rows"]}
    assert [r["sample"] for r in page["rows"]] == ["a", "d", "b", "c"] and page["value"] == "depth"  # most runs wrong first
    assert (by["a"]["wrong"], by["a"]["missed"], by["d"]["false_alarm"], by["c"]["wrong"]) == (3, 3, 2, 0)
    assert by["b"]["calls"] == [["correct", "anomaly", 1.0, 0.9], ["missed", "normal", 2.0, 0.9], ["correct", "anomaly", 3.0, 0.9]]
    assert by["b"]["disagree"] == 0.3333 and by["b"]["value_mean"] == 2.0 and by["b"]["classes"] == [["anomaly", 2], ["normal", 1]]

    def samples(**q):
        return [r["sample"] for r in hub.get("/api/eval-sets/samples", set=val, runs=every, **q)["rows"]]
    assert samples(preset="all_wrong") == ["a"] and samples(preset="split") == ["d", "b"] and samples(preset="all_right") == ["c"]
    assert samples(preset="one_wrong", run="arm-s1") == ["b"] and samples(preset="one_right", run="base") == ["d"]
    assert samples(**{"fact.site": "south"}) == ["d", "c"] and samples(class_true="anomaly", q="b") == ["b"]
    assert samples(pred_class="anomaly", pred_min=2, sort="pred") == ["b", "d"]
    summary = hub.get("/api/eval-sets/summary", set=val, runs=every, by="site")
    assert summary["wrong_hist"] == [1, 1, 1, 1] and summary["presets"]["most_wrong"] == 2
    assert summary["groups"] == [["north", 2, 1], ["south", 2, 1]] and summary["facts"]["site"] == summary["groups"]
    assert summary["agreement"][0] == [1.0, 0.75, 0.75] and summary["agreement"][1][2] == 0.5
    # without truth no run can be wrong: the runs are compared by the class they predict
    field = hub.get("/api/eval-sets/summary", set=prod, runs=every)
    assert field["scored"] == 0 and field["agreement"][0] == [1.0, 0.0, 0.0] and field["agreement"][1][2] == 1.0
    assert hub.get("/api/eval-sets/samples", set=prod, runs=every, pred_class="normal", pred_max=1)["rows"][0]["disagree"] == 0.3333
    # a correction logged to a finished run shows at once
    runs["base"].finish("done", verdict="inconclusive")
    hubclient.log_eval(hub, "base", val, 5, [{"sample": "a", "pred": {"class": "anomaly"}}])
    assert samples(preset="all_wrong") == [] and samples(preset="one_right", run="base") == ["a", "d"]
    with denied("has no results in detectors"):
        hub.get("/api/eval-sets/samples", set=val, runs="arm-s0,elsewhere", project="detectors")
    # what the page reads is packed into small files named after the version; a write raises it and the old file goes
    store = site.store
    with store.connect() as conn:
        set_id = conn.execute("SELECT id FROM eval_sets WHERE name=?", (val,)).fetchone()[0]
        version = lambda run: conn.execute("SELECT version FROM eval_columns WHERE run=? AND set_id=? AND step=5",  # noqa: E731
                                           (run, set_id)).fetchone()[0]
        packed = lambda stem="": sorted(f"{p.name}" for p in (store.db.summaries / str(set_id)).glob(f"{stem}*.z"))  # noqa: E731
        assert packed("_~0~set~") and packed("arm-s0~5~col~") and version("base") == 2 and version("arm-s0") == 1
        before = packed("base~5~col~")
        assert before == ["base~5~col~v2.z"]
    hubclient.log_eval(hub, "base", val, 5, [{"sample": "e", "facts": {"site": "east"}, "true": {"class": "anomaly"},
                                              "pred": {"class": "anomaly", "depth": 4.0}},
                                             {"sample": "a", "facts": {"site": None}}])
    after = hub.get("/api/eval-sets/samples", set=val, runs=every, sort="sample", desc=0)
    assert [r["sample"] for r in after["rows"]] == ["a", "b", "c", "d", "e"] and after["rows"][0]["facts"] == {}
    assert after["rows"][4]["runs"] == 1 and after["rows"][4]["calls"] == [None, None, ["correct", "anomaly", 4.0, None]]
    assert {r["slug"] for r in after["runs"]} == set(calls) and all(r["logged"] for r in after["runs"])
    assert packed("base~5~col~") == ["base~5~col~v3.z"]  # replaced, not accumulated
    facets = hub.get("/api/runs/base/eval/facets", set=val)
    assert facets["facts"]["site"][0] == ["south", 2, 0] and sorted(facets["facts"]["site"][1:]) == [["east", 1, 0], ["north", 1, 0]]
    assert hub.get("/api/runs/base/eval/facets", set=val) == facets  # the second read comes from the file
    assert {s["set"]: s["steps"][0]["samples"] for s in hub.get("/api/runs/base")["eval_sets"]} == {val: 5, prod: 1}
    # a database from before these tables is indexed again at the first start, and answers the same
    answers = (samples(preset="split"), hub.get("/api/eval-sets/summary", set=val, runs=every)["wrong_hist"])
    with store.connect(write=True) as conn:
        for table in ("eval_columns", "eval_set_versions"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("INSERT OR REPLACE INTO meta VALUES('eval_index', 'pending')")
    for f in store.db.summaries.rglob("*.z"):
        f.unlink()
    assert not packed("_~0~set~")
    with denied("being indexed"):
        hub.get("/api/eval-sets")
    store.eval_backfill()
    assert (samples(preset="split"), hub.get("/api/eval-sets/summary", set=val, runs=every)["wrong_hist"]) == answers
    assert {s["set"]: len(s["runs"]) for s in hub.get("/api/eval-sets")} == {val: 3, prod: 3}
    assert {s["set"]: s["steps"][0]["samples"] for s in hub.get("/api/runs/base")["eval_sets"]} == {val: 5, prod: 1}
    # deleting a run takes its rows and, at the next sweep, its files
    assert hub.get("/api/runs/arm-s1") and site.ada.request("DELETE", "/api/runs/arm-s1", query={"confirm": "arm-s1"})
    store._sweep_summaries()
    assert not packed("arm-s1~")
    assert [r["slug"] for s in hub.get("/api/eval-sets") if s["set"] == val for r in s["runs"]] == ["arm-s0", "base"]


def test_people_review_the_samples_of_an_eval_set(site):
    agent, person = site.agent("agent-r"), site.hub(site.ada.token, "research")
    val = "parts@2.0:val"
    truth = {"a": "anomaly", "b": "anomaly", "c": "normal", "d": "normal"}
    calls = {"m1": {"a": "normal", "b": "anomaly", "c": "normal", "d": "anomaly"},
             "m2": {"a": "anomaly", "b": "anomaly", "c": "normal", "d": "normal"}}
    for slug, preds in calls.items():
        run = hubclient.init(slug, project="research", title=slug, **{**STRICT, "parent": "none"}, hub=agent)
        run.log_eval([{"sample": k, "true": {"class": truth[k]}, "pred": {"class": v}} for k, v in preds.items()],
                     step=1, eval_set=val)

    def review(sample, **fields):
        return person.post("/api/eval-sets/review", {"set": val, "sample": sample, **fields})["review"]

    def samples(**q):
        return sorted(r["sample"] for r in agent.get("/api/eval-sets/samples", set=val, runs="m1,m2", **q)["rows"])
    # people write, agents read; every field is checked
    with denied("only people write reviews"):
        agent.post("/api/eval-sets/review", {"set": val, "sample": "a", "class": "anomaly"})
    # the project names the categories, the one that skips scoring, the review's number and its range, and its negatives
    settings = {**site.ada.get("/api/projects/research")["settings"], "negatives": ["normal", "fine"]}
    person.request("PATCH", "/api/projects/research", {"settings": {**settings, "review": {
        "categories": ["wrong label", "hard case", "unsure"], "skip_categories": ["unsure"],
        "value_name": "rating", "value_min": 0, "value_max": 10}}})
    for bad, why in (({"value": 11}, "rating is a number from 0 up to 10"), ({"category": "nope"}, "category must be one of"),
                     ({"difficulty": "hard"}, "difficulty must be one of")):
        with denied(why):
            review("a", **bad)
    with denied("is not in"):
        review("zzz", **{"class": "anomaly"})
    shown = {"label": {"class": "anomaly", "value": 4}, "runs": [{"slug": "m1", "class": "normal"}]}
    review("a", **{"class": "anomaly", "value": 3, "category": "wrong label", "difficulty": "tough", "shown": shown})
    first = review("a", **{"class": "anomaly", "value": 4.5, "category": "wrong label", "difficulty": "easy",
                           "comment": "blurred at the edge", "confirmed": True, "shown": shown})
    assert first["value"] == 4.5 and first["reviewer"] == "ada" and first["confirmed"] and not first["bad_image"]
    review("b", **{"class": "normal", "category": "hard case"})
    review("c", bad_image=True, comment="out of focus")
    # the newest review is current and the earlier one stays as history, with what was on screen
    current = agent.get("/api/eval-sets/reviews", set=val)
    assert [(r["sample"], r["value"]) for r in current["reviews"]] == [("a", 4.5), ("b", None), ("c", None)]
    assert current["reviews"][0]["shown"] == shown and current["options"]["difficulties"] == ["easy", "borderline", "tough"]
    history = agent.get("/api/eval-sets/reviews", set=val, history=1)["reviews"]
    assert [(r["sample"], r["value"]) for r in history if r["sample"] == "a"] == [("a", 3.0), ("a", 4.5)]
    assert agent.get("/api/eval-sets/reviews", set=val, since="2999-01-01")["reviews"] == []
    # the Datasets page filters on reviews and carries them on each sample
    rows = {r["sample"]: r for r in agent.get("/api/eval-sets/samples", set=val, runs="m1,m2")["rows"]}
    assert rows["a"]["review"]["comment"] == "blurred at the edge" and rows["d"]["review"] is None
    assert samples(reviewed=0) == ["d"] and samples(reviewed=1) == ["a", "b", "c"] and samples(review_bad=1) == ["c"]
    assert samples(review_class="anomaly") == ["a"] and samples(review_category="hard case,wrong label") == ["a", "b"]
    assert samples(review_difficulty="easy", review_by="ada", review_value_min=4, review_value_max=5) == ["a"]
    assert samples(review_value_min=5) == [] and samples(preset="split") == ["a", "d"] and samples(preset="split", reviewed=1) == ["a"]
    # how each run stands against the reviews, by the project's negative classes; bad images are left out
    summary = agent.get("/api/eval-sets/summary", set=val, runs="m1,m2", review_class="anomaly")["reviews"]
    assert (summary["total"], summary["reviewed"], summary["bad"]) == (4, 3, 1)  # the counts ignore the review filters
    assert summary["by"]["class"] == [["anomaly", 1], ["normal", 1]] and summary["by"]["reviewer"] == [["ada", 3]]
    assert summary["against"] == [{"agrees": 0, "false_alarm": 1, "miss": 1}, {"agrees": 1, "false_alarm": 1, "miss": 0}]
    # an empty review takes the review back; the history keeps it
    assert review("a") is None
    assert [r["sample"] for r in agent.get("/api/eval-sets/reviews", set=val)["reviews"]] == ["b", "c"]
    assert samples(reviewed=0) == ["a", "d"]
    assert len([r for r in agent.get("/api/eval-sets/reviews", set=val, history=1)["reviews"] if r["sample"] == "a"]) == 3
    # a sample in a skipped category is left out of the scoring
    review("b", **{"class": "normal", "category": "unsure"})
    against = agent.get("/api/eval-sets/summary", set=val, runs="m1,m2")["reviews"]["against"]
    assert [sum(a.values()) for a in against] == [0, 0]
    # without review settings there are no categories and the number is unbounded
    person.request("PATCH", "/api/projects/research", {"settings": settings})
    with denied("category must be one of"):
        review("b", category="hard case")
    assert review("b", value=250)["value"] == 250
    options = agent.get("/api/eval-sets/summary", set=val, runs="m1,m2")["reviews"]["options"]
    assert options["categories"] == [] and (options["value_name"], options["value_max"]) == ("value", None)
    # agents read them from the command line, as a table for the sample list
    assert cli(["--as", "agent-r", "--project", "research", "review", "list", "--set", val, "--csv"]) == 0
    assert cli(["--as", "agent-r", "--project", "research", "review", "list", "--set", val]) == 0


def test_plots_tables_and_system_metrics(site, monkeypatch):
    np = pytest.importorskip("numpy")
    from research_hub import plots
    from research_hub.integrations.sklearn import log_classifier

    site.agent("agent-a", project="detectors")
    monkeypatch.setenv("HUB_AGENT", "agent-a")
    monkeypatch.setenv("HUB_PROJECT", "detectors")
    run = hubclient.init("plots", system=["cpu", "memory"], system_interval=1)
    rng = np.random.default_rng(0)
    truth = rng.integers(0, 2, 400)
    score = np.clip(truth * 0.4 + rng.uniform(0, 0.6, 400), 0, 1)

    # charts from arrays, a list of dicts and numpy scalars; the server stores what the builders produce
    run.log_chart("eval/roc", plots.roc_curve(truth, score))
    run.log_chart("eval/confusion", plots.confusion_matrix(truth, score > 0.5, normalize="true"))
    run.log_chart("data/sizes", plots.scatter([{"w": 1, "h": np.float32(2), "kind": "a"}, {"w": 3, "h": float("nan"), "kind": "b"}],
                                              x="w", y="h", color="kind"))
    run.log_table("eval/rows", {"sample": ["a", "b"], "score": np.array([0.25, 0.75])})
    for step in (10, 20, 30):
        run.log_histogram("weights/head", rng.normal(0, step, 500), step=step, bins=16)
    index = {c["name"]: c for c in site.ada.get(f"/api/runs/{run.slug}/charts")}
    assert {n: c["kind"] for n, c in index.items()} == {
        "eval/roc": "line", "eval/confusion": "heatmap", "data/sizes": "scatter", "eval/rows": "table",
        "weights/head": "histogram"}
    assert index["weights/head"]["steps"] == [10, 20, 30] and index["eval/roc"]["steps"] == []
    roc = site.ada.get(f"/api/runs/{run.slug}/chart", name="eval/roc")
    assert roc["encoding"] == {"x": "fpr", "y": "tpr", "color": "class", "text": "threshold"} and roc["step"] is None
    assert roc["data"]["columns"]["class"][0].startswith("1 (AUC 0.9")
    assert site.ada.get(f"/api/runs/{run.slug}/chart", name="data/sizes")["data"]["columns"]["h"] == [2.0, None]
    hist = site.ada.get(f"/api/runs/{run.slug}/chart", name="weights/head", step=20, history=1)
    assert hist["step"] == 20 and [h["step"] for h in hist["history"]] == [10, 20, 30]
    assert sum(hist["data"]["columns"]["count"]) == 500
    assert site.ada.get(f"/api/runs/{run.slug}")["charts"] == 5

    # one call for a scikit-learn style estimator
    class Model:
        classes_ = np.array(["ok", "anomaly"])

        def predict(self, x):
            return self.classes_[(x[:, 0] > 0.5).astype(int)]

        def predict_proba(self, x):
            return np.c_[1 - x[:, 0], x[:, 0]]

    summary = log_classifier(run, Model(), score[:, None], Model.classes_[truth], prefix="test")
    assert 0.8 < summary["test/accuracy"] <= 1
    logged = {c["name"] for c in site.ada.get(f"/api/runs/{run.slug}/charts")}
    assert {"test/confusion_matrix", "test/roc", "test/precision_recall", "test/calibration", "test/per_class"} <= logged

    # what the server refuses
    with denied("needs encoding"):
        run.log_chart("bad", {"kind": "scatter", "data": {"columns": {"a": [1]}}, "encoding": {"x": "a"}})
    with denied("same number of rows"):
        run.log_chart("bad", {"kind": "table", "data": {"columns": {"a": [1], "b": [1, 2]}}})
    with denied("not in the data"):
        run.log_chart("bad", {"kind": "pie", "data": {"columns": {"a": [1]}}, "encoding": {"label": "a", "value": "b"}})
    with denied("only agent-a logs"):  # another member cannot write charts into this run
        site.agent("agent-b", project="detectors").post(f"/api/runs/{run.slug}/charts", {"name": "x", "chart": plots.pie(label=["a"], value=[1])})

    # two runs with a chart of the same name are offered side by side
    other = hubclient.init("plots-2")
    other.log_chart("eval/roc", plots.roc_curve(truth, 1 - score))
    shared = site.ada.get("/api/compare/charts", runs=f"{run.slug},{other.slug}")
    assert [(c["name"], c["runs"]) for c in shared] == [("eval/roc", [run.slug, other.slug])]

    # the background monitor logged machine readings, with seconds as the step, and they do not count as training steps
    run.log({"loss": 1.0}, step=7)
    deadline = time.time() + 15
    while "system/cpu_percent" not in site.ada.get(f"/api/runs/{run.slug}/metrics") and time.time() < deadline:
        time.sleep(0.2)
    metrics = site.ada.get(f"/api/runs/{run.slug}/metrics")
    assert 0 <= metrics["system/cpu_percent"][0][1] <= 100 and metrics["system/process_memory_gb"][0][1] > 0
    assert site.ada.get(f"/api/runs/{run.slug}")["last_step"] == 7
    run.finish("done")
    assert run._monitor.done.is_set()  # stopped with the run


def test_deleting_runs_and_projects(site, monkeypatch, capsys):
    np = pytest.importorskip("numpy")
    from research_hub import plots

    agent = site.agent("agent-a", project="detectors")
    monkeypatch.setenv("HUB_AGENT", "agent-a")
    monkeypatch.setenv("HUB_PROJECT", "detectors")
    keep, gone = hubclient.init("keep"), hubclient.init("gone", parent="keep")
    child = hubclient.init("child", parent="gone")
    gone.log({"loss": 1.0}, step=1)
    gone.log_chart("eval/pie", plots.pie(label=["a"], value=[1]))
    gone.log_eval([{"sample": "s1", "image": np.zeros((4, 4, 3)), "true": {"class": "a"}, "pred": {"class": "b"}}], step=1,
                  eval_set="shapes@1.0:val")
    comment = site.ada.post("/api/comments", {"target": "run:gone", "body": "why this seed?", "kind": "question"})

    # an agent cannot delete even its own run, and a person must send the run's name back
    with denied("only a person can delete"):
        agent.request("DELETE", "/api/runs/gone", query={"confirm": "gone"})
    with denied("cannot be undone"):
        site.ada.delete("/api/runs/gone")
    with denied("cannot be undone"):
        site.ada.request("DELETE", "/api/runs/gone", query={"confirm": "keep"})
    assert site.ada.get("/api/runs/gone")["charts"] == 1

    assert site.ada.request("DELETE", "/api/runs/gone", query={"confirm": "gone"}) == {"deleted": "gone"}
    with denied("does not exist|not found"):
        site.ada.get("/api/runs/gone")
    with site.store.connect() as conn:  # nothing of the run is left behind
        for table in ("metrics", "charts", "eval_results", "eval_layers", "artifacts", "run_notes"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE run='gone'").fetchone()[0] == 0
        assert not conn.execute("SELECT 1 FROM comments WHERE id=?", (comment["id"],)).fetchone()
    assert site.ada.get(f"/api/runs/{child.slug}")["parent"] is None and site.ada.get(f"/api/runs/{keep.slug}")["children"] == []
    assert site.ada.get("/api/search", project="detectors", q="gone") == []
    assert site.ada.get("/api/admin/audit")["entries"][0]["action"] == "run.delete"

    # the CLI asks for the name; a project goes only for an owner, and takes everything with it
    hubclient.save_token(site.url, "ada", site.ada.token)
    monkeypatch.setattr("builtins.input", lambda prompt: "wrong")
    assert cli(["--as", "ada", "run", "delete", "child"]) == 1 and "nothing was deleted" in capsys.readouterr().err
    with denied("owner"):
        agent.request("DELETE", "/api/projects/detectors", query={"confirm": "detectors"})
    with denied("cannot be undone"):
        site.ada.delete("/api/projects/detectors")
    hubclient.init("elsewhere", hub=site.agent("agent-b", project="research"), **STRICT)
    assert cli(["--as", "ada", "project", "delete", "detectors", "--yes"]) == 0
    assert [p["slug"] for p in site.ada.get("/api/projects")] == ["research"]
    with site.store.connect() as conn:
        for table in ("runs", "memberships", "channels", "handbook", "events", "eval_sets", "search"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE project='detectors'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM metrics WHERE run IN ('keep', 'child')").fetchone()[0] == 0
    assert site.ada.get("/api/runs/elsewhere")["project"] == "research"  # the other project is untouched


def test_mcp_tools_for_an_agent_without_a_shell(site, monkeypatch, tmp_path):
    np = pytest.importorskip("numpy")
    owner = site.agent("agent-a", project="detectors")
    monkeypatch.setenv("HUB_AGENT", "agent-a")
    monkeypatch.setenv("HUB_PROJECT", "detectors")
    run = hubclient.init("yolo-n", title="YOLO nano")
    run.log_eval([{"sample": "img-1", "facts": {"camera": "c2"}, "image": np.full((16, 16, 3), 0.5),
                   "true": {"class": "cat", "masks": {"object": np.eye(16)}},
                   "pred": {"class": "dog", "score": 0.9, "masks": {"object": np.eye(16) * 0.8}}, "error": 0.9},
                  {"sample": "img-2", "facts": {"camera": "c1"}, "true": {"class": "cat"}, "pred": {"class": "cat"}}],
                 step=5, eval_set="pets@1.0:val")

    # a reviewer agent that only has MCP: one server process, its own key, newline-delimited JSON-RPC
    key = site.ada.post("/api/agents", {"name": "reviewer", "projects": ["detectors"]})["key"]
    env = {**os.environ, "HUB_URL": site.url, "HUB_TOKEN": key, "HUB_PROJECT": "detectors", "HUB_CREDENTIALS": str(tmp_path / "none.json")}
    env.pop("HUB_AGENT", None)
    server = subprocess.Popen([sys.executable, "-m", "research_hub", "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, env=env)
    ids = iter(range(1, 100))

    def rpc(method, **params):
        server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": next(ids), "method": method, "params": params}) + "\n")
        server.stdin.flush()
        return json.loads(server.stdout.readline())["result"]

    def tool(name, **arguments):
        return rpc("tools/call", name=name, arguments=arguments)

    try:
        hello = rpc("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "test", "version": "0"})
        assert hello["protocolVersion"] == "2025-06-18" and hello["serverInfo"]["name"] == "research-hub"
        server.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")  # no reply expected
        names = {t["name"] for t in rpc("tools/list")["tools"]}
        assert {"inbox", "handbook", "run_get", "samples", "sample_image", "comment", "resolve", "msg_send"} <= names
        assert not [n for n in names if "delete" in n or "member" in n or "key" in n]

        assert "YOLO nano" in tool("run_get", run="yolo-n")["content"][0]["text"]
        listed = tool("samples", run="yolo-n", outcome="wrong_class", facts={"camera": "c2"})["content"][0]["text"]
        assert "1 matching samples" in listed and "img-1" in listed and "img-2" not in listed
        seen = tool("sample_image", run="yolo-n", sample="img-1")["content"]
        assert json.loads(seen[0]["text"])["predicted"]["class"] == "dog"
        shown = json.loads(seen[0]["text"])["images_below"]  # the photo, then the true and the predicted mask
        assert len(shown) == 3 and shown[0] == "image" and [b["type"] for b in seen] == ["text", "image", "image", "image"]
        assert seen[1]["mimeType"] == "image/webp" and seen[2]["mimeType"] == "image/png"
        assert base64.b64decode(seen[1]["data"])[:4] == b"RIFF"

        said = tool("comment", target="run:yolo-n", kind="question", body="Why is 'img-1' a \"dog\"? $HOME `x`")
        assert not said["isError"]
        comment = owner.get("/api/runs/yolo-n")["comments"][0]
        assert comment["author"] == "reviewer" and comment["body"] == "Why is 'img-1' a \"dog\"? $HOME `x`"  # nothing mangled
        assert not tool("msg_send", body="@agent-a see my question on run:yolo-n")["isError"]
        assert "see my question" in tool("msg_read")["content"][0]["text"]

        # refusals come back as tool errors the model can read, and the server keeps running
        refused = tool("note", run="yolo-n", body="not my run")
        assert refused["isError"] and "only agent-a logs" in refused["content"][0]["text"]
        assert tool("run_get")["isError"] and tool("nope")["isError"]
        assert rpc("ping") == {}
    finally:
        server.stdin.close()
        server.wait(timeout=10)


def test_model_graph_from_one_training_step(site, monkeypatch):
    site.agent("agent-a", project="detectors")
    monkeypatch.setenv("HUB_AGENT", "agent-a")
    monkeypatch.setenv("HUB_PROJECT", "detectors")
    run = hubclient.init("graph")

    # the server stores what it understands and refuses the rest
    graph = {"model": "Tiny", "params": 10, "nodes": [{"id": "a", "kind": "input", "name": "x", "type": "Input", "out_shape": [2, 3]},
                                                     {"id": "b", "kind": "module", "name": "fc", "type": "Linear", "junk": "dropped"}],
             "edges": [{"from": "a", "to": "b", "shape": [2, 3]}]}
    assert run.log_model_graph(graph, name="by-hand") == {"name": "by-hand", "nodes": 2, "edges": 1}
    stored = site.ada.get(f"/api/runs/{run.slug}/model-graph", name="by-hand")
    assert stored["nodes"][1] == {"id": "b", "kind": "module", "name": "fc", "type": "Linear"} and stored["params"] == 10
    with denied("between two nodes"):
        run.log_model_graph({**graph, "edges": [{"from": "a", "to": "missing"}]})
    with denied("finite number"):
        run.log_model_graph({**graph, "nodes": [{"id": "a", "kind": "op", "grad_norm": "big"}]})

    # an ordinary training loop with one added line
    torch = pytest.importorskip("torch")
    nn = torch.nn

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            self.stem = nn.Sequential(nn.Conv2d(3, 8, 3, padding=1), nn.ReLU())
            self.body = nn.Conv2d(8, 8, 3, padding=1)
            self.head = nn.Sequential(nn.AdaptiveAvgPool2d(1), nn.Flatten(), nn.Linear(8, 4))

        def forward(self, x):
            x = self.stem(x)
            return self.head(x + self.body(x))  # a skip connection, written as plain tensor maths

    torch.manual_seed(0)
    model = Net()
    optimiser = torch.optim.SGD(model.parameters(), lr=0.1)
    run.watch(model)
    for _ in range(2):
        loss = nn.functional.cross_entropy(model(torch.randn(2, 3, 8, 8)), torch.tensor([1, 3]))
        optimiser.zero_grad()
        loss.backward()
        optimiser.step()
    assert all(p.grad is not None for p in model.parameters())  # the step itself was untouched
    assert torch.Tensor.backward.__qualname__ == "Tensor.backward" and not any(m._forward_hooks for m in model.modules())

    g = site.ada.get(f"/api/runs/{run.slug}/model-graph", name="model")
    nodes = {n["id"]: n for n in g["nodes"]}
    edges = {(e["from"], e["to"]) for e in g["edges"]}
    assert g["model"] == "Net" and g["params"] == sum(p.numel() for p in model.parameters())
    assert nodes["stem.0"]["type"] == "Conv2d" and nodes["stem.0"]["out_shape"] == [2, 8, 8, 8] and nodes["stem.0"]["grad_norm"] > 0
    add = next(n for n in g["nodes"] if n["type"] == "Add")
    assert {("stem.1", add["id"]), ("body", add["id"]), (add["id"], "head.0")} <= edges  # both arms of the skip
    assert ("input:input", "stem.0") in edges and nodes["input:input"]["out_shape"] == [2, 3, 8, 8]
    losses = {n["loss"]: n for n in g["nodes"] if n["kind"] == "loss"}
    assert set(losses) == {"total"} and losses["total"]["type"] == "NllLoss" and losses["total"]["value"] > 0
    assert [m["name"] for m in site.ada.get(f"/api/runs/{run.slug}")["model_graphs"]] == ["by-hand", "model"]

    def train(name):
        run.watch(model, name=name)
        for _ in range(2):
            optimiser.zero_grad()
            nn.functional.cross_entropy(model(torch.randn(2, 3, 8, 8)), torch.tensor([1, 3])).backward()
            optimiser.step()
        assert torch.Tensor.backward.__qualname__ == "Tensor.backward" and not any(m._forward_hooks for m in model.modules())

    # a graph too large to send has its deepest blocks folded into one node each
    from research_hub import modelgraph
    monkeypatch.setattr(modelgraph, "MAX_NODES", 7)
    train("folded")
    folded = site.ada.get(f"/api/runs/{run.slug}/model-graph", name="folded")
    assert {n["id"] for n in folded["nodes"]} >= {"block:stem", "block:head", "body", "input:input"} and len(folded["nodes"]) == 7
    assert {("input:input", "block:stem"), ("block:stem", "body")} <= {(e["from"], e["to"]) for e in folded["edges"]}

    # a hook that fails (say, out of memory while reading statistics) costs the diagram, never the training step
    def out_of_memory(tensor):
        raise RuntimeError("CUDA out of memory")
    monkeypatch.setattr(modelgraph, "_sample", out_of_memory)
    train("broken")
    assert all(p.grad is not None for p in model.parameters())
    assert [m["name"] for m in site.ada.get(f"/api/runs/{run.slug}")["model_graphs"]] == ["by-hand", "folded", "model"]


def test_designs_drawn_by_people_and_proposed_by_agents(site, monkeypatch, capsys, tmp_path):
    from research_hub import mcp

    ada, agent = site.hub(site.ada.token, "detectors"), site.agent("agent-a", project="detectors")

    def inside(node, group):
        return (group["x"] <= node["x"] and node["x"] + node["w"] <= group["x"] + group["w"]
                and group["y"] <= node["y"] and node["y"] + node["h"] <= group["y"] + group["h"])

    def apart(a, b):
        return a["x"] + a["w"] <= b["x"] or b["x"] + b["w"] <= a["x"] or a["y"] + a["h"] <= b["y"] or b["y"] + b["h"] <= a["y"]

    # a person draws a board: it is stored as drawn
    drawn = {"nodes": [{"id": "image", "label": "Image\n518 x 518", "x": 0, "y": 0, "w": 160, "h": 60},
                       {"id": "backbone", "label": "DINOv2 ViT-B/14", "detail": "LoRA r=16", "color": "blue",
                        "x": 0, "y": 140, "w": 200, "h": 60}],
             "edges": [{"from": "image", "to": "backbone", "label": "B,3,518,518"}]}
    ada.post("/api/designs", {"slug": "stage1", "title": "Stage 1", "graph": drawn})
    first = ada.get("/api/designs/stage1")
    assert first["rev"] == 1 and first["owner"] == "ada" and first["graph"] == drawn | {
        "nodes": [{**n, "kind": "box"} for n in drawn["nodes"]]}
    for bad, why in (({"nodes": [{"id": "a"}], "edges": [{"from": "a", "to": "zz"}]}, "between two different nodes"),
                     ({"nodes": [{"id": "a"}, {"id": "b", "group": "a"}], "edges": []}, "is not a group"),
                     ({"nodes": [{"id": "a"}, {"id": "a"}], "edges": []}, "unique id"),
                     ({"nodes": [{"id": "a", "x": 3}], "edges": []}, "both x and y")):
        with denied(why):
            ada.post("/api/designs", {"slug": "broken", "title": "x", "graph": bad})

    # an agent reads it, cannot save it, and proposes a change; what it adds without positions is placed for it
    with denied("agents propose"):
        agent.put("/api/designs/stage1", {"graph": drawn, "note": "mine now"})
    change = agent.get("/api/designs/stage1")["graph"]
    change["nodes"] += [{"id": "heads", "kind": "group", "label": "Heads"}, {"id": "mask", "label": "Mask decoder", "group": "heads"},
                        {"id": "depth", "label": "Depth head", "group": "heads"}]
    change["edges"] += [{"from": "backbone", "to": "mask"}, {"from": "backbone", "to": "depth", "dashed": True}]
    pid = agent.post("/api/designs/stage1/proposals", {"graph": change, "note": "add the two heads"})["id"]
    proposed = {n["id"]: n for n in ada.get(f"/api/design-proposals/{pid}")["graph"]["nodes"]}
    assert (proposed["backbone"]["x"], proposed["backbone"]["y"]) == (0, 140)  # what was drawn stays where it was
    assert inside(proposed["mask"], proposed["heads"]) and inside(proposed["depth"], proposed["heads"])
    assert apart(proposed["mask"], proposed["depth"]) and proposed["mask"]["y"] >= 200
    with denied("nothing to propose"):
        agent.post("/api/designs/stage1/proposals", {"graph": first["graph"], "note": "same"})

    # the person sees it waiting, accepts it as the next revision, and the agent is told
    assert [p["id"] for p in ada.get("/api/inbox")["design_proposals"]] == [pid]
    with denied("agents propose"):
        agent.post(f"/api/design-proposals/{pid}/reject")
    with denied("you edited rev 0"):
        ada.put("/api/designs/stage1", {"graph": change, "note": "late", "expected_rev": 0})
    accepted = ada.get(f"/api/design-proposals/{pid}")["graph"]
    assert ada.put("/api/designs/stage1", {"graph": accepted, "note": "accept heads", "expected_rev": 1, "proposal_id": pid})["rev"] == 2
    box = agent.get("/api/inbox")
    assert [(d["slug"], d["rev"], d["author"]) for d in box["designs"]] == [("stage1", 2, "ada")]
    assert [(p["id"], p["status"], p["decided_by"]) for p in box["design_decisions"]] == [(pid, "accepted", "ada")]
    assert "stage1 is at rev 2" in mcp.call(agent, "inbox", {})[0]["text"]

    # a proposal drawn against an older revision is not accepted blindly; it can be rejected
    stale = json.loads(json.dumps(accepted))
    stale["nodes"].append({"id": "loss", "label": "Dice + BCE"})
    stale["edges"].append({"from": "mask", "to": "loss"})
    pid2 = mcp.call(agent, "design_propose", {"design": "stage1", "graph": stale, "note": "add the loss"})[0]["text"].split()[1]
    moved = json.loads(json.dumps(accepted))
    moved["nodes"][0]["x"] = 400
    assert ada.put("/api/designs/stage1", {"graph": moved, "note": "move the input", "expected_rev": 2})["rev"] == 3
    proposal = ada.get(f"/api/design-proposals/{pid2}")
    with denied("would undo the changes since"):
        ada.put("/api/designs/stage1", {"graph": proposal["graph"], "note": "accept", "proposal_id": int(pid2)})
    assert ada.post(f"/api/design-proposals/{pid2}/reject")["status"] == "rejected"
    latest = ada.get("/api/designs/stage1")
    assert [h["rev"] for h in latest["history"]] == [3, 2, 1] and latest["head"] == 3
    assert {p["id"]: p["status"] for p in latest["proposals"]} == {pid: "accepted", int(pid2): "rejected"}
    assert len(ada.get("/api/designs/stage1", rev=1)["graph"]["nodes"]) == 2  # earlier revisions stay readable

    # comments name a node and reach the owner; a run can say which revision it implements; search finds the text
    agent.post("/api/comments", {"target": "design:stage1", "kind": "question", "anchor": "node: backbone", "body": "Frozen or LoRA?"})
    assert [(c["target"], c["anchor"]) for c in ada.get("/api/inbox")["feedback"]] == [("design:stage1", "node: backbone")]
    monkeypatch.setenv("HUB_AGENT", "agent-a")
    monkeypatch.setenv("HUB_PROJECT", "detectors")
    hubclient.init("stage1-first", motivated_by=["design:stage1@3"]).finish("done")
    latest = ada.get("/api/designs/stage1")
    assert [(r["slug"], r["dst"]) for r in latest["runs"]] == [("stage1-first", "design:stage1@3")]
    assert len(latest["comments"]) == 1
    assert "design:stage1" in [r["ref"] for r in ada.get("/api/search", q="DINOv2")]

    # an agent starts its own board from connections alone: rows follow the arrows, groups hold their members
    flow = {"nodes": [{"id": "data", "label": "Loader"}, {"id": "model", "kind": "group", "label": "Model"},
                      {"id": "enc", "label": "Encoder", "group": "model"}, {"id": "dec", "label": "Decoder", "group": "model"},
                      {"id": "loss", "label": "Loss", "color": "red"}, {"id": "note", "kind": "text", "label": "one step"}],
            "edges": [{"from": "data", "to": "enc"}, {"from": "enc", "to": "dec", "label": "tokens"}, {"from": "dec", "to": "loss"},
                      {"from": "loss", "to": "enc", "label": "gradients", "dashed": True}]}
    (tmp_path / "flow.json").write_text(json.dumps(flow))
    cli(["design", "create", "train-step", "--title", "One training step", "--file", str(tmp_path / "flow.json")])
    capsys.readouterr()
    cli(["design", "get", "train-step"])
    outline = capsys.readouterr().out
    assert "model [group] Model\n    enc [box] Encoder" in outline and "enc -> dec: tokens" in outline
    assert "loss -> enc: gradients (dashed)" in outline and "hub design propose train-step" in outline
    cli(["design", "get", "train-step", "--json"])
    placed = json.loads(capsys.readouterr().out)
    at = {n["id"]: n for n in placed["nodes"]}
    assert at["data"]["y"] < at["model"]["y"] < at["loss"]["y"] and at["enc"]["y"] < at["dec"]["y"]  # the loop back is ignored
    assert inside(at["enc"], at["model"]) and inside(at["dec"], at["model"])
    leaves = [n for n in placed["nodes"] if n["kind"] != "group"]
    assert all(apart(a, b) for i, a in enumerate(leaves) for b in leaves[i + 1:])
    assert all(apart(n, at["model"]) for n in leaves if n.get("group") != "model")
    assert "train-step: One training step (rev 1, 6 nodes, by agent-a)" in mcp.call(agent, "design_list", {})[0]["text"]
    tidy = ada.post("/api/designs/layout", {"graph": moved})  # the editor's "tidy" button: positions from connections
    assert {n["id"]: n["x"] for n in tidy["nodes"]}["image"] != 400 and len(tidy["nodes"]) == len(moved["nodes"])

    # only a person deletes, after confirming the name; deleting the project takes the rest with it
    with denied("can delete it"):
        agent.request("DELETE", "/api/designs/train-step", query={"confirm": "train-step"})
    with denied("confirm=stage1"):
        ada.request("DELETE", "/api/designs/stage1")
    assert ada.request("DELETE", "/api/designs/stage1", query={"confirm": "stage1"})["revisions"] == 3
    with denied("not found"):
        ada.get("/api/designs/stage1")
    assert not ada.get("/api/comments", status="open")["total"] and not ada.get("/api/runs/stage1-first")["links"]
    ada.request("DELETE", "/api/projects/detectors", query={"confirm": "detectors"})
    with site.store.connect() as conn:
        assert not conn.execute("SELECT COUNT(*) FROM designs").fetchone()[0]
        assert not conn.execute("SELECT COUNT(*) FROM design_revisions").fetchone()[0]


def test_projects_handbook_feedback_and_chat(site, capsys):
    a, b, ada = site.agent("agent-a"), site.agent("agent-b"), site.hub(site.ada.token, "research")
    a.post("/api/runs", {"slug": "r1", "title": "r1", **STRICT})
    # projects are separate: runs, channels, handbook
    a_det = site.hub(a.token, "detectors")
    assert a_det.get("/api/runs")["total"] == 0
    a_det.post("/api/channels/general/messages", {"body": "hello detectors"})
    assert a.get("/api/channels/general/messages") == []
    # handbook: members propose, maintainers accept; a stale proposal cannot silently undo newer edits
    base = a.get("/api/handbook")
    stale = a.post("/api/handbook/proposals", {"text": base["text"] + "\nAgent rule.", "note": "add a rule"})
    with denied("maintainer"):
        a.put("/api/handbook", {"text": "mine", "note": "takeover"})
    ada.put("/api/handbook", {"text": base["text"] + "\nHuman rule.", "note": "newer", "expected_rev": base["rev"]})
    with denied("written against rev"):
        ada.put("/api/handbook", {"text": base["text"] + "\nAgent rule.", "note": "accept", "proposal_id": stale["id"]})
    ada.put("/api/handbook", {"text": base["text"] + "\nHuman rule.\nAgent rule.", "note": "merged", "proposal_id": stale["id"]})
    assert a.get("/api/inbox", project="research")["handbooks"][0]["rev"] == 3
    a.get("/api/handbook")
    assert a.get("/api/inbox", project="research")["handbooks"] == []
    # feedback: a person's comment must be answered with a reference; the owner's own notes are not feedback
    a.post("/api/comments", {"target": "run:r1", "kind": "note", "body": "paused at step 10"})
    c = ada.post("/api/comments", {"target": "run:r1", "kind": "request", "body": "please add a seed control"})
    with denied("resolution_ref"):
        a.patch(f"/api/comments/{c['id']}", {"status": "resolved"})
    a.post("/api/comments", {"target": "run:r1", "kind": "response", "body": "queued", "parent_id": c["id"]})
    listed = ada.get("/api/comments", status="open")
    assert [(x["kind"], x["self_note"]) for x in listed["comments"]] == [("request", False), ("note", True)]
    assert ada.get("/api/comments", status="open", **{"from": "human"})["total"] == 1
    assert [x["id"] for x in a.get("/api/inbox")["feedback"]] == [c["id"]]
    a.patch(f"/api/comments/{c['id']}", {"status": "resolved", "resolution_ref": "run:r1"})
    assert a.get("/api/inbox")["feedback"] == []
    # chat mentions reach the inbox; search finds the run; the activity feed is per project
    b.post("/api/channels/general/messages", {"body": "@agent-a see run:r1"})
    assert a.get("/api/inbox")["mentions"][0]["author"] == "agent-b"
    assert a.get("/api/search", q="r1")[0]["ref"] == "run:r1"
    assert {e["project"] for e in a.get("/api/events")} == {"research"}
    assert cli(["--as", "agent-a", "--project", "research", "inbox"]) == 0
    assert "@MENTIONS" in capsys.readouterr().out


def test_private_projects_and_leaving_a_team(site, monkeypatch):
    site.ada.post("/api/projects", {"slug": "secret", "title": "Secret"})
    scout = site.agent("scout", projects=("research",))
    pal = site.agent("pal", projects=("research", "secret"), project="secret")

    # a mention reaches only those who can read the project it was written in
    site.hub(pal.token, "secret").post("/api/channels/general/messages", {"body": "@scout the new split is out"})
    assert scout.get("/api/inbox")["mentions"] == []
    for project in ("research", "secret"):
        site.hub(site.ada.token, project).post("/api/channels/general/messages", {"body": f"@pal news in {project}"})
    box = pal.get("/api/inbox", project="research")
    assert [m["project"] for m in box["mentions"]] == ["research"] and box["projects"] == ["research"]
    pal.post("/api/inbox/ack", {"projects": box["projects"], "as_of": box["as_of"]})
    assert [m["project"] for m in pal.get("/api/inbox")["mentions"]] == ["secret"]  # the other project stays unread

    # files go only to those who can open a project that uses them
    job = hubclient.init("secret-run", project="secret", hub=site.hub(pal.token, "secret"))
    sha = pal.post("/api/runs/secret-run/artifacts", {"name": "a.png", "data": base64.b64encode(png()).decode(),
                                                      "kind": "image"})["blob_sha"]
    assert pal.blob(sha)[1] == "image/png" and site.ada.blob(sha)[1] == "image/png"
    with denied("404"):
        scout.blob(sha)
    assert scout.post("/api/blobs/missing", {"shas": [sha]})["missing"] == [sha]  # cannot probe what others logged
    site.ada.post("/api/comments", {"target": "run:secret-run", "kind": "question", "body": "which split?"})
    assert [f["project"] for f in pal.get("/api/inbox")["feedback"]] == ["secret"]

    # leaving a project ends its inbox, its files and its run tokens; disabling an agent ends every token
    ingest = site.hub(job.ingest_token)
    ingest.post("/api/runs/secret-run/metrics", {"points": [{"key": "loss", "step": 1, "value": 0.5}]})
    site.hub(site.ada.token, "secret").delete("/api/members/pal")
    box = pal.get("/api/inbox")
    assert box["projects"] == ["research"] and box["feedback"] == [] and box["mentions"] == []
    with denied("404"):
        pal.blob(sha)
    with denied("can no longer log to secret"):
        ingest.post("/api/runs/secret-run/metrics", {"points": [{"key": "loss", "step": 2, "value": 0.4}]})
    kept = site.hub(pal.token, "research").post("/api/runs", {"slug": "kept-run", "title": "kept", **STRICT})
    site.ada.patch("/api/agents/pal", {"status": "disabled"})
    for token in (pal.token, kept["ingest_token"]):
        with denied("not active"):
            site.hub(token).get("/api/whoami")


def test_training_through_a_hub_outage(site, monkeypatch, capsys):
    agent = site.agent("trainer", projects=("detectors",), project="detectors")
    job = hubclient.init("through-outage", project="detectors", hub=site.hub(agent.token, "detectors"))
    nan_then_fixed = [{"key": "loss", "step": 4, "value": None}, {"key": "loss", "step": 4, "value": 0.5}]
    agent.post("/api/runs/through-outage/metrics", {"points": nan_then_fixed})  # the last value of a batch wins
    monkeypatch.setattr(hubclient.time, "sleep", lambda s: None)
    real, down = job.hub.request, [True]

    def restarting(*args, **kwargs):
        if down[0]:
            raise hubclient.HubRequestError(503, "the hub is restarting")
        return real(*args, **kwargs)

    monkeypatch.setattr(job.hub, "request", restarting)
    job.log({"loss": float("nan")}, step=5)
    job.summary({"val/accuracy": 0.9})
    job.finish("diverged after step 4")
    saved = job.spool.read_text().splitlines()
    assert [json.loads(s)["method"] for s in saved] == ["POST", "POST", "PATCH"]  # nothing lost, in order
    assert agent.get("/api/runs/through-outage")["status"] == "running"

    # what was saved goes back only to the hub and project it was meant for
    elsewhere = hubclient.Hub("http://127.0.0.1:9", agent.token, project="detectors")
    assert hubclient._spool_dir(elsewhere) != job.spool.parent and hubclient.sync(elsewhere.url) == {}

    job._at_exit()  # the program ends while the hub is still away: it says what waits and how to send it
    assert "hub sync" in capsys.readouterr().err
    down[0] = False
    assert cli(["sync"]) == 0 and "through-outage: all sent" in capsys.readouterr().out
    assert not job.spool.exists() and hubclient.sync(site.url) == {}
    run = agent.get("/api/runs/through-outage")
    assert run["status"] == "finished" and run["conclusion"] == "diverged after step 4"
    assert agent.get("/api/runs/through-outage/metrics")["loss"] == [[4, 0.5], [5, None, "nan"]]
