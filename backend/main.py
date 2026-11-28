import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Literal

import jwt
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from backend.rescue.signal import extract
from backend.rescue.store import configured_store, Unit, Conflict, transact
from backend.rescue.workflow import (OPEN_CASE, TERMINAL, Problem, command, event, intake, now,
    propose, record, require, seed, snapshot, stamp, step)
from backend.rescue.worker import run
from backend.rescue.supervisor import register

MODE=os.getenv("APP_MODE","demo")
if MODE not in {"demo","operations"}:
    raise RuntimeError("APP_MODE must be demo or operations")
store=configured_store()
log=logging.getLogger("annasetu")


@asynccontextmanager
async def lifespan(app):
    if MODE=="operations":
        driver=os.getenv("DISPATCH_DRIVER","gateway")
        if driver not in {"gateway","whatsapp"}:
            raise RuntimeError("Unknown DISPATCH_DRIVER")
        dispatch_vars=("DISPATCH_SECRET","DISPATCH_URL") if driver=="gateway" else (
            "WHATSAPP_GRAPH_VERSION","WHATSAPP_PHONE_NUMBER_ID","WHATSAPP_ACCESS_TOKEN","WHATSAPP_OFFER_TEMPLATE")
        for key in ("COGNITO_ISSUER","COGNITO_CLIENT_ID",*dispatch_vars):
            if not os.getenv(key):
                raise RuntimeError(f"Missing operational setting {key}")
    stop=threading.Event()
    thread=threading.Thread(target=run,args=(store,stop,MODE=="operations"),daemon=True)
    thread.start()
    yield
    stop.set()
    thread.join(timeout=12)


app=FastAPI(title="AnnaSetu Rescue API",version="2.0",lifespan=lifespan)
origins=os.getenv("WEB_ORIGINS","").split(",")
app.add_middleware(CORSMiddleware,allow_origins=[o for o in origins if o],allow_methods=["GET","POST","PUT"],
                   allow_headers=["Authorization","Content-Type","Idempotency-Key"])


@app.exception_handler(Problem)
async def problem(request,exc):
    return JSONResponse({"detail":exc.message},status_code=exc.status)


@app.exception_handler(Conflict)
async def busy(request,exc):
    return JSONResponse({"detail":"Concurrent updates. Retry with the same request key."},status_code=409)


@app.exception_handler(Exception)
async def failed(request,exc):
    ref=secrets.token_hex(8)
    log.exception("Request failed reference=%s",ref)
    return JSONResponse({"detail":"Request failed","reference":ref},status_code=500)


@lru_cache
def jwks(issuer):
    return jwt.PyJWKClient(issuer+"/.well-known/jwks.json")


def principal(authorization:str=Header(default="")):
    token=authorization.removeprefix("Bearer ")
    if token==authorization or not token or len(token)>8192:
        raise Problem(401,"Sign in to continue")
    if MODE=="demo":
        scope="demo/"+hashlib.sha256(token.encode()).hexdigest()
        session=store.read(scope,"session")
        if not session or session[1]["expires"]<=time.time():
            raise Problem(401,"Demo session expired")
        return scope,"operator","demo operator"
    issuer=os.environ["COGNITO_ISSUER"]
    try:
        claims=jwt.decode(token,jwks(issuer).get_signing_key_from_jwt(token).key,algorithms=["RS256"],
            issuer=issuer,options={"verify_aud":False,"require":["exp","sub","iss","token_use","client_id"]})
        if claims["token_use"]!="access" or claims["client_id"]!=os.environ["COGNITO_CLIENT_ID"]:
            raise ValueError()
        roles=[r for r in ("operator","vendor","rider","ngo") if r in claims.get("cognito:groups",[])]
        if len(roles)!=1:
            raise ValueError()
        return "operations",roles[0],claims["sub"]
    except (jwt.PyJWTError,ValueError) as exc:
        raise Problem(401,"Invalid access token or role") from exc


def operator(p):
    if p[1]!="operator":
        raise Problem(403,"Operator role required")


def request_key(idempotency_key:str=Header(min_length=1,max_length=128)):
    return idempotency_key


@app.get("/health")
def health():
    return {"status":"ok","mode":MODE,"login":({"domain":os.getenv("COGNITO_DOMAIN"),
        "client_id":os.getenv("COGNITO_CLIENT_ID"),"origin":os.getenv("CONSOLE_ORIGIN")} if MODE=="operations" else None)}


@app.get("/ready")
def ready():
    store.read("operations","readiness")
    return {"status":"ready"}


@app.post("/api/demo/session")
def demo_session():
    if MODE!="demo":
        raise Problem(404,"Demo disabled")
    token=secrets.token_urlsafe(32)
    scope="demo/"+hashlib.sha256(token.encode()).hexdigest()
    def init(u):
        u.put("session",{"expires":time.time()+86400})
        seed(u)
    transact(store,scope,init)
    return {"token":token}


class Message(BaseModel):
    autonomous_demo:bool=False
    sender_id:str=Field(min_length=1,max_length=128)
    text:str=Field(min_length=3,max_length=2000)
    idempotency_key:str|None=Field(default=None,max_length=128)


def accept_message(p,body,key):
    scope,role,actor=p
    if role!="operator" and (role!="vendor" or body.sender_id!=actor):
        raise Problem(403,"Donor identity mismatch")
    # Extraction has no external writes. Replayed commands reuse the committed result.
    payload=body.model_dump(exclude={"idempotency_key"})
    if not body.autonomous_demo:
        payload.pop("autonomous_demo")  # Preserve fingerprints for existing clients.
    elif MODE != "demo":
        raise Problem(422, "Simulated handoffs require demo mode")
    else:
        register(store, scope)
    receipt="receipt/"+hashlib.sha256((actor+"|"+key).encode()).hexdigest()
    if store.read(scope,receipt):
        return command(store,scope,actor,key,payload,lambda u:None)
    try:
        draft=extract(body.text,MODE=="operations" or bool(os.getenv("OLLAMA_MODEL")))
    except Exception:
        log.warning("Signal extraction unavailable; using deterministic parser")
        draft=extract(body.text)
        draft._execution = "fallback"
    return command(store,scope,actor,key,payload,lambda u:intake(u,body.sender_id,draft,actor,autonomous_demo=body.autonomous_demo))


@app.post("/api/webhooks/whatsapp",status_code=202)
@app.post("/api/events/webhook/whatsapp",status_code=202)
def report(body:Message,p=Depends(principal),idempotency_key:str|None=Header(default=None,max_length=128)):
    key=idempotency_key or body.idempotency_key
    if not key:
        raise Problem(422,"A stable message key is required")
    return accept_message(p,body,key)


@app.get("/api/provider/whatsapp")
def verify_provider(request:Request):
    q=request.query_params
    secret=os.getenv("WHATSAPP_VERIFY_TOKEN")
    if MODE!="operations" or not secret or q.get("hub.mode")!="subscribe" or not hmac.compare_digest(secret,q.get("hub.verify_token","")):
        raise Problem(403,"Verification failed")
    return PlainTextResponse(q.get("hub.challenge",""))


@app.post("/api/provider/whatsapp")
async def provider(request:Request):
    from starlette.concurrency import run_in_threadpool
    secret=os.getenv("WHATSAPP_APP_SECRET")
    number=os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    if MODE!="operations" or not secret or not number:
        raise Problem(404,"Provider unavailable")
    raw=bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw)>262144:
            raise Problem(413,"Payload too large")
    sig="sha256="+hmac.new(secret.encode(),raw,hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig,request.headers.get("X-Hub-Signature-256","")):
        raise Problem(403,"Verification failed")
    try:
        envelope=json.loads(raw)
        if not isinstance(envelope,dict):
            raise ValueError()
    except (ValueError,TypeError):
        raise Problem(400,"Invalid webhook envelope")
    results=[]
    for entry in envelope.get("entry",[]):
        for change in entry.get("changes",[]):
            value=change.get("value",{})
            if value.get("metadata",{}).get("phone_number_id")!=number:
                continue
            for m in value.get("messages",[]):
                if m.get("type")!="text":
                    continue
                mapping=await run_in_threadpool(store.read,"operations","contact/"+str(m["from"]))
                if mapping:
                    donor=mapping[1]["vendor_id"]
                    try:
                        message=Message(sender_id=donor,text=m["text"]["body"])
                    except (KeyError,ValidationError):
                        continue
                    results.append(await run_in_threadpool(accept_message,("operations","vendor",donor),message,m["id"]))
    return {"processed":len(results)}


@app.post("/api/simulation/trigger/{name}",status_code=202)
def scenario(name:str,p=Depends(principal),key=Depends(request_key),autonomous_demo:bool=False):
    if MODE!="demo" or name not in {"normal","clarification","safety_block","rider_failure","capacity_split"}:
        raise Problem(404,"Unknown demonstration")
    if autonomous_demo:
        register(store, p[0])
    def simulate(u):
        msg="45 vegetarian meals pickup within 60 minutes"
        if name=="capacity_split":
            msg="90 vegetarian meals pickup within 60 minutes"
        if name=="clarification":
            msg="We have food to donate"
        result=intake(u,"vendor_1",extract(msg),"simulation",100 if name=="safety_block" else 0, autonomous_demo=autonomous_demo)
        if name=="rider_failure" and result["status"]=="ASSIGNED":
            return step(u,require(u,"workflow/"+result["id"]),"FAIL","simulation",expected_plan=result["plan_id"])
        return result
    return command(store,p[0],p[2],key,({"scenario":name,"autonomous_demo":True} if autonomous_demo else {"scenario":name}),simulate)


class Action(BaseModel):
    action:Literal["ACCEPT","PICKUP","TRANSIT","DELIVER","CANCEL","FAIL","DISPOSE","REEVALUATE"]
    plan_id:str|None=None
    note:str=Field(default="",max_length=1000)


def authorized(u,w,p,action):
    if p[1]=="operator":
        return
    plan=require(u,"plan/"+w["plan_id"]) if w["plan_id"] else {}
    if p[1]=="rider" and plan.get("rider_id")==p[2] and action in {"ACCEPT","PICKUP","TRANSIT","FAIL"}:
        return
    if p[1]=="ngo" and plan.get("ngo_id")==p[2] and action=="DELIVER":
        return
    if p[1]=="vendor" and w["vendor_id"]==p[2] and action=="CANCEL" and w["status"] in (OPEN_CASE|{"ASSIGNED","ACCEPTED"}):
        return
    raise Problem(403,"This role cannot perform that action")


@app.post("/api/workflows/{wid}/actions")
def action(wid:str,body:Action,p=Depends(principal),key=Depends(request_key)):
    def apply(u):
        w=require(u,"workflow/"+wid)
        authorized(u,w,p,body.action)
        if p[0]=="operations" and body.action=="DELIVER" and p[1]!="ngo":
            raise Problem(403,"Recipient acknowledgement required")
        actor, note = p[2], body.note
        if body.action == "DELIVER" and p[0].startswith("demo/"):
            plan = require(u, "plan/" + w["plan_id"]) if w["plan_id"] else None
            if plan:
                actor = "Demo recipient · " + plan["ngo_id"]
                note = note or "Receipt confirmed manually for " + plan["ngo_id"] + "."
        return step(u,w,body.action,actor,note,body.plan_id)
    return command(store,p[0],p[2],key,{"wid":wid,**body.model_dump()},apply)


class Quote(BaseModel):
    rider_id:str
    ngo_id:str
    pickup_minutes:int=Field(ge=1,le=1440)
    delivery_minutes:int=Field(ge=1,le=1440)
    valid_until:AwareDatetime


class Facts(BaseModel):
    quantity:int=Field(gt=0,le=10000)
    category:Literal["vegetarian","non-vegetarian","unknown"]
    pickup_deadline:AwareDatetime
    delivery_deadline:AwareDatetime
    evidence_reference:str=Field(min_length=3,max_length=400)
    routes:list[Quote]=Field(default_factory=list,max_length=50)


@app.post("/api/workflows/{wid}/evidence")
def evidence(wid:str,body:Facts,p=Depends(principal),key=Depends(request_key)):
    operator(p)
    quoted={}
    if MODE=="operations" and not body.routes and os.getenv("ROUTING_URL"):
        from backend.rescue.routing import quotes
        view=Unit(store,p[0])
        batch=require(view,"workflow/"+wid)
        quoted=quotes(os.environ["ROUTING_URL"],require(view,"vendor/"+batch["vendor_id"]),
            [r for r in view.rows("rider/") if r["online"] and not r["owner"]],
            [n for n in view.rows("ngo/") if n["online"]])
    def apply(u):
        w=require(u,"workflow/"+wid)
        if w["status"] not in OPEN_CASE:
            raise Problem(409,"Case is not awaiting review")
        if (w.get("parent_id") or w["attempts"]) and body.quantity!=w["quantity"]:
            raise Problem(422,"Quantity is fixed once a batch is partitioned or reserved")
        normalize=lambda d:d.astimezone(timezone.utc).isoformat()
        pickup,deadline=normalize(body.pickup_deadline),normalize(body.delivery_deadline)
        if (w["pickup_deadline"] and pickup>w["pickup_deadline"]) or (w["deadline"] and deadline>w["deadline"]):
            raise Problem(422,"An established deadline cannot be extended")
        w.update(quantity=body.quantity,category=body.category,pickup_deadline=pickup,deadline=deadline,
            evidence={"reference":body.evidence_reference,"actor":p[2],"at":stamp()},
            routes={q.rider_id+"|"+q.ngo_id:{**q.model_dump(),"valid_until":normalize(q.valid_until)} for q in body.routes} or quoted)
        event(u,wid,p[2],"EVIDENCE","Batch evidence and route estimates recorded")
        return propose(u,w,p[2])
    return command(store,p[0],p[2],key,{"wid":wid,"evidence":body.model_dump(mode="json")},apply)


class Participant(BaseModel):
    name:str=Field(min_length=1,max_length=100)
    location:tuple[float,float]
    capacity:int=Field(ge=0,le=10000)
    categories:list[Literal["vegetarian","non-vegetarian","unknown"]]=Field(default_factory=list,max_length=3)
    online:bool=True
    whatsapp_number:str|None=Field(default=None,pattern=r"^\d{7,16}$")


@app.put("/api/participants/{kind}/{identifier}")
def participant(kind:Literal["rider","ngo","vendor"],identifier:str,body:Participant,p=Depends(principal)):
    operator(p)
    lat,lng=body.location
    if not(-90<=lat<=90 and -180<=lng<=180) or len(identifier)>128:
        raise Problem(422,"Invalid participant details")
    def save(u):
        key=kind+"/"+identifier
        old=u.get(key) or dict(capacity=0,remaining=0,owner=None)
        used=old["capacity"]-old["remaining"]
        if body.capacity<used or old["owner"]:
            raise Problem(409,"Participant has committed capacity or an active reservation")
        if old.get("whatsapp_number") and old["whatsapp_number"]!=body.whatsapp_number:
            raise Problem(409,"Contact reassignment requires migration")
        u.put(key,{**body.model_dump(), "id":identifier,"remaining":body.capacity-used,"reserved":old.get("reserved",0),"received":old.get("received",0),"owner":None})
        if kind=="vendor" and body.whatsapp_number:
            ck="contact/"+body.whatsapp_number
            prior=u.get(ck)
            if prior and prior["vendor_id"]!=identifier:
                raise Problem(409,"Contact already registered")
            u.put(ck,{"vendor_id":identifier})
        return {"id":identifier}
    return transact(store,p[0],save)


@app.get("/api/network/")
@app.get("/api/events/state")
def network(p=Depends(principal),cursor:str|None=None):
    operator(p)
    u=Unit(store,p[0])
    rows=list(u.rows("workflow/",51,True,after="workflow/"+cursor if cursor else None))
    return dict(mode=MODE,actor=p[2],workflows=rows[:50],next_cursor=rows[49]["id"] if len(rows)>50 else None,
        metrics=u.get("stats/totals") or {"meals_delivered":0,"auto_recoveries":0},
        riders=list(u.rows("rider/",100)),vendors=list(u.rows("vendor/",100)),ngos=list(u.rows("ngo/",100)),
        timeline=list(u.rows("event/",20,True)),as_of=stamp())


@app.get("/api/workflows/{wid}")
def detail(wid:str,p=Depends(principal)):
    u=Unit(store,p[0])
    w=require(u,"workflow/"+wid)
    plan=u.get("plan/"+w["plan_id"]) if w["plan_id"] else None
    if p[1]!="operator" and not ((p[1]=="vendor" and w["vendor_id"]==p[2]) or
        (plan and p[1] in {"rider","ngo"} and plan[p[1]+"_id"]==p[2])):
        raise Problem(403,"Workflow unavailable")
    return {"workflow":w,"plan":plan,"events":list(u.rows("history/"+wid+"/",100,True))}


@app.get("/api/metrics")
def metrics(p=Depends(principal)):
    operator(p)
    return Unit(store,p[0]).get("stats/totals") or {"meals_delivered":0,"auto_recoveries":0}


@app.get("/api/events/timeline")
def timeline(p=Depends(principal)):
    operator(p)
    return list(Unit(store,p[0]).rows("event/",50,True))


@app.get("/api/plans/{pid}")
@app.get("/api/events/plans/{pid}")
def get_plan(pid:str,p=Depends(principal)):
    operator(p)
    return require(Unit(store,p[0]),"plan/"+pid)


@app.get("/api/agents")
def agents():
    planning_provider = bool(os.getenv("RESCUE_AGENT_MODEL") or os.getenv("OLLAMA_MODEL"))
    intake_provider = bool(os.getenv("OLLAMA_MODEL") or (MODE=="operations" and os.getenv("SIGNAL_MODEL_ID")))
    return {
        "supervisor": "transactional lifecycle; model-assisted split or wait decision in autonomous demos",
        "signal": "model-assisted intake configured" if intake_provider else "deterministic intake",
        "allocation": "planning agent",
        "recovery": "recovery agent",
        "planning_provider_configured": planning_provider,
        "safety": "AnnaGuard deterministic gate",
        "roles": {
            "Intake": "Extract donation facts and identify missing fields",
            "Planning": "Rank eligible rider and recipient pairs for the initial assignment",
            "Recovery": "Select a replacement pair after pre-pickup failure or offer expiry",
            "AnnaGuard": "Enforce evidence, dietary, capacity and time constraints",
            "Supervisor": "Commit guarded reservations, monitor capacity and enforce custody transitions. In autonomous demos choose wait or delegate a split.",
            "Dispatch": "Send operational offers and retry failed sends",
            **({"Demo rider": "Simulate acceptance, pickup and transit",
                "Demo recipient": "Manually confirm receipt of an assigned delivery"} if MODE=="demo" else {}),
        },
    }


@app.get("/api/me")
def me(p=Depends(principal)):
    return {"role":p[1],"subject":p[2],"mode":MODE}


@app.get("/api/inbox")
def inbox(p=Depends(principal),cursor:str|None=None):
    u=Unit(store,p[0])
    prefix="inbox/"+p[1]+"/"+p[2]+"/"
    rows=list(u.rows(prefix,51,True,after=prefix+cursor if cursor else None))
    visible=[]
    for row in rows[:50]:
        w=require(u,"workflow/"+row["id"])
        plan=u.get("plan/"+w["plan_id"]) if w["plan_id"] else {}
        if (p[1]=="vendor" and w["vendor_id"]==p[2]) or (p[1] in {"rider","ngo"} and plan.get(p[1]+"_id")==p[2]):
            visible.append(w)
    return {"mode":MODE,"workflows":visible,"next_cursor":rows[49]["id"] if len(rows)>50 else None,
            "as_of":stamp(),"vendors":[{"id":p[2],"name":"My donor account"}] if p[1]=="vendor" else [],
            "riders":[],"ngos":[]}


class Clarification(BaseModel):
    quantity:int|None=Field(default=None,gt=0,le=10000)
    pickup_deadline:AwareDatetime|None=None
    category:Literal["vegetarian","non-vegetarian","unknown"]|None=None


@app.post("/api/workflows/{wid}/clarify")
def clarify(wid:str,body:Clarification,p=Depends(principal),key=Depends(request_key)):
    def apply(u):
        w=require(u,"workflow/"+wid)
        if p[1]!="operator" and (p[1]!="vendor" or p[2]!=w["vendor_id"]):
            raise Problem(403,"Donor or operator required")
        if w["status"]!="NEEDS_CLARIFICATION":
            raise Problem(409,"No clarification pending")
        deadline=w["pickup_deadline"]
        if body.pickup_deadline is not None:
            supplied=body.pickup_deadline.astimezone(timezone.utc)
            if deadline and supplied>datetime.fromisoformat(deadline):
                raise Problem(422,"Pickup deadline cannot be extended")
            deadline=supplied.isoformat()
        w.update(quantity=body.quantity or w["quantity"],pickup_deadline=deadline,
                 category=body.category or w["category"])
        if MODE=="demo":
            w["deadline"]=deadline
        event(u,wid,p[2],"CLARIFICATION","Donor details supplied")
        return propose(u,w,p[2])
    return command(store,p[0],p[2],key,{"wid":wid,"clarification":body.model_dump(mode="json")},apply)


@app.post("/api/allocate",status_code=202)
def allocate_alias(p=Depends(principal),key=Depends(request_key)):
    return scenario("normal",p,key)


@app.post("/api/replan",status_code=202)
def replan_alias(p=Depends(principal),key=Depends(request_key)):
    return scenario("rider_failure",p,key)


@app.get("/api/decisions")
def decisions(p=Depends(principal),cursor:str|None=None):
    operator(p)
    return list(Unit(store,p[0]).rows("plan/",50,after="plan/"+cursor if cursor else None))


class PlanStatus(BaseModel):
    status:Literal["ACCEPTED","PICKED_UP","IN_TRANSIT","DELIVERED","CANCELLED","FAILED"]


@app.post("/api/events/plans/{pid}/status")
@app.post("/api/plans/{pid}/status")
def status_alias(pid:str,body:PlanStatus,p=Depends(principal),key=Depends(request_key)):
    plan=require(Unit(store,p[0]),"plan/"+pid)
    cmd={"ACCEPTED":"ACCEPT","PICKED_UP":"PICKUP","IN_TRANSIT":"TRANSIT","DELIVERED":"DELIVER","CANCELLED":"CANCEL","FAILED":"FAIL"}
    return action(plan["workflow_id"],Action(action=cmd[body.status],plan_id=pid),p,key)


@app.post("/api/events/plans/{pid}/rider-unavailable",status_code=202)
def unavailable_alias(pid:str,p=Depends(principal),key=Depends(request_key)):
    return status_alias(pid,PlanStatus(status="FAILED"),p,key)


class Split(BaseModel):
    quantities:list[int]=Field(min_length=2,max_length=3)


@app.post("/api/workflows/{wid}/split")
def split(wid:str,body:Split,p=Depends(principal),key=Depends(request_key)):
    from backend.rescue.split import partition
    operator(p)
    return command(store,p[0],p[2],key,{"wid":wid,"loads":body.quantities},
        lambda u:partition(u,require(u,"workflow/"+wid),body.quantities,p[2]))


class Distribution(BaseModel):
    quantity:int=Field(gt=0,le=10000)
    reference:str=Field(min_length=3,max_length=200)


@app.post("/api/recipients/{identifier}/distributed")
def distributed(identifier:str,body:Distribution,p=Depends(principal),key=Depends(request_key)):
    if p[1]!="operator" and (p[1]!="ngo" or p[2]!=identifier):
        raise Problem(403,"Recipient identity mismatch")
    def apply(u):
        ngo=require(u,"ngo/"+identifier)
        if body.quantity>ngo.get("received",0):
            raise Problem(409,"Distributed quantity exceeds confirmed stock")
        ngo["received"]-=body.quantity
        ngo["remaining"]+=body.quantity
        u.put("ngo/"+identifier,ngo)
        event(u,"inventory-"+identifier,p[2],"DISTRIBUTED",f"{body.quantity} meals distributed; reference {body.reference}")
        return {"remaining":ngo["remaining"],"received":ngo["received"]}
    return command(store,p[0],p[2],key,{"ngo":identifier,"distribution":body.model_dump()},apply)


@app.post("/api/plans/{pid}/retry-dispatch")
def retry_dispatch(pid:str,p=Depends(principal),key=Depends(request_key)):
    operator(p)
    def apply(u):
        item=require(u,"send/"+pid)
        plan=require(u,"plan/"+pid)
        if item["status"]!="DEAD" or plan["status"]!="ASSIGNED" or plan["offer_expires"]<=stamp():
            raise Problem(409,"Only a current, undelivered offer can be retried")
        item.update(status="PENDING",attempts=0,due=stamp())
        u.put("send/"+pid,item)
        u.put("pending/"+pid,{"plan_id":pid})
        event(u,plan["workflow_id"],p[2],"DISPATCH_RETRY","Operator requeued the original dispatch",pid)
        return {"id":pid,"status":"PENDING"}
    return command(store,p[0],p[2],key,{"retry_dispatch":pid},apply)


static=Path(__file__).resolve().parents[1]/"frontend"/"dist"
if static.exists():
    app.mount("/",StaticFiles(directory=static,html=True),name="dashboard")
