import unittest
import numpy as np
import pandas as pd
from model import daily_chart
from diamond import clean, regime, forecast, stock_trend, training_data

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

if __name__ == "__main__":
    unittest.main()
