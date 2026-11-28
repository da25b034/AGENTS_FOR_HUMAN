"""Integration check enabled by CI with the official DynamoDB Local service."""
import os
import unittest
from uuid import uuid4
from backend.rescue.store import Dynamo,Unit,transact,Conflict


@unittest.skipUnless(os.getenv("DYNAMODB_LOCAL_TEST")=="1","Requires disposable DynamoDB Local")
class DynamoLocal(unittest.TestCase):
    def test_atomicity_and_json_roundtrip(self):
        import boto3
        table="RescueTest"+uuid4().hex[:12]
        db=Dynamo(table)
        db.client.create_table(TableName=table,BillingMode="PAY_PER_REQUEST",AttributeDefinitions=[
            {"AttributeName":k,"AttributeType":"S"} for k in ("PK","SK")],KeySchema=[
            {"AttributeName":"PK","KeyType":"HASH"},{"AttributeName":"SK","KeyType":"RANGE"}])
        try:
            db.client.get_waiter("table_exists").wait(TableName=table)
            stale=Unit(db,"s");stale.put("p/a",1);stale.put("p/b",{"lat":0.0})
            transact(db,"s",lambda u:u.put("p/b",{"lat":28.615}))
            with self.assertRaises(Conflict):db.commit(stale)
            self.assertIsNone(db.read("s","p/a"))
            result=list(db.rows("s","p/"))
            self.assertEqual(result[0][2],{"lat":28.615})
        finally:
            db.client.delete_table(TableName=table)
