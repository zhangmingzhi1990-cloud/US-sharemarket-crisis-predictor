"""Two-week pullback forecasts and price floors: mostly technicals, plus two big-trend inputs.

One model each for the broad market (SPY), tech (QQQ) and AI chips (SMH).

* Pullback probability: the chance that the ETF closes at least `drop` percent below today's close at
  some point in the next 10 trading days. A small ridge logistic regression on six inputs.
* Volatility index, 0-100: expected volatility of the next 10 trading days, ranked against the actual
  10-day volatility of the past three years. 50 is normal. Volatility clusters, so this is far more
  predictable than direction.
* Big trend: price against its 200-day average, and whether that average is rising. Shown together
  with what followed the same trend and volatility combination in the past.
* Price floors: the levels that the lowest close of the next 10 trading days stays above about 80% and
  90% of the time. Expected volatility comes from a regression on recent daily ranges and the implied
  volatility index; the floor is that volatility times the matching historical quantile.

Everything is refitted once a year on data that ended before that year, here and in the published history,
so every historical value is one the model could have given at the time. Standard library only.

Inputs, training start and volatility index were chosen in Dec 2026 with this history in view, so the
published accuracy is still somewhat flattering; readings after that date are the clean test. For QQQ
and SMH, candidates had to improve both 2006-2015 and 2016-2026 to be kept. Boosted trees, pooled
training, faster refits and extra inputs (relative strength, distance from the high, MOVE) did not.
"""
from __future__ import annotations

import bisect
import math
import statistics
from datetime import date, timedelta

HORIZON = 10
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
# Bands start near 0.65, 1.1 and 1.6 times each ETF's usual rate. Training from 2001 (two more bear
# markets) and using VXN helped QQQ and SMH; SPY did better with VIX and data from 2009.
ASSETS = {
    "SPY": {"drop": 3.0, "bands": (0.12, 0.20, 0.30), "vol": "VIX", "train_from": "2009-01-01", "first_test": 2014},
    "QQQ": {"drop": 5.0, "bands": (0.09, 0.15, 0.22), "vol": "VXN", "train_from": "2001-03-01", "first_test": 2006},
    "SMH": {"drop": 5.0, "bands": (0.15, 0.25, 0.36), "vol": "VXN", "train_from": "2001-03-01", "first_test": 2006},
}
FLOOR_LEVELS = (0.8, 0.9)
VOL_WINDOWS = (1, 5, 22, 66)
VOL_RIDGE = 5.0
MIN_DAILY_VARIANCE = 1e-7
VOL_TRAIN_FROM = "2001-03-01"
VOL_FIRST_TEST = 2006
VOL_MEMORY = 756  # trading days, three years
VOL_LEVELS = (("calm", 0), ("normal", 40), ("wild", 70))
TREND_DAYS = 200
OUTCOME_DAYS = 63  # three months
MIN_COMBO_DAYS = 60


def bands_for(symbol):
    return list(zip(("low", "normal", "elevated", "high"), (0.0, *ASSETS[symbol]["bands"])))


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
    """bars: {iso date: (open, high, low, close)}; vix: {iso date: close of the ETF's volatility index};
    macro: FRED id -> [(date, value)].

    Returns [(iso date, close, inputs or None, daily variance)], oldest first. Every input uses only
    what was public at that day's close.
    """
    days = sorted(bars)
    close = [bars[d][-1] for d in days]
    variance = []
    total = [0.0]
    vix_at = _asof(list(vix.items()))
    two, fed = _asof(macro["DGS2"], _next_day), _asof(macro["EFFR"], _next_day)
    brent, wti = _asof(macro["DCOILBRENTEU"], _next_wednesday), _asof(macro["DCOILWTICO"], _next_wednesday)
    dearest = []
    true_range = []
    out = []
    gain = loss = 0.0
    for i, text in enumerate(days):
        day = date.fromisoformat(text)
        opened, high, low, c = bars[text]
        prev = close[i - 1] if i else c
        opened = opened or prev
        high, low = max(high, opened, c), min(low, opened, c)
        # Overnight move plus the Garman-Klass estimate of the day's own range.
        ranged = 0.5 * math.log(high / low) ** 2 - (2 * math.log(2) - 1) * math.log(c / opened) ** 2
        variance.append(max(math.log(opened / prev) ** 2 + max(ranged, 0.0), MIN_DAILY_VARIANCE))
        total.append(total[-1] + variance[-1])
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
        if i >= 66 and None not in (v, t, f, dearest[i], dearest[i - 20]):
            raw = {
                "vix": v,
                "atr": statistics.fmean(true_range[-14:]) / c * 100,
                "rsi": 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss),
                "ma50": (c / statistics.fmean(close[i - 49:i + 1]) - 1) * 100,
                "policy_gap": t - f,
                "oil": (dearest[i] / dearest[i - 20] - 1) * 100,
                "vol": [math.log((total[-1] - total[-1 - n]) / n) / 2 for n in VOL_WINDOWS] + [math.log(v)],
            }
        out.append((text, c, raw, variance[-1]))
    return out


def _vector(raw):
    return [math.log(raw["vix"]), math.log(raw["atr"]), raw["rsi"], raw["ma50"], raw["policy_gap"], raw["oil"]]


def labels(rows, drop):
    """True/False once the next 10 closes are known, else None."""
    closes = [row[1] for row in rows]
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


def fit(vectors, targets, start=None):
    """Ridge logistic regression by Newton's method; the intercept is not penalised."""
    columns = list(zip(*vectors))
    mean = [statistics.fmean(c) for c in columns]
    sd = [statistics.stdev(c) for c in columns]
    model = {"mean": mean, "sd": sd}
    data = [[1.0] + _scaled(model, v) for v in vectors]
    n = len(mean) + 1
    beta = start[:] if start else [0.0] * n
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


def expected_vol(model, raw):
    """Expected volatility of the next 10 trading days, as a log-price move."""
    x = [1.0] + raw["vol"]
    return math.exp(sum(b * v for b, v in zip(model["vol_coef"], x))) * math.sqrt(HORIZON)


def _lowest(rows, i):
    """Log distance from today's close to the lowest close of the next 10 trading days."""
    return math.log(min(row[1] for row in rows[i + 1:i + HORIZON + 1]) / rows[i][1])


def fit_floors(rows, train):
    n = len(VOL_WINDOWS) + 2
    a = [[VOL_RIDGE if i == j and i else 0.0 for j in range(n)] for i in range(n)]
    b = [0.0] * n
    for i in train:
        x = [1.0] + rows[i][2]["vol"]
        y = math.log(statistics.fmean(row[3] for row in rows[i + 1:i + HORIZON + 1])) / 2
        for r in range(n):
            b[r] += x[r] * y
            for c in range(n):
                a[r][c] += x[r] * x[c]
    model = {"vol_coef": _solve(a, b)}
    ratios = sorted(_lowest(rows, i) / expected_vol(model, rows[i][2]) for i in train)
    model["floor_ratio"] = [_quantile(ratios, 1 - level) for level in FLOOR_LEVELS]
    return model


def _quantile(ordered, q):
    position = q * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def realised_vol(rows):
    """Actual log-price volatility of the 10 trading days ending on each day."""
    out = [None] * len(rows)
    total = 0.0
    for i, row in enumerate(rows):
        total += row[3]
        if i >= HORIZON:
            total -= rows[i - HORIZON][3]
        if i >= HORIZON:  # the first day has no overnight move
            out[i] = math.sqrt(max(total, MIN_DAILY_VARIANCE))
    return out


def rank(ordered, value):
    return 100 * bisect.bisect_left(ordered, value) / len(ordered)


def vol_level(index):
    return [name for name, floor in VOL_LEVELS if index >= floor][-1]


def trends(rows):
    """[(state, percent above the 200-day average)]; None until there is enough history."""
    out, averages, total = [], [], 0.0
    for i, row in enumerate(rows):
        total += row[1]
        if i >= TREND_DAYS:
            total -= rows[i - TREND_DAYS][1]
        averages.append(total / TREND_DAYS if i >= TREND_DAYS - 1 else None)
        if i < TREND_DAYS + 19:
            out.append(None)
            continue
        above, rising = row[1] > averages[i], averages[i] > averages[i - 20]
        state = ("up" if rising else "recovering") if above else ("weakening" if rising else "down")
        out.append((state, (row[1] / averages[i] - 1) * 100))
    return out


def combo_key(state, index):
    return f"{state if state in ('up', 'down') else 'mixed'}-{vol_level(index)}"


def volatility_track_record(rows, forecasts):
    """How the walk-forward volatility forecasts turned out. forecasts: {row number: expected volatility}."""
    actual, trend = realised_vol(rows), trends(rows)
    memory, days, combos, every, indexes = [], [], {}, [], {}
    for i in range(len(rows)):
        if actual[i] is not None:
            bisect.insort(memory, actual[i])
        if len(memory) > VOL_MEMORY:
            memory.pop(bisect.bisect_left(memory, actual[i - VOL_MEMORY]))
        if i not in forecasts or len(memory) < VOL_MEMORY // 3:
            continue
        index = indexes[rows[i][0]] = rank(memory, forecasts[i])
        if i + HORIZON < len(rows):
            move = abs(math.log(rows[i + HORIZON][1] / rows[i][1]))
            days.append((index, rank(memory, actual[i + HORIZON]) >= 50, move, move <= forecasts[i]))
        if i + OUTCOME_DAYS < len(rows) and trend[i]:
            change = (rows[i + OUTCOME_DAYS][1] / rows[i][1] - 1) * 100
            combos.setdefault(combo_key(trend[i][0], index), []).append(change)
            every.append(change)
    summary = lambda changes: {"days": len(changes), "up": round(statistics.fmean(c > 0 for c in changes), 4),
                               "bad_case": round(_quantile(sorted(changes), 0.1), 1)}
    buckets = []
    for low in range(0, 100, 20):
        part = [d for d in days if low <= d[0] < low + 20 or (low == 80 and d[0] == 100)]
        buckets.append({"from": low, "to": low + 20, "days": len(part),
                        "wilder": round(statistics.fmean(d[1] for d in part), 4) if part else None,
                        "move": round((math.exp(statistics.fmean(d[2] for d in part)) - 1) * 100, 1) if part else None})
    return indexes, {
        "from": rows[min(forecasts)][0], "days": len(days),
        "hit_rate": round(statistics.fmean((d[0] >= 50) == d[1] for d in days), 4),
        "within": round(statistics.fmean(d[3] for d in days), 4), "buckets": buckets,
        "combos": {k: summary(v) for k, v in sorted(combos.items()) if len(v) >= MIN_COMBO_DAYS}, "any": summary(every),
    }


def floors_of(model, raw):
    vol = expected_vol(model, raw)
    return [ratio * vol for ratio in model["floor_ratio"]]


def walk_forward(symbol, rows):
    """Refit every January on earlier data only.

    Returns (current model, {date: probability}, {date: volatility index}, validation)."""
    asset = ASSETS[symbol]
    y = labels(rows, asset["drop"])
    years = [int(row[0][:4]) for row in rows]
    probabilities, model, held, expected = {}, None, {}, {}
    for year in range(VOL_FIRST_TEST, years[-1] + 1):
        test = [i for i, value in enumerate(years) if value == year and rows[i][2]]
        if not test:
            continue
        # Drop the last 10 days before the year: their outcome was not known yet.
        train = [i for i in range(years.index(year) - HORIZON)
                 if rows[i][2] and y[i] is not None and rows[i][0] >= VOL_TRAIN_FROM]
        if len(train) < 1000:
            raise RuntimeError(f"Not enough history to fit the short-term model for {symbol}")
        volatility = fit_floors(rows, train)
        for i in test:
            expected[i] = expected_vol(volatility, rows[i][2])
            if y[i] is not None:
                low = _lowest(rows, i)
                held.setdefault(year, []).append([low >= floor for floor in floors_of(volatility, rows[i][2])])
        if year < asset["first_test"]:
            continue
        train = [i for i in train if rows[i][0] >= asset["train_from"]]
        previous = [model["intercept"], *model["coef"]] if model else None
        model = fit([_vector(rows[i][2]) for i in train], [int(y[i]) for i in train], previous)
        model.update(volatility)
        model["trained_through"] = rows[train[-1]][0]
        for i in test:
            probabilities[rows[i][0]] = predict(model, rows[i][2])[0]
    known = [(probabilities[d], int(y[i])) for i, (d, *_) in enumerate(rows) if d in probabilities and y[i] is not None]
    base = statistics.fmean(e for _, e in known)
    bands = []
    levels = bands_for(symbol)
    for k, (name, floor) in enumerate(levels):
        ceiling = levels[k + 1][1] if k + 1 < len(levels) else 1.01
        hits = [e for p, e in known if floor <= p < ceiling]
        bands.append({"id": name, "from": floor, "to": min(ceiling, 1.0), "days": len(hits),
                      "rate": round(statistics.fmean(hits), 4) if hits else None})
    floors = []
    for k, level in enumerate(FLOOR_LEVELS):
        by_year = {year: statistics.fmean(day[k] for day in days) for year, days in held.items() if len(days) >= 100}
        worst = min(by_year, key=by_year.get)
        floors.append({"level": level, "held": round(statistics.fmean(day[k] for days in held.values() for day in days), 4),
                       "worst_year": worst, "worst_held": round(by_year[worst], 4)})
    validation = {
        "from": min(probabilities), "days": len(known), "base_rate": round(base, 4),
        "auc": round(_auc([p for p, _ in known], [e for _, e in known]), 3), "bands": bands,
        "floors": floors,
    }
    indexes, validation["volatility"] = volatility_track_record(rows, expected)
    return model, probabilities, indexes, validation


def snapshot(symbol, model, validation, rows):
    """The latest complete session's forecast, ready for latest.json."""
    day, close, raw, _ = rows[-1]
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
    actual = realised_vol(rows)
    memory = sorted(v for v in actual[-VOL_MEMORY:] if v is not None)
    if len(memory) < VOL_MEMORY * 0.9:
        raise RuntimeError(f"Not enough {symbol} history for the volatility index")
    vol = expected_vol(model, raw)
    index = rank(memory, vol)
    record = validation["volatility"]
    state, distance = trends(rows)[-1]
    percent = lambda x: round((math.exp(x) - 1) * 100, 1)
    return {
        "symbol": symbol, "vol_index": ASSETS[symbol]["vol"], "asof": day, "close": round(close, 2), "horizon_days": HORIZON,
        "drop_pct": ASSETS[symbol]["drop"],
        "probability": round(p, 4), "base_rate": validation["base_rate"], "band": band,
        "band_rate": next(b["rate"] for b in validation["bands"] if b["id"] == band),
        "auc": validation["auc"], "validated_from": validation["from"], "bands": validation["bands"],
        "floors": [{**checked, "price": round(close * math.exp(floor), 2), "pct": round((math.exp(floor) - 1) * 100, 1)}
                   for checked, floor in zip(validation["floors"], floors_of(model, raw))],
        "volatility": {"index": round(index), "level": vol_level(index), "move_pct": percent(vol),
                       "last_two_weeks_pct": percent(actual[-1]), "hit_rate": record["hit_rate"], "within": record["within"],
                       "from": record["from"], "buckets": record["buckets"]},
        "trend": {"state": state, "vs_average_pct": round(distance, 1),
                  "after": record["combos"].get(combo_key(state, index)), "any": record["any"]},
        "technical_weight": round(technical, 3),
        "technical_effect": round(groups["technical"], 2), "trend_effect": round(groups["trend"], 2),
        "factors": [{"id": fid, "group": g, "display": shown[fid], "effect": round(effects[fid], 2),
                     "weight": round(w / sum(weight), 3)} for (fid, g), w in zip(FACTORS, weight)],
    }
