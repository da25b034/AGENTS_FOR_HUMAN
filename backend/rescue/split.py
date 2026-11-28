"""Atomic operator-requested partition of one verified batch into two or three loads."""
from copy import deepcopy
from .workflow import OPEN_CASE, Problem, event, propose, record, require, uid


def partition(u,w,quantities,actor):
    if w["status"] not in OPEN_CASE or w.get("parent_id") or not w.get("evidence"):
        raise Problem(409,"Only an unscheduled, verified original batch can be split")
    if len(quantities) not in (2,3) or min(quantities)<1 or sum(quantities)!=w["quantity"]:
        raise Problem(422,"Two or three positive loads must exactly conserve the batch quantity")
    children=[]
    for n,quantity in enumerate(sorted(quantities,reverse=True),1):
        child=deepcopy(w)
        child.update(id=w["id"]+"."+str(n),quantity=quantity,parent_id=w["id"],plan_id=None,attempts=0)
        result=propose(u,child,actor)
        if result["status"]!="ASSIGNED":
            raise Problem(409,"No complete reservation for these loads. No split was committed.")
        children.append(result["id"])
    w["children"]=children
    return record(u,w,actor,"PARTITIONED","Reserved all child loads: "+", ".join(children))
