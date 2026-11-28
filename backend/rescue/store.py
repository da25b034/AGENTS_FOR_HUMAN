"""Versioned, namespace-scoped documents. Domain mutations commit as one transaction."""
import json
import os
import random
import sqlite3
import time
from pathlib import Path


class Conflict(Exception):
    pass


class Unit:
    def __init__(self, store, scope):
        self.store = store
        self.scope = scope
        self.versions = {}
        self.writes = {}

    def get(self, key):
        if key in self.writes:
            return self.writes[key]
        row = self.store.read(self.scope, key)
        self.versions.setdefault(key, row[0] if row else 0)
        return row[1] if row else None

    def rows(self, prefix, limit=None, reverse=False, after=None):
        if any(k.startswith(prefix) for k in self.writes):
            if limit is not None or after is not None:
                raise ValueError("Paged reads must precede writes for this collection")
            view = {key: (v, value) for key,v,value in self.store.rows(self.scope,prefix)}
            for key,value in self.writes.items():
                if key.startswith(prefix):
                    view[key] = (self.versions[key],value)
            for key in sorted(view,reverse=reverse):
                version,value = view[key]
                self.versions.setdefault(key,version)
                if value is not None:
                    yield value
            return
        for key, version, value in self.store.rows(self.scope, prefix, limit, reverse, after):
            self.versions.setdefault(key, version)
            yield value

    def remove(self, key):
        if self.get(key) is not None:
            self.writes[key] = None

    def put(self, key, value):
        if key not in self.versions:
            self.get(key)
        self.writes[key] = value


def transact(store, scope, fn):
    for attempt in range(9):
        unit = Unit(store, scope)
        result = fn(unit)
        try:
            store.commit(unit)
            return result
        except Conflict:
            if attempt == 8:
                raise
            time.sleep(random.uniform(0.001, min(0.08, 0.002 * 2**attempt)))


class SQLite:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        with self.connect() as db:
            db.execute("pragma journal_mode=WAL")
            db.execute("""create table if not exists records (
                scope text, key text, version integer, body text, expiry integer,
                primary key(scope,key))""")
            db.execute("create index if not exists expiry_records on records(expiry) where expiry is not null")

    def connect(self):
        import contextlib
        return contextlib.closing(sqlite3.connect(self.path, timeout=15, isolation_level=None))

    def read(self, scope, key):
        with self.connect() as db:
            row = db.execute("select version,body from records where scope=? and key=?", (scope,key)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def rows(self, scope, prefix, limit=None, reverse=False, after=None):
        direction = "desc" if reverse else "asc"
        lower, upper = prefix, prefix + "\uffff"
        if after and not after.startswith(prefix):
            raise ValueError("Invalid cursor")
        clause = (" and key < ?" if reverse else " and key > ?") if after else ""
        args = [scope,lower,upper] + ([after] if after else []) + [limit if limit is not None else -1]
        with self.connect() as db:
            cursor = db.execute(f"select key,version,body from records where scope=? and key>=? and key<?{clause} order by key {direction} limit ?", args)
            for key,version,body in cursor:
                yield key,version,json.loads(body)

    def commit(self, unit):
        with self.connect() as db:
            db.execute("begin immediate")
            for key, body in unit.writes.items():
                version = unit.versions[key]
                if body is None:
                    if db.execute("delete from records where scope=? and key=? and version=?", (unit.scope,key,version)).rowcount!=1:
                        raise Conflict()
                    continue
                raw = json.dumps(body,allow_nan=False)
                expiry = int(time.time()) + 86400 if unit.scope.startswith("demo/") else None
                if version:
                    count = db.execute("update records set version=version+1,body=?,expiry=? where scope=? and key=? and version=?",
                                       (raw,expiry,unit.scope,key,version)).rowcount
                else:
                    count = db.execute("insert or ignore into records values(?,?,1,?,?)",(unit.scope,key,raw,expiry)).rowcount
                if not count:
                    raise Conflict()
            db.commit()

    def cleanup(self):
        with self.connect() as db:
            db.execute("delete from records where expiry < ?", (int(time.time()),))


class Dynamo:
    def __init__(self, table):
        import boto3
        self.client = boto3.client("dynamodb")
        self.table = table

    def keys(self, scope, key):
        return {"PK":{"S":scope}, "SK":{"S":key}}

    def unpack(self, item):
        return int(item["version"]["N"]), json.loads(item["body"]["S"])

    def read(self, scope, key):
        result = self.client.get_item(TableName=self.table,Key=self.keys(scope,key),ConsistentRead=True)
        return self.unpack(result["Item"]) if "Item" in result else None

    def rows(self, scope, prefix, limit=None, reverse=False, after=None):
        if after and not after.startswith(prefix):
            raise ValueError("Invalid cursor")
        args = dict(TableName=self.table,KeyConditionExpression="PK = :p AND begins_with(SK,:s)",
                    ExpressionAttributeValues={":p":{"S":scope},":s":{"S":prefix}},ConsistentRead=True,
                    ScanIndexForward=not reverse)
        if after:
            args["ExclusiveStartKey"] = self.keys(scope,after)
        while limit is None or limit > 0:
            args["Limit"] = min(100,limit) if limit is not None else 100
            page = self.client.query(**args)
            for item in page["Items"]:
                yield item["SK"]["S"], *self.unpack(item)
                if limit is not None:
                    limit -= 1
            if "LastEvaluatedKey" not in page:
                break
            args["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def commit(self, unit):
        items = []
        for key,body in unit.writes.items():
            version = unit.versions[key]
            if body is None:
                items.append({"Delete":dict(TableName=self.table,Key=self.keys(unit.scope,key),
                    ConditionExpression="#v = :v",ExpressionAttributeNames={"#v":"version"},
                    ExpressionAttributeValues={":v":{"N":str(version)}})})
                continue
            item = {**self.keys(unit.scope,key),"version":{"N":str(version+1)},
                    "body":{"S":json.dumps(body,allow_nan=False)}}
            if unit.scope.startswith("demo/"):
                item["expiry"] = {"N":str(int(time.time())+86400)}
            put = dict(TableName=self.table,Item=item,ConditionExpression="attribute_not_exists(PK)")
            if version:
                put.update(ConditionExpression="#v = :v",ExpressionAttributeNames={"#v":"version"},
                           ExpressionAttributeValues={":v":{"N":str(version)}})
            items.append({"Put":put})
        if not items:
            return
        try:
            self.client.transact_write_items(TransactItems=items)
        except self.client.exceptions.TransactionCanceledException as exc:
            if any(r.get("Code") in {"ConditionalCheckFailed","TransactionConflict"} for r in exc.response.get("CancellationReasons",[])):
                raise Conflict() from exc
            raise

    def cleanup(self):
        pass  # DynamoDB TTL expires demonstration records.


def configured_store():
    if os.getenv("RESCUE_STORE","sqlite") == "dynamodb":
        return Dynamo(os.environ["DYNAMODB_TABLE_NAME"])
    if os.getenv("RESCUE_STORE","sqlite") != "sqlite":
        raise ValueError("Unknown RESCUE_STORE")
    return SQLite(os.getenv("RESCUE_DB","var/rescues.sqlite3"))
