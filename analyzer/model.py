import pandas as pd
from catboost import CatBoostClassifier

FEATURES = ["Open", "High", "Low", "Close", "Volume"]


def analyze_history(history, threshold, iterations, depth, learning_rate, direction, partial_date=None):
    bars = history.sort_index()[FEATURES].dropna()
    bars = bars[~bars.index.duplicated(keep="last")]
    if len(bars) < 60 or (bars["Close"] <= 0).any():
        raise ValueError("At least 60 valid daily sessions are required.")

    as_of = bars.index[-1].date()
    is_partial = as_of == partial_date
    completed_bars = bars.iloc[:-1] if is_partial else bars
    if len(completed_bars) < 60:
        raise ValueError("At least 60 valid daily sessions are required.")

    # Features at session t predict events in session t+1.
    next_open = completed_bars["Open"].shift(-1)
    next_close = completed_bars["Close"].shift(-1)
    gap = (next_open - completed_bars["Close"]).abs() / completed_bars["Close"]
    candle = next_close > next_open if direction == "bullish" else next_close < next_open

    def probability(target):
        labels = target.iloc[:-1].astype(int)
        if labels.nunique() != 2:
            return None
        model = CatBoostClassifier(
            iterations=iterations,
            depth=depth,
            learning_rate=learning_rate,
            random_seed=0,
            thread_count=1,
            verbose=False,
            allow_writing_files=False,
        )
        model.fit(completed_bars.iloc[:-1], labels)
        return round(float(model.predict_proba(bars.iloc[[-1]])[0, 1]) * 100, 2)

    return {
        "asOf": as_of.isoformat(),
        "isPartial": is_partial,
        "lastClose": float(bars["Close"].iloc[-1]),
        "gapProbability": probability(gap > threshold / 100),
        "candleProbability": probability(candle),
        "chart": daily_chart(bars),
    }


def daily_chart(bars):
    prices = bars[["Open", "High", "Low", "Close"]].copy()
    prices["SMA5"] = prices["Close"].rolling(5).mean()
    prices["SMA21"] = prices["Close"].rolling(21).mean()

    return [
        {
            "date": timestamp.date().isoformat(),
            "open": float(open_price),
            "high": float(high),
            "low": float(low),
            "close": float(close),
            "sma5": None if pd.isna(sma5) else float(sma5),
            "sma21": None if pd.isna(sma21) else float(sma21),
        }
        for timestamp, open_price, high, low, close, sma5, sma21
        in prices.tail(150).itertuples()
    ]
