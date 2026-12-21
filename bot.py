"""Robot de trading OKX + Bitget (spot, sans levier).

Règles (validées par l'utilisateur) :
- Perte cumulée max : 2 % des fonds -> tout fermer, arrêt complet, alerte.
- Risque visé par trade : 0,5 % des fonds.
- Stop-loss posé SUR LA PLATEFORME pour chaque position, remonté (trailing) avec le gain.
- Budget de trading : 45 % des fonds (10 % Earn conservé, 45 % réserve USDT).
- Journal CSV de chaque trade.
- MODE=demo par défaut. Le réel exige MODE=live ET LIVE_CONFIRM=OUI.

Aucun gain n'est garanti. Les clés sont lues uniquement dans les variables
d'environnement et ne sont jamais écrites dans un fichier ou un journal.
"""
import csv
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import ccxt

# ---------------------------------------------------------------- réglages
MODE = os.getenv("MODE", "demo").lower()
LIVE = MODE == "live" and os.getenv("LIVE_CONFIRM", "") == "OUI"
SYMBOLS = [s.strip() for s in os.getenv("SYMBOLS", "BTC/USDT,ETH/USDT,SOL/USDT,XRP/USDT").split(",") if s.strip()]
TIMEFRAME = os.getenv("TIMEFRAME", "1h")
LOOP_SECONDS = int(os.getenv("LOOP_SECONDS", "300"))

MAX_TOTAL_LOSS = float(os.getenv("MAX_TOTAL_LOSS", "0.02"))   # 2 %
RISK_PER_TRADE = float(os.getenv("RISK_PER_TRADE", "0.005"))  # 0,5 %
# Période d'essai : risque réduit jusqu'à cette date (ISO, UTC), choisi par l'utilisateur.
START_RISK = float(os.getenv("START_RISK", "0.001"))          # 0,1 %
START_RISK_UNTIL = os.getenv("START_RISK_UNTIL", "")


def current_risk():
    if START_RISK_UNTIL:
        until = datetime.fromisoformat(START_RISK_UNTIL.replace("Z", "+00:00"))
        if datetime.now(timezone.utc) < until:
            return START_RISK
    return RISK_PER_TRADE
MAX_TRADE_RISK = float(os.getenv("MAX_TRADE_RISK", "0.005"))  # plafond si le minimum OKX impose plus
EARN_SHARE = float(os.getenv("EARN_SHARE", "0.10"))            # 10 % gardés en Earn
TRADING_SHARE = float(os.getenv("TRADING_SHARE", "0.45"))     # 45 % des fonds
STOP_ATR = float(os.getenv("STOP_ATR", "2.0"))                # stop initial = 2 ATR
TRAIL_ATR = float(os.getenv("TRAIL_ATR", "2.5"))              # stop suiveur = plus haut - 2,5 ATR

DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
STATE_FILE = DATA_DIR / "state.json"
JOURNAL_FILE = DATA_DIR / "journal.csv"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    stream=sys.stdout)
log = logging.getLogger("robot")


# ---------------------------------------------------------------- plateformes
def make_exchanges():
    exchanges = {}
    specs = {
        "okx": ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE"),
        "bitget": ("BITGET_API_KEY", "BITGET_API_SECRET", "BITGET_API_PASSPHRASE"),
    }
    for name, (k, s, p) in specs.items():
        if not (os.getenv(k) and os.getenv(s) and os.getenv(p)):
            log.warning("%s : clés absentes, plateforme ignorée", name)
            continue
        ex = getattr(ccxt, name)({
            "apiKey": os.environ[k], "secret": os.environ[s], "password": os.environ[p],
            "enableRateLimit": True, "options": {"defaultType": "spot"},
        })
        if not LIVE:
            ex.set_sandbox_mode(True)  # compte démo (argent fictif)
        ex.load_markets()
        if name == "okx":
            # Sécurité : refuser une clé qui a le droit de retrait.
            cfg = ex.privateGetAccountConfig()["data"][0]
            perm = cfg.get("perm", "")
            log.info("okx : droits de la clé = %s", perm)
            if "withdraw" in perm:
                alert("La clé OKX a le droit de RETRAIT : refus de l'utiliser. "
                      "Créez une clé Lecture + Trading seulement.")
                continue
        exchanges[name] = ex
        log.info("%s connecté (%s)", name, "RÉEL" if LIVE else "démo")
    return exchanges


# ---------------------------------------------------------------- état / journal
def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"start_equity": {}, "positions": {}, "halted": False}


def save_state(state):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def journal(row):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    new = not JOURNAL_FILE.exists()
    with JOURNAL_FILE.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", "plateforme", "symbole", "action",
                                          "quantite", "prix", "stop", "pnl_usdt", "note"])
        if new:
            w.writeheader()
        row.setdefault("date", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        w.writerow({k: row.get(k, "") for k in w.fieldnames})
    log.info("JOURNAL %s", row)


STATUS = {"mode": "RÉEL" if LIVE else "DÉMO", "derniere_boucle": None, "fonds_usdt": None,
          "perte_pct": None, "positions": 0, "arret": False}


def start_health_server():
    """Petit serveur web (exigé par Render gratuit, et réveillé par un pinger)."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(STATUS, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        do_HEAD = do_GET

        def log_message(self, *a):
            pass

    port = int(os.getenv("PORT", "10000"))
    threading.Thread(target=HTTPServer(("0.0.0.0", port), H).serve_forever, daemon=True).start()
    log.info("Serveur de santé sur le port %s", port)

    # Render gratuit s'endort après 15 min sans visite : le robot se rend visite
    # lui-même toutes les 5 minutes par son adresse publique.
    url = os.getenv("RENDER_EXTERNAL_URL")
    if url:
        def keep_awake():
            import urllib.request
            while True:
                time.sleep(300)
                try:
                    urllib.request.urlopen(url, timeout=30).read()
                except Exception as e:
                    log.warning("Réveil : visite de %s impossible (%s)", url, e)
        threading.Thread(target=keep_awake, daemon=True).start()


def alert(msg):
    # Point d'extension : e-mail / Telegram plus tard. Pour l'instant : logs.
    log.error("ALERTE : %s", msg)


# ---------------------------------------------------------------- calculs
def equity_usdt(ex):
    """Valeur totale du compte de trading en USDT."""
    bal = ex.fetch_balance()
    total = 0.0
    for asset, qty in (bal.get("total") or {}).items():
        if not qty:
            continue
        if asset in ("USDT", "USDC"):
            total += qty
            continue
        sym = f"{asset}/USDT"
        if sym in ex.markets:
            try:
                total += qty * ex.fetch_ticker(sym)["last"]
            except Exception:  # actif sans prix : ignoré
                pass
    return total


def ema(values, n):
    k = 2 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def atr(ohlcv, n=14):
    trs = []
    for i in range(1, len(ohlcv)):
        h, l, pc = ohlcv[i][2], ohlcv[i][3], ohlcv[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-n:]) / n


def entry_signal(ohlcv):
    """Suivi de tendance simple : EMA20 > EMA50 et clôture qui repasse au-dessus de l'EMA20."""
    closes = [c[4] for c in ohlcv]
    e20, e50 = ema(closes, 20), ema(closes, 50)
    return e20[-1] > e50[-1] and closes[-2] <= e20[-2] and closes[-1] > e20[-1]


# ---------------------------------------------------------------- ordres
def place_stop(ex, symbol, amount, stop_price):
    amount = float(ex.amount_to_precision(symbol, amount))
    stop_price = float(ex.price_to_precision(symbol, stop_price))
    order = ex.create_order(symbol, "market", "sell", amount, None,
                            {"triggerPrice": stop_price})
    return order["id"], stop_price


def cancel_stop(ex, symbol, order_id):
    try:
        ex.cancel_order(order_id, symbol, {"trigger": True})
    except ccxt.OrderNotFound:
        pass


def close_position(ex, name, symbol, pos, reason):
    cancel_stop(ex, symbol, pos["stop_id"])
    base = symbol.split("/")[0]
    free = ex.fetch_balance().get("free", {}).get(base, 0) or 0
    qty = min(free, pos["amount"])
    price = ex.fetch_ticker(symbol)["last"]
    if qty > 0:
        ex.create_order(symbol, "market", "sell", float(ex.amount_to_precision(symbol, qty)))
    journal({"plateforme": name, "symbole": symbol, "action": "VENTE", "quantite": qty,
             "prix": price, "pnl_usdt": round((price - pos["entry"]) * qty, 2), "note": reason})


def journal_missed_stops(name, ex, hours=6):
    """Au redémarrage : journalise les stops déclenchés par OKX pendant la pause."""
    since = ex.milliseconds() - hours * 3600 * 1000
    for symbol in SYMBOLS:
        if symbol not in ex.markets:
            continue
        try:
            time.sleep(1)
            orders = ex.fetch_closed_orders(symbol, since, None, {"trigger": True})
        except Exception as e:
            log.warning("%s %s : historique des stops illisible (%s)", name, symbol, e)
            continue
        for o in orders:
            if o.get("side") != "sell" or o.get("status") not in ("closed", "filled"):
                continue
            stop = o.get("triggerPrice") or o.get("stopPrice")
            journal({"plateforme": name, "symbole": symbol, "action": "STOP TOUCHÉ (pendant la pause)",
                     "quantite": o.get("filled") or o.get("amount"), "prix": o.get("average") or stop,
                     "stop": stop, "note": f"ordre {o.get('id')} le {o.get('datetime')}"})


def recover_positions(name, ex, state):
    """Disque effacé au redémarrage (Render gratuit) : on retrouve les positions
    grâce aux ordres stop encore posés sur la plateforme."""
    for symbol in SYMBOLS:
        key = f"{name}:{symbol}"
        if symbol not in ex.markets or key in state["positions"]:
            continue
        try:
            orders = ex.fetch_open_orders(symbol, None, None, {"trigger": True})
        except Exception as e:
            log.warning("%s %s : lecture des stops impossible (%s)", name, symbol, e)
            continue
        for o in orders:
            stop = o.get("triggerPrice") or o.get("stopPrice")
            if o.get("side") == "sell" and stop:
                price = ex.fetch_ticker(symbol)["last"]
                state["positions"][key] = {"symbol": symbol, "amount": o["amount"],
                                           "entry": price, "stop": stop, "stop_id": o["id"],
                                           "high": price, "recupere": True}
                log.info("%s %s : position retrouvée (stop %s)", name, symbol, stop)
                break


def value_usdt(ex, totals):
    v = 0.0
    for asset, qty in totals.items():
        if not qty:
            continue
        if asset in ("USDT", "USDC"):
            v += qty
        elif f"{asset}/USDT" in ex.markets:
            try:
                v += qty * ex.fetch_ticker(f"{asset}/USDT")["last"]
            except Exception:
                pass
    return v


def okx_rebalance(ex, earn, e_val, total):
    """Petit compte presque tout en Earn : on sort de l'Earn ce qui dépasse 10 %
    des fonds, on le ramène sur le compte Trading et on le vend en USDT."""
    keep_ratio = min(1.0, total * EARN_SHARE / e_val) if e_val else 1.0
    redeemed = {}
    for ccy, amt in earn.items():
        qty = amt * (1 - keep_ratio)
        if qty <= 0:
            continue
        try:
            ex.privatePostFinanceSavingsPurchaseRedempt(
                {"ccy": ccy, "amt": ex.decimal_to_precision(qty, 0, 8), "side": "redempt"})
            redeemed[ccy] = qty
            log.info("okx : Earn -> Financement : %s %s", qty, ccy)
        except Exception as e:
            log.warning("okx : sortie d'Earn impossible pour %s (%s: %s)", ccy, type(e).__name__, e)
    if redeemed:
        time.sleep(5)
    funding = (ex.fetch_balance({"type": "funding"}).get("free") or {})
    for ccy, qty in funding.items():
        if qty:
            try:
                ex.transfer(ccy, qty, "funding", "trading")
            except Exception as e:
                log.warning("okx : transfert %s impossible (%s)", ccy, e)
    time.sleep(2)
    bal = (ex.fetch_balance().get("free") or {})
    for ccy, qty in bal.items():
        sym = f"{ccy}/USDT"
        if ccy == "USDT" or not qty or sym not in ex.markets:
            continue
        min_amt = ((ex.markets[sym].get("limits") or {}).get("amount") or {}).get("min") or 0
        if qty < min_amt:
            continue
        try:
            q = float(ex.amount_to_precision(sym, qty))
            ex.create_order(sym, "market", "sell", q)
            journal({"plateforme": "okx", "symbole": sym, "action": "CONVERSION EN USDT",
                     "quantite": q, "note": "rééquilibrage : 10 % Earn, reste en USDT"})
        except Exception as e:
            log.warning("okx : vente de %s impossible (%s)", sym, e)
    time.sleep(2)


def okx_allocate(ex):
    """Répartition voulue par l'utilisateur : 10 % Earn, 45 % réserve USDT,
    45 % fonds de trading. On ne déplace que des USDT du compte Financement vers
    le compte Trading, et seulement si le compte Trading est (presque) vide :
    jamais deux fois."""
    if os.getenv("AUTO_TRANSFER", "OUI") != "OUI":
        return
    try:
        funding = {k: v for k, v in (ex.fetch_balance({"type": "funding"}).get("total") or {}).items() if v}
        trading = {k: v for k, v in (ex.fetch_balance().get("total") or {}).items() if v}
        earn = {}
        try:
            for r in ex.privateGetFinanceSavingsBalance().get("data", []):
                earn[r["ccy"]] = earn.get(r["ccy"], 0) + float(r.get("amt") or 0)
        except Exception as e:
            log.info("okx : solde Earn illisible avec cette clé (%s)", type(e).__name__)
        f_val, t_val, e_val = value_usdt(ex, funding), value_usdt(ex, trading), value_usdt(ex, earn)
        total = f_val + t_val + e_val
        log.info("okx : Financement %s (%.2f USDT) | Trading %s (%.2f USDT) | Earn %s (%.2f USDT) | total %.2f USDT",
                 funding, f_val, trading, t_val, earn, e_val, total)
        trading_usdt = trading.get("USDT", 0)
        if total > 0 and trading_usdt < 1 and e_val > total * EARN_SHARE * 1.5:
            okx_rebalance(ex, earn, e_val, total)
            return
        target = total * TRADING_SHARE
        if total <= 0 or t_val >= 0.05 * target:
            log.info("okx : pas de transfert (compte Trading déjà alimenté ou fonds nuls)")
            return
        usdt_free = (ex.fetch_balance({"type": "funding"}).get("free") or {}).get("USDT", 0) or 0
        amount = round(min(target - t_val, usdt_free), 2)
        if amount < 1:
            log.warning("okx : pas assez d'USDT libres sur Financement (%.2f) pour alimenter le Trading "
                        "(objectif %.2f USDT). Conversion en USDT nécessaire.", usdt_free, target)
            return
        ex.transfer("USDT", amount, "funding", "trading")
        journal({"plateforme": "okx", "symbole": "USDT", "action": "TRANSFERT Financement->Trading",
                 "quantite": amount, "note": f"objectif {target:.2f} USDT = {TRADING_SHARE:.0%} des fonds"})
        time.sleep(2)
    except Exception as e:
        alert(f"okx : transfert vers le compte Trading impossible ({type(e).__name__}: {e})")


# ---------------------------------------------------------------- boucle
def check_kill_switch(exchanges, state):
    start = sum(state["start_equity"].get(n, 0) for n in exchanges)
    now = sum(equity_usdt(ex) for ex in exchanges.values())
    loss = (start - now) / start if start else 0
    log.info("Fonds : départ %.2f USDT, actuel %.2f USDT, perte %.2f %%", start, now, loss * 100)
    STATUS.update(fonds_usdt=round(now, 2), perte_pct=round(loss * 100, 2),
                  positions=len(state["positions"]),
                  derniere_boucle=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if loss >= MAX_TOTAL_LOSS:
        alert(f"Perte cumulée {loss:.2%} >= {MAX_TOTAL_LOSS:.0%} : fermeture de tout et arrêt.")
        for name, ex in exchanges.items():
            for key, pos in list(state["positions"].items()):
                if key.startswith(name + ":"):
                    close_position(ex, name, pos["symbol"], pos, "ARRÊT 2 %")
                    state["positions"].pop(key)
        state["halted"] = True
        STATUS["arret"] = True
        save_state(state)
        return True
    return False


def manage(name, ex, state):
    for symbol in SYMBOLS:
        if symbol not in ex.markets:
            continue
        key = f"{name}:{symbol}"
        time.sleep(1)  # ménage la limite de requêtes d'OKX
        try:
            ohlcv = ex.fetch_ohlcv(symbol, TIMEFRAME, limit=200)
        except ccxt.RateLimitExceeded:
            log.warning("%s %s : limite de requêtes OKX, symbole repris au tour suivant", name, symbol)
            time.sleep(5)
            continue
        price, a = ohlcv[-1][4], atr(ohlcv)
        pos = state["positions"].get(key)

        if pos:
            # Le stop a-t-il été déclenché sur la plateforme ?
            try:
                st = ex.fetch_order(pos["stop_id"], symbol, {"trigger": True})
                triggered = st.get("status") in ("closed", "canceled")
            except ccxt.OrderNotFound:
                triggered = True
            if triggered:
                journal({"plateforme": name, "symbole": symbol, "action": "STOP TOUCHÉ",
                         "quantite": pos["amount"], "prix": pos["stop"],
                         "pnl_usdt": round((pos["stop"] - pos["entry"]) * pos["amount"], 2)})
                state["positions"].pop(key)
                continue
            # Stop suiveur : ne fait que monter.
            pos["high"] = max(pos["high"], price)
            new_stop = pos["high"] - TRAIL_ATR * a
            if new_stop > pos["stop"] * 1.002:
                cancel_stop(ex, symbol, pos["stop_id"])
                pos["stop_id"], pos["stop"] = place_stop(ex, symbol, pos["amount"], new_stop)
                journal({"plateforme": name, "symbole": symbol, "action": "STOP REMONTÉ",
                         "quantite": pos["amount"], "prix": price, "stop": pos["stop"]})
            continue

        if not entry_signal(ohlcv):
            continue
        eq = equity_usdt(ex)
        stop = price - STOP_ATR * a
        risk_usdt = eq * current_risk()
        amount = risk_usdt / (price - stop)
        # Ne jamais dépasser le budget de trading ni l'USDT disponible.
        used = sum(p["amount"] * p["entry"] for k, p in state["positions"].items()
                   if k.startswith(name + ":"))
        budget = eq * TRADING_SHARE - used
        usdt_free = ex.fetch_balance().get("free", {}).get("USDT", 0) or 0
        amount = min(amount, budget / price, usdt_free * 0.98 / price)
        limits = ex.markets[symbol].get("limits", {}) or {}
        min_amt = (limits.get("amount") or {}).get("min") or 0
        min_cost = (limits.get("cost") or {}).get("min") or 0
        floor = max(min_amt, (min_cost / price) if min_cost else 0) * 1.03  # marge frais
        if 0 < amount < floor:
            # Petit capital : on prend la plus petite taille acceptée par OKX,
            # si le risque réel reste sous le plafond.
            real_risk = floor * (price - stop) / eq if eq else 1
            room = min(budget / price, usdt_free * 0.98 / price)
            if real_risk <= MAX_TRADE_RISK and floor <= room:
                log.info("%s %s : taille minimale OKX, risque réel %.2f %%", name, symbol, real_risk * 100)
                amount, risk_usdt = floor, floor * (price - stop)
            else:
                log.info("%s %s : signal ignoré (minimum OKX => risque %.2f %% ou budget insuffisant)",
                         name, symbol, real_risk * 100)
                continue
        amount = float(ex.amount_to_precision(symbol, amount)) if amount > 0 else 0
        if amount <= 0:
            log.info("%s %s : signal mais montant nul, ignoré", name, symbol)
            continue
        # Prix fourni : OKX convertit alors le montant en coût USDT pour l'achat au marché.
        order = ex.create_order(symbol, "market", "buy", amount, price)
        fill = order.get("average") or price
        # Les frais sont prélevés en crypto sur un achat spot : on protège ce qu'on détient vraiment.
        time.sleep(2)
        held = ex.fetch_balance().get("free", {}).get(symbol.split("/")[0], 0) or 0
        amount = float(ex.amount_to_precision(symbol, min(amount, held))) if held else amount
        stop_id, stop = place_stop(ex, symbol, amount, fill - STOP_ATR * a)
        state["positions"][key] = {"symbol": symbol, "amount": amount, "entry": fill,
                                   "stop": stop, "stop_id": stop_id, "high": fill}
        journal({"plateforme": name, "symbole": symbol, "action": "ACHAT", "quantite": amount,
                 "prix": fill, "stop": stop, "note": f"risque {risk_usdt:.2f} USDT"})


def main():
    log.info("Démarrage, mode %s", "RÉEL" if LIVE else "DÉMO")
    start_health_server()
    if MODE == "live" and not LIVE:
        log.error("MODE=live sans LIVE_CONFIRM=OUI : refus de démarrer en réel.")
        sys.exit(1)
    state = load_state()
    if state.get("halted") or os.getenv("HALTED") == "OUI":
        STATUS["arret"] = True
        alert("Robot à l'arrêt (limite de 2 % atteinte). Aucune action.")
        while True:  # reste en ligne pour afficher l'état, sans trader
            time.sleep(3600)
    exchanges = make_exchanges()
    if not exchanges:
        STATUS["attente"] = "clés API à saisir dans Render > Environment"
        log.error("Aucune plateforme configurée : en attente des clés.")
        while True:
            time.sleep(3600)
    if "okx" in exchanges:
        okx_allocate(exchanges["okx"])
    for name, ex in exchanges.items():
        env_start = os.getenv(f"START_EQUITY_{name.upper()}")
        depart = Path(__file__).with_name("depart.json")
        if not env_start and depart.exists():
            env_start = json.loads(depart.read_text()).get(name)
        if env_start:
            state["start_equity"][name] = float(env_start)
        elif name not in state["start_equity"]:
            state["start_equity"][name] = equity_usdt(ex)
            log.warning("%s : fonds de départ = %.2f USDT. À enregistrer dans "
                        "START_EQUITY_%s pour que la limite de 2 %% survive aux redémarrages.",
                        name, state["start_equity"][name], name.upper())
        journal_missed_stops(name, ex)
        recover_positions(name, ex, state)
    save_state(state)

    while True:
        try:
            if check_kill_switch(exchanges, state):
                while True:  # arrêt complet : plus aucun ordre
                    time.sleep(3600)
            for name, ex in exchanges.items():
                manage(name, ex, state)
            save_state(state)
        except Exception as e:  # on continue, les stops restent sur la plateforme
            log.exception("Erreur dans la boucle : %s", e)
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    main()
