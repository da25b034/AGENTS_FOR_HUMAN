"""Supervise durable demo jobs. Physical acknowledgements are synthetic only in demo scopes."""
from datetime import datetime
import logging
import time

from .agents import SUPERVISOR
from .store import transact
from .split import partition
from .workflow import DEMO_HANDOFFS, OPEN_CASE, Problem, event, now, record, reconsider_capacity, require, step

log = logging.getLogger(__name__)
DIRECTORY = "demo/supervisor-directory"


def register(store, scope):
    if not scope.startswith("demo/") or scope == DIRECTORY:
        raise ValueError("Synthetic execution requires a private demo session")
    key = "session/" + scope
    if not store.read(DIRECTORY, key):
        transact(store, DIRECTORY, lambda u: u.put(key, {"scope": scope}))


class SplitRejected(Exception):
    """The proposed loads failed validation and their transaction must roll back."""


def consider_split(u, w):
    signature = w["watch_capacity"]
    if w.get("split_checked") == signature or w.get("parent_id") or w["attempts"]:
        return
    w["split_checked"] = signature
    u.put("workflow/" + w["id"], w)
    riders = sorted((r["capacity"] for r in u.rows("rider/") if r["online"] and not r["owner"]), reverse=True)
    ngos = sorted((n["remaining"] for n in u.rows("ngo/") if n["online"] and w["category"] in n["categories"]), reverse=True)
    total = w["quantity"]
    if len(riders) < 2 or not ngos:
        return
    first = min(riders[0], ngos[0], total - 1)
    second = total - first
    if first < second or second > riders[1] or (ngos[0] < total and (len(ngos) < 2 or ngos[1] < second)):
        return
    options = [{"option": 1, "action": "attempt_split", "loads": [first, second]},
               {"option": 2, "action": "wait_for_capacity"}]
    minutes = int((datetime.fromisoformat(w["pickup_deadline"]) - now()).total_seconds() // 60)
    options[0]["minutes_until_pickup_deadline"] = minutes
    index, mode, reason = SUPERVISOR.propose(options, total)
    choice = options[index if index is not None else 0]["action"]
    message = f"{mode}: {reason}. Selected {choice}."
    event(u, w["id"], "Supervisor", "TOOL_CHOICE", message)
    if choice == "wait_for_capacity":
        record(u, w, "Supervisor", "HUMAN_REQUIRED", "Monitoring rider and recipient capacity.")
    else:
        try:
            partition(u, w, [first, second], "Supervisor")
        except Problem as exc:
            if exc.status != 409:
                raise
            raise SplitRejected(signature, message) from exc


def advance(u, job):
    if not u.scope.startswith("demo/"):
        raise ValueError("Synthetic execution requires demo mode")
    w = require(u, "workflow/" + job["workflow_id"])
    if not w.get("autonomous_demo") or job["updated"] != w["updated"]:
        return
    if w["status"] in OPEN_CASE and any(
        w.get(key) and datetime.fromisoformat(w[key]) <= now() for key in ("pickup_deadline", "deadline")
    ):
        record(u, w, "Supervisor", "EXPIRED", "Original deadline elapsed while awaiting resolution.")
        return
    if w.get("watch_capacity"):
        if reconsider_capacity(u, w) is None:
            consider_split(u, w)
        return
    if w["status"] == "IN_TRANSIT":
        if datetime.fromisoformat(w["deadline"]) <= now():
            step(u, w, "TIMEOUT", "Supervisor", "Delivery deadline elapsed while awaiting recipient confirmation.", w["plan_id"])
        return
    handoff = DEMO_HANDOFFS.get(w["status"])
    if handoff:
        role, action, participant = handoff
        plan = require(u, "plan/" + w["plan_id"])
        step(u, w, action, role + " · " + plan[participant],
             "Simulated " + action.lower() + " by " + plan[participant], plan["id"])


def run_job(store, scope, job):
    try:
        transact(store, scope, lambda u: advance(u, job))
    except SplitRejected as exc:
        signature, message = exc.args
        def record_rejection(u):
            w = u.get("workflow/" + job["workflow_id"])
            if w and w["updated"] == job["updated"] and w.get("split_checked") != signature:
                w["split_checked"] = signature
                u.put("workflow/" + w["id"], w)
                event(u, w["id"], "Supervisor", "TOOL_CHOICE", message)
                record(u, w, "Supervisor", "HUMAN_REQUIRED", "Route checks rejected the split. Monitoring capacity.")
        transact(store, scope, record_rejection)
    except Problem as exc:
        current = store.read(scope, "workflow/" + job["workflow_id"])
        if exc.status != 409 or not current or current[1]["updated"] == job["updated"]:
            raise
        # Another actor advanced the rescue between reads. Discard this entire unit.


def demo_tick(store, cursors):
    sessions = list(store.rows(DIRECTORY, "session/", 20, after=cursors.get("directory")))
    cursors["directory"] = sessions[-1][0] if len(sessions) == 20 else None
    for key, _, entry in sessions:
        scope = entry["scope"]
        session = store.read(scope, "session")
        if not session or session[1]["expires"] <= time.time():
            transact(store, DIRECTORY, lambda u: u.remove(key))
            cursors.pop(scope, None)
            continue
        jobs = list(store.rows(scope, "auto/", 40, after=cursors.get(scope)))
        cursors[scope] = jobs[-1][0] if len(jobs) == 40 else None
        for _, _, job in jobs:
            try:
                run_job(store, scope, job)
            except Exception:
                log.exception("Unable to advance demo workflow %s", job["workflow_id"])
