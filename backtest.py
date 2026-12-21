"""Test de stratégies sur l'historique OKX (frais et tailles minimales inclus).

Usage : python backtest.py data.json
data.json : {"BTC-USDT|1H": [[ts, o, h, l, c, vol], ...], "BTC-USDT|4H": [...], ...}
"""
import json
import sys
from datetime import datetime, timezone

FEE = 0.001          # 0,1 % par ordre (taker spot OKX)
MIN_SIZE = {"BTC-USDT": 0.00001, "ETH-USDT": 0.0001}
START = 6.35


def ema(v, n):
    k, out = 2 / (n + 1), [v[0]]
    for x in v[1:]:
        out.append(x * k + out[-1] * (1 - k))
    return out


def atr_series(c, n=14):
    tr = [c[0][2] - c[0][3]]
    for i in range(1, len(c)):
        h, l, pc = c[i][2], c[i][3], c[i - 1][4]
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
    out, s = [], 0.0
    for i, t in enumerate(tr):
        s += t
        if i >= n:
            s -= tr[i - n]
        out.append(s / min(i + 1, n))
    return out


def adx_series(c, n=14):
    pdm, ndm, tr = [0.0], [0.0], [c[0][2] - c[0][3]]
    for i in range(1, len(c)):
        up, dn = c[i][2] - c[i - 1][2], c[i - 1][3] - c[i][3]
        pdm.append(up if up > dn and up > 0 else 0.0)
        ndm.append(dn if dn > up and dn > 0 else 0.0)
        h, l, pc = c[i][2], c[i][3], c[i - 1][4]
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
    a = 1 / n
    sp = sn = st = 0.0
    dx, out = [], []
    for i in range(len(c)):
        sp, sn, st = sp + a * (pdm[i] - sp), sn + a * (ndm[i] - sn), st + a * (tr[i] - st)
        if st == 0:
            dx.append(0.0)
        else:
            pdi, ndi = sp / st, sn / st
            dx.append(abs(pdi - ndi) / (pdi + ndi) * 100 if pdi + ndi else 0.0)
    s = 0.0
    for x in dx:
        s += a * (x - s)
        out.append(s)
    return out


def prepare(data, inst):
    h1, h4 = data[f"{inst}|1H"], data[f"{inst}|4H"]
    c1 = [r[4] for r in h1]
    c4 = [r[4] for r in h4]
    ind = {
        "e20": ema(c1, 20), "e50": ema(c1, 50), "atr": atr_series(h1), "adx": adx_series(h1),
        "e20_4": ema(c4, 20), "e50_4": ema(c4, 50),
    }
    # index de la dernière bougie 4 h CLÔTURÉE pour chaque bougie 1 h
    j, map4 = -1, []
    for r in h1:
        while j + 1 < len(h4) and h4[j + 1][0] + 4 * 3600_000 <= r[0] + 3600_000:
            j += 1
        map4.append(j)
    ind["map4"] = map4
    ind["c4"] = c4
    return h1, ind


def signal(p, h1, ind, i):
    c = h1[i][4]
    e20, e50 = ind["e20"], ind["e50"]
    base = e20[i] > e50[i] and h1[i - 1][4] <= e20[i - 1] and c > e20[i]
    if not base:
        return False
    if p.get("f4h"):
        j = ind["map4"][i]
        if j < 51:
            return False
        if not (ind["e20_4"][j] > ind["e50_4"][j] and ind["c4"][j] > ind["e50_4"][j]):
            return False
    if p.get("adx") and ind["adx"][i] < p["adx"]:
        return False
    if p.get("volmax"):
        if ind["atr"][i] / c > p["volmax"]:
            return False
    return True


def run(data, p, t0=None, t1=None):
    insts = p.get("insts", ["BTC-USDT", "ETH-USDT"])
    prep = {k: prepare(data, k) for k in insts}
    times = sorted({r[0] for k in insts for r in prep[k][0]})
    idx = {k: {r[0]: n for n, r in enumerate(prep[k][0])} for k in insts}
    cash, pos = START, {}
    trades, peak, mdd = [], START, 0.0
    month, month_start, halted = None, START, False

    def equity(t):
        v = cash
        for k, ps in pos.items():
            n = idx[k].get(t)
            px = prep[k][0][n][4] if n is not None else ps["entry"]
            v += ps["qty"] * px
        return v

    for t in times:
        if t0 and t < t0 or t1 and t >= t1:
            continue
        m = datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m")
        if m != month:
            month, month_start, halted = m, equity(t), False
        for k in insts:
            n = idx[k].get(t)
            if n is None or n < 60:
                continue
            h1, ind = prep[k]
            o, h, l, c = h1[n][1:5]
            ps = pos.get(k)
            if ps:
                if l <= ps["stop"]:
                    px = min(o, ps["stop"])
                    cash += ps["qty"] * px * (1 - FEE)
                    trades.append(ps["qty"] * px * (1 - FEE) - ps["cost"])
                    del pos[k]
                else:
                    ps["high"] = max(ps["high"], h)
                    ps["stop"] = max(ps["stop"], ps["high"] - p["trail"] * ind["atr"][n])
                continue
            if halted or not signal(p, h1, ind, n) or n + 1 >= len(h1):
                continue
            eq = equity(t)
            entry = h1[n + 1][1]
            stop = entry - p["stop"] * ind["atr"][n]
            if stop <= 0:
                continue
            qty = eq * p["risk"] / (entry - stop)
            floor = MIN_SIZE[k] * 1.03
            if qty < floor:
                if floor * (entry - stop) / eq > p["maxrisk"]:
                    continue
                qty = floor
            used = sum(x["cost"] for x in pos.values())
            if qty * entry > eq * 0.45 - used or qty * entry * (1 + FEE) > cash:
                continue
            cost = qty * entry * (1 + FEE)
            cash -= cost
            pos[k] = {"qty": qty * (1 - FEE), "entry": entry, "stop": stop, "high": entry, "cost": cost}
        eq = equity(t)
        if (month_start - eq) / month_start >= 0.02 and not halted:
            for k, ps in list(pos.items()):
                n = idx[k].get(t)
                px = prep[k][0][n][4]
                cash += ps["qty"] * px * (1 - FEE)
                trades.append(ps["qty"] * px * (1 - FEE) - ps["cost"])
                del pos[k]
            halted = True
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak)
    last = times[-1] if not t1 else min(t1, times[-1])
    fin = equity(last)
    wins = sum(1 for x in trades if x > 0)
    return {"rendement_%": round((fin / START - 1) * 100, 2), "baisse_max_%": round(mdd * 100, 2),
            "trades": len(trades), "gagnants_%": round(100 * wins / len(trades), 1) if trades else 0}


V1 = {"stop": 2.0, "trail": 2.5, "risk": 0.005, "maxrisk": 0.005}

if __name__ == "__main__":
    data = json.load(open(sys.argv[1]))
    data = {k.replace("BTC/USDT", "BTC-USDT"): v for k, v in data.items()}
    ts = [r[0] for r in data["BTC-USDT|1H"]]
    mid = ts[len(ts) // 2]
    variants = {"V1 actuelle": V1}
    for st in (2.0, 3.0, 4.0):
        for tr in (2.5, 3.0, 4.0):
            for adx in (0, 20, 25):
                for vm in (0, 0.02):
                    name = f"4h stop{st} trail{tr} adx{adx} volmax{vm}"
                    variants[name] = {"stop": st, "trail": tr, "risk": 0.005, "maxrisk": 0.005,
                                      "f4h": True, "adx": adx, "volmax": vm}
    res = []
    for name, p in variants.items():
        a, b, full = run(data, p, t1=mid), run(data, p, t0=mid), run(data, p)
        res.append((name, a, b, full))
    res.sort(key=lambda r: (max(r[1]["baisse_max_%"], r[2]["baisse_max_%"]), -r[3]["rendement_%"]))
    for name, a, b, full in [r for r in res if r[0] == "V1 actuelle"] + res[:15]:
        print(f"{name:40s} | 1re moitié {a} | 2e moitié {b} | total {full}")
