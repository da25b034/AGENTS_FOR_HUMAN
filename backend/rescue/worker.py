"""Each worker owns a short lease. Delivery gateways deduplicate by plan ID."""
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import timedelta

import httpx

from .store import Unit, transact
from .supervisor import demo_tick
from .workflow import OPEN_CASE, reconsider_capacity, record, PRE_PICKUP, CUSTODY, now, stamp, step, uid, event

log=logging.getLogger(__name__)


def deliver(item):
    if os.getenv("DISPATCH_DRIVER","gateway")=="whatsapp":
        recipient=item.get("rider_contact")
        if not recipient:
            raise ValueError("Rider has no registered WhatsApp contact")
        version=os.environ["WHATSAPP_GRAPH_VERSION"]
        number=os.environ["WHATSAPP_PHONE_NUMBER_ID"]
        body={"messaging_product":"whatsapp","to":recipient,"type":"template","template":{
            "name":os.environ["WHATSAPP_OFFER_TEMPLATE"],"language":{"code":os.getenv("WHATSAPP_LANGUAGE","en_US")},
            "components":[{"type":"body","parameters":[{"type":"text","text":str(item[k])}
                for k in ("workflow_id","quantity","vendor_id","ngo_id")]}]}}
        response=httpx.post(f"https://graph.facebook.com/{version}/{number}/messages",json=body,
            headers={"Authorization":"Bearer "+os.environ["WHATSAPP_ACCESS_TOKEN"]},timeout=8)
        response.raise_for_status()
        return response.json()["messages"][0]["id"]
    url=os.environ["DISPATCH_URL"]
    if not url.startswith("https://"):
        raise ValueError("DISPATCH_URL must use HTTPS")
    payload={k:item[k] for k in ("id","plan_id","workflow_id","rider_id","ngo_id","vendor_id","quantity")}
    body=json.dumps(payload,sort_keys=True).encode()
    signature=hmac.new(os.environ["DISPATCH_SECRET"].encode(),body,hashlib.sha256).hexdigest()
    httpx.post(url,content=body,headers={"Content-Type":"application/json","Idempotency-Key":item["id"],
        "X-Rescue-Signature":signature},timeout=8).raise_for_status()


def dispatch_one(store,scope,key,send=deliver):
    lease=uid()
    def claim(u):
        item=u.get(key)
        if not item or item["status"] in {"SENT","DEAD","OBSOLETE"} or item["due"]>stamp():
            return
        plan=u.get("plan/"+item["plan_id"])
        if not plan or plan["status"]!="ASSIGNED" or plan["offer_expires"]<=stamp():
            u.remove("pending/"+item["plan_id"])
            item["status"]="OBSOLETE"
            u.put(key,item)
            return
        item.update(lease=lease,status="SENDING",due=(now()+timedelta(seconds=45)).isoformat())
        item["attempts"]+=1
        u.put(key,item)
        return item
    item=transact(store,scope,claim)
    if not item:
        return
    try:
        acknowledgement=send(item)
        status="SENT"
    except (httpx.HTTPError,KeyError,ValueError,IndexError):
        acknowledgement=None
        status="DEAD" if item["attempts"]>=5 else "PENDING"
    def finish(u):
        result=u.get(key)
        if result["lease"]!=lease:
            return
        if acknowledgement:
            result["provider_id"]=acknowledgement
        result.update(status=status,due=(now()+timedelta(seconds=2**item["attempts"])).isoformat())
        u.put(key,result)
        if status in {"SENT","DEAD"}:
            u.remove("pending/"+item["plan_id"])
        event(u,item["workflow_id"],"dispatch",status,"Dispatch gateway: "+status,item["plan_id"])
    transact(store,scope,finish)


def tick(store,scope,cursors,send=deliver):
    for prefix in ("timer/","pending/"):
        rows=list(store.rows(scope,prefix,40,after=cursors.get(prefix)))
        cursors[prefix]=rows[-1][0] if len(rows)==40 else None
        for key,_,item in rows:
            if prefix=="pending/":
                dispatch_one(store,scope,"send/"+item["plan_id"],send)
                continue
            def expire(u):
                w=u.get("workflow/"+item["workflow_id"])
                if w["status"] in OPEN_CASE and any(d and d<=stamp() for d in (w.get("pickup_deadline"),w.get("deadline"))):
                    record(u,w,"timer","EXPIRED","Original deadline elapsed while awaiting review.")
                    return
                if w.get("watch_capacity"):
                    reconsider_capacity(u, w)
                    return
                if w["status"] in PRE_PICKUP | (CUSTODY-{"CUSTODY_REVIEW"}):
                    plan=u.get("plan/"+w["plan_id"])
                    expired=w["deadline"]<=stamp() or (w["status"] in PRE_PICKUP and w["pickup_deadline"]<=stamp())
                    if expired or (w["status"]=="ASSIGNED" and plan["offer_expires"]<=stamp()):
                        step(u,w,"TIMEOUT","timer",expected_plan=w["plan_id"])
            transact(store,scope,expire)


def run(store,stop,operational):
    cursors={}
    while not stop.is_set():
        try:
            if operational:
                tick(store,"operations",cursors)
            else:
                demo_tick(store, cursors)
            store.cleanup()
        except Exception:
            log.exception("Worker iteration failed")
        stop.wait(5)
