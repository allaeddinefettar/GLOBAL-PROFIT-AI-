"""
TITAN V4 BACKTESTER (Kraken, public data only, no API keys)

Replays the exact V4 entry/exit rules on historical candles:
- same 6-point score, ATR stop/target, fees, slippage, max positions, daily loss limit
- no look-ahead: a signal uses only candles that were closed at that moment
- entry at the close of the signal candle, exits checked on later candles
  (stop first if both levels touched in the same candle)
- compares against RANDOM entries using the same exit rules, to test for real edge

V4.2: presets now 15m / 1h / 4h entry (longer history: ~7.5 / 30 / 120 days),
max ATR raised to 6% for the slower timeframes.

V4.1 changes (based on the first backtest):
- stablecoins / fiat pairs excluded (they cannot move enough to beat costs)
- minimum ATR is cost-aware: the target distance must be at least
  "cost_multiple" times the round-trip cost (fees + slippage)
- tested with two fee levels: 0.10% (optimistic) and 0.25% (closer to Kraken retail)

Kraken only returns the latest 720 candles per timeframe, so each preset
covers a limited period (1m ~12h, 5m ~2.5 days, 15m ~7.5 days).
"""
import bisect
import random
import statistics
import sys
import time
from datetime import datetime, timezone

import ccxt

CONFIG = {
    "quote": "USDT",
    "max_symbols": 15,
    "minimum_quote_volume": 250_000,
    "starting_balance": 1000.0,
    "trade_amount": 25.0,
    "max_positions": 3,
    "fee_percent": 0.10,
    "slippage_percent": 0.05,
    "minimum_score": 4,
    "stop_atr": 1.5,
    "target_atr": 2.2,
    "max_daily_loss": 20.0,
    "minimum_atr_percent": 0.08,
    "maximum_atr_percent": 6.0,
    "random_seeds": 10,
    "cost_multiple": 3.0,
    "fee_scenarios": [0.10, 0.25],
    "exclude_bases": [
        "USDC", "USDG", "DAI", "PYUSD", "TUSD", "USDD", "FDUSD", "USD1",
        "USDE", "EURT", "EURC", "EUR", "GBP", "AUD", "CAD", "CHF", "JPY",
        "USDQ", "RLUSD", "USDR", "AUSD", "USDT",
    ],
}

# (entry timeframe, [two confirmation timeframes])
PRESETS = [
    ("15m", ["1h", "4h"]),    # ~7.5 days
    ("1h", ["4h", "1d"]),     # ~30 days
    ("4h", ["1d", "1w"]),     # ~120 days
]

TF_MS = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000,
    "1h": 3_600_000, "4h": 14_400_000,
    "1d": 86_400_000, "1w": 604_800_000,
}

REPORT = []


def out(line=""):
    print(line, flush=True)
    REPORT.append(str(line))


# ------------------------- INDICATORS -------------------------

def ema(values, period):
    if len(values) < period:
        return None
    value = sum(values[:period]) / period
    alpha = 2.0 / (period + 1)
    for x in values[period:]:
        value = alpha * x + (1.0 - alpha) * value
    return value


def rsi(values, period=14):
    if len(values) < period + 1:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(x, 0.0) for x in changes]
    losses = [max(-x, 0.0) for x in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = ((period - 1) * avg_gain + gains[i]) / period
        avg_loss = ((period - 1) * avg_loss + losses[i]) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    return 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))


def atr(candles, period=14):
    if len(candles) < period + 1:
        return None
    ranges = []
    for i in range(1, len(candles)):
        high, low, prev_close = candles[i][2], candles[i][3], candles[i - 1][4]
        ranges.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return sum(ranges[-period:]) / period


def trend(closed):
    if len(closed) < 30:
        return None
    closes = [c[4] for c in closed]
    fast, slow = ema(closes, 9), ema(closes, 21)
    if fast is None or slow is None:
        return None
    return fast > slow and closes[-1] > fast


# ------------------------- FEATURES ---------------------------

def build_features(candles_by_tf, entry_tf, conf_tfs):
    """Score for every closed entry candle, using only data known at that time."""
    E = candles_by_tf.get(entry_tf, [])
    ems = TF_MS[entry_tf]
    conf = {tf: candles_by_tf.get(tf, []) for tf in conf_tfs}
    conf_close = {tf: [c[0] + TF_MS[tf] for c in conf[tf]] for tf in conf_tfs}
    feats = {}

    for i in range(40, len(E)):
        t_close = E[i][0] + ems
        trends = []
        for tf in conf_tfs:
            k = bisect.bisect_right(conf_close[tf], t_close)
            trends.append(trend(conf[tf][max(0, k - 99):k]))
        if any(x is None for x in trends):
            continue

        window = E[max(0, i - 98):i + 1]
        closes = [c[4] for c in window]
        volumes = [c[5] for c in window]
        price = closes[-1]
        fast, slow = ema(closes, 9), ema(closes, 21)
        strength = rsi(closes)
        vol = atr(window)
        if any(x is None for x in (fast, slow, strength, vol)):
            continue
        if price <= 0 or vol <= 0:
            continue

        avg_volume = sum(volumes[-21:-1]) / 20
        volume_ratio = volumes[-1] / avg_volume if avg_volume > 0 else 0.0
        prior_high = max(c[2] for c in window[-21:-1])
        atr_pct = vol / price * 100.0

        score = 0
        if fast > slow and price > fast:
            score += 1
        if 50 <= strength <= 68:
            score += 1
        if volume_ratio >= 1.3:
            score += 1
        if price > prior_high:
            score += 1
        score += sum(1 for x in trends if x)

        feats[E[i][0]] = {
            "price": price,
            "atr": vol,
            "score": score,
            "volume_ratio": volume_ratio,
            "atr_pct": atr_pct,
        }
    return feats


# ------------------------- SIMULATION -------------------------

def simulate(feats, cmap, ems, qualifies, rng=None):
    cfg = CONFIG
    balance = cfg["starting_balance"]
    positions, trades, daily, last = {}, [], {}, {}
    peak, max_dd = balance, 0.0
    times = sorted({t for s in cmap for t in cmap[s]})

    def close_trade(sym, price, reason, t):
        nonlocal balance
        p = positions.pop(sym)
        execution = price * (1 - cfg["slippage_percent"] / 100)
        revenue = p["qty"] * execution
        exit_fee = revenue * cfg["fee_percent"] / 100
        pnl = revenue - exit_fee - p["cost"] - p["entry_fee"]
        balance += revenue - exit_fee
        return pnl, {"symbol": sym, "pnl": pnl, "reason": reason,
                     "bars": (t - p["entry_t"]) / ems}

    for T in times:
        day = datetime.fromtimestamp(T / 1000, timezone.utc).date().isoformat()

        for sym in list(positions):
            c = cmap[sym].get(T)
            p = positions[sym]
            if not c or T <= p["entry_t"]:
                continue
            if c[3] <= p["stop"]:
                pnl, rec = close_trade(sym, p["stop"], "STOP", T)
            elif c[2] >= p["target"]:
                pnl, rec = close_trade(sym, p["target"], "TARGET", T)
            else:
                continue
            daily[day] = daily.get(day, 0.0) + pnl
            trades.append(rec)

        for sym in cmap:
            c = cmap[sym].get(T)
            if c:
                last[sym] = c[4]

        if daily.get(day, 0.0) > -cfg["max_daily_loss"]:
            cands = []
            for sym, fm in feats.items():
                f = fm.get(T)
                if f and sym not in positions and qualifies(f):
                    key = rng.random() if rng else (f["score"], f["volume_ratio"])
                    cands.append((key, sym, f))
            cands.sort(key=lambda x: x[0], reverse=True)

            for _, sym, f in cands:
                if len(positions) >= cfg["max_positions"]:
                    break
                amount = min(cfg["trade_amount"], balance / (1 + cfg["fee_percent"] / 100))
                if amount < 5:
                    break
                fee = amount * cfg["fee_percent"] / 100
                execution = f["price"] * (1 + cfg["slippage_percent"] / 100)
                stop = execution - cfg["stop_atr"] * f["atr"]
                target = execution + cfg["target_atr"] * f["atr"]
                if stop <= 0 or target <= execution:
                    continue
                positions[sym] = {
                    "qty": amount / execution, "cost": amount, "entry_fee": fee,
                    "stop": stop, "target": target, "entry_t": T,
                }
                balance -= amount + fee

        equity = balance + sum(p["qty"] * last.get(s, 0) for s, p in positions.items())
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak * 100)

    unrealized = 0.0
    for sym in list(positions):
        p = positions[sym]
        px = last.get(sym, 0) * (1 - cfg["slippage_percent"] / 100)
        rev = p["qty"] * px
        unrealized += rev - rev * cfg["fee_percent"] / 100 - p["cost"] - p["entry_fee"]

    return {"trades": trades, "unrealized": unrealized, "open": len(positions),
            "max_dd": max_dd}


def summarize(res):
    t = res["trades"]
    pnls = [x["pnl"] for x in t]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    gross_loss = abs(sum(losses))
    return {
        "n": len(t),
        "win_rate": (len(wins) / len(t) * 100) if t else 0.0,
        "total": sum(pnls),
        "avg": statistics.mean(pnls) if pnls else 0.0,
        "pf": (sum(wins) / gross_loss) if gross_loss > 0 else (float("inf") if wins else 0.0),
        "bars": statistics.mean([x["bars"] for x in t]) if t else 0.0,
        "dd": res["max_dd"],
        "open": res["open"],
        "unrealized": res["unrealized"],
    }


# ------------------------- DATA -------------------------------

def pick_symbols(exchange):
    exchange.load_markets()
    tickers = exchange.fetch_tickers()
    cands = []
    for symbol, m in exchange.markets.items():
        if m.get("spot") is not True or m.get("active") is False:
            continue
        if m.get("quote") != CONFIG["quote"]:
            continue
        base = m.get("base") or ""
        if any(base.endswith(x) for x in ("UP", "DOWN", "BULL", "BEAR")):
            continue
        if base.upper() in CONFIG["exclude_bases"]:
            continue
        qv = (tickers.get(symbol) or {}).get("quoteVolume")
        try:
            qv = float(qv)
        except (TypeError, ValueError):
            continue
        if qv >= CONFIG["minimum_quote_volume"]:
            cands.append((symbol, qv))
    cands.sort(key=lambda x: x[1], reverse=True)
    return [s for s, _ in cands[:CONFIG["max_symbols"]]]


def fetch_all(exchange, symbols, tfs):
    data = {}
    for s in symbols:
        data[s] = {}
        for tf in tfs:
            try:
                candles = exchange.fetch_ohlcv(s, timeframe=tf, limit=720)
                data[s][tf] = candles[:-1]  # drop the still-forming candle
            except Exception as exc:
                print(f"WARN fetch {s} {tf}: {exc}", flush=True)
                data[s][tf] = []
        print(f"fetched {s}", flush=True)
    return data


# ------------------------- REPORT -----------------------------

def min_atr_percent():
    cfg = CONFIG
    round_trip = 2 * cfg["fee_percent"] + 2 * cfg["slippage_percent"]
    needed = cfg["cost_multiple"] * round_trip / cfg["target_atr"]
    return max(cfg["minimum_atr_percent"], needed)


def atr_ok(f):
    return min_atr_percent() <= f["atr_pct"] <= CONFIG["maximum_atr_percent"]


def fmt(x):
    return "inf" if x == float("inf") else f"{x:.2f}"


def run_preset(data, entry_tf, conf_tfs):
    ems = TF_MS[entry_tf]
    feats, cmap, spans = {}, {}, []
    for sym, by_tf in data.items():
        if not by_tf.get(entry_tf):
            continue
        cmap[sym] = {c[0]: c for c in by_tf[entry_tf]}
        spans.append((by_tf[entry_tf][0][0], by_tf[entry_tf][-1][0]))
        feats[sym] = build_features(by_tf, entry_tf, conf_tfs)

    out("=" * 54)
    out(f"PRESET: entry {entry_tf} | confirm {', '.join(conf_tfs)} | "
        f"fee {CONFIG['fee_percent']}% | min ATR {min_atr_percent():.2f}%")
    if not cmap:
        out("No data for this preset.")
        return
    days = (max(b for _, b in spans) - min(a for a, _ in spans)) / 86_400_000
    out(f"Pairs: {len(cmap)} | Period covered: ~{days:.1f} days")

    qual = lambda f: atr_ok(f) and f["score"] >= CONFIG["minimum_score"]
    real = summarize(simulate(feats, cmap, ems, qual))

    ok = sig = 0
    for fm in feats.values():
        for f in fm.values():
            if atr_ok(f):
                ok += 1
                if f["score"] >= CONFIG["minimum_score"]:
                    sig += 1
    p = sig / ok if ok else 0.0

    out(f"Signals (score>={CONFIG['minimum_score']}): {sig} of {ok} candles")
    out(f"Closed trades: {real['n']} | Win rate: {real['win_rate']:.1f}%")
    out(f"Total PnL: {real['total']:+.2f} USDT | Avg/trade: {real['avg']:+.3f}")
    out(f"Profit factor: {fmt(real['pf'])} | Max drawdown: {real['dd']:.2f}%")
    out(f"Avg holding: {real['bars']:.1f} candles | Still open: {real['open']} "
        f"(unrealized {real['unrealized']:+.2f})")

    rand_totals = []
    for seed in range(CONFIG["random_seeds"]):
        rng = random.Random(seed)
        rq = lambda f, rng=rng: atr_ok(f) and rng.random() < p
        rand_totals.append(summarize(simulate(feats, cmap, ems, rq, rng))["total"])
    rmean = statistics.mean(rand_totals)
    out(f"RANDOM entries, same exits ({CONFIG['random_seeds']} runs): "
        f"mean {rmean:+.2f}, range {min(rand_totals):+.2f} to {max(rand_totals):+.2f}")

    if real["n"] < 30:
        verdict = "TOO FEW TRADES to conclude anything."
    elif real["total"] > 0 and real["total"] > max(rand_totals):
        verdict = "Positive and better than random. Promising, but confirm on more data."
    elif real["total"] > 0:
        verdict = "Positive but NOT clearly better than random entries. Likely luck."
    else:
        verdict = "NEGATIVE. No edge shown after fees."
    out(f"Verdict: {verdict}")


def main():
    exchange = ccxt.kraken({"enableRateLimit": True, "timeout": 30000})
    symbols = pick_symbols(exchange)
    out(f"TITAN V4.2 BACKTEST | {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    out(f"Pairs tested ({len(symbols)}): {', '.join(symbols)}")
    out(f"Fee scenarios {CONFIG['fee_scenarios']}% per side | Slippage {CONFIG['slippage_percent']}%")

    tfs = sorted({tf for e, c in PRESETS for tf in [e] + c}, key=TF_MS.get)
    data = fetch_all(exchange, symbols, tfs)

    for fee in CONFIG["fee_scenarios"]:
        CONFIG["fee_percent"] = fee
        for entry_tf, conf_tfs in PRESETS:
            run_preset(data, entry_tf, conf_tfs)

    out("=" * 54)
    out("Note: Kraken gives only 720 candles per timeframe, so results come")
    out("from a short window. Treat them as a first filter, not proof.")

    with open("backtest_report.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(REPORT) + "\n")


if __name__ == "__main__":
    t0 = time.time()
    try:
        main()
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)
    print(f"Done in {time.time() - t0:.0f}s")
