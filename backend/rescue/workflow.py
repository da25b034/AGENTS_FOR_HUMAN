"""Rescue lifecycle. Every command reads and writes through one versioned unit."""
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from math import radians, sin, cos, asin, sqrt, ceil
from uuid import uuid4
import json

from .agents import choose
from .store import transact
from backend.tools.safety_tools import evaluate_delivery

PRE_PICKUP = {"ASSIGNED","ACCEPTED"}
CUSTODY = {"PICKED_UP","IN_TRANSIT","CUSTODY_REVIEW"}
OPEN_CASE = {"HUMAN_REVIEW","SAFETY_BLOCKED","NEEDS_CLARIFICATION","HUMAN_REQUIRED"}
TERMINAL = {"DELIVERED","CANCELLED","EXPIRED","DISPOSED"}


DEMO_HANDOFFS = {
    "ASSIGNED": ("Demo rider", "ACCEPT", "rider_id"),
    "ACCEPTED": ("Demo rider", "PICKUP", "rider_id"),
    "PICKED_UP": ("Demo rider", "TRANSIT", "rider_id"),
    "IN_TRANSIT": ("Demo recipient", "DELIVER", "ngo_id"),
}


def schedule(u, w):
    key = "auto/" + w["id"]
    if w["status"] in DEMO_HANDOFFS or (w["status"] in OPEN_CASE and (w.get("deadline") or w.get("pickup_deadline"))):
        u.put(key, {"workflow_id": w["id"], "updated": w["updated"]})
    else:
        u.remove(key)


class Problem(Exception):
    def __init__(self,status,message):
        self.status,self.message = status,message


def now():
    return datetime.now(timezone.utc)


def stamp():
    return now().isoformat()


def uid():
    return uuid4().hex


def require(unit,key):
    value=unit.get(key)
    if value is None:
        raise Problem(404,"Record not found")
    return value


def event(unit,wf,actor,kind,message,plan=None):
    time=stamp()
    item=dict(id=uid(),workflow_id=wf,actor=actor,type=kind,message=message,timestamp=time,plan_id=plan)
    key=time+"#"+item["id"]
    unit.put("event/"+key,item)
    unit.put("history/"+wf+"/"+key,item)


def command(store,scope,actor,key,payload,fn):
    cache="receipt/"+sha256((actor+"|"+key).encode()).hexdigest()
    fingerprint=sha256(json.dumps(payload,sort_keys=True,default=str).encode()).hexdigest()
    def apply(u):
        prior=u.get(cache)
        if prior:
            if prior["fingerprint"]!=fingerprint:
                raise Problem(409,"This request key was already used for a different command")
            return prior["result"]
        try:
            result=fn(u)
        except Problem:
            raced=store.read(scope,cache)
            if raced and raced[1]["fingerprint"]==fingerprint:
                return raced[1]["result"]
            raise
        u.put(cache,dict(fingerprint=fingerprint,result=result))
        return result
    return transact(store,scope,apply)


def leg(a,b):
    lat,lon=map(radians,a)
    lat2,lon2=map(radians,b)
    h=sin((lat2-lat)/2)**2+cos(lat)*cos(lat2)*sin((lon2-lon)/2)**2
    km=12742*asin(sqrt(min(1,h)))
    return max(2,ceil(km*1.35/22*60))


def seed(u):
    for kind,items in {
        "vendor":[("vendor_1","Restaurant A",[28.61,77.23],0)],
        "ngo":[("ngo_1","Shelter X",[28.63,77.22],20),("ngo_2","Food Bank Y",[28.60,77.25],80)],
        "rider":[("rider_1","John",[28.615,77.225],60),("rider_2","Sarah",[28.605,77.245],80)]
    }.items():
        for identifier,name,location,capacity in items:
            u.put(kind+"/"+identifier,dict(id=identifier,name=name,location=location,capacity=capacity,
                remaining=capacity,online=True,owner=None,categories=["vegetarian","non-vegetarian","unknown"]))


def snapshot(w):
    return {k:w.get(k) for k in ("id","status","plan_id","reason","deadline","quantity")}


def record(u,w,actor,status,reason):
    w.update(status=status,reason=reason,updated=stamp())
    if status != "HUMAN_REQUIRED":
        w.pop("watch_capacity", None)
    if u.scope.startswith("demo/") and w.get("autonomous_demo"):
        schedule(u, w)
    if not u.scope.startswith("demo/"):
        timer="timer/"+w["id"]
        if status in PRE_PICKUP | {"PICKED_UP","IN_TRANSIT"} or (status in OPEN_CASE and (w.get("pickup_deadline") or w.get("deadline"))):
            u.put(timer,{"workflow_id":w["id"]})
        else:
            u.remove(timer)
    u.put("workflow/"+w["id"],w)
    participants={"vendor":w["vendor_id"]}
    if w.get("plan_id"):
        plan=require(u,"plan/"+w["plan_id"])
        participants.update(rider=plan["rider_id"],ngo=plan["ngo_id"])
    for role,identifier in participants.items():
        u.put("inbox/"+role+"/"+identifier+"/"+w["id"],snapshot(w))
    event(u,w["id"],actor,status,reason,w.get("plan_id"))
    if w.get("parent_id") and status in TERMINAL:
        parent=require(u,"workflow/"+w["parent_id"])
        children=[require(u,"workflow/"+key) for key in parent["children"]]
        if all(c["status"] in TERMINAL for c in children):
            count=sum(c["quantity"] for c in children if c["status"]=="DELIVERED")
            final="DELIVERED" if count==parent["quantity"] else "PARTIALLY_DELIVERED" if count else "CANCELLED"
            record(u,parent,actor,final,f"{count} of {parent['quantity']} meals confirmed across child loads.")
        else:
            # All sibling completions contend on this parent, including intermediate ones.
            record(u,parent,actor,"PARTITIONED","Child load updated: "+w["id"]+" "+status)
    return snapshot(w)


def capacity_signature(ngos, riders):
    states = sorted((n["id"], n["online"], n["remaining"], sorted(n["categories"])) for n in ngos)
    vehicles = sorted((r["id"], r["online"], r["capacity"], r.get("owner")) for r in riders)
    return sha256(json.dumps([states, vehicles]).encode()).hexdigest()


def reconsider_capacity(u, w):
    if not w.get("watch_capacity") or w["status"] != "HUMAN_REQUIRED":
        return
    if min(datetime.fromisoformat(w[key]) for key in ("pickup_deadline", "deadline")) <= now():
        return record(u, w, "Supervisor", "EXPIRED", "Deadline elapsed while waiting for capacity.")
    signature = capacity_signature(u.rows("ngo/"), u.rows("rider/"))
    if signature != w["watch_capacity"]:
        return propose(u, w, "Supervisor", recovery=bool(w["attempts"]))


def propose(u,w,actor,delay=0,*,recovery=False):
    w.pop("watch_capacity", None)
    clock=now()
    missing = []
    if not w.get("quantity"):
        missing.append("how many people the donation can serve")
    if not w.get("pickup_deadline"):
        missing.append("the latest pickup time")
    if missing:
        return record(u,w,actor,"NEEDS_CLARIFICATION","Please enter " + " and ".join(missing) + ".")
    if datetime.fromisoformat(w["pickup_deadline"])<=clock or (w.get("deadline") and datetime.fromisoformat(w["deadline"])<=clock):
        return record(u,w,actor,"EXPIRED","The original deadline has elapsed.")
    if not w.get("evidence") or not w.get("deadline"):
        return record(u,w,actor,"HUMAN_REVIEW","Verify the batch evidence and its delivery deadline.")
    vendor=require(u,"vendor/"+w["vendor_id"])
    ngos=list(u.rows("ngo/"))
    riders=list(u.rows("rider/"))
    feasible=[]
    rejected={}
    for ngo in ngos:
        for rider in riders:
            reason=None
            if not rider["online"] or rider["owner"] or rider["capacity"]<w["quantity"]:
                reason="Rider unavailable or carrying capacity insufficient"
            elif not ngo["online"] or ngo["remaining"]<w["quantity"] or w["category"] not in ngo["categories"]:
                reason="Recipient availability, capacity or dietary acceptance"
            quote=w.get("routes",{}).get(rider["id"]+"|"+ngo["id"])
            if not reason and u.scope.startswith("demo/") and not quote:
                pickup=leg(rider["location"],vendor["location"])+2
                delivery=leg(vendor["location"],ngo["location"])+2+w.get("route_delay",0)
            elif (not reason and quote and datetime.fromisoformat(quote["valid_until"])>clock
                  and (not quote.get("locations") or quote["locations"]==[rider["location"],vendor["location"],ngo["location"]])):
                pickup,delivery=quote["pickup_minutes"],quote["delivery_minutes"]
            elif not reason:
                reason="Fresh route estimate required"
            if not reason:
                minutes=lambda end: int((datetime.fromisoformat(end)-clock).total_seconds()//60)
                margin=min(minutes(w["pickup_deadline"])-pickup,minutes(w["deadline"])-pickup-delivery)
                guard=evaluate_delivery(quantity=w["quantity"],available_capacity=ngo["remaining"],eta_mins=pickup+delivery,
                    remaining_safe_window_mins=minutes(w["deadline"]),rider_available=True,food_category=w["category"],
                    evidence_verified=bool(w["evidence"]))
                if margin<0 or guard.status=="BLOCK":
                    reason="Route exceeds pickup or delivery deadline"
                elif margin<10 or guard.status=="REVIEW":
                    reason="Margin below ten-minute dispatch policy"
                else:
                    feasible.append((pickup+delivery,-margin,rider["id"],ngo["id"],pickup,delivery))
            if reason:
                rejected[reason]=rejected.get(reason,0)+1
    w["decision"]={"evaluated":len(ngos)*len(riders),"eligible":len(feasible),"rejected":rejected,"policy":"pilot-v2"}
    event(u,w["id"],"AnnaGuard","ELIGIBILITY",
          f"{len(feasible)} of {len(ngos)*len(riders)} pairs passed route and capacity checks.")
    if not feasible:
        status="SAFETY_BLOCKED" if "Route exceeds pickup or delivery deadline" in rejected else "HUMAN_REQUIRED"
        capacity_reasons = {"Rider unavailable or carrying capacity insufficient",
                            "Recipient availability, capacity or dietary acceptance"}
        if status == "HUMAN_REQUIRED" and set(rejected) <= capacity_reasons and w["attempts"] < 3:
            w["watch_capacity"] = capacity_signature(ngos, riders)
        return record(u,w,actor,status,"; ".join(rejected) or "No registered candidates")
    proposal, agent_name, mode, reason = choose(feasible,w["quantity"],recovery)
    _,_,rid,nid,pickup,delivery=proposal
    # Account for time spent consulting the agent before committing a reservation.
    clock=now()
    margin=min(minutes(w["pickup_deadline"])-pickup,minutes(w["deadline"])-pickup-delivery)
    quote=w.get("routes",{}).get(rid+"|"+nid)
    event(u,w["id"],agent_name,"PROPOSAL",
          f"{mode}: {reason}. Selected rider {rid} and recipient {nid}.")
    w["decision"].update(agent=agent_name, mode=mode)
    if margin<10 or (quote and datetime.fromisoformat(quote["valid_until"])<=clock):
        return record(u,w,"Supervisor","HUMAN_REVIEW","Route margin or quote changed while checking the proposal.")
    rider=require(u,"rider/"+rid)
    ngo=require(u,"ngo/"+nid)
    pid=uid()
    chosen_quote=w.get("routes",{}).get(rid+"|"+nid,{})
    plan=dict(id=pid,workflow_id=w["id"],surplus_id=w.get("parent_id",w["id"]),previous_plan_id=w.get("plan_id"),
        rider_id=rid,ngo_id=nid,quantity=w["quantity"],eta_mins=pickup+delivery,
        pickup_mins=pickup,delivery_mins=delivery,margin=margin,status="ASSIGNED",
        offer_expires=min(clock+timedelta(minutes=5),datetime.fromisoformat(w["pickup_deadline"])).isoformat(),
        route_source="demo estimate" if u.scope.startswith("demo/") else chosen_quote.get("source","operator-verified quote"),
        created_at=stamp())
    rider["owner"]=pid
    ngo["remaining"]-=w["quantity"]
    ngo["reserved"]=ngo.get("reserved",0)+w["quantity"]
    u.put("rider/"+rid,rider)
    u.put("ngo/"+nid,ngo)
    u.put("plan/"+pid,plan)
    w["plan_id"]=pid
    w["attempts"]+=1
    if not u.scope.startswith("demo/"):
        u.put("pending/"+pid,{"plan_id":pid})
        u.put("send/"+pid,dict(id=pid,status="PENDING",attempts=0,due=stamp(),plan_id=pid,
            workflow_id=w["id"],rider_id=rid,ngo_id=nid,vendor_id=w["vendor_id"],quantity=w["quantity"],rider_contact=rider.get("whatsapp_number")))
    event(u,w["id"],"Supervisor","RESERVATION","Validated the proposal and reserved rider and recipient capacity.",pid)
    return record(u,w,actor,"ASSIGNED","Rider and recipient capacity reserved. Awaiting acceptance.")


def intake(u,vendor,draft,actor,delay=0,*,autonomous_demo=False):
    require(u,"vendor/"+vendor)
    created=now()
    pickup=(created+timedelta(minutes=draft.pickup_minutes)).isoformat() if draft.pickup_minutes else None
    demo=u.scope.startswith("demo/")
    w=dict(id=created.strftime("%Y%m%d%H%M%S%f")+"-"+uid()[:12],vendor_id=vendor,created=created.isoformat(),quantity=draft.quantity,
        pickup_deadline=pickup,category=draft.category,deadline=pickup if demo else None,
        evidence={"source":"synthetic fixture"} if demo else None,plan_id=None,attempts=0,route_delay=delay)
    if autonomous_demo and demo:
        w["autonomous_demo"] = True
    event(u,w["id"],"Intake agent","EXTRACTION",f"{draft._execution}: extracted the donation facts.")
    return propose(u,w,actor,delay)


def step(u,w,action,actor,note="",expected_plan=None):
    status=w["status"]
    if expected_plan!=w.get("plan_id"):
        raise Problem(409,"This plan was superseded. Refresh the rescue.")
    if action=="REEVALUATE" and status in OPEN_CASE:
        return propose(u,w,actor)
    if action=="CANCEL" and status in OPEN_CASE:
        return record(u,w,actor,"CANCELLED",note or "Closed by operator")
    plan=require(u,"plan/"+expected_plan) if expected_plan else None
    if plan is None or plan["status"]!=status:
        raise Problem(409,"Action unavailable in current state")
    rider=require(u,"rider/"+plan["rider_id"])
    ngo=require(u,"ngo/"+plan["ngo_id"])
    if rider["owner"]!=plan["id"]:
        raise Problem(409,"Reservation no longer active")
    clock=now()
    expired=clock>=datetime.fromisoformat(w["deadline"])
    late_pickup=clock>=datetime.fromisoformat(w["pickup_deadline"])
    expired_offer=clock>=datetime.fromisoformat(plan["offer_expires"])
    next_state={("ASSIGNED","ACCEPT"):"ACCEPTED",("ACCEPTED","PICKUP"):"PICKED_UP",
        ("PICKED_UP","TRANSIT"):"IN_TRANSIT",("IN_TRANSIT","DELIVER"):"DELIVERED"}.get((status,action))
    stale_quote=False
    if not u.scope.startswith("demo/") and status in PRE_PICKUP and action in {"ACCEPT","PICKUP"}:
        quote=w["routes"].get(plan["rider_id"]+"|"+plan["ngo_id"])
        stale_quote=not quote or datetime.fromisoformat(quote["valid_until"])<=clock
    if status in PRE_PICKUP and action in {"ACCEPT","PICKUP"}:
        time_needed=plan["eta_mins"] if action=="ACCEPT" else plan["delivery_mins"]
        stale_quote=stale_quote or clock+timedelta(minutes=time_needed+10)>datetime.fromisoformat(w["deadline"])
        if action=="ACCEPT":
            stale_quote=stale_quote or clock+timedelta(minutes=plan["pickup_mins"]+10)>datetime.fromisoformat(w["pickup_deadline"])
    if status in PRE_PICKUP and (expired or late_pickup or (expired_offer and status=="ASSIGNED")):
        next_state="EXPIRED" if expired or late_pickup else "FAILED"
    elif stale_quote:
        next_state="ROUTE_REVIEW"
    elif status in CUSTODY and action=="DISPOSE" and note:
        next_state="DISPOSED"
    elif status in CUSTODY and (expired or action in {"FAIL","TIMEOUT"}):
        next_state="CUSTODY_REVIEW"
    elif status in PRE_PICKUP and action in {"CANCEL","FAIL"}:
        next_state="FAILED" if action=="FAIL" else "CANCELLED"
    if not next_state:
        raise Problem(409,"Action unavailable in current state")
    release=next_state in {"DELIVERED","DISPOSED","FAILED","EXPIRED","CANCELLED","ROUTE_REVIEW"}
    if release:
        rider["owner"]=None
        if next_state=="FAILED":
            rider["online"]=False
        ngo["reserved"]-=plan["quantity"]
        if next_state!="DELIVERED":
            ngo["remaining"]+=plan["quantity"]
        else:
            ngo["received"]=ngo.get("received",0)+plan["quantity"]
        u.put("rider/"+rider["id"],rider)
        u.put("ngo/"+ngo["id"],ngo)
    plan["status"]=next_state
    u.put("plan/"+plan["id"],plan)
    res=record(u,w,actor,next_state,note or next_state.replace("_"," ").title())
    if next_state=="ROUTE_REVIEW":
        return record(u,w,actor,"HUMAN_REVIEW","Reservation released. Obtain a fresh route quote and re-evaluate.")
    if next_state=="DELIVERED":
        metrics=u.get("stats/totals") or {"meals_delivered":0,"auto_recoveries":0}
        metrics["meals_delivered"]+=plan["quantity"]
        metrics["auto_recoveries"]+=int(w["attempts"]>1)
        u.put("stats/totals",metrics)
    if next_state=="FAILED":
        if w["attempts"]<3:
            return propose(u,w,actor,recovery=True)
        return record(u,w,actor,"HUMAN_REQUIRED","Three assignment attempts exhausted.")
    return res
