"""Rolling-origin baselines for observed daily donor supply. CSV: date,vendor_id,meals."""
import argparse
import csv
from collections import defaultdict
from datetime import date, timedelta
from statistics import mean


def backtest(rows):
    observed=defaultdict(dict)
    for row in rows:
        day=date.fromisoformat(row["date"])
        meals=int(row["meals"])
        history=observed[row["vendor_id"]]
        if day in history or meals<0:
            raise ValueError("Expected one nonnegative recorded total per donor per day")
        history[day]=meals
    errors=[]
    for history in observed.values():
        for day in sorted(history):
            last_week=day-timedelta(days=7)
            prior=[history[d] for d in sorted(history) if day-timedelta(days=28)<=d<day]
            if last_week in history and len(prior)>=7:
                errors.append((abs(history[day]-mean(prior)),abs(history[day]-history[last_week])))
    if not errors:
        raise ValueError("Insufficient observed history for paired out-of-sample evaluation")
    return {"observations":len(errors),"trailing_mean_mae":mean(x for x,_ in errors),
            "same_weekday_mae":mean(y for _,y in errors)}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument("csv")
    with open(parser.parse_args().csv,newline="") as src:
        print(backtest(csv.DictReader(src)))
