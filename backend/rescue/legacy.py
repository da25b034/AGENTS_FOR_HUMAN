"""Read-only inventory of v1 DynamoDB records for cutover reconciliation."""
import argparse
import json
from collections import Counter


def inventory(items):
    counts=Counter();open_plans=[];seeded=[]
    for row in items:
        kind=row.get("entity_type","UNKNOWN");counts[kind]+=1
        if kind=="ALLOCATION":
            item={k:row.get(k) for k in ("id","workflow_id","surplus_id","status","quantity","rider_id","ngo_id")}
            if item["id"] in {"plan_hist_1","plan_hist_2"}:seeded.append(item["id"])
            elif item["status"] not in {"DELIVERED","CANCELLED","FAILED","EXPIRED"}:open_plans.append(item)
    return {"entity_counts":dict(counts),"seeded_plans":seeded,"requires_operator_reconciliation":open_plans}


if __name__=="__main__":
    import boto3
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument("old_table")
    args=parser.parse_args();table=boto3.resource("dynamodb").Table(args.old_table)
    def read():
        kwargs={}
        while True:
            page=table.scan(**kwargs);yield from page["Items"]
            if "LastEvaluatedKey" not in page:return
            kwargs["ExclusiveStartKey"]=page["LastEvaluatedKey"]
    print(json.dumps(inventory(read()),default=str,indent=2))
