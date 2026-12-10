#!/usr/bin/env python3
"""
aktier — pris-hämtare (Avanza + Frankfurter, ingen Yahoo).

Aktier  -> Avanza market-guide/stock/{id}/quote (kurs) + price-chart/stock/{id} (historik)
Fonder  -> Avanza fund-reference/reference/{id} (NAV) + fund-guide/chart (historik)
Valuta  -> Frankfurter (ECB-dagskurser, ingen nyckel)
Skriver till Supabase-schemat 'aktier': prices, quotes, fx_rates.

Miljövariabler (kan ligga i .env bredvid scriptet):
  SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, BACKFILL (true=~1 års historik för alla)

Instrument/valutapar med färre än MIN_HISTORY rader (t.ex. en nyinlagd aktie)
får ~1 års historik automatiskt även när BACKFILL=false.
"""
import os
import time
import datetime as dt
import requests


def _load_dotenv(path):
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


_load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SERVICE_KEY  = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
SCHEMA       = "aktier"
BACKFILL     = os.environ.get("BACKFILL", "false").lower() == "true"

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"}

AV_STOCK      = "https://www.avanza.se/_api/market-guide/stock/{id}/quote"
AV_STOCK_CH   = "https://www.avanza.se/_api/price-chart/stock/{id}"
AV_FUND       = "https://www.avanza.se/_api/fund-reference/reference/{id}"
AV_FUND_CH    = "https://www.avanza.se/_api/fund-guide/chart/{id}/{period}"
AV_INDEX      = "https://www.avanza.se/_api/market-index/{id}"
FRANKFURTER   = "https://api.frankfurter.app"

# Marknadsindex som visas i appens header + används som proxy för fond-uppskattning
INDEXES = [("18988", "OMX Stockholm PI"), ("155458", "Dow Jones U.S. Index")]

STOCK_PERIOD  = "one_year"       # för historik-backfill (aktier)
FUND_PERIOD   = "one_year"
PAUSE         = 0.3
# Har ett instrument/valutapar färre rader än så här hämtas ~1 års historik
# automatiskt (t.ex. när en ny aktie läggs in). 200 = vad analysen (SMA200) kräver.
MIN_HISTORY   = 200
NOW_ISO       = dt.datetime.now(dt.timezone.utc).isoformat()  # när kurserna hämtades


def utc_date(ms_or_s, is_ms=True):
    ts = ms_or_s / 1000 if is_ms else ms_or_s
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date().isoformat()


# ----------------------------- Supabase ---------------------------------
def sb_headers(write=False):
    h = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"}
    if write:
        h["Content-Type"]    = "application/json"
        h["Content-Profile"] = SCHEMA
        h["Prefer"]          = "resolution=merge-duplicates,return=minimal"
    else:
        h["Accept-Profile"]  = SCHEMA
    return h


def sb_get(table, params):
    r = requests.get(f"{SUPABASE_URL}/rest/v1/{table}",
                     headers=sb_headers(), params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def sb_count(table, params):
    """Antal rader som matchar filtret (via PostgREST Content-Range)."""
    h = sb_headers()
    h["Prefer"] = "count=exact"
    r = requests.get(f"{SUPABASE_URL}/rest/v1/{table}",
                     headers=h, params={**params, "limit": "1"}, timeout=30)
    r.raise_for_status()
    total = (r.headers.get("Content-Range") or "*/0").split("/")[-1]
    return int(total) if total.isdigit() else 0


def needs_backfill(table, params):
    """True om historiken är för kort (t.ex. nytillagd aktie/valuta)."""
    if BACKFILL:
        return True
    try:
        return sb_count(table, params) < MIN_HISTORY
    except Exception as e:
        print(f"  ! kunde inte räkna historik i {table}: {e}")
        return False


def sb_upsert(table, rows, on_conflict):
    if not rows:
        return
    for i in range(0, len(rows), 500):
        chunk = rows[i:i + 500]
        r = requests.post(f"{SUPABASE_URL}/rest/v1/{table}",
                          headers=sb_headers(write=True),
                          params={"on_conflict": on_conflict},
                          json=chunk, timeout=60)
        if r.status_code >= 300:
            print(f"  ! upsert {table} misslyckades {r.status_code}: {r.text[:300]}")
            r.raise_for_status()


# ----------------------------- Teknisk analys --------------------------
def sma(closes, n):
    return sum(closes[-n:]) / n

def wilder_rsi(closes, period=14):
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


# ----------------------------- Avanza: aktier ----------------------------
def avanza_stock_quote(oid):
    r = requests.get(AV_STOCK.format(id=oid), headers=UA, timeout=30)
    r.raise_for_status()
    # /quote svarar med kursfälten direkt på toppnivå (gamla /stock/{id} hade
    # dem under "quote" men togs bort av Avanza 2026-12-10).
    q = r.json() or {}
    last = q.get("last")
    change = q.get("change")
    chg = q.get("changePercent")
    prev = None
    if last is not None and change is not None:
        prev = round(last - change, 4)
    elif last is not None and chg is not None:
        prev = round(last / (1 + chg / 100.0), 4)
    return last, prev


def avanza_stock_hist(oid):
    try:
        r = requests.get(AV_STOCK_CH.format(id=oid), headers=UA,
                         params={"timePeriod": STOCK_PERIOD}, timeout=30)
        r.raise_for_status()
        ohlc = r.json().get("ohlc") or []
    except Exception as e:
        print(f"  ! aktiehistorik {oid}: {e}")
        return []
    out = []
    for p in ohlc:
        c = p.get("close")
        t = p.get("timestamp")
        if c is None or t is None:
            continue
        out.append((utc_date(t), round(float(c), 4)))
    return out


# ----------------------------- Avanza: fonder ----------------------------
def avanza_nav(oid):
    r = requests.get(AV_FUND.format(id=oid), headers=UA, timeout=30)
    r.raise_for_status()
    j = r.json()
    return j.get("nav"), (j.get("navDate") or "")[:10]


def avanza_fund_hist(oid, nav_now):
    try:
        r = requests.get(AV_FUND_CH.format(id=oid, period=FUND_PERIOD),
                         headers=UA, timeout=30)
        r.raise_for_status()
        serie = r.json().get("dataSerie") or []
    except Exception as e:
        print(f"  ! fondhistorik {oid}: {e}")
        return []
    if not serie or nav_now is None:
        return []
    y_last = serie[-1].get("y", 0.0)
    base = nav_now / (1 + y_last / 100.0)
    out = []
    for p in serie:
        if p.get("y") is None:
            continue
        out.append((utc_date(p["x"]), round(base * (1 + p["y"] / 100.0), 4)))
    return out


# ----------------------------- Avanza: index -----------------------------
def avanza_index(oid):
    r = requests.get(AV_INDEX.format(id=oid), headers=UA, timeout=30)
    r.raise_for_status()
    j = r.json()
    q = j.get("quote") or {}
    return j.get("name"), q.get("last"), q.get("changePercent")


# ----------------------------- Frankfurter (FX) --------------------------
def fx_latest(ccy):
    r = requests.get(f"{FRANKFURTER}/latest", params={"from": ccy, "to": "SEK"}, timeout=30)
    r.raise_for_status()
    return r.json().get("rates", {}).get("SEK")


def fx_hist(ccy, start):
    r = requests.get(f"{FRANKFURTER}/{start}..", params={"from": ccy, "to": "SEK"}, timeout=30)
    r.raise_for_status()
    rates = r.json().get("rates", {})
    return [(d, v.get("SEK")) for d, v in sorted(rates.items()) if v.get("SEK") is not None]


# ----------------------------- Main --------------------------------------
def main():
    print(f"BACKFILL={BACKFILL}")
    instruments = sb_get("instruments", {
        "select": "id,name,type,currency,price_source,yahoo_ticker,avanza_orderbook_id"
    })
    print(f"{len(instruments)} instrument.")

    prices, quotes = [], []
    currencies = set()

    for ins in instruments:
        currencies.add(ins["currency"])
        oid = ins.get("avanza_orderbook_id")
        try:
            if ins["type"] in ("aktie", "fond"):
                backfill = needs_backfill("prices", {"instrument_id": f"eq.{ins['id']}"})
                if backfill and not BACKFILL:
                    print(f"  {ins['name']}: för lite historik — hämtar ~1 år")

            if ins["type"] == "aktie":
                if not oid:
                    print(f"  ! {ins['name']}: saknar avanza_orderbook_id — hoppar")
                    continue
                last, prev = avanza_stock_quote(oid)
                today = dt.date.today().isoformat()
                if last is not None:
                    quotes.append({"instrument_id": ins["id"], "price": last,
                                   "prev_close": prev, "as_of": NOW_ISO})
                    prices.append({"instrument_id": ins["id"], "date": today, "close": last})
                if backfill:
                    for d, c in avanza_stock_hist(oid):
                        prices.append({"instrument_id": ins["id"], "date": d, "close": c})
                print(f"  {ins['name']}: {last}")

            elif ins["type"] == "fond":
                nav, navdate = avanza_nav(oid)
                hist = avanza_fund_hist(oid, nav) if backfill else []
                prev = None
                earlier = [c for (dd, c) in hist if dd < navdate]
                if earlier:
                    prev = earlier[-1]
                if nav is not None and navdate:
                    prices.append({"instrument_id": ins["id"], "date": navdate, "close": nav})
                    for d, c in hist:
                        prices.append({"instrument_id": ins["id"], "date": d, "close": c})
                    quotes.append({"instrument_id": ins["id"], "price": nav,
                                   "prev_close": prev, "as_of": NOW_ISO})
                    print(f"  {ins['name']}: NAV {nav} ({navdate})")
            time.sleep(PAUSE)
        except Exception as e:
            print(f"  ! {ins['name']} misslyckades: {e}")

    dedup = {(p["instrument_id"], p["date"]): p for p in prices}
    prices = list(dedup.values())
    sb_upsert("prices", prices, "instrument_id,date")
    sb_upsert("quotes", quotes, "instrument_id")
    print(f"Skrev {len(prices)} priser, {len(quotes)} quotes.")

    # ---- FX via Frankfurter ----
    fx = []
    start = (dt.date.today() - dt.timedelta(days=370)).isoformat()
    for ccy in sorted(currencies):
        if ccy == "SEK":
            continue
        try:
            pair = f"{ccy}SEK"
            if needs_backfill("fx_rates", {"pair": f"eq.{pair}"}):
                if not BACKFILL:
                    print(f"  FX {pair}: för lite historik — hämtar ~1 år")
                for d, rate in fx_hist(ccy, start):
                    fx.append({"pair": pair, "date": d, "rate": round(float(rate), 6)})
            latest = fx_latest(ccy)
            if latest is not None:
                fx.append({"pair": pair, "date": dt.date.today().isoformat(),
                           "rate": round(float(latest), 6)})
            print(f"  FX {pair}: {latest}")
            time.sleep(PAUSE)
        except Exception as e:
            print(f"  ! FX {ccy} misslyckades: {e}")

    dedup = {(f["pair"], f["date"]): f for f in fx}
    fx = list(dedup.values())
    sb_upsert("fx_rates", fx, "pair,date")
    print(f"Skrev {len(fx)} FX-rader. Klart.")

    # ---- Marknadsindex (OMXSPI m.fl.) ----
    idx_rows = []
    for oid, fallback in INDEXES:
        try:
            name, last, chg = avanza_index(oid)
            if last is not None:
                idx_rows.append({"id": oid, "name": name or fallback,
                                 "price": last, "change_pct": chg, "as_of": NOW_ISO})
                print(f"  Index {name or fallback}: {last} ({chg}%)")
            time.sleep(PAUSE)
        except Exception as e:
            print(f"  ! index {oid} misslyckades: {e}")
    sb_upsert("market_index", idx_rows, "id")
    print(f"Skrev {len(idx_rows)} index.")

    # ---- Teknisk analys (aktier + fonder, samma logik som gamla AktieBOT) ----
    an_rows = []
    for ins in instruments:
        if ins["type"] not in ("aktie", "fond"):
            continue
        try:
            hist = sb_get("prices", {"instrument_id": f"eq.{ins['id']}",
                                     "select": "date,close",
                                     "order": "date.desc", "limit": "320"})
            hist = sorted(hist, key=lambda p: p["date"])
            closes = [float(p["close"]) for p in hist if p["close"] is not None]
            if len(closes) < 200:
                print(f"  Analys {ins['name']}: för lite data ({len(closes)})")
                continue
            s50, s200 = sma(closes, 50), sma(closes, 200)
            s50_prev = sum(closes[-55:-5]) / 50          # SMA50 för ~en vecka sedan
            rsi = wilder_rsi(closes, 14)
            close = closes[-1]
            high = max(closes)                            # ~1-års högsta (trailing)
            golden = s50 > s200
            above = close > s200
            rsi_ok = rsi is not None and 40 < rsi < 75
            rising = s50 > s50_prev
            score = (3 if golden else 0) + (3 if above else 0) + (2 if rsi_ok else 0) + (2 if rising else 0)
            rec = "KÖP" if score >= 8 else ("BEHÅLL" if score >= 5 else "SÄLJ")
            stop = round(high * 0.85, 2)                  # trailing stop: -15% från högsta (gäller alla)
            entry = target = None
            if score >= 8:
                entry = round(close, 2)
                target = round(close * 1.30, 2)           # +30% take profit
            an_rows.append({
                "instrument_id": ins["id"], "date": hist[-1]["date"], "score": score,
                "recommendation": rec, "rsi": round(rsi, 2) if rsi is not None else None,
                "sma50": round(s50, 4), "sma200": round(s200, 4), "close": round(close, 4),
                "golden_cross": golden, "above_sma200": above, "rsi_ok": rsi_ok,
                "sma50_rising": rising, "entry": entry, "stop_loss": stop, "take_profit": target,
                "high": round(high, 4), "updated_at": NOW_ISO,
            })
            print(f"  Analys {ins['name']}: {score}/10 {rec}")
        except Exception as e:
            print(f"  ! analys {ins['name']} misslyckades: {e}")
    sb_upsert("analysis", an_rows, "instrument_id")
    print(f"Skrev {len(an_rows)} analysrader.")


if __name__ == "__main__":
    main()
