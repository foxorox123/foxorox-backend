"""Diamond: completed-session, six-session directional forecast."""
import numpy as np
import pandas as pd
from scipy.stats import kendalltau, theilslopes
from catboost import CatBoostClassifier

FEATURES = ["Open", "High", "Low", "Close", "Volume"]
HORIZON = 6

def clean(history):
    bars = history.sort_index()[FEATURES].dropna()
    bars = bars[~bars.index.duplicated(keep="last")]
    return bars[(bars[["Open","High","Low","Close"]] > 0).all(axis=1)]

def regime(history):
    prices = np.log(clean(history).Close.to_numpy()[-63:])
    if len(prices) != 63:
        raise ValueError("63 completed index sessions required")
    # Logarithmic recency kernel; last ten sessions have half the total observation weight.
    x = np.arange(63)
    base = 1 / np.log2(2 + (62-x))
    w = base.copy()
    w[:-10] *= .5 / base[:-10].sum()
    w[-10:] *= .5 / base[-10:].sum()
    i,j = np.triu_indices(63,1)
    slopes = (prices[j]-prices[i])/(j-i)
    pair_weights = w[i]*w[j]
    order = np.argsort(slopes)
    slope = float(slopes[order[np.searchsorted(np.cumsum(pair_weights[order]), pair_weights.sum()/2)]])
    return {"direction": "long" if slope > 0 else "short" if slope < 0 else "neutral",
            "slope": float(np.expm1(slope)*100)}

def training_data(bars, direction):
    # A feature row t has a fully observed label only after session t+6.
    entry = bars.Open.shift(-1)
    exit_ = bars.Close.shift(-HORIZON)
    target = (exit_ > entry) if direction == "long" else (exit_ < entry)
    return bars.iloc[:-HORIZON], target.iloc[:-HORIZON].astype(int)

def stock_trend(history):
    bars = clean(history)
    if len(bars) < 21:
        raise ValueError("21 completed sessions required")
    trend = np.log(bars.Close.to_numpy()[-21:])
    tau, p = kendalltau(np.arange(21), trend, variant="b")
    slope = float(theilslopes(trend).slope)
    if not np.isfinite(tau) or not np.isfinite(p):
        raise ValueError("Trend cannot be estimated")
    return {"slope": float(np.expm1(slope)*100), "tau": float(tau), "p": float(p)}

def forecast(history, direction):
    bars = clean(history)
    if len(bars) < 100:
        raise ValueError("100 completed sessions required")
    stats = stock_trend(bars)
    slope, tau, p = stats["slope"], stats["tau"], stats["p"]
    if direction == "long":
        eligible = slope > 0 and tau > 0 and p <= .05
    else:
        eligible = slope < 0 and tau < 0 and p <= .01
    if not eligible:
        return None
    x,y = training_data(bars, direction)
    if y.nunique() != 2:
        raise ValueError("Both training classes required")
    model = CatBoostClassifier(iterations=100, depth=6, learning_rate=.08,
        random_seed=0, thread_count=1, verbose=False, allow_writing_files=False)
    model.fit(x, y)
    return {"probability": round(float(model.predict_proba(bars.iloc[[-1]])[0,1])*100,2),
            **stats}

def holding_training_data(bars, direction, horizon):
    if direction not in ("long", "short") or horizon not in range(1, 7):
        raise ValueError("Invalid holding horizon or direction")
    entry = bars.Open.shift(-1)
    exit_ = bars.Close.shift(-horizon)
    target = (exit_ > entry) if direction == "long" else (exit_ < entry)
    return bars.iloc[:-horizon], target.iloc[:-horizon].astype(int)


def holding_plan(history, direction, six_session_score):
    """Directional confidence by exit horizon, not a calibrated survival probability."""
    bars = clean(history)
    if len(bars) < 100:
        raise ValueError("100 completed sessions required")
    if direction not in ("long", "short"):
        raise ValueError("Invalid holding direction")
    horizons = []
    for h in range(1, 7):
        score = None
        if h == 6:
            score = float(six_session_score)
        else:
            x, y = holding_training_data(bars, direction, h)
            if y.nunique() == 2:
                model = CatBoostClassifier(iterations=100, depth=6, learning_rate=.08,
                    random_seed=0, thread_count=1, verbose=False, allow_writing_files=False)
                model.fit(x, y)
                score = round(float(model.predict_proba(bars.iloc[[-1]])[0, 1]) * 100, 2)
        horizons.append({"sessions": h, "score": score})
    candidates = [r for r in horizons if r["score"] is not None and r["score"] > 50]
    preferred = max(candidates, key=lambda r: (r["score"], -r["sessions"])) if candidates else None
    return {"horizons": horizons, "preferredSessions": preferred["sessions"] if preferred else None,
            "preferredScore": preferred["score"] if preferred else None, "calibrated": False}


def select_candidates(rows, strong_trend=False):
    """In reversal-guard mode, restrict candidates to the strongest trend quartile."""
    from math import ceil
    pool = list(rows)
    if strong_trend:
        pool = sorted(pool, key=lambda row: (-abs(row["slope"]), row["symbol"]))[:max(6, ceil(len(pool) * .25))]
    return sorted(pool, key=lambda row: (-row["probability"], row["symbol"]))[:6], len(pool)
