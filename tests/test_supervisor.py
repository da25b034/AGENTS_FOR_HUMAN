import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient
from backend import main
from backend.rescue.store import SQLite, transact
from backend.rescue.supervisor import advance, demo_tick, run_job


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = SQLite(directory.name + "/demo.sqlite")
        for name, value in (("store", self.db), ("MODE", "demo")):
            change = patch.object(main, name, value)
            change.start()
            self.addCleanup(change.stop)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        token = self.client.post("/api/demo/session").json()["token"]
        self.auth = {"Authorization": "Bearer " + token}
        self.scope = main.principal(self.auth["Authorization"])[0]

    def send(self, path, idempotency_key, body=None):
        response = self.client.post("/api/" + path, json=body or {},
            headers={**self.auth, "Idempotency-Key": idempotency_key})
        self.assertIn(response.status_code, (200, 202), response.text)
        return response.json()

    def row(self, key):
        return self.db.read(self.scope, key)[1]

    def confirm(self, wid, key):
        w = self.row("workflow/" + wid)
        return self.send("workflows/" + wid + "/actions", key, {"action":"DELIVER", "plan_id":w["plan_id"]})

    def test_restart_concurrency_recovery_and_manual_isolation(self):
        result = self.send("simulation/trigger/rider_failure?autonomous_demo=true", "fail")
        wid = result["id"]
        job = self.row("auto/" + wid)
        def repeat(_):
            run_job(self.db, self.scope, job)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(repeat, range(8)))
        self.assertEqual(self.row("workflow/" + wid)["status"], "ACCEPTED")
        for _ in range(5):
            demo_tick(SQLite(self.db.path), {})
        self.assertEqual(self.row("workflow/" + wid)["status"], "IN_TRANSIT")
        self.assertIsNone(self.db.read(self.scope, "stats/totals"))
        self.confirm(wid, "receipt")
        self.confirm(wid, "receipt")
        self.assertEqual(self.row("stats/totals"), {"meals_delivered":45, "auto_recoveries":1})
        self.assertIsNone(self.db.read(self.scope, "auto/" + wid))
        events = [row for _, _, row in self.db.rows(self.scope, "history/" + wid + "/")]
        self.assertEqual(sum(e["type"] == "DELIVERED" for e in events), 1)
        self.assertTrue(events[-1]["actor"].startswith("Demo recipient"))
        manual = self.send("events/webhook/whatsapp", "manual",
                           {"sender_id":"vendor_1","text":"10 vegetarian meals, 60 minutes"})
        demo_tick(self.db, {})
        self.assertEqual(self.row("workflow/" + manual["id"])["status"], "ASSIGNED")

    def test_wait_for_capacity_then_replan_without_click(self):
        first = self.send("simulation/trigger/normal", "hold")
        second = self.send("simulation/trigger/normal?autonomous_demo=true", "wait")
        self.assertEqual(second["status"], "HUMAN_REQUIRED")
        demo_tick(self.db, {})
        self.send("workflows/" + first["id"] + "/actions", "release",
                  {"action":"CANCEL", "plan_id":first["plan_id"]})
        demo_tick(self.db, {})
        self.assertEqual(self.row("workflow/" + second["id"])["status"], "ASSIGNED")
        for _ in range(4):
            demo_tick(self.db, {})
        self.assertEqual(self.row("workflow/" + second["id"])["status"], "IN_TRANSIT")
        self.confirm(second["id"], "capacity-receipt")
        self.assertEqual(self.row("stats/totals")["meals_delivered"], 45)

    def test_no_assumed_facts_or_operational_handoffs(self):
        for scenario, status in (("clarification","NEEDS_CLARIFICATION"), ("safety_block","SAFETY_BLOCKED")):
            result = self.send("simulation/trigger/" + scenario + "?autonomous_demo=true", scenario)
            demo_tick(self.db, {})
            self.assertEqual(self.row("workflow/" + result["id"])["status"], status)
        with self.assertRaises(ValueError):
            transact(self.db, "operations", lambda u: advance(u, {}))
        body = main.Message(sender_id="vendor_1", text="34 butterchicken, 60 minutes", autonomous_demo=True)
        with patch.object(main, "MODE", "operations"), self.assertRaises(main.Problem) as error:
            main.accept_message(("operations", "vendor", "vendor_1"), body, "op")
        self.assertEqual(error.exception.status, 422)

    def test_real_report_replay_and_normal_completion(self):
        body = {"sender_id":"vendor_1","text":"34 butterchicken, 60 minutes","autonomous_demo":True}
        result = self.send("events/webhook/whatsapp", "donor", body)
        for _ in range(7):
            demo_tick(self.db, {})
        self.assertEqual(result, self.send("events/webhook/whatsapp", "donor", body))
        self.assertEqual(self.row("workflow/" + result["id"])["status"], "IN_TRANSIT")
        self.confirm(result["id"], "donation-receipt")
        self.assertEqual(self.row("workflow/" + result["id"])["status"], "DELIVERED")
        self.assertEqual(self.row("stats/totals")["meals_delivered"], 34)

    def test_supervisor_can_choose_to_wait_or_delegate_split(self):
        body = {"sender_id":"vendor_1","text":"90 vegetarian meals, 60 minutes","autonomous_demo":True}
        result = self.send("events/webhook/whatsapp", "bulk", body)
        wid = result["id"]
        with patch("backend.rescue.supervisor.SUPERVISOR", autospec=True) as supervisor:
            supervisor.propose.return_value = (1, "model", "proposed option 2")
            for _ in range(3):
                demo_tick(self.db, {})
            supervisor.propose.assert_called_once()
            self.assertEqual(self.row("workflow/" + wid)["status"], "HUMAN_REQUIRED")
            def change_capacity(u):
                ngo = u.get("ngo/ngo_1")
                ngo["remaining"] -= 1
                u.put("ngo/ngo_1", ngo)
            transact(self.db, self.scope, change_capacity)
            supervisor.propose.return_value = (0, "model", "proposed option 1")
            for _ in range(8):
                demo_tick(self.db, {})
        parent = self.row("workflow/" + wid)
        self.assertEqual(parent["status"], "PARTITIONED")
        first, second = parent["children"]
        for child in (first, second):
            self.assertEqual(self.row("workflow/" + child)["status"], "IN_TRANSIT")
        self.confirm(first, "first-receipt")
        self.assertEqual(self.row("workflow/" + wid)["status"], "PARTITIONED")
        self.confirm(second, "second-receipt")
        self.assertEqual(self.row("workflow/" + wid)["status"], "DELIVERED")
        self.assertEqual([self.row("workflow/" + child)["quantity"] for child in parent["children"]], [80, 10])
        self.assertEqual(self.row("stats/totals")["meals_delivered"], 90)

    def test_rejected_second_load_rolls_back_first_reservation(self):
        def move_recipient(u):
            ngo = u.get("ngo/ngo_1")
            ngo["location"] = [20, 70]
            u.put("ngo/ngo_1", ngo)
        transact(self.db, self.scope, move_recipient)
        result = self.send("simulation/trigger/capacity_split?autonomous_demo=true", "too-far")
        for _ in range(3):
            demo_tick(self.db, {})
        self.assertEqual(self.row("workflow/" + result["id"])["status"], "HUMAN_REQUIRED")
        self.assertEqual(list(self.db.rows(self.scope, "plan/")), [])
        for _, _, rider in self.db.rows(self.scope, "rider/"):
            self.assertIsNone(rider["owner"])
        self.assertEqual(self.row("ngo/ngo_2")["remaining"], 80)


    def test_unconfirmed_receipt_expires_into_custody_review(self):
        from datetime import timedelta
        from backend.rescue import supervisor, workflow
        result = self.send("simulation/trigger/normal?autonomous_demo=true", "late")
        wid = result["id"]
        for _ in range(4):
            demo_tick(self.db, {})
        self.assertEqual(self.row("workflow/" + wid)["status"], "IN_TRANSIT")
        late = workflow.now() + timedelta(hours=2)
        with patch.object(supervisor, "now", return_value=late), patch.object(workflow, "now", return_value=late):
            demo_tick(self.db, {})
        self.assertEqual(self.row("workflow/" + wid)["status"], "CUSTODY_REVIEW")
        self.assertIsNone(self.db.read(self.scope, "stats/totals"))
