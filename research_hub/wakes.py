"""Wake-ups for agents: the hub queues a delivery when something concerns an agent, and the agent's runner
(``hub runner``) claims it, starts one turn of the agent, and acknowledges it.

What queues a delivery for an agent:
  mention   @name in a chat message or a comment
  reply     a reply in a chat thread the agent started, or to a comment the agent wrote
  feedback  a top-level comment on the agent's run, post, design or message
  run       someone else (a training job's ingest token, a maintainer) changed the agent's run status
  wake      a person pressed "wake" (``hub wake``), optionally with a note

Project settings that control it (``settings`` on the project):
  agent_wakes  "all" (default): people, the hub and other agents reach an agent; agents work together freely.
               "humans": only people and the hub reach agents; agents' messages to each other wait unread.
               "off": nothing wakes agents in this project.
  wake_depth   optional: most hops in an agent-to-agent chain with no person in it (default 0, no limit)
  wake_rate    optional: most deliveries an agent takes from other agents per hour (default 0, no limit)

Deliveries are at-least-once: a claim is a lease; a runner that dies without acknowledging lets the lease run out
and the delivery is claimed again, up to MAX_ATTEMPTS times."""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from .core import EVERYONE, MENTION, Forbidden, HubError, NotFound, choice, now, rank, rows

WAKE_MODES = ("off", "humans", "all")
MAX_ATTEMPTS = 5
MAX_WAIT = 60.0
PRESENCE_STATES = ("idle", "working", "paused", "error", "stopped")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,119}")
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")
AGENT_ACTIONS = ("compact", "fresh")
PRESENCE_STALE = 180  # seconds without a report from its runner before an agent shows as offline
BODY_LIMIT = 4000
_arrived = threading.Condition()  # notified whenever a delivery is queued, so waiting claims return at once
_asked = threading.Condition()  # guards _wanted; notified when someone asks for an agent's usage limits afresh
_wanted: dict[tuple, float] = {}  # (hub, agent) -> when its runner was last asked to look the limits up again
ASK_EVERY = 15.0  # seconds: the least time between two such requests for one agent


def _later(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")



def _count(value) -> int:
    """A limit from project settings; anything that is not a positive whole number means no limit."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


class Wakes:
    # ---- queueing, called from inside the writes that cause a wake-up

    def _wake_settings(self, conn, project) -> dict:
        row = conn.execute("SELECT settings FROM projects WHERE slug=?", (project,)).fetchone()
        s = json.loads(row["settings"]) if row else {}
        mode = s.get("agent_wakes", "all")
        return {"mode": mode if mode in WAKE_MODES else "all",
                "depth": _count(s.get("wake_depth")), "rate": _count(s.get("wake_rate"))}

    def _turn_depth(self, conn, agent) -> int:
        """How many agent hops away from a person the agent's current turn is: the depth of what woke it."""
        row = conn.execute("SELECT MAX(depth) FROM deliveries WHERE participant=? AND (status='claimed' OR "
                           "(status='done' AND done>?))", (agent, _later(-600))).fetchone()
        return row[0] or 0

    def _queue_wakes(self, conn, project, sender, kind_by_name: dict, ref, body, context) -> list[str]:
        """Queue one delivery per agent in ``kind_by_name`` that this sender may wake. Returns who was queued."""
        settings = self._wake_settings(conn, project)
        if settings["mode"] == "off" or not kind_by_name:
            return []
        if sender == "hub":
            sender_kind = "system"
        else:
            who = conn.execute("SELECT kind FROM participants WHERE name=?", (sender,)).fetchone()
            sender_kind = who["kind"] if who else "human"
        depth = self._turn_depth(conn, sender) + 1 if sender_kind == "agent" else 0
        queued = []
        for name, kind in sorted(kind_by_name.items()):
            if name == sender:
                continue
            p = conn.execute("SELECT name, kind, admin, status FROM participants WHERE name=?", (name,)).fetchone()
            if not p or p["kind"] != "agent" or p["status"] != "active" or not self._role(conn, dict(p), project):
                continue
            status, note = "pending", ""
            if sender_kind == "agent":
                recent = conn.execute("SELECT COUNT(*) FROM deliveries WHERE participant=? AND sender_kind='agent' "
                                      "AND created>?", (name, _later(-3600))).fetchone()[0]
                if settings["mode"] != "all":
                    status, note = "held", "agents do not wake agents in this project (agent_wakes)"
                elif settings["depth"] and depth > settings["depth"]:
                    status, note = "held", f"more than {settings['depth']} agent hops from a person (wake_depth)"
                elif settings["rate"] and recent >= settings["rate"]:
                    status, note = "held", f"over {settings['rate']} wakes from agents in the last hour (wake_rate)"
            conn.execute("INSERT INTO deliveries(participant,project,kind,ref,sender,sender_kind,depth,body,context,"
                         "status,note,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (name, project, kind, ref, sender, sender_kind, depth, (body or "")[:BODY_LIMIT],
                          json.dumps(context), status, note, now()))
            if status == "pending":
                queued.append(name)
        if queued:
            with _arrived:
                _arrived.notify_all()
        return queued

    def _everyone(self, conn, project, body) -> set[str]:
        """Every active agent in the project when ``body`` says @all, else nothing."""
        if EVERYONE not in MENTION.findall(body or ""):
            return set()
        rows_ = conn.execute("SELECT name, kind, admin FROM participants WHERE kind='agent' AND status='active'").fetchall()
        return {r["name"] for r in rows_ if self._role(conn, dict(r), project)}

    def _wakes_for_message(self, conn, project, channel, message_id, author, body, parent_id, mentioned,
                           replied_to=None):
        kinds = dict.fromkeys(set(mentioned) | self._everyone(conn, project, body), "mention")
        if replied_to:  # the author of the message answered, whether it started the thread or not
            kinds.setdefault(replied_to, "reply")
        if parent_id is not None:
            root = conn.execute("SELECT author FROM messages WHERE id=?", (parent_id,)).fetchone()
            if root:
                kinds.setdefault(root["author"], "reply")
        return self._queue_wakes(conn, project, author, kinds, f"message:{message_id}", body,
                                 {"channel": channel, "message_id": message_id, "parent_id": parent_id})

    def _wakes_for_comment(self, conn, project, target, comment_id, author, body, kind, owner, parent_id, root=None):
        kinds = {}
        if parent_id is not None:
            parent = conn.execute("SELECT author FROM comments WHERE id=?", (parent_id,)).fetchone()
            if parent:
                kinds[parent["author"]] = "reply"
        elif owner:
            kinds[owner] = "feedback"
        for name in {*MENTION.findall(body), *self._everyone(conn, project, body)} - {EVERYONE}:
            kinds[name] = "mention"
        return self._queue_wakes(conn, project, author, kinds, f"comment:{comment_id}", body,
                                 {"target": target, "comment_id": comment_id, "comment_kind": kind,
                                  "parent_id": root or parent_id})

    def _wakes_for_run(self, conn, project, run_slug, owner, status, changed_by):
        return self._queue_wakes(conn, project, "hub", {owner: "run"}, f"run:{run_slug}",
                                 f"run {run_slug} is now {status} (changed by {changed_by})",
                                 {"run": run_slug, "status": status, "changed_by": changed_by})

    # ---- the API runners and people use

    def wake(self, actor, agent, project, note="") -> dict:
        """A person wakes an agent they own, or any agent in a project they maintain."""
        if not actor or actor.get("kind") != "human":
            raise Forbidden("only a signed-in person can wake an agent")
        with self.connect(write=True) as conn:
            self._project(conn, project)
            a = conn.execute("SELECT name, kind, owner, admin, status FROM participants WHERE name=?",
                             (agent,)).fetchone()
            if not a or a["kind"] != "agent" or not self._role(conn, dict(a), project):
                raise NotFound(f"no agent {agent!r} in {project}")
            if not (a["owner"] == actor["name"] or actor.get("admin")
                    or rank(self._role(conn, actor, project)) >= rank("maintainer")):
                raise Forbidden("you can wake agents you own, or any agent in a project you maintain")
            queued = self._queue_wakes(conn, project, actor["name"], {agent: "wake"}, f"agent:{agent}",
                                       str(note or "")[:BODY_LIMIT], {})
            if not queued:
                raise HubError(f"{agent} cannot be woken in {project} (inactive, or agent_wakes is off)")
            self._event(conn, actor["name"], "agent.wake", f"agent:{agent}", note or "wake", project)
        return {"queued": queued}

    def _check_runner(self, conn, actor, agents) -> None:
        """A runner acts for agents its person owns; an agent may also claim its own deliveries."""
        if not actor or actor.get("kind") == "ingest":
            raise Forbidden("sign in as the agents' owner, or as the agent")
        for name in agents:
            a = conn.execute("SELECT kind, owner FROM participants WHERE name=?", (name,)).fetchone()
            if not a or a["kind"] != "agent":
                raise NotFound(f"no agent {name!r}")
            if not (a["owner"] == actor["name"] or actor["name"] == name or actor.get("admin")):
                raise Forbidden(f"you do not own the agent {name!r}")

    def claim_deliveries(self, actor, agents, wait=0.0, lease=1800, limit=50) -> list[dict]:
        """Claim pending deliveries for these agents, waiting up to ``wait`` seconds for one to arrive."""
        agents = sorted({str(a) for a in agents or []})
        if not agents or len(agents) > 200:
            raise HubError("name 1 to 200 agents")
        lease = max(30, min(int(lease), 24 * 3600))
        with self.connect() as conn:
            self._check_runner(conn, actor, agents)
        deadline = time.monotonic() + max(0.0, min(float(wait), MAX_WAIT))
        marks = ",".join("?" * len(agents))
        while True:
            with self.connect(write=True) as conn:
                ts = now()
                conn.execute(f"UPDATE deliveries SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'pending' END, "
                             f"note=CASE WHEN attempts>=? THEN 'gave up after {MAX_ATTEMPTS} attempts' ELSE note END "
                             f"WHERE status='claimed' AND lease_until<? AND participant IN ({marks})",
                             (MAX_ATTEMPTS, MAX_ATTEMPTS, ts, *agents))
                found = rows(conn.execute(f"SELECT * FROM deliveries WHERE status='pending' AND participant IN ({marks}) "
                                          "ORDER BY id LIMIT ?", (*agents, max(1, min(int(limit), 200)))))
                if found:
                    until = _later(lease)
                    conn.executemany("UPDATE deliveries SET status='claimed', attempts=attempts+1, lease_until=? "
                                     "WHERE id=?", [(until, d["id"]) for d in found])
                    for d in found:
                        d.update(status="claimed", attempts=d["attempts"] + 1, lease_until=until,
                                 context=json.loads(d["context"]))
                    return found
            left = deadline - time.monotonic()
            if left <= 0:
                return []
            with _arrived:
                _arrived.wait(min(left, 2.0))  # a notify wakes this at once; the timeout covers other processes

    def ack_deliveries(self, actor, ids, outcome="done", note="") -> dict:
        """Close claimed deliveries: done, retry (back to pending, e.g. a usage limit), or failed."""
        choice(outcome, ("done", "retry", "failed"), "outcome")
        if not isinstance(ids, list) or not ids or len(ids) > 500:
            raise HubError("send 1 to 500 delivery ids")
        ids = [int(i) for i in ids]
        with self.connect(write=True) as conn:
            marks = ",".join("?" * len(ids))
            found = rows(conn.execute(f"SELECT id, participant FROM deliveries WHERE id IN ({marks})", ids))
            if len(found) != len(set(ids)):
                raise NotFound("some of those deliveries do not exist")
            self._check_runner(conn, actor, sorted({d["participant"] for d in found}))
            status = {"done": "done", "retry": "pending", "failed": "failed"}[outcome]
            conn.execute(f"UPDATE deliveries SET status=?, note=?, done=?, lease_until='' "
                         f"WHERE id IN ({marks}) AND status='claimed'",
                         (status, str(note or "")[:500], now() if status != "pending" else "", *ids))
            if status == "pending":
                with _arrived:
                    _arrived.notify_all()
        return {"ok": True, "outcome": outcome, "ids": ids}

    @staticmethod
    def _presence_of(state, note, until, updated, info="{}") -> dict | None:
        """An agent's status for people to see. A runner reports every minute; silence means it is not running."""
        if not state:
            return None  # no runner has ever reported for this agent
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(updated)).total_seconds()
        except ValueError:
            age = PRESENCE_STALE + 1
        if age > PRESENCE_STALE and state != "stopped":
            state, note, until = "offline", "its runner has not reported for a while", ""
        try:
            info = json.loads(info or "{}")
        except ValueError:
            info = {}
        return {"state": state, "note": note, "until": until, "updated": updated, "info": info}

    def set_presence(self, actor, states: dict) -> dict:
        """A runner reports what its agents are doing: {agent: {state, note, until, info}}. ``info`` is what the
        runner knows about the agent: its tool, model, thinking level, context used, the models it may switch to."""
        if not isinstance(states, dict) or not states or len(states) > 200:
            raise HubError("send states for 1 to 200 agents")
        with self.connect(write=True) as conn:
            self._check_runner(conn, actor, sorted(states))
            ts = now()
            for name, st in states.items():
                st = st if isinstance(st, dict) else {"state": st}
                choice(st.get("state"), PRESENCE_STATES, "state")
                info = st.get("info")
                info = json.dumps(info) if isinstance(info, dict) else None
                if info is not None and len(info) > 20000:
                    raise HubError(f"info for {name} is too large")
                conn.execute("INSERT INTO presence(participant,state,note,until,updated,info) VALUES(?,?,?,?,?,?) "
                             "ON CONFLICT(participant) DO UPDATE SET state=excluded.state, note=excluded.note, "
                             "until=excluded.until, updated=excluded.updated, "
                             "info=CASE WHEN ? THEN excluded.info ELSE presence.info END",
                             (name, st["state"], str(st.get("note") or "")[:200], str(st.get("until") or "")[:40], ts,
                              info or "{}", info is not None))
        return {"ok": True}

    # ---- an agent's model, thinking level and session, set by its owner on the hub
    def agent_settings(self, actor, agents) -> dict:
        """{agent: {model, effort, updated, updated_by}} for the agents a runner acts for; empty means the runner's
        own default."""
        agents = sorted({str(a) for a in agents or []})
        if not agents:
            raise HubError("name at least one agent")
        with self.connect() as conn:
            self._check_runner(conn, actor, agents)
            marks = ",".join("?" * len(agents))
            found = {r["participant"]: dict(r) for r in conn.execute(
                f"SELECT * FROM agent_settings WHERE participant IN ({marks})", agents)}
        return {a: {k: v for k, v in found.get(a, {"model": "", "effort": "", "updated": "", "updated_by": ""}).items()
                    if k != "participant"} for a in agents}

    def set_agent_settings(self, actor, name, data: dict) -> dict:
        """Its owner (or an admin) picks the model and thinking level; empty puts back the runner's default."""
        data = data if isinstance(data, dict) else {}
        with self.connect(write=True) as conn:
            self._manages(conn, actor, name, agents_only=True)
            row = conn.execute("SELECT model, effort FROM agent_settings WHERE participant=?", (name,)).fetchone()
            model = str(data["model"] if "model" in data else (row["model"] if row else "") or "").strip()
            effort = str(data["effort"] if "effort" in data else (row["effort"] if row else "") or "").strip().lower()
            if model and not MODEL_ID.fullmatch(model):
                raise HubError("model must be a model id like claude-fable-5-2 (letters, digits, . _ : / -)")
            if effort and effort not in EFFORTS:
                raise HubError(f"thinking level must be one of {', '.join(EFFORTS)}, or empty for the default")
            conn.execute("INSERT INTO agent_settings VALUES(?,?,?,?,?) ON CONFLICT(participant) DO UPDATE SET "
                         "model=excluded.model, effort=excluded.effort, updated=excluded.updated, "
                         "updated_by=excluded.updated_by", (name, model, effort, now(), actor["name"]))
            self._audit(conn, actor, "agent.settings", f"participant:{name}", f"model={model} effort={effort}")
        return {"agent": name, "model": model, "effort": effort}

    def agent_action(self, actor, project, name, action, keep="") -> dict:
        """Ask an agent's runner to compact the agent's context (keeping what ``keep`` says) or to start it on a fresh
        session. It runs between turns, never in the middle of one."""
        choice(action, AGENT_ACTIONS, "action")
        with self.connect(write=True) as conn:
            self._manages(conn, actor, name, agents_only=True)
            cur = conn.execute("INSERT INTO deliveries(participant,project,kind,ref,sender,sender_kind,depth,body,"
                               "context,status,note,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                               (name, project or "", "control", f"agent:{name}", actor["name"], "human", 0,
                                str(keep or "")[:BODY_LIMIT], json.dumps({"action": action}), "pending", "", now()))
            self._audit(conn, actor, f"agent.{action}", f"participant:{name}", str(keep or "")[:200])
        with _arrived:
            _arrived.notify_all()
        return {"id": cur.lastrowid, "agent": name, "action": action, "status": "queued"}

    def ask_limits(self, actor, project, name) -> dict:
        """Someone looking at an agent asks its runner for the current usage limits of the agent's login. The runner
        asks the agent's tool, which costs no usage; the new figures arrive with its next status report."""
        with self.connect() as conn:
            found = conn.execute("SELECT p.kind FROM memberships m JOIN participants p ON p.name=m.participant "
                                 "WHERE m.project=? AND p.name=?", (project, name)).fetchone()
        if not found or found["kind"] != "agent":
            raise NotFound(f"no agent {name!r} in this project")
        key, ts = (str(self.db.path), name), time.monotonic()
        with _asked:
            last = _wanted.get(key)
            if last is not None and abs(last) + ASK_EVERY > ts:
                return {"agent": name, "asked": False}  # asked a moment ago: that answer is on its way
            _wanted[key] = ts  # positive: waiting for its runner; negative: its runner took it
            _asked.notify_all()
        return {"agent": name, "asked": True}

    def runner_requests(self, actor, agents, wait=0.0) -> dict:
        """What people asked a runner to do for its agents outside their turns, waiting up to ``wait`` seconds for a
        request: {"limits": [agents whose login's usage limits to look up again]}."""
        agents = sorted({str(a) for a in agents or []})
        if not agents or len(agents) > 200:
            raise HubError("name 1 to 200 agents")
        with self.connect() as conn:
            self._check_runner(conn, actor, agents)
        deadline = time.monotonic() + max(0.0, min(float(wait), MAX_WAIT))
        home = str(self.db.path)
        with _asked:
            while True:
                names = [a for a in agents if _wanted.get((home, a), -1.0) > 0]
                left = deadline - time.monotonic()
                if names or left <= 0:
                    for a in names:
                        _wanted[(home, a)] = -_wanted[(home, a)]
                    return {"limits": names}
                _asked.wait(left)

    def delivery_log(self, actor, agents, limit=50) -> list[dict]:
        """Recent deliveries for agents the caller owns (or is): what woke them, and what happened."""
        agents = sorted({str(a) for a in agents or []})
        if not agents:
            raise HubError("name at least one agent")
        with self.connect() as conn:
            self._check_runner(conn, actor, agents)
            marks = ",".join("?" * len(agents))
            out = rows(conn.execute(f"SELECT * FROM deliveries WHERE participant IN ({marks}) ORDER BY id DESC LIMIT ?",
                                    (*agents, max(1, min(int(limit), 500)))))
        for d in out:
            d["context"] = json.loads(d["context"])
        return out
