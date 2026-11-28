import json
import os
import tempfile
import unittest
from unittest.mock import patch

import httpx

from backend.rescue import workflow
from backend.rescue.signal import Draft
from backend.rescue.store import SQLite, transact


class AgentWorkflow(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SQLite(directory.name + "/rescue.db")
        self.scope = "demo/agent-test"
        transact(self.store, self.scope, workflow.seed)
        env = patch.dict(os.environ, {"RESCUE_AGENT_MODEL":"test-model", "RESCUE_AGENT_API_KEY":""})
        env.start()
        self.addCleanup(env.stop)

    def intake(self, delay=0):
        draft = Draft(quantity=45, pickup_minutes=60, category="vegetarian")
        return transact(self.store, self.scope, lambda u: workflow.intake(u, "vendor_1", draft, "demo", delay))

    def read(self, key):
        return self.store.read(self.scope, key)[1]

    def history(self, result):
        return [data for _, _, data in self.store.rows(self.scope, "history/" + result["id"] + "/")]

    @staticmethod
    def reply(option):
        return httpx.Response(200, json={"message":{"content":json.dumps({"option":option})}},
                              request=httpx.Request("POST","http://localhost/api/chat"))

    def test_model_changes_assignment_and_recovery_reuses_workflow(self):
        with patch("backend.rescue.agents.httpx.post", side_effect=[self.reply(2), self.reply(1)]) as post:
            started = self.intake()
            original = self.read("plan/" + started["plan_id"])
            self.assertEqual(original["rider_id"], "rider_2")
            recovery = transact(self.store, self.scope, lambda u: workflow.step(
                u, workflow.require(u,"workflow/"+started["id"]), "FAIL", "demo",
                expected_plan=started["plan_id"]))
        self.assertEqual(recovery["id"], started["id"])
        self.assertEqual(recovery["deadline"], started["deadline"])
        self.assertEqual(self.read("plan/"+recovery["plan_id"])["rider_id"], "rider_1")
        self.assertEqual(post.call_count, 2)
        prompts=[call.kwargs["json"]["messages"][0]["content"] for call in post.call_args_list]
        self.assertIn("initial rescue", prompts[0])
        self.assertIn("rider failure", prompts[1])
        proposals=[event["actor"] for event in self.history(recovery) if event["type"]=="PROPOSAL"]
        self.assertEqual(proposals, ["Planning agent", "Recovery agent"])

    def test_invalid_option_falls_back_and_safety_block_skips_model(self):
        with patch("backend.rescue.agents.httpx.post", return_value=self.reply(12)) as post:
            blocked = self.intake(delay=100)
            self.assertEqual(blocked["status"], "SAFETY_BLOCKED")
            post.assert_not_called()
            resumed = self.intake()
            self.assertEqual(resumed["status"],"ASSIGNED")
            self.assertEqual(self.read("plan/"+resumed["plan_id"])["rider_id"], "rider_1")
        self.assertTrue(any(e["message"].startswith("fallback:") for e in self.history(resumed)))
