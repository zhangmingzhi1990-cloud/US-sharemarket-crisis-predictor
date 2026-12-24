"""Two-week pullback forecasts: mostly technicals, plus two big-trend inputs.

One model each for the broad market (SPY), tech (QQQ) and AI chips (SMH). Target: probability that
the ETF closes at least `drop` percent below today's close at some point in the next 10 trading days.
Each is a small ridge logistic regression on the same six inputs, standard library only.

The model is refitted once a year on data that ended before that year, both here and in the
published history, so every historical probability is one the model could have given at the time.
The six inputs were chosen in Dec 2026 with this same history in view, so the published accuracy is
still somewhat flattering; readings after that date are the clean test.
"""
from __future__ import annotations

import bisect
import math
import statistics
from datetime import date, timedelta

HORIZON = 10
TRAIN_FROM = date(2009, 1, 1)
FIRST_TEST_YEAR = 2014
RIDGE = 10.0
Z_CAP = 4.0
FACTORS = [  # id, group
    ("vix", "technical"),
    ("atr", "technical"),
    ("rsi", "technical"),
    ("ma50", "technical"),
    ("policy_gap", "trend"),
    ("oil", "trend"),
]
# Band floors for normal / elevated / high sit near 0.65, 1.1 and 1.6 times each ETF's usual rate.
# QQQ has no "high" band: past pullbacks were no more frequent above 22% than between 15% and 22%.
ASSETS = {
    "SPY": {"drop": 3.0, "floors": (0.12, 0.20, 0.30)},
    "QQQ": {"drop": 5.0, "floors": (0.09, 0.15)},
    "SMH": {"drop": 5.0, "floors": (0.15, 0.25, 0.36)},
}


def bands_for(symbol):
    return list(zip(("low", "normal", "elevated", "high"), (0.0, *ASSETS[symbol]["floors"])))


def _next_day(day):
    return day + timedelta(days=1)


def _next_wednesday(day):
    """EIA publishes the daily spot prices once a week, on Wednesday, up to the day before."""
    return day + timedelta(days=(1 - day.weekday()) % 7 + 1)


def _asof(rows, published=lambda day: day):
    rows = sorted(rows)
    days = [published(date.fromisoformat(d)) for d, _ in rows]
    values = [v for _, v in rows]

    def lookup(day, max_age=30):
        i = bisect.bisect_right(days, day) - 1
        return values[i] if i >= 0 and (day - days[i]).days <= max_age else None
    return lookup


def features(bars, vix, macro):
    """bars: {iso date: (high, low, close)}; vix: {iso date: close}; macro: FRED id -> [(date, value)].

    Returns [(iso date, close, inputs or None)], oldest first. Every input uses only what was public
    at that day's close.
    """
    days = sorted(bars)
    close = [bars[d][2] for d in days]
    vix_at = _asof(list(vix.items()))
    two, fed = _asof(macro["DGS2"], _next_day), _asof(macro["DFEDTARU"], _next_day)
    brent, wti = _asof(macro["DCOILBRENTEU"], _next_wednesday), _asof(macro["DCOILWTICO"], _next_wednesday)
    dearest = []
    true_range = []
    out = []
    gain = loss = 0.0
    for i, text in enumerate(days):
        day = date.fromisoformat(text)
        high, low, c = bars[text]
        prev = close[i - 1] if i else c
        true_range.append(max(high - low, abs(high - prev), abs(low - prev)))
        # Wilder RSI(14)
        up, down = max(c - prev, 0.0), max(prev - c, 0.0)
        if i == 1:
            gain, loss = up, down
        elif i > 1:
            gain, loss = gain + (up - gain) / 14, loss + (down - loss) / 14
        oils = [x for x in (brent(day), wti(day)) if x is not None]
        dearest.append(max(oils) if oils else None)
        raw = None
        v, t, f = vix_at(day, 4), two(day), fed(day)
        if i >= 60 and None not in (v, t, f, dearest[i], dearest[i - 20]):
            raw = {
                "vix": v,
                "atr": statistics.fmean(true_range[-14:]) / c * 100,
                "rsi": 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss),
                "ma50": (c / statistics.fmean(close[i - 49:i + 1]) - 1) * 100,
                "policy_gap": t - f,
                "oil": (dearest[i] / dearest[i - 20] - 1) * 100,
            }
        out.append((text, c, raw))
    return out


def _vector(raw):
    return [math.log(raw["vix"]), math.log(raw["atr"]), raw["rsi"], raw["ma50"], raw["policy_gap"], raw["oil"]]


def labels(rows, drop):
    """True/False once the next 10 closes are known, else None."""
    closes = [c for _, c, _ in rows]
    return [None if i + HORIZON >= len(closes)
            else (1 - min(closes[i + 1:i + HORIZON + 1]) / closes[i]) * 100 >= drop
            for i in range(len(closes))]


def _sigmoid(x):
    return 1 / (1 + math.exp(-x)) if x >= 0 else math.exp(x) / (1 + math.exp(x))


def _solve(a, b):
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for k in range(n):
        p = max(range(k, n), key=lambda r: abs(m[r][k]))
        m[k], m[p] = m[p], m[k]
        for r in range(k + 1, n):
            q = m[r][k] / m[k][k]
            for col in range(k, n + 1):
                m[r][col] -= q * m[k][col]
    x = [0.0] * n
    for k in range(n - 1, -1, -1):
        x[k] = (m[k][n] - sum(m[k][c] * x[c] for c in range(k + 1, n))) / m[k][k]
    return x


def fit(vectors, targets):
    """Ridge logistic regression by Newton's method; the intercept is not penalised."""
    columns = list(zip(*vectors))
    mean = [statistics.fmean(c) for c in columns]
    sd = [statistics.stdev(c) for c in columns]
    model = {"mean": mean, "sd": sd}
    data = [[1.0] + _scaled(model, v) for v in vectors]
    n = len(mean) + 1
    beta = [0.0] * n
    for _ in range(50):
        grad = [0.0] + [RIDGE * b for b in beta[1:]]
        hess = [[RIDGE if i == j and i else 0.0 for j in range(n)] for i in range(n)]
        for z, y in zip(data, targets):
            p = _sigmoid(sum(b * x for b, x in zip(beta, z)))
            w = p * (1 - p)
            for i in range(n):
                grad[i] += (p - y) * z[i]
                wi = w * z[i]
                row = hess[i]
                for j in range(i, n):
                    row[j] += wi * z[j]
        for i in range(n):
            for j in range(i):
                hess[i][j] = hess[j][i]
        step = _solve(hess, grad)
        beta = [b - s for b, s in zip(beta, step)]
        if max(abs(s) for s in step) < 1e-8:
            break
    model["intercept"], model["coef"] = beta[0], beta[1:]
    return model


def _scaled(model, vector):
    return [max(-Z_CAP, min(Z_CAP, (x - m) / s)) for x, m, s in zip(vector, model["mean"], model["sd"])]


def predict(model, raw):
    """Probability, and how many percentage points each input adds versus its own long-run average."""
    parts = [b * z for b, z in zip(model["coef"], _scaled(model, _vector(raw)))]
    total = model["intercept"] + sum(parts)
    p = _sigmoid(total)
    effects = {fid: (p - _sigmoid(total - part)) * 100 for (fid, _), part in zip(FACTORS, parts)}
    groups = {g: (p - _sigmoid(total - sum(x for (_, h), x in zip(FACTORS, parts) if h == g))) * 100
              for g in ("technical", "trend")}
    return p, effects, groups


def band_of(symbol, p):
    return [name for name, floor in bands_for(symbol) if p >= floor][-1]


def _auc(scores, events):
    pairs = sorted(zip(scores, events))
    positives = sum(events)
    negatives = len(events) - positives
    if not positives or not negatives:
        return None
    total = i = 0
    while i < len(pairs):
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        total += (i + 1 + j) / 2 * sum(e for _, e in pairs[i:j])
        i = j
    return (total - positives * (positives + 1) / 2) / (positives * negatives)


def walk_forward(symbol, rows):
    """Refit every January on earlier data only. Returns (current model, {date: probability}, validation)."""
    y = labels(rows, ASSETS[symbol]["drop"])
    years = [int(d[:4]) for d, _, _ in rows]
    probabilities, model = {}, None
    for year in range(FIRST_TEST_YEAR, years[-1] + 1):
        test = [i for i, value in enumerate(years) if value == year and rows[i][2]]
        if not test:
            continue
        # Drop the last 10 days before the year: their outcome was not known yet.
        train = [i for i in range(years.index(year) - HORIZON)
                 if rows[i][2] and y[i] is not None and rows[i][0] >= TRAIN_FROM.isoformat()]
        if len(train) < 1000:
            raise RuntimeError("Not enough history to fit the short-term model")
        model = fit([_vector(rows[i][2]) for i in train], [int(y[i]) for i in train])
        model["trained_through"] = rows[train[-1]][0]
        for i in test:
            probabilities[rows[i][0]] = predict(model, rows[i][2])[0]
    known = [(probabilities[d], int(y[i])) for i, (d, _, _) in enumerate(rows) if d in probabilities and y[i] is not None]
    base = statistics.fmean(e for _, e in known)
    bands = []
    levels = bands_for(symbol)
    for k, (name, floor) in enumerate(levels):
        ceiling = levels[k + 1][1] if k + 1 < len(levels) else 1.01
        hits = [e for p, e in known if floor <= p < ceiling]
        bands.append({"id": name, "from": floor, "to": min(ceiling, 1.0), "days": len(hits),
                      "rate": round(statistics.fmean(hits), 4) if hits else None})
    validation = {
        "from": min(probabilities), "days": len(known), "base_rate": round(base, 4),
        "auc": round(_auc([p for p, _ in known], [e for _, e in known]), 3), "bands": bands,
    }
    return model, probabilities, validation


def snapshot(symbol, model, validation, rows):
    """The latest complete session's forecast, ready for latest.json."""
    day, close, raw = rows[-1]
    if raw is None:
        raise RuntimeError(f"Missing {symbol} inputs for {day}")
    p, effects, groups = predict(model, raw)
    shown = {
        "vix": f"{raw['vix']:.2f}", "atr": f"{raw['atr']:.2f}%", "rsi": f"{raw['rsi']:.0f}",
        "ma50": f"{raw['ma50']:+.1f}%", "policy_gap": f"{raw['policy_gap']:+.2f}pp", "oil": f"{raw['oil']:+.1f}%",
    }
    weight = [abs(b) for b in model["coef"]]
    technical = sum(w for w, (_, g) in zip(weight, FACTORS) if g == "technical") / sum(weight)
    band = band_of(symbol, p)
    return {
        "symbol": symbol, "asof": day, "close": round(close, 2), "horizon_days": HORIZON,
        "drop_pct": ASSETS[symbol]["drop"],
        "probability": round(p, 4), "base_rate": validation["base_rate"], "band": band,
        "band_rate": next(b["rate"] for b in validation["bands"] if b["id"] == band),
        "auc": validation["auc"], "validated_from": validation["from"], "bands": validation["bands"],
        "technical_weight": round(technical, 3),
        "technical_effect": round(groups["technical"], 2), "trend_effect": round(groups["trend"], 2),
        "factors": [{"id": fid, "group": g, "display": shown[fid], "effect": round(effects[fid], 2)} for fid, g in FACTORS],
    }
