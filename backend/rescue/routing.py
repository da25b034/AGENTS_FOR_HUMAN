"""Two-leg driving quotes from an operator-configured OSRM-compatible routing service."""
from datetime import timedelta
import math
import httpx
from .workflow import now, Problem


def quotes(base_url,vendor,riders,ngos,client=httpx):
    if not base_url.startswith("https://"):
        raise Problem(503,"Routing service must use HTTPS")
    if not riders or not ngos:
        return {}
    if len(riders)+len(ngos)+1>100 or len(riders)*len(ngos)>256:
        raise Problem(422,"Select a smaller dispatch area or submit scoped route quotes")
    locations=[r["location"] for r in riders]+[vendor["location"]]+[n["location"] for n in ngos]
    coords=";".join(f"{lon:.6f},{lat:.6f}" for lat,lon in locations)
    donor=len(riders)
    params={"sources":";".join(str(i) for i in range(donor+1)),
            "destinations":";".join(str(i) for i in range(donor,len(locations))),"annotations":"duration"}
    try:
        response=client.get(base_url.rstrip("/")+"/table/v1/driving/"+coords,params=params,timeout=6)
        response.raise_for_status()
        result=response.json()
        if result.get("code")!="Ok":
            raise ValueError("No route matrix")
        matrix=result["durations"]
        valid=(now()+timedelta(minutes=5)).isoformat()
        rows={}
        for ri,rider in enumerate(riders):
            for ni,ngo in enumerate(ngos):
                legs=(matrix[ri][0],matrix[donor][ni+1])
                if any(v is None or not isinstance(v,(int,float)) or not math.isfinite(v) or v<0 for v in legs):
                    continue
                # Two minutes at each stop is a pilot handling allowance.
                rows[rider["id"]+"|"+ngo["id"]]=dict(pickup_minutes=max(1,math.ceil(legs[0]/60))+2,
                    delivery_minutes=max(1,math.ceil(legs[1]/60))+2,valid_until=valid,source="road-network estimate",
                    locations=[rider["location"],vendor["location"],ngo["location"]])
        return rows
    except (httpx.HTTPError,ValueError,KeyError,IndexError,TypeError) as exc:
        raise Problem(503,"Route quote unavailable. Retry or enter an independently verified estimate.") from exc
