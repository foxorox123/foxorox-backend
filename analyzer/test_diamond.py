import unittest
import numpy as np
import pandas as pd
from model import daily_chart
from diamond import clean, regime, forecast, stock_trend, training_data, holding_plan, holding_training_data, select_candidates
from diamond_guard import filtered_regime

def bars(close):
    return pd.DataFrame({"Open": close, "High":close*1.01, "Low":close*.99,
                         "Close":close, "Volume":1000}, index=pd.bdate_range("2025-01-01",periods=len(close)))

class DiamondTests(unittest.TestCase):
    def test_regime(self):
        self.assertEqual(regime(bars(np.exp(np.arange(100)*.001)))["direction"],"long")
        self.assertEqual(regime(bars(np.exp(-np.arange(100)*.001)))["direction"],"short")
        self.assertEqual(regime(bars(np.ones(100)))["direction"],"neutral")
    def test_chart(self):
        b=bars(np.arange(200)+1.)
        chart=daily_chart(b)
        self.assertEqual(len(chart),150)
        self.assertEqual(chart[-1]["date"],b.index[-1].date().isoformat())
        self.assertEqual(chart[-1]["close"],200.)
        self.assertEqual(chart[-1]["sma5"],198.)
        self.assertEqual(chart[-1]["sma21"],190.)
    def test_labels(self):
        b=bars(np.arange(100)+1.)
        b.iloc[6,b.columns.get_loc("Close")]=.1
        x,y=training_data(b,"long")
        self.assertEqual(len(x),94)
        self.assertEqual(y.iloc[0],0)
        self.assertEqual(y.iloc[1],1)
        self.assertEqual(x.index[-1],b.index[-7])
    def test_trend_and_model(self):
        rng=np.random.default_rng(42)
        price=100*np.exp(np.cumsum(rng.normal(0,.025,160)))
        price[-21:]=price[-22]*np.exp(np.arange(1,22)*.01)
        b=bars(price)
        self.assertGreater(stock_trend(b)["tau"],.9)
        self.assertIsNone(forecast(b,"short"))
        result=forecast(b,"long")
        self.assertTrue(0<=result["probability"]<=100)
        self.assertAlmostEqual(result["slope"],np.expm1(.01)*100,places=7)


class Diamond2Tests(unittest.TestCase):
    def test_reversal_blocks_short(self):
        b=bars(100*np.exp(-np.arange(100)*.003))
        b.iloc[-2:,:4]=b.iloc[-2:,:4].mul([1.035,1.08],axis=0)
        self.assertEqual(regime(b)["direction"],"short")
        self.assertEqual(filtered_regime(b)["direction"],"neutral")
    def test_original_trend(self):
        self.assertEqual(filtered_regime(bars(np.exp(np.arange(100)*.001)))["direction"],"long")
        self.assertEqual(filtered_regime(bars(np.exp(-np.arange(100)*.001)))["direction"],"short")
    def test_horizon_labels(self):
        b=bars(np.arange(100)+1.)
        for h in range(1,7):
            x,y=holding_training_data(b,"long",h)
            self.assertEqual(len(x),100-h)
            self.assertEqual(x.index[-1],b.index[-h-1])
    def test_holding_plan(self):
        rng=np.random.default_rng(42)
        b=bars(100*np.exp(np.cumsum(rng.normal(0,.025,160))))
        plan=holding_plan(b,"long",73.5)
        self.assertEqual([r["sessions"] for r in plan["horizons"]],list(range(1,7)))
        self.assertEqual(plan["horizons"][-1]["score"],73.5)
        self.assertFalse(plan["calibrated"])
        self.assertTrue(all(r["score"] is None or 0<=r["score"]<=100 for r in plan["horizons"]))

class NeutralSelectionTests(unittest.TestCase):
    def test_strong_quartile_then_model_rank(self):
        rows=[{"symbol":str(i), "slope":-i, "probability":100-i} for i in range(1,41)]
        picked,pool=select_candidates(rows,True)
        self.assertEqual(pool,10)
        self.assertEqual([x["symbol"] for x in picked],["31","32","33","34","35","36"])
        regular,_=select_candidates(rows,False)
        self.assertEqual([x["symbol"] for x in regular],["1","2","3","4","5","6"])
    def test_bullish_and_small_pool(self):
        rows=[{"symbol":str(i),"slope":i,"probability":i} for i in range(1,9)]
        p,n=select_candidates(rows,True)
        self.assertEqual(n,6)
        self.assertEqual([x["symbol"] for x in p],["8","7","6","5","4","3"])
        self.assertEqual(select_candidates([],True),([],0))

if __name__ == "__main__":
    unittest.main()

