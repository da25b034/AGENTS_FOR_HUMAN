"""Run with python -m unittest discover -s tests -p 'test_lifecycle.py'."""
import concurrent.futures
import os
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from backend import main
from backend.rescue import workflow as wf
from backend.rescue.store import SQLite,Unit,transact
from backend.rescue.signal import extract
from backend.rescue.worker import dispatch_one,tick


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db=SQLite(self.temp.name+"/db")
        for attr,value in (("store",self.db),("MODE","demo")):
            p=patch.object(main,attr,value);p.start();self.addCleanup(p.stop)
        self.client=TestClient(main.app)
        self.addCleanup(self.client.close)
        self.auth={"Authorization":"Bearer "+self.client.post("/api/demo/session").json()["token"]}
        self.scope=main.principal(self.auth["Authorization"])[0]

    def post(self,path,payload=None,key=None,expected=200):
        r=self.client.post("/api/"+path,json=payload or {},headers={**self.auth,"Idempotency-Key":key or uuid4().hex})
        self.assertEqual(r.status_code,expected,r.text)
        return r.json()

    def scenario(self,name="normal"):
        return self.post("simulation/trigger/"+name,expected=202)

    def action(self,r,action,key=None,expected=200):
        return self.post("workflows/"+r["id"]+"/actions",dict(action=action,plan_id=r["plan_id"]),key,expected)

    def val(self,key):
        return self.db.read(self.scope,key)[1]

    def test_normal_handoff_and_replay(self):
        r=self.scenario()
        self.assertEqual(r["status"],"ASSIGNED")
        plan=self.val("plan/"+r["plan_id"])
        for a in ("ACCEPT","PICKUP","TRANSIT"):
            r=self.action(r,a)
        self.action(r,"DELIVER","finish")
        self.action(r,"DELIVER","finish")
        self.assertEqual(self.val("stats/totals"),{"meals_delivered":45,"auto_recoveries":0})
        self.assertIsNone(self.val("rider/"+plan["rider_id"])["owner"])
        self.assertEqual(self.val("ngo/"+plan["ngo_id"])["remaining"],35)

    def test_release_before_pickup(self):
        r=self.scenario();plan=self.val("plan/"+r["plan_id"])
        self.action(r,"CANCEL","cancel");self.action(r,"CANCEL","cancel")
        self.assertEqual(self.val("ngo/"+plan["ngo_id"])["remaining"],80)
        self.assertIsNone(self.val("rider/"+plan["rider_id"])["owner"])

    def test_duplicate_and_content_conflict(self):
        url="events/webhook/whatsapp";body=dict(sender_id="vendor_1",text="45 veg meals pickup within 60 min")
        first=self.post(url,body,"k",202);second=self.post(url,body,"k",202)
        self.assertEqual(first,second)
        self.post(url,{**body,"text":"40 meals in 60 minutes"},"k",409)
        self.assertEqual(len(list(self.db.rows(self.scope,"workflow/"))),1)

    def test_rider_failure_preserves_lineage(self):
        result=self.scenario("rider_failure")
        w=self.val("workflow/"+result["id"])
        plans=[v for _,_,v in self.db.rows(self.scope,"plan/")]
        self.assertEqual({p["status"] for p in plans},{"FAILED","ASSIGNED"})
        self.assertEqual(len({p["rider_id"] for p in plans}),2)
        self.assertEqual({p["surplus_id"] for p in plans},{w["id"]})
        self.assertEqual(w["attempts"],2)
        old=next(p for p in plans if p["status"]=="FAILED")
        self.action({**result,"plan_id":old["id"]},"FAIL",expected=409)
        for action in ["ACCEPT","PICKUP","TRANSIT","DELIVER"]:
            result=self.action(result,action)
        self.assertEqual(self.val("stats/totals")["auto_recoveries"],1)

    def test_late_failure_does_not_renew(self):
        r=self.scenario()
        w=self.val("workflow/"+r["id"])
        with patch.object(wf,"now",return_value=wf.now()+timedelta(minutes=70)):
            result=self.action(r,"FAIL")
        self.assertEqual(result["status"],"EXPIRED")
        self.assertEqual(w["deadline"],result["deadline"])

    def test_custody_failure_requires_resolution(self):
        r=self.scenario();r=self.action(r,"ACCEPT");r=self.action(r,"PICKUP");r=self.action(r,"FAIL")
        self.assertEqual(r["status"],"CUSTODY_REVIEW")
        p=self.val("plan/"+r["plan_id"])
        self.assertEqual(self.val("rider/"+p["rider_id"])["owner"],p["id"])
        self.action(r,"DELIVER",expected=409)
        self.post("workflows/"+r["id"]+"/actions",dict(action="DISPOSE",plan_id=p["id"],note="Return documented by operator"))
        self.assertIsNone(self.val("rider/"+p["rider_id"])["owner"])

    def test_hard_block_cannot_force_dispatch(self):
        r=self.scenario("safety_block")
        self.assertEqual(self.action(r,"REEVALUATE")["status"],"SAFETY_BLOCKED")
        self.action(r,"ACCEPT",expected=409);self.assertEqual(self.action(r,"CANCEL")["status"],"CANCELLED")

    def test_clarification_resumes_original(self):
        r=self.scenario("clarification")
        self.assertEqual(r["status"],"NEEDS_CLARIFICATION")
        result=self.post("workflows/"+r["id"]+"/clarify",dict(quantity=15,category="vegetarian",pickup_deadline=(wf.now()+timedelta(hours=1)).isoformat()))
        self.assertEqual(result["id"],r["id"]);self.assertEqual(result["status"],"ASSIGNED")

    def test_free_text_plate_count_and_partial_clarification(self):
        text = "34 full plate butter chicken with 45 naans"
        r = self.post("events/webhook/whatsapp", {"sender_id": "vendor_1", "text": text}, expected=202)
        self.assertEqual(r["status"], "NEEDS_CLARIFICATION")
        self.assertEqual(r["quantity"], 34)
        self.assertEqual(r["reason"], "Please enter the latest pickup time.")
        result = self.post("workflows/"+r["id"]+"/clarify",
                           {"pickup_deadline": (wf.now()+timedelta(hours=1)).isoformat()})
        self.assertEqual(result["id"], r["id"])
        self.assertEqual(result["quantity"], 34)
        self.assertEqual(result["status"], "ASSIGNED")

    def test_serving_units_and_ambiguous_package_sizes(self):
        draft = extract("34 full plates of butter chicken with 45 naans, collect within 1 hour")
        self.assertEqual((draft.quantity, draft.pickup_minutes), (34, 60))
        self.assertEqual(extract("Biryani for an event; serves 25 people").quantity, 25)
        self.assertEqual(extract("20 thalis and 40 rotis").quantity, 20)
        self.assertIsNone(extract("4 trays of biryani and 30 naans").quantity)
        self.assertIsNone(extract("12.5 plates").quantity)

    def test_shorthand_pickup_window_assigns_directly(self):
        result = self.post("events/webhook/whatsapp", {
            "sender_id": "vendor_1", "text": "34 full plate butter chicken, 60 minutes",
        }, expected=202)
        self.assertEqual((result["quantity"], result["status"]), (34, "ASSIGNED"))
        self.assertIsNone(extract("34 plates of butter chicken, cooked 60 minutes ago").pickup_minutes)

    def test_count_and_compact_dish_name_assigns_without_model(self):
        text = "34 butterchicken, 60 minutes"
        result = self.post("events/webhook/whatsapp", {
            "sender_id": "vendor_1", "text": text,
        }, expected=202)
        self.assertEqual((result["quantity"], result["status"]), (34, "ASSIGNED"))
        draft = extract("34 x Butter-Chicken; pickup within 1 hour")
        self.assertEqual((draft.quantity, draft.pickup_minutes, draft.category),
                         (34, 60, "non-vegetarian"))
        for ambiguous in (
            "34 kg butter chicken, 60 minutes",
            "34 trays of butter chicken, 60 minutes",
            "34 butterchicken and 45 naans, 60 minutes",
            "34 butterchicken and 2 biryanis, 60 minutes",
            "about 34 butterchicken, 60 minutes",
        ):
            with self.subTest(ambiguous=ambiguous):
                self.assertIsNone(extract(ambiguous).quantity)

    def test_bulk_trays_keep_pickup_window_and_ask_for_servings(self):
        text = "43 trays of mutton biryani, 56 minutes to pickup"
        draft = extract(text)
        self.assertEqual((draft.quantity, draft.pickup_minutes, draft.category),
                         (None, 56, "non-vegetarian"))
        result = self.post("events/webhook/whatsapp", {
            "sender_id": "vendor_1", "text": text,
        }, expected=202)
        self.assertEqual(result["status"], "NEEDS_CLARIFICATION")
        self.assertEqual(result["reason"], "Please enter how many people the donation can serve.")
        self.assertIsNotNone(result["deadline"])
        self.assertIsNone(extract("43 trays, 56.5 minutes to pickup").pickup_minutes)
        self.assertIsNone(extract("43 trays, 56 minutes to cook").pickup_minutes)

    def test_free_text_intake_examples(self):
        examples = [
            ("Thirty-four portions of butter chicken, pickup within an hour", 34, 60, "non-vegetarian"),
            ("34 butterchicken, 60 minutes", 34, 60, "non-vegetarian"),
            ("43 trays of mutton biryani, 56 minutes to pickup", None, 56, "non-vegetarian"),
            ("43 trays of mutton biryani; each serves 5 people; pickup in 56 mins", 215, 56, "non-vegetarian"),
            ("2 kg paneer, enough for 12 people; collect in half an hour", 12, 30, "unknown"),
            ("60 vegetarian food packets, pick up in 1h 15m", 60, 75, "vegetarian"),
            ("We have twenty-five veg lunch boxes; collection: 1.5 hours", 25, 90, "vegetarian"),
            ("25 log ke liye dal chawal, 45 min tak le lo", 25, 45, "unknown"),
            ("４０ plates of mutton biryani; collect within 30 mins.", 40, 30, "non-vegetarian"),
            ("1,200 vegetarian meals; 2 hours for pickup", 1200, 120, "vegetarian"),
            ("10 trays of biryani; 2 hours for pickup", None, 120, "unknown"),
            ("10 trays of biryani; each feed was photographed; pickup in 2h", None, 120, "unknown"),
            ("20–25 meals, pickup in 1 hour", None, 60, "unknown"),
            ("about 25 meals, pickup in 1 hour", None, 60, "unknown"),
            ("12 veg meals and 10 non-veg meals, 60 minutes", None, 60, "unknown"),
            ("20 plates, cooked 60 minutes ago", 20, None, "unknown"),
            ("20 meals ready in 60 minutes", 20, None, "unknown"),
            ("20 meals; pickup in 30 minutes or 60 minutes", 20, None, "unknown"),
            ("20 meals; pickup in 30 minutes; pickup in 60 minutes", 20, None, "unknown"),
            ("20 meals; pick-up within 30 minutes; pickup in 30 minutes", 20, 30, "unknown"),
            ("20 meals; pickup by 7 pm", 20, None, "unknown"),
        ]
        for text, quantity, minutes, category in examples:
            with self.subTest(text=text):
                result = extract(text)
                self.assertEqual((result.quantity, result.pickup_minutes, result.category),
                                 (quantity, minutes, category))

    def test_ollama_structured_draft_and_unavailable_fallback(self):
        import httpx
        with patch.dict(os.environ, {"OLLAMA_MODEL": "fixture"}):
            response = httpx.Response(
                200, json={"message": {"content": '{"quantity":34,"pickup_minutes":60,"category":"non-vegetarian"}'}},
                request=httpx.Request("POST", "http://127.0.0.1:11434/api/chat"),
            )
            with patch("backend.rescue.signal.httpx.post", return_value=response) as post:
                self.assertEqual(extract("Food for thirty-four, collect in an hour", True).quantity, 34)
                self.assertIn("quantity", post.call_args.kwargs["json"]["format"]["properties"])
                self.assertEqual(extract("34 full plate butter chicken, 60 minutes", True).quantity, 34)
                self.assertEqual(post.call_count, 1)
            with patch("backend.rescue.signal.httpx.post", side_effect=httpx.ConnectError("offline")):
                result = self.post("events/webhook/whatsapp", {
                    "sender_id": "vendor_1", "text": "34 full plate butter chicken",
                }, expected=202)
                self.assertEqual((result["quantity"], result["status"]), (34, "NEEDS_CLARIFICATION"))

    def test_sessions_are_isolated(self):
        r=self.scenario();other=self.client.post("/api/demo/session").json()["token"]
        h={"Authorization":"Bearer "+other}
        self.assertEqual(self.client.get("/api/network/",headers=h).json()["workflows"],[])
        self.assertEqual(self.client.get("/api/workflows/"+r["id"],headers=h).status_code,404)
        self.assertEqual(self.client.get("/api/network/").status_code,401)

    def test_restart_persists(self):
        r=self.scenario()
        with patch.object(main,"store",SQLite(self.db.path)):
            self.assertEqual(self.client.get("/api/workflows/"+r["id"],headers=self.auth).json()["plan"]["id"],r["plan_id"])

    def test_concurrent_claims(self):
        def attempt(i):
            return wf.command(self.db,self.scope,"test",str(i),{"i":i},
                lambda u:wf.intake(u,"vendor_1",extract("45 meals in 60 min"),"test"))
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            results=list(pool.map(attempt,range(24)))
        assigned=[r for r in results if r["status"]=="ASSIGNED"]
        self.assertEqual(len(assigned),1)
        self.assertEqual(self.val("ngo/ngo_2")["remaining"],35)

    def test_concurrent_same_message(self):
        def attempt(_):
            return wf.command(self.db,self.scope,"donor","same",{"q":45},
                lambda u:wf.intake(u,"vendor_1",extract("45 meals in 60 min"),"donor"))
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            results=list(pool.map(attempt,range(30)))
        self.assertEqual(len({r["id"] for r in results}),1)
        self.assertEqual(len(list(self.db.rows(self.scope,"workflow/"))),1)

    def test_dietary_negation_and_ambiguity(self):
        self.assertEqual(extract("45 non-vegetarian meals in 90 minutes").category,"non-vegetarian")
        self.assertEqual(extract("45 non veg meals in 90 minutes").category,"non-vegetarian")
        self.assertIsNone(extract("10 meals and 40 meals").quantity)

    def test_split_all_or_nothing_and_parent_handoff(self):
        transact(self.db,self.scope,lambda u:u.put("rider/rider_2",{**u.get("rider/rider_2"),"capacity":90}))
        r=self.post("events/webhook/whatsapp",dict(sender_id="vendor_1",text="90 meals in 60 minutes"),expected=202)
        path="workflows/"+r["id"]+"/split"
        self.post(path,{"quantities":[70,25]},expected=422)
        self.post(path,{"quantities":[65,25]},expected=409)
        self.assertEqual(self.val("ngo/ngo_2")["remaining"],80)
        self.assertFalse(list(self.db.rows(self.scope,"plan/")))
        self.assertEqual(self.post(path,{"quantities":[70,20]})["status"],"PARTITIONED")
        for child in self.val("workflow/"+r["id"])["children"]:
            part=self.val("workflow/"+child)
            for a in ["ACCEPT","PICKUP","TRANSIT","DELIVER"]:
                part=self.action(part,a)
        self.assertEqual(self.val("workflow/"+r["id"])["status"],"DELIVERED")
        self.assertEqual(self.val("stats/totals")["meals_delivered"],90)

    def operations(self):
        main.MODE="operations";self.scope="operations"
        transact(self.db,self.scope,wf.seed)
        self.user=("operations","operator","ops")
        main.app.dependency_overrides[main.principal]=lambda:self.user
        self.addCleanup(main.app.dependency_overrides.clear)
        r=self.post("events/webhook/whatsapp",dict(sender_id="vendor_1",text="45 vegetarian meals in 60 minutes"),expected=202)
        self.assertEqual(r["status"],"HUMAN_REVIEW")
        w=self.val("workflow/"+r["id"])
        facts=dict(quantity=45,category="vegetarian",pickup_deadline=w["pickup_deadline"],
            delivery_deadline=(wf.now()+timedelta(hours=2)).isoformat(),evidence_reference="Operator inspection record 42",
            routes=[dict(rider_id="rider_2",ngo_id="ngo_2",pickup_minutes=5,delivery_minutes=15,
                         valid_until=(wf.now()+timedelta(minutes=15)).isoformat())])
        return self.post("workflows/"+r["id"]+"/evidence",facts)

    def test_gateway_claim_and_restart(self):
        r=self.operations();calls=[]
        def send(item):calls.append(item["id"])
        tick(SQLite(self.db.path),self.scope,{},send)
        tick(SQLite(self.db.path),self.scope,{},send)
        self.assertEqual(calls,[r["plan_id"]])
        self.assertEqual(self.val("send/"+r["plan_id"])["status"],"SENT")

    def test_recipient_only_delivery(self):
        r=self.operations()
        self.user=("operations","rider","rider_1");self.action(r,"ACCEPT",expected=403)
        self.user=("operations","rider","rider_2")
        for a in ("ACCEPT","PICKUP","TRANSIT"):r=self.action(r,a)
        self.user=("operations","operator","ops");self.action(r,"DELIVER",expected=403)
        self.user=("operations","ngo","ngo_2");self.assertEqual(self.action(r,"DELIVER")["status"],"DELIVERED")

    def test_signed_provider_duplicate_maps_to_one_donor_report(self):
        import hashlib,hmac,json
        self.operations()
        transact(self.db,self.scope,lambda u:u.put("contact/123456789",{"vendor_id":"vendor_1"}))
        body=json.dumps({"entry":[{"changes":[{"value":{"metadata":{"phone_number_id":"phone"},
            "messages":[{"from":"123456789","id":"m1","type":"text","text":{"body":"10 veg meals in 50 minutes"}}]}}]}]}).encode()
        with patch.dict(os.environ,WHATSAPP_APP_SECRET="fixture",WHATSAPP_PHONE_NUMBER_ID="phone"):
            signature="sha256="+hmac.new(b"fixture",body,hashlib.sha256).hexdigest()
            for _ in range(2):
                r=self.client.post("/api/provider/whatsapp",content=body,headers={"X-Hub-Signature-256":signature})
                self.assertEqual(r.json(),{"processed":1})
        self.assertEqual(len(list(self.db.rows(self.scope,"workflow/"))),2)

    def test_direct_template_adapter_records_provider_ack(self):
        from backend.rescue.worker import deliver
        import httpx
        item={"workflow_id":"w","quantity":45,"vendor_id":"v","ngo_id":"n","rider_contact":"123456789"}
        env=dict(DISPATCH_DRIVER="whatsapp",WHATSAPP_PHONE_NUMBER_ID="test",WHATSAPP_ACCESS_TOKEN="dummy",
            WHATSAPP_GRAPH_VERSION="v00.0",WHATSAPP_OFFER_TEMPLATE="fixture")
        reply=httpx.Response(200,json={"messages":[{"id":"fixture_ack"}]},request=httpx.Request("POST","https://example.invalid"))
        with patch.dict(os.environ,env),patch("backend.rescue.worker.httpx.post",return_value=reply) as sender:
            self.assertEqual(deliver(item),"fixture_ack")
            self.assertEqual(sender.call_args.kwargs["json"]["template"]["components"][0]["parameters"][1]["text"],"45")

    def test_stale_route_is_released(self):
        result=self.operations()
        def stale(u):
            w=u.get("workflow/"+result["id"])
            for q in w["routes"].values():q["valid_until"]="2000-01-01T00:00:00+00:00"
            u.put("workflow/"+w["id"],w)
        transact(self.db,self.scope,stale)
        self.assertEqual(self.action(result,"ACCEPT")["status"],"HUMAN_REVIEW")
        self.assertEqual(self.val("ngo/ngo_2")["remaining"],80)

    def test_operational_simulation_disabled(self):
        self.operations()
        self.post("simulation/trigger/normal",expected=404)
        self.assertEqual(len(list(self.db.rows(self.scope,"workflow/"))),1)


if __name__=="__main__":
    unittest.main()
