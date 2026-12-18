#!/usr/bin/env python3
"""Fetch delayed Yahoo option chains + chart series, write data.json.

Runs server-side (GitHub Actions), so Yahoo's cookie+crumb flow works and
the public page only reads same-origin data.json. Falls back to CBOE delayed
chains for option legs if Yahoo fails for an underlying.
"""
import json
import os
import sys
import urllib.parse
import urllib.request
import http.cookiejar
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


class Yahoo:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self.opener.addheaders = [("User-Agent", UA)]
        try:
            self.opener.open("https://fc.yahoo.com", timeout=20).read()
        except Exception:
            pass  # warm-up only sets cookies; it answers 404
        self.crumb = self.opener.open(
            "https://query2.finance.yahoo.com/v1/test/getcrumb",
            timeout=20).read().decode().strip()
        if not self.crumb or len(self.crumb) > 40:
            raise RuntimeError("could not get Yahoo crumb")
        self.chains = {}
        self.quotes = {}

    def get_json(self, url):
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}crumb={urllib.parse.quote(self.crumb)}"
        return json.loads(self.opener.open(url, timeout=30).read())

    def chain(self, underlying, expiration):
        key = (underlying, expiration)
        if key not in self.chains:
            epoch = int(datetime.strptime(expiration, "%Y-%m-%d")
                        .replace(tzinfo=timezone.utc).timestamp())
            data = self.get_json(
                f"https://query2.finance.yahoo.com/v7/finance/options/"
                f"{underlying}?date={epoch}")
            result = data["optionChain"]["result"][0]
            self.chains[key] = result["options"][0] if result.get("options") else {}
            quote = result.get("quote") or {}
            if quote.get("regularMarketPrice") is not None:
                self.quotes[underlying] = quote
        return self.chains[key]

    def quote(self, underlying):
        if underlying not in self.quotes:
            data = self.get_json(
                "https://query2.finance.yahoo.com/v7/finance/quote"
                f"?symbols={underlying}")
            rows = data.get("quoteResponse", {}).get("result", [])
            self.quotes[underlying] = rows[0] if rows else {}
        return self.quotes[underlying]

    def chart(self, underlying, range_, interval):
        data = self.get_json(
            f"https://query2.finance.yahoo.com/v8/finance/chart/{underlying}"
            f"?range={range_}&interval={interval}")
        result = data["chart"]["result"][0]
        stamps = result.get("timestamp") or []
        closes = (result.get("indicators", {}).get("quote", [{}])[0]
                  .get("close") or [])
        points = [[t, round(c, 4)] for t, c in zip(stamps, closes)
                  if c is not None]
        meta = result.get("meta") or {}
        return {"points": points,
                "prev_close": meta.get("chartPreviousClose") or meta.get("previousClose")}


def cboe_legs(underlying):
    """Fallback: CBOE delayed chain, keyed by OCC symbol."""
    req = urllib.request.Request(
        f"https://cdn.cboe.com/api/global/delayed_quotes/options/{underlying}.json",
        headers={"User-Agent": UA})
    data = json.loads(urllib.request.urlopen(req, timeout=30).read())["data"]
    legs = {}
    for row in data.get("options", []):
        legs[row["option"]] = row
    return legs, data.get("current_price")


def occ(underlying, expiration, type_, strike):
    yymmdd = expiration[2:].replace("-", "")
    return f"{underlying}{yymmdd}{type_}{int(round(strike * 1000)):08d}"


def mid(bid, ask, last=None):
    if bid is not None and ask is not None and (bid + ask) > 0:
        return (bid + ask) / 2.0
    return float(last) if last is not None else None


def price_trade(yahoo, trade):
    underlying = trade["underlying"]
    legs_out = []
    position_value = 0.0
    source = "Yahoo Finance (delayed)"
    cboe = None
    for leg in trade["legs"]:
        exp = leg.get("expiration", trade["expiration"])
        quote = None
        try:
            chain = yahoo.chain(underlying, exp)
            book = chain.get("puts" if leg["type"] == "P" else "calls") or []
            for c in book:
                if abs(float(c.get("strike", -1)) - leg["strike"]) < 0.001:
                    quote = {"bid": c.get("bid"), "ask": c.get("ask"),
                             "mid": mid(c.get("bid"), c.get("ask"),
                                        c.get("lastPrice")),
                             "iv": c.get("impliedVolatility")}
                    break
        except Exception as e:
            print(f"yahoo chain {underlying} {exp} failed: {e}", file=sys.stderr)
        if quote is None or quote["mid"] is None:
            if cboe is None:
                cboe = cboe_legs(underlying)
            row = cboe[0].get(occ(underlying, exp, leg["type"], leg["strike"]))
            if row:
                quote = {"bid": row.get("bid"), "ask": row.get("ask"),
                         "mid": mid(row.get("bid"), row.get("ask"),
                                    row.get("last_trade_price")),
                         "iv": row.get("iv")}
                source = "CBOE delayed (Yahoo fallback)"
        if quote is None or quote["mid"] is None:
            raise RuntimeError(f"no quote for {underlying} {leg['strike']}{leg['type']}")
        position_value += leg["side"] * leg["qty"] * quote["mid"]
        legs_out.append({**leg, **quote})
    entry = trade["entry_cash"]
    gain_per = entry + position_value
    mark = -position_value if entry > 0 else position_value
    base = abs(entry)
    spot = None
    try:
        spot = yahoo.quote(underlying).get("regularMarketPrice")
    except Exception:
        pass
    if spot is None and cboe is not None:
        spot = cboe[1]
    return {
        **trade,
        "legs": legs_out,
        "spot": spot,
        "mark": round(mark, 4),
        "gain_dollars": round(gain_per * 100 * trade["contracts"], 2),
        "gain_pct": round(gain_per / base * 100, 1) if base else None,
        "source": source,
    }


def main():
    if "--gate" in sys.argv:
        now = datetime.now(ZoneInfo("America/Chicago"))
        minutes = now.hour * 60 + now.minute
        if now.weekday() >= 5 or not (8 * 60 + 30 <= minutes <= 15 * 60 + 15):
            print(f"outside market window ({now:%a %H:%M} CT); skipping")
            return 0
    with open(os.path.join(ROOT, "trades.json")) as f:
        trades = json.load(f)["trades"]
    yahoo = Yahoo()
    priced, errors = [], []
    for trade in trades:
        try:
            priced.append(price_trade(yahoo, trade))
        except Exception as e:
            errors.append(f"{trade['id']}: {e}")
            print(errors[-1], file=sys.stderr)
    if not priced:
        print("no trades priced; keeping existing data.json", file=sys.stderr)
        return 0
    charts = {}
    for symbol in sorted({t["underlying"] for t in trades}):
        charts[symbol] = {}
        for range_, interval in [("1d", "5m"), ("5d", "30m"),
                                 ("1mo", "1d"), ("3mo", "1d")]:
            try:
                charts[symbol][range_] = yahoo.chart(symbol, range_, interval)
            except Exception as e:
                print(f"chart {symbol} {range_} failed: {e}", file=sys.stderr)
        try:
            q = yahoo.quote(symbol)
            charts[symbol]["quote"] = {
                "price": q.get("regularMarketPrice"),
                "change": q.get("regularMarketChange"),
                "change_pct": q.get("regularMarketChangePercent"),
                "open": q.get("regularMarketOpen"),
                "high": q.get("regularMarketDayHigh"),
                "low": q.get("regularMarketDayLow"),
                "prev_close": q.get("regularMarketPreviousClose"),
            }
        except Exception as e:
            print(f"quote {symbol} failed: {e}", file=sys.stderr)
    out = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "trades": priced,
        "charts": charts,
        "errors": errors,
        "totals": {
            "gain_dollars": round(sum(t["gain_dollars"] for t in priced), 2),
            "max_risk": sum(t["max_loss"] for t in priced),
            "count": len(priced),
        },
    }
    with open(os.path.join(ROOT, "data.json"), "w") as f:
        json.dump(out, f, indent=1)
    print(f"wrote data.json: {len(priced)} trades, "
          f"total gain ${out['totals']['gain_dollars']}, errors={errors}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
