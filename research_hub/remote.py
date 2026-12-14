"""Reaching the hub from outside its network, privately: ``hub remote setup`` puts the hub on the team's Tailscale
network under an HTTPS address, so phones and laptops that joined that network can open it from anywhere while the
internet at large cannot see it.

Tailscale Serve terminates HTTPS on this machine and forwards to the hub's second listener (``hub serve
--proxy-port``), the only place the hub accepts "this came over HTTPS". Nothing here ever turns on Tailscale
Funnel, which would publish the hub to the internet.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request

INSTALL = "curl -fsSL https://tailscale.com/install.sh | sh"
DNS_PAGE = "https://login.tailscale.com/admin/dns"
HTTPS_PORT = 443


class RemoteError(Exception):
    """Something a person has to do before the hub can be reached remotely; the message says what."""


def _tailscale(*args, timeout=90) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["tailscale", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RemoteError(f"`tailscale {' '.join(args)}` did not answer in {timeout} seconds") from None


def _json(*args) -> dict:
    res = _tailscale(*args)
    try:
        data = json.loads(res.stdout or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def machine() -> dict:
    """{name, https} of this machine on its Tailscale network; raises RemoteError with the step that is missing."""
    if not shutil.which("tailscale"):
        raise RemoteError("Tailscale is not installed on this machine. Install it and sign in:\n"
                          f"    {INSTALL}\n    sudo tailscale up\nThen run this command again.")
    status = _json("status", "--json")
    if status.get("BackendState") != "Running":
        raise RemoteError("Tailscale is installed but not signed in (state: "
                          f"{status.get('BackendState') or 'unknown'}). Run:\n    sudo tailscale up\n"
                          "Then run this command again.")
    name = str((status.get("Self") or {}).get("DNSName") or "").rstrip(".")
    if not name:
        raise RemoteError("This Tailscale network has no machine names yet. Turn on MagicDNS on\n"
                          f"    {DNS_PAGE}\nThen run this command again.")
    return {"name": name, "https": name in (status.get("CertDomains") or [])}


def served() -> dict:
    """What Tailscale Serve does on this machine's HTTPS port: {target, public}. Empty when nothing is served."""
    config = _json("serve", "status", "--json")
    out: dict = {}
    for host, site in (config.get("Web") or {}).items():
        if not str(host).endswith(f":{HTTPS_PORT}"):
            continue
        root = ((site or {}).get("Handlers") or {}).get("/") or {}
        out = {"host": host, "target": root.get("Proxy") or root.get("Path") or root.get("Text") or "something else",
               "public": bool((config.get("AllowFunnel") or {}).get(host))}
    return out


def _health(url: str, timeout=5) -> dict:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/health", timeout=timeout) as resp:
            data = json.loads(resp.read())
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError, urllib.error.URLError):
        return {}


def check_listener(port: int) -> None:
    """The hub's listener for HTTPS proxies must answer on this machine at ``port``."""
    got = _health(f"http://127.0.0.1:{port}")
    if not got.get("ok"):
        raise RemoteError(f"No hub answers on 127.0.0.1:{port}. Start the hub with its listener for HTTPS proxies:\n"
                          f"    hub serve --proxy-port {port}\n"
                          f"(with Docker: set HUB_PROXY_PORT={port} in .env, then `docker compose up -d`).\n"
                          "If it listens on another port, pass it with --port.")
    if not got.get("https"):
        raise RemoteError(f"127.0.0.1:{port} is the hub's ordinary port. Remote access needs its second listener, "
                          "so that sign-ins over HTTPS are kept apart from those on your own network:\n"
                          f"    hub serve --proxy-port {port + 1}\n"
                          f"then `hub remote setup --port {port + 1}`.")


def setup(port: int, replace: bool = False, wait: int = 240, say=print) -> str:
    """Put the hub's proxy listener behind this machine's private HTTPS address. Returns that address."""
    me = machine()
    if not me["https"]:
        raise RemoteError("HTTPS is not turned on for this Tailscale network. An admin of the network opens\n"
                          f"    {DNS_PAGE}\nand selects \"Enable HTTPS\" under HTTPS Certificates (MagicDNS must be "
                          "on as well).\nThen run this command again.")
    check_listener(port)
    target, now = f"http://127.0.0.1:{port}", served()
    if now.get("public"):
        raise RemoteError(f"This machine publishes {now['target']} to the whole internet with Tailscale Funnel. The "
                          "hub is not put behind a public address. Turn that off first:\n"
                          f"    tailscale funnel --https={HTTPS_PORT} off")
    if now and now["target"] != target and not replace:
        raise RemoteError(f"This machine already serves {now['target']} at https://{me['name']}. "
                          "Run again with --replace to serve the hub there instead.")
    if not now or now["target"] != target:
        res = _tailscale("serve", "--bg", f"--https={HTTPS_PORT}", target)
        if res.returncode:
            err = (res.stderr or res.stdout).strip()
            if "denied" in err.lower() or "permission" in err.lower() or "operator" in err.lower():
                raise RemoteError("Tailscale did not let this user change what the machine serves. Allow it once:\n"
                                  f"    sudo tailscale set --operator={os.environ.get('USER', '$USER')}\n"
                                  "Then run this command again.")
            raise RemoteError(f"Tailscale could not serve the hub: {err}")
    if served().get("public"):  # never leave the hub public, whatever made it so
        _tailscale("funnel", f"--https={HTTPS_PORT}", "off")
        raise RemoteError("Tailscale reported the address as public, so it was turned off again. Nothing is served.")
    url = f"https://{me['name']}"
    say(f"Tailscale now serves the hub at {url}. Waiting for it to answer; the first time, fetching its "
        "certificate can take a few minutes ...")
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if _health(url, timeout=20).get("https"):
            return url
        time.sleep(3)
    say(f"warning: {url} did not answer from this machine within {wait} seconds. Certificates can take a few "
        "minutes the first time; try the address in a browser.")
    return url


def off(say=print) -> None:
    if not shutil.which("tailscale"):
        raise RemoteError("Tailscale is not installed on this machine.")
    res = _tailscale("serve", f"--https={HTTPS_PORT}", "off")
    if res.returncode:
        raise RemoteError(f"Tailscale could not stop serving: {(res.stderr or res.stdout).strip()}")
    say("Tailscale no longer serves the hub. People on your own network reach it as before.")


PHONE_STEPS = """\
On a phone or a laptop outside your network:
  1. Install the Tailscale app and sign in to the same Tailscale network as this machine.
  2. Open {url} and sign in to the hub.
Only devices on that Tailscale network can open the address; it is not on the public internet."""
