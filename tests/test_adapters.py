import os
import tempfile
import unittest
from unittest.mock import patch
from datetime import timedelta
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from backend import main
from backend.rescue.store import Dynamo,SQLite,Unit,transact
from backend.rescue.workflow import now
from backend.rescue.worker import dispatch_one
import httpx


class Adapters(unittest.TestCase):
    def test_signed_cognito_contract(self):
        key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        class Keys:
            def get_signing_key_from_jwt(self,token):
                from types import SimpleNamespace
                return SimpleNamespace(key=key.public_key())
        issuer="https://issuer.example"
        valid={"exp":now()+timedelta(minutes=5),"sub":"participant-7","iss":issuer,"token_use":"access","client_id":"console","cognito:groups":["rider"]}
        with patch.object(main,"MODE","operations"),patch.object(main,"jwks",return_value=Keys()),patch.dict(os.environ,COGNITO_ISSUER=issuer,COGNITO_CLIENT_ID="console"):
            def verify(data):
                return main.principal("Bearer "+jwt.encode(data,key,algorithm="RS256"))
            self.assertEqual(verify(valid),("operations","rider","participant-7"))
            for changes in [{"token_use":"id"},{"client_id":"wrong"},{"exp":now()-timedelta(seconds=1)},{"cognito:groups":["operator","ngo"]}]:
                with self.assertRaises(main.Problem):verify({**valid,**changes})

    def test_dynamo_wire_format_versioned_write_and_query_cursor(self):
        class Fake:
            def get_item(self,**kwargs):return {}
            def transact_write_items(self,TransactItems):self.items=TransactItems
            def query(self,**kwargs):
                result={"Items":[self.items[0]["Put"]["Item"]]}
                if "ExclusiveStartKey" not in kwargs:
                    result["LastEvaluatedKey"]={"PK":{"S":"test"},"SK":{"S":"a/1"}}
                return result
        db=Dynamo.__new__(Dynamo);db.client=Fake();db.table="test"
        u=Unit(db,"test");u.put("a/1",{"lat":28.615});db.commit(u)
        put=db.client.items[0]["Put"]
        self.assertEqual(put["ConditionExpression"],"attribute_not_exists(PK)")
        self.assertEqual(list(db.rows("test","a/")), [("a/1",1,{"lat":28.615})]*2)
        u.versions["a/1"]=1;db.commit(u)
        self.assertEqual(db.client.items[0]["Put"]["ExpressionAttributeValues"],{":v":{"N":"1"}})

    def test_dispatch_failure_retries_with_stable_id(self):
        with tempfile.TemporaryDirectory() as d:
            db=SQLite(d+"/records")
            def seed(u):
                u.put("plan/p",{"status":"ASSIGNED","offer_expires":"9999"})
                u.put("send/p",{"id":"p","plan_id":"p","workflow_id":"w","status":"PENDING","due":"0","attempts":0})
                u.put("pending/p",{"plan_id":"p"})
            transact(db,"operations",seed);calls=[]
            def send(item):
                calls.append(item["id"])
                if len(calls)==1:raise httpx.ConnectTimeout("timeout")
            dispatch_one(db,"operations","send/p",send)
            self.assertEqual(db.read("operations","send/p")[1]["status"],"PENDING")
            transact(db,"operations",lambda u:u.put("send/p",{**u.get("send/p"),"due":"0"}))
            dispatch_one(db,"operations","send/p",send)
            self.assertEqual(calls,["p","p"])
            self.assertIsNone(db.read("operations","pending/p"))
