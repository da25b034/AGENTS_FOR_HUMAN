import unittest
from datetime import date,timedelta
from experiments.forecast import backtest
from experiments.planning import evaluate
from backend.rescue.legacy import inventory


class Analysis(unittest.TestCase):
    def test_forecast_uses_only_prior_observations(self):
        rows=[{"vendor_id":"v","date":str(date(2026,1,1)+timedelta(days=i)),"meals":i%7} for i in range(28)]
        result=backtest(rows)
        self.assertEqual(result["observations"],21)
        self.assertEqual(result["same_weekday_mae"],0)
        self.assertGreater(result["trailing_mean_mae"],0)

    def test_batch_planner_looks_ahead(self):
        capacities=[40,40];jobs=[10,40]
        edges=[[(5,0,0),(7,1,1)],[(6,0,0)]]
        self.assertEqual(evaluate(jobs,capacities,edges,False)[0],10)
        self.assertEqual(evaluate(jobs,capacities,edges,True)[0],50)

    def test_legacy_reconciliation_keeps_seeds_separate(self):
        rows=[dict(entity_type="ALLOCATION",id="plan_hist_1",status="DELIVERED"),
              dict(entity_type="ALLOCATION",id="p",status="ASSIGNED",quantity=20)]
        result=inventory(rows)
        self.assertEqual(result["seeded_plans"],["plan_hist_1"])
        self.assertEqual(result["requires_operator_reconciliation"][0]["id"],"p")
