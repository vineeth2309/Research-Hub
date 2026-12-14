"""Reaching the hub over HTTPS from outside its network: the second listener for a local HTTPS proxy, and
`hub remote setup`, which puts it on a Tailscale network."""

import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from research_hub import client as hubclient
from research_hub import remote
from research_hub.cli import main as cli
from research_hub.server import Api, make_handler
from research_hub.store import Store

PASSWORD = "correct horse battery"
REPO = Path(__file__).resolve().parents[1]


def call(url, path, body=None, headers=None, method=None):
    req = urllib.request.Request(url + path, data=json.dumps(body).encode() if body is not None else None,
                                 method=method or ("POST" if body is not None else "GET"),
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read()), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read()), e.headers


@pytest.fixture
def two(tmp_path, monkeypatch):
    """One hub with its ordinary listener and its listener for a local HTTPS proxy."""
    store = Store(tmp_path / "hub")
    api = Api(store)
    plain = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(api))
    proxied = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(api, https_proxy=True))
    for httpd in (plain, proxied):
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
    store.create_admin("ada", "ada@example.org", PASSWORD)
    for var in ("HUB_TOKEN", "HUB_PROJECT", "HUB_AGENT", "HUB_PROXY_PORT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(hubclient, "CRED_PATH", tmp_path / "creds.json")
    monkeypatch.setenv("HUB_URL", f"http://127.0.0.1:{plain.server_port}")
    yield type("Two", (), {"plain": f"http://127.0.0.1:{plain.server_port}", "port": proxied.server_port,
                           "proxied": f"http://127.0.0.1:{proxied.server_port}", "store": store,
                           "key": store.create_key({"name": "ada", "kind": "human", "admin": True}, "ada", "t")["key"]})
    plain.shutdown()
    proxied.shutdown()


def _session_ips(store):
    with store.connect() as conn:
        return [r[0] for r in conn.execute("SELECT ip FROM sessions ORDER BY created, rowid")]


def test_one_hub_serves_http_on_its_network_and_https_through_a_proxy(two):
    login = {"email": "ada@example.org", "password": PASSWORD}
    # the ordinary port: as before, and a forged "I came over HTTPS from 9.9.9.9" changes nothing
    status, body, headers = call(two.plain, "/api/auth/login", login,
                                 {"X-Forwarded-For": "9.9.9.9", "X-Forwarded-Proto": "https"})
    cookie = headers["Set-Cookie"]
    assert status == 200 and "Secure" not in cookie and "HttpOnly" in cookie
    assert "Strict-Transport-Security" not in headers
    assert _session_ips(two.store) == ["127.0.0.1"]
    assert call(two.plain, "/api/health")[1]["https"] is False

    # the proxy's port: cookies only travel over HTTPS, browsers are told to stay on HTTPS, and the address is the
    # one the proxy saw (the last entry: earlier ones are whatever the client claimed)
    status, body, headers = call(two.proxied, "/api/auth/login", login, {"X-Forwarded-For": "1.1.1.1, 100.64.0.7"})
    cookie = headers["Set-Cookie"]
    assert status == 200 and "; Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert headers["Strict-Transport-Security"].startswith("max-age=")
    assert _session_ips(two.store)[-1] == "100.64.0.7"
    assert call(two.proxied, "/api/health")[1]["https"] is True

    # both sessions work, each on the address it was made on, and signing out clears the cookie the same way
    session = cookie.split(";")[0]
    assert call(two.proxied, "/api/whoami", headers={"Cookie": session})[1]["name"] == "ada"
    status, _, headers = call(two.proxied, "/api/auth/logout", {}, {"Cookie": session, "X-Hub-CSRF": body["csrf"]})
    assert status == 200 and "Max-Age=0" in headers["Set-Cookie"] and "; Secure" in headers["Set-Cookie"]
    assert call(two.proxied, "/api/whoami", headers={"Cookie": session})[0] == 401

    # a proxy that also listens on plain HTTP says so, and then nothing is marked Secure
    status, _, headers = call(two.proxied, "/api/auth/login", login, {"X-Forwarded-Proto": "http"})
    assert status == 200 and "Secure" not in headers["Set-Cookie"] and "Strict-Transport-Security" not in headers
    assert call(two.proxied, "/api/health", headers={"X-Forwarded-Proto": "http"})[1]["https"] is False

    # the page itself and the login throttle follow the same rules
    with urllib.request.urlopen(two.proxied + "/") as resp:
        assert "Strict-Transport-Security" in resp.headers and b"<div id=\"root\">" in resp.read()
    with urllib.request.urlopen(two.plain + "/") as resp:
        assert "Strict-Transport-Security" not in resp.headers
    wrong = {"email": "ada@example.org", "password": "not the password"}
    for _ in range(8):
        assert call(two.proxied, "/api/auth/login", wrong, {"X-Forwarded-For": "100.64.0.9"})[0] in (401, 403)
    assert call(two.proxied, "/api/auth/login", wrong, {"X-Forwarded-For": "100.64.0.9"})[0] == 429
    assert call(two.proxied, "/api/auth/login", login, {"X-Forwarded-For": "100.64.0.10"})[0] == 200  # another phone


def test_the_remote_address_is_a_site_setting(two):
    admin = {"Authorization": f"Bearer {two.key}"}
    assert call(two.plain, "/api/remote", headers=admin)[1] == {"url": "", "https": False}
    assert call(two.plain, "/api/remote")[0] == 401
    for bad in ("http://hub.example.org", "https://hub.example.org/path", "javascript:alert(1)", "https://a b"):
        status, body, _ = call(two.plain, "/api/admin/settings", {"remote_url": bad}, admin, "PATCH")
        assert status == 400 and "remote_url" in body["error"], bad
    status, body, _ = call(two.plain, "/api/admin/settings", {"remote_url": "https://hub.tail1234.ts.net/"}, admin, "PATCH")
    assert status == 200 and body["remote_url"] == "https://hub.tail1234.ts.net" and body["signup"] == "invite"
    assert call(two.proxied, "/api/remote", headers=admin)[1] == {"url": "https://hub.tail1234.ts.net", "https": True}
    assert call(two.plain, "/api/admin/settings", {"remote_url": ""}, admin, "PATCH")[1]["remote_url"] == ""


FAKE_TAILSCALE = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Stands in for the tailscale command: answers from, and records into, the JSON file $TS_STATE."""
    import json, os, pathlib, sys
    path = pathlib.Path(os.environ["TS_STATE"])
    st = json.loads(path.read_text())
    args = sys.argv[1:]
    st.setdefault("calls", []).append(args)
    host = st.get("name", "") + ":443"
    out, code = "", 0
    if args[:2] == ["status", "--json"]:
        out = json.dumps({"BackendState": st.get("state", "Running"), "Self": {"DNSName": st.get("name", "") and st["name"] + "."},
                          "CertDomains": [st["name"]] if st.get("https", True) and st.get("name") else None})
    elif args[:3] == ["serve", "status", "--json"]:
        out = json.dumps({"Web": {host: {"Handlers": {"/": {"Proxy": st["target"]}}}},
                          "AllowFunnel": {host: True} if st.get("public") else {}} if st.get("target") else {})
    elif args[0] == "serve" and args[-1] == "off":
        st["target"] = ""
    elif args[0] == "serve":
        if st.get("denied"):
            print("Access denied: serve config denied", file=sys.stderr); code = 1
        else:
            assert args[1:3] == ["--bg", "--https=443"], args
            st["target"] = args[3]
            st["public"] = bool(st.get("goes_public"))
    elif args[0] == "funnel" and args[-1] == "off":
        st["public"] = False; st["target"] = ""
    path.write_text(json.dumps(st))
    sys.stdout.write(out)
    sys.exit(code)
''')


@pytest.fixture
def ts(tmp_path, monkeypatch):
    bin_dir, state = tmp_path / "bin", tmp_path / "ts.json"
    bin_dir.mkdir()
    (bin_dir / "tailscale").write_text(FAKE_TAILSCALE)
    (bin_dir / "tailscale").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("TS_STATE", str(state))

    class Ts:
        def set(self, **kw):
            state.write_text(json.dumps(kw))

        def get(self):
            return json.loads(state.read_text())
    out = Ts()
    out.set(name="hub.tail1234.ts.net")
    return out


def test_remote_setup_says_what_is_missing(two, ts, monkeypatch, tmp_path):
    def fails(port=None, **kw):
        with pytest.raises(remote.RemoteError) as e:
            remote.setup(port or two.port, wait=0, say=lambda *_: None, **kw)
        return str(e.value)

    empty = tmp_path / "empty"
    empty.mkdir()
    with monkeypatch.context() as m:  # no tailscale at all
        m.setenv("PATH", str(empty))
        assert "not installed" in fails() and "install.sh" in fails()
    ts.set(name="hub.tail1234.ts.net", state="NeedsLogin")
    assert "sudo tailscale up" in fails()
    ts.set(name="")
    assert "MagicDNS" in fails()
    ts.set(name="hub.tail1234.ts.net", https=False)
    assert "Enable HTTPS" in fails() and "admin/dns" in fails()
    ts.set(name="hub.tail1234.ts.net")
    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    assert "No hub answers" in fails(free) and f"--proxy-port {free}" in fails(free)
    plain = int(two.plain.rsplit(":", 1)[1])
    assert "ordinary port" in fails(plain)
    assert not [c for c in ts.get()["calls"] if c[0] == "serve" and "--bg" in c]  # nothing was served so far

    ts.set(name="hub.tail1234.ts.net", target="http://127.0.0.1:3000")
    assert "already serves http://127.0.0.1:3000" in fails() and "--replace" in fails()
    ts.set(name="hub.tail1234.ts.net", target="http://127.0.0.1:3000", public=True)
    assert "whole internet" in fails() and "Funnel" in fails(replace=True)
    assert ts.get()["target"] == "http://127.0.0.1:3000"  # left alone
    ts.set(name="hub.tail1234.ts.net", denied=True)
    assert "--operator=" in fails()
    # whatever made the address public, the hub is not left behind it
    ts.set(name="hub.tail1234.ts.net", goes_public=True)
    assert "turned off again" in fails()
    assert ts.get()["target"] == "" and not ts.get()["public"]


def test_remote_setup_serves_the_proxy_port_privately(two, ts, monkeypatch, capsys):
    monkeypatch.setattr(remote, "_health", lambda url, timeout=5: (
        {"ok": True, "https": True} if url.startswith("https://") or str(two.port) in url else {"ok": True, "https": False}))
    monkeypatch.setenv("HUB_TOKEN", two.key)
    assert cli(["remote", "setup", "--port", str(two.port)]) == 0
    out = capsys.readouterr().out
    assert "https://hub.tail1234.ts.net" in out and "not on the public internet" in out and "Tailscale app" in out
    serve = [c for c in ts.get()["calls"] if c[0] == "serve" and "--bg" in c]
    assert serve == [["serve", "--bg", "--https=443", f"http://127.0.0.1:{two.port}"]]
    assert not [c for c in ts.get()["calls"] if c[0] == "funnel"]
    assert two.store.site_settings()["remote_url"] == "https://hub.tail1234.ts.net"

    assert cli(["remote", "setup", "--port", str(two.port)]) == 0  # again: nothing to change
    assert len([c for c in ts.get()["calls"] if c[0] == "serve" and "--bg" in c]) == 1
    capsys.readouterr()
    assert cli(["remote", "status"]) == 0
    assert f"https://hub.tail1234.ts.net -> http://127.0.0.1:{two.port} (private)" in capsys.readouterr().out

    # taking the address over from something else is a deliberate choice
    ts.set(name="hub.tail1234.ts.net", target="http://127.0.0.1:3000")
    assert cli(["remote", "setup", "--port", str(two.port)]) == 1
    assert "--replace" in capsys.readouterr().err
    assert cli(["remote", "setup", "--port", str(two.port), "--replace"]) == 0
    assert ts.get()["target"] == f"http://127.0.0.1:{two.port}"

    assert cli(["remote", "off"]) == 0
    assert ts.get()["target"] == "" and two.store.site_settings()["remote_url"] == ""
    capsys.readouterr()
    assert cli(["remote", "status"]) == 1 and "Not set up" in capsys.readouterr().out

    # someone who is not a site admin can still set it up; the hub just does not record the address
    monkeypatch.setenv("HUB_TOKEN", "hub_not-a-key")
    assert cli(["remote", "setup", "--port", str(two.port)]) == 0
    assert "a site admin runs" in capsys.readouterr().out and two.store.site_settings()["remote_url"] == ""


def _lan_address():
    """An address of this machine that other machines use, or None when it has no network."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # nothing is sent: this only asks which interface would be used
            return s.getsockname()[0]
    except OSError:
        return None


def test_hub_serve_opens_the_second_listener_on_this_machine_only(tmp_path):
    ports = []
    for _ in range(2):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
    env = {**os.environ, "PYTHONPATH": str(REPO), "HUB_HOME": str(tmp_path / "hub"), "HUB_PROXY_PORT": str(ports[1])}
    env.pop("HUB_PROXY_HOST", None)
    proc = subprocess.Popen([sys.executable, "-m", "research_hub", "serve", "--host", "0.0.0.0", "--port", str(ports[0])],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        end = time.monotonic() + 20
        while time.monotonic() < end and not remote._health(f"http://127.0.0.1:{ports[1]}").get("ok"):
            time.sleep(0.2)
        assert remote._health(f"http://127.0.0.1:{ports[0]}") .get("https") is False
        assert remote._health(f"http://127.0.0.1:{ports[1]}").get("https") is True
        remote.check_listener(ports[1])
        # the main port listens on every address, the proxy's port on this machine only
        lan = _lan_address()
        if lan and not lan.startswith("127."):
            assert remote._health(f"http://{lan}:{ports[0]}").get("ok")
            assert remote._health(f"http://{lan}:{ports[1]}") == {}
    finally:
        proc.terminate()
        out = proc.communicate(timeout=10)[0]
    assert f"for a local HTTPS proxy: 127.0.0.1:{ports[1]}" in out
