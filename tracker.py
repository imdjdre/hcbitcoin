#!/usr/bin/env python3
"""Hidden test: would picks on Kalshi's 15-minute Bitcoin market make money?

Paper only. It never signs in to Kalshi and has no way to place a bet.
It reads the market every 15 seconds until it closes, and once a minute writes down
the real price and our own chance (data/minutes.csv).
The live picks are limit orders in minutes 4 to 8 (data/limits.csv), graded with Kalshi's own result.
The first rule, which paid the asking price at any minute, still runs quietly beside them (data/picks.csv).
"""
import csv, json, math, os, subprocess, sys, threading, time, urllib.error, urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
COINBASE = "https://api.exchange.coinbase.com/products/BTC-USD"
ETHER = "https://api.exchange.coinbase.com/products/ETH-USD"
SERIES = "KXBTC15M"
EAST = ZoneInfo("America/New_York")
FEE = 0.07                       # Kalshi's taker fee: 0.07 x contracts x price x (1 - price)
STAKE = 10
WINDOW = 900
RUN_FOR = 5.5 * 3600             # GitHub stops a job at 6 hours; the next one in line carries on
EDGE = 0.03                      # "value": our chance beats the price by 3 cents after the fee
SURE = (0.97, 0.995)             # "sure": the leader once it costs this much
LEADER_MINUTE = 10               # "leader": whoever is ahead at minute 10. The plain comparison
GREAT = 0.06                     # "great": the studied chance, averaged with Kalshi's, beats the price by 6 cents after the fee
GREAT_FROM = 0.10                # and it costs at least 10 cents: cheaper long shots lost money in the replay
PURPLE = (0.70, 0.97)            # "purple": the weather site's own rule. A likely winner whose price still pays after the fee
EVERY = 15                       # seconds between reads, right up to the end of each market
PURPLE_UNTIL = 14                # no purple in the last minute: the page is some seconds behind, and by then prices jump
INDEX_GAP = 5.4                  # how far Kalshi's index drifts from ours in 15 minutes, in dollars, over 4,985 past markets
STOP = 0.50                      # quiet side test: what if every purple pick was sold once its price fell to this?
STOP_SINCE = 1797948900          # it counts markets that end after this one, Dec 22 2026
BANK = dict(start=50, share=0.05, least=10, since=1797961500)        # the pretend bankroll, same rule as bankroll.html: $10 or 5% of it on every bet from minutes 4 to 8
RULES = {"purple": "First rule: pays the asking price (live until Dec 26)",
         "great": "Big disagreement (often a long shot)",
         "value": "Value (our chance beats the price)",
         "sure": "Near-sure leader (97¢+)",
         "leader": "Whoever leads at minute 10"}

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
# One set of weights per minute, learned from a year of Bitcoin up to Oct 28 2026 and tested on the 5,000 Kalshi markets after that.
MODEL = {int(k): v for k, v in json.loads((HERE / "model.json").read_text()).items()}
PAGE = os.environ.get("PAGE_FEED")       # folder that is pushed to the live branch for the page; unset means no page
PICKS, MINUTES, REPORT = DATA / "picks.csv", DATA / "minutes.csv", DATA / "report.md"
PICK_COLS = ["ticker", "close", "rule", "minute", "side", "seen", "price", "size", "chance", "contracts", "fee", "result", "profit"]
STOPS = DATA / "stops.csv"
STOP_COLS = ["ticker", "close", "side", "bought", "contracts", "minute", "seen", "sold", "fee", "profit"]
EXCHANGES = DATA / "exchanges.csv"
# Kalshi settles on CF Benchmarks' index, which is built from several exchanges. We steer by Coinbase; these are the others
# that answer without a key. Quiet for now: they are only compared with what Kalshi settled on.
middle_of = lambda bid, ask: (float(bid) + float(ask)) / 2
OTHERS = {
    "kraken": ("https://api.kraken.com/0/public/Ticker?pair=XBTUSD", lambda j: middle_of(*[next(iter(j["result"].values()))[k][0] for k in "ba"])),
    "bitstamp": ("https://www.bitstamp.net/api/v2/ticker/btcusd/", lambda j: middle_of(j["bid"], j["ask"])),
    "gemini": ("https://api.gemini.com/v1/pubticker/btcusd", lambda j: middle_of(j["bid"], j["ask"])),
    "cryptocom": ("https://api.crypto.com/exchange/v1/public/get-tickers?instrument_name=BTC_USD", lambda j: middle_of(j["result"]["data"][0]["b"], j["result"]["data"][0]["k"])),
    "bullish": ("https://api.exchange.bullish.com/trading-api/v1/markets/BTCUSD/tick", lambda j: middle_of(j["bestBid"], j["bestAsk"])),
}
EXCHANGE_COLS = ["time", "settled", "coinbase", *OTHERS]
LIMITS = DATA / "limits.csv"
LIMIT_COLS = ["ticker", "close", "side", "minute", "placed", "price", "contracts", "filled", "result", "profit", "shown"]
LIMIT_WHEN = (4, 8)              # the same purple rule, but only in these minutes and bought with a limit order
LIMIT_WAIT = 60                  # seconds the order waits before it is given up
LIMIT_SINCE = 1797950700         # it counts markets that end after this one, 9:45 AM New York time Dec 22 2026
SWITCH = 1798332300              # markets that end after this one, 7:45 PM New York time Dec 26 2026, use limit orders as the live picks
MINUTE_COLS = ["ticker", "minute", "btc", "target", "yes_bid", "yes_ask", "chance", "studied"]


# ---- the sums ----

def fee(price, n=1):
    return math.ceil(FEE * n * price * (1 - price) * 1e4 - 1e-9) / 1e4       # rounded up to a hundredth of a cent


def yes_chance(spot, target, per_second, left):
    """Chance the last minute's average ends at or above the target. Averaging that minute is worth 40 seconds less movement."""
    z = math.log(spot / target) / (per_second * math.sqrt(max(left - 40, 1)))
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def end_chance(spot, target, per_second, left, so_far=None):
    """The same chance for the last three minutes. In the last one, part of the average is already known: so_far."""
    s, now_known = spot * per_second, left < 60 and so_far is not None
    middle = ((60 - left) * so_far + left * spot) / 60 if now_known else spot
    spread = s * s * (left ** 3 / 10800 if now_known else max(left - 40, 1)) + INDEX_GAP ** 2
    return 0.5 * (1 + math.erf((middle - target) / math.sqrt(2 * spread)))


def average_since(ticks, start, now):
    """The average price from start to now, each price counting until the next one."""
    got = [(max(t, start), p) for i, (t, p) in enumerate(ticks) if i + 1 == len(ticks) or ticks[i + 1][0] > start]
    if not got or got[0][0] > start + 10:
        return None
    ends = [t for t, _ in got[1:]] + [max(now, got[-1][0] + 0.1)]
    return sum(p * (e - t) for (t, p), e in zip(got, ends)) / (ends[-1] - got[0][0])


def swing(closes, minutes):
    """Usual size of a one-minute move over the last so many minutes. closes: one price a minute, newest last."""
    logs = [math.log(p) for p in closes[-minutes - 1:]]
    return math.sqrt(sum((b - a) ** 2 for a, b in zip(logs, logs[1:])) / minutes) + 1e-6


def studied_chance(minute, spot, target, btc, eth):
    """Chance of ending up, from the distance to the target, how wild it is, and recent Bitcoin and Ether moves."""
    if not min(MODEL) <= minute <= max(MODEL):
        return None
    clip = lambda x, top=4: max(-top, min(top, x))
    z = clip(math.log(spot / target) / (swing(btc, 30) * math.sqrt((WINDOW - 60 * minute - 40) / 60)), 8)
    wild, usual = clip(math.log(swing(btc, 15) / swing(btc, 240))), swing(btc, 60)
    move = lambda c, k: clip(math.log(c[-1] / c[-1 - k]) / (usual * math.sqrt(k)))
    x = [z, z * wild, wild] + [move(btc, k) for k in (1, 3, 5, 15, 30, 60, 240)] + [move(eth, k) for k in (1, 5, 15, 60)]
    low, part = int(minute), minute - int(minute)          # between two minutes, a mix of both sets of weights
    first, *weights = [a + part * (b - a) for a, b in zip(MODEL[low], MODEL[low + 1 if part else low])]
    return 1 / (1 + math.exp(-(first + sum(w * v for w, v in zip(weights, x)))))


def our_chance(minute, left, spot, target, btc, eth, so_far):
    """The studied chance up to minute 12, then over one minute it hands over to the last-minutes sum."""
    last = max(MODEL)
    if minute <= last:
        return studied_chance(minute, spot, target, btc, eth)
    late = end_chance(spot, target, swing(btc, 30) / math.sqrt(60), left, so_far)
    if minute < last + 1:
        early = studied_chance(last, spot, target, btc, eth)
        return early + (minute - last) * (late - early)
    return late


def best_side(cost, chance):
    """The better side and how far our chance beats its price after the fee."""
    edge = {s: (chance if s == "YES" else 1 - chance) - c - FEE * c * (1 - c) for s, c in cost.items()}
    best = max(edge, key=edge.get)
    return best, edge[best]


def is_great(cost, studied, middle):
    """The side to buy right now, or None."""
    side, edge = best_side(cost, (studied + middle) / 2)
    return side if edge > GREAT and cost[side] >= GREAT_FROM else None


def is_purple(cost, studied, middle):
    """The likelier side, if it's 70 to 97% likely and still pays at this price. Otherwise None."""
    up = (studied + middle) / 2
    side, chance = ("YES", up) if up >= 0.5 else ("NO", 1 - up)
    c = cost[side]
    return side if PURPLE[0] <= chance < PURPLE[1] and chance - c - FEE * c * (1 - c) > 0 else None


def buy_below(studied):
    """The highest price, in cents, that would make a side purple. None if no price would."""
    for k in range(98, 0, -1):
        c = k / 100
        chance = (studied + c) / 2
        if PURPLE[0] <= chance < PURPLE[1] and chance - c - FEE * c * (1 - c) > 0:
            return k
    return None


def rules_now(minute, bid, ask, chance, studied=None):
    """Which rules would bet this minute: {rule: side}."""
    if not 0 < bid < ask < 1:
        return {}
    out = {}
    cost = {"YES": ask, "NO": 1 - bid}
    leader = "YES" if bid + ask >= 1 else "NO"
    if chance is not None:
        side, edge = best_side(cost, chance)
        if edge > EDGE:
            out["value"] = side
    if studied is not None:
        side = is_great(cost, studied, (bid + ask) / 2)
        if side:
            out["great"] = side
        side = is_purple(cost, studied, (bid + ask) / 2)
        if side:
            out["purple"] = side
    if SURE[0] <= cost[leader] <= SURE[1]:
        out["sure"] = leader
    if minute == LEADER_MINUTE:
        out["leader"] = leader
    return out


def profit(price, n, won):
    return round(n * ((1 if won else 0) - price) - fee(price, n), 4)


# ---- the outside world ----

def get(url, tries=4):
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "weather-desk/1.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=8) as r:
                return json.load(r)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            if attempt == tries - 1:
                raise
            time.sleep(0.5 + attempt)


FOUND = {}                       # the market that's open now; its name and target don't change


def open_market(close):
    """The market that ends at this time, with its live prices. Those come from its order book:
    Kalshi repeats an old answer for 15 seconds or more when asked for the market itself."""
    if close not in FOUND:
        for m in get(f"{KALSHI}/markets?series_ticker={SERIES}&status=open&limit=20")["markets"]:
            if datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")).timestamp() == close and m.get("floor_strike") is not None:
                FOUND.clear()
                FOUND[close] = dict(ticker=m["ticker"], floor_strike=m["floor_strike"])
    if close not in FOUND:
        return None
    book = get(f"{KALSHI}/markets/{FOUND[close]['ticker']}/orderbook?depth=1")["orderbook_fp"]
    best = {side: max(((float(p), float(n)) for p, n in book.get(f"{side}_dollars") or []), default=(0.0, 0.0)) for side in ("yes", "no")}
    return dict(FOUND[close], bid=best["yes"][0], ask=round(1 - best["no"][0], 4), size={"YES": best["no"][1], "NO": best["yes"][1]})


def quote(m):
    return m["bid"], m["ask"]


KEPT = {}                        # finished minutes already seen, so one bad answer from Coinbase doesn't leave a hole


def candles(product):
    """Coinbase's last 5 hours of minutes. Now and then it repeats an old list; asking for exact times gets a fresh one."""
    got = get(f"{product}/candles?granularity=60")
    now = time.time()
    if max((c[0] for c in got), default=0) < now - 180:
        stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        print("Coinbase minutes: old list, asking again", flush=True)
        fresh = get(f"{product}/candles?granularity=60&start={stamp(now - 299 * 60)}&end={stamp(now)}")
        got = list({c[0]: c for c in got + fresh}.values())        # the old list may end in a half-done minute, so fresh ones win
    return got


def closes(product, now, minutes):
    """One price a minute, newest last. The newest is the live price, because Coinbase posts a finished minute late."""
    mark = int(now // 60) * 60
    ended = KEPT.setdefault(product, {})
    try:
        ended.update({c[0] + 60: c[4] for c in candles(product) if c[0] + 60 < mark})
    except Exception as problem:
        print(f"Coinbase minutes: {type(problem).__name__}, using the ones we have", flush=True)
    live = float(get(f"{product}/ticker")["price"])
    ended.setdefault(mark, live)
    if not any(t in ended for t in (mark - 60, mark - 120, mark - 180)):
        raise ValueError("Coinbase's recent minutes are missing")
    out, last = [], None
    for t in range(mark - 60 * (minutes + 5), mark, 60):       # a minute with no price keeps the one before
        last = ended.get(t, last)
        out.append(last)
    out = out[-minutes:] + [live]
    for t in [t for t in ended if t < mark - 6 * 3600]:
        del ended[t]
    if out[0] is None:
        raise ValueError("Coinbase's older minutes are missing")
    return out


HEARD = {name: deque(maxlen=150) for name in OTHERS}


def listen(name):
    """Keep one exchange's latest prices, on its own thread so a slow one never holds up the reads."""
    url, middle = OTHERS[name]
    wait, told = 2, False
    while True:
        try:
            price = middle(get(url, 1))
            if price > 0:
                HEARD[name].append((time.time(), price))
            wait = 2
        except Exception as problem:
            wait = min(wait * 2, 60)
            if not told:
                told = True
                print(f"{name}: {type(problem).__name__}: {str(problem)[:80]}", flush=True)
        time.sleep(wait)


# ---- the record ----

def read(path):
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def write(path, cols, rows):
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, cols, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def add(path, cols, row):
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, cols, lineterminator="\n")
        if new:
            w.writeheader()
        w.writerow(row)


def grade():
    """Fill in Kalshi's own result for every finished pick that doesn't have one yet."""
    rows, new = read(PICKS), False
    waiting = {r["ticker"] for r in rows if not r["result"] and int(r["close"]) + 20 < time.time()}
    for ticker in waiting:
        result = get(f"{KALSHI}/markets/{ticker}", 1)["market"].get("result")
        if result not in ("yes", "no"):
            continue
        for r in rows:
            if r["ticker"] == ticker and not r["result"]:
                r["result"], new = result.upper(), True
                r["profit"] = profit(float(r["price"]), int(r["contracts"]), r["side"] == r["result"])
    if new:
        write(PICKS, PICK_COLS, rows)
    return new


def limit_order(close, minute, ticker, bid, ask, studied):
    """The live rule: the first time purple shows in minutes 4 to 8, offer to buy at the best price others are bidding, instead of paying the asking price."""
    if studied is None or close <= LIMIT_SINCE or not LIMIT_WHEN[0] <= minute <= LIMIT_WHEN[1] or any(r["ticker"] == ticker for r in read(LIMITS)):
        return
    middle = (bid + ask) / 2
    side = is_purple({"YES": ask, "NO": 1 - bid}, studied, middle)
    price = round(bid if side == "YES" else 1 - ask, 4)
    if side and 0 < price < 1:
        add(LIMITS, LIMIT_COLS, dict(ticker=ticker, close=close, side=side, minute=minute, placed=int(time.time()), price=price,
                                     contracts=int(STAKE / price), filled="", result="", profit="",
                                     shown=round((studied + middle) / 2 if side == "YES" else 1 - (studied + middle) / 2, 3)))
        print(f"{ticker} minute {minute}: limit order {side} at {price}", flush=True)


def would_fill(r):
    """Did someone sell for less than our price while the order waited? Trades at exactly our price don't count: others were in line first."""
    cursor, start = "", int(r["placed"])
    for turn in range(12):
        if turn:
            time.sleep(1)                              # there can be a thousand trades in 20 seconds; go easy on Kalshi
        page = get(f"{KALSHI}/markets/trades?ticker={r['ticker']}&min_ts={start}&max_ts={start + LIMIT_WAIT}&limit=1000" + (f"&cursor={cursor}" if cursor else ""))
        if any(float(t["yes_price_dollars" if r["side"] == "YES" else "no_price_dollars"]) < float(r["price"]) - 1e-9 for t in page["trades"]):
            return True
        cursor = page.get("cursor")
        if not cursor or not page["trades"]:
            break
    return False


FILLED, CHECKING = {}, set()


def check_fill(r):
    """On its own thread, because reading that many trades is slow. If it fails, a later read starts it again."""
    try:
        FILLED[r["ticker"]] = would_fill(r)
    except Exception as problem:
        print(f"limit test: {type(problem).__name__}, trying again", flush=True)
        time.sleep(20)
    CHECKING.discard(r["ticker"])


def limit_settle():
    """Check waiting orders against Kalshi's real trades, then grade the filled ones. True if a market was finished."""
    rows, changed, finished = read(LIMITS), False, False
    for r in rows:
        if not r["filled"] and int(r["placed"]) + LIMIT_WAIT + 5 < time.time():
            if r["ticker"] in FILLED:
                r["filled"], changed = "yes" if FILLED[r["ticker"]] else "no", True
            elif r["ticker"] not in CHECKING:
                CHECKING.add(r["ticker"])
                threading.Thread(target=check_fill, args=(dict(r),), daemon=True).start()
        if r["filled"] and not r["result"] and int(r["close"]) + 20 < time.time():
            result = get(f"{KALSHI}/markets/{r['ticker']}", 1)["market"].get("result")
            if result in ("yes", "no"):
                r["result"], changed, finished = result.upper(), True, True
                r["profit"] = round(int(r["contracts"]) * ((r["side"] == r["result"]) - float(r["price"])), 4) if r["filled"] == "yes" else 0
    if changed:
        write(LIMITS, LIMIT_COLS, rows)
    return finished


def exchange_check(opened, settled, coinbase):
    """Once a market: every exchange's average over the minute Kalshi just settled on, next to Kalshi's own number."""
    if not coinbase or exchange_check.last == opened:
        return
    exchange_check.last = opened
    row = dict(time=opened, settled=settled, coinbase=round(coinbase, 2))
    for name, heard in HEARD.items():
        before = [(t, p) for t, p in list(heard) if t < opened]
        average = average_since(before, opened - 60, opened) if before and before[-1][0] > opened - 15 else None
        row[name] = "" if average is None else round(average, 2)
    add(EXCHANGES, EXCHANGE_COLS, row)


exchange_check.last = None


def exchange_lines():
    """How far off each one was at calling Bitcoin's move from one market's end to the next, for the report."""
    rows = {int(r["time"]): r for r in read(EXCHANGES)}
    miss = {}
    for t, r in rows.items():
        old = rows.get(t - WINDOW)
        if not old:
            continue
        true = float(r["settled"]) - float(old["settled"])
        near = lambda x, n: x[n] and abs(float(x[n]) / float(x["settled"]) - 1) < .002      # a price far from Kalshi's is an old one: leave it out
        moved = {n: float(r[n]) - float(old[n]) for n in EXCHANGE_COLS[2:] if near(r, n) and near(old, n)}
        if len(moved) < 3:
            continue
        for n, v in {**moved, "all together": sum(moved.values()) / len(moved)}.items():
            miss.setdefault(n, []).append(abs(v - true))
    if not miss:
        return []
    return ["", "## Side test: more exchanges", "", "How far off each one was from the move Kalshi settled on, over 15 minutes.", "",
            "| Exchange | Markets | Typical miss |", "|---|---|---|"] + [f"| {n} | {len(v)} | ${sum(v) / len(v):.2f} |" for n, v in sorted(miss.items(), key=lambda x: sum(x[1]) / len(x[1]))]


def stop_check(close, minute, ticker, bid, ask):
    """Side test, never shown on the page and never touching the record: note when a stop would have sold this market's purple pick."""
    mine = next((r for r in read(PICKS) if r["ticker"] == ticker and r["rule"] == "purple"), None)
    if not mine or close <= STOP_SINCE or any(r["ticker"] == ticker for r in read(STOPS)):
        return
    worth = lambda b, a: round(b if mine["side"] == "YES" else 1 - a, 4)       # what a buyer is offering for our side
    seen = worth(bid, ask)
    if seen > STOP:
        return
    time.sleep(1)                                      # selling isn't instant either: take the offer a moment later
    m = open_market(close)
    sold = worth(*quote(m)) if m else 0
    if not 0 < sold < 1:                               # nobody is buying; try again at the next read
        return
    n, bought = int(mine["contracts"]), float(mine["price"])
    add(STOPS, STOP_COLS, dict(ticker=ticker, close=close, side=mine["side"], bought=bought, contracts=n, minute=minute, seen=seen, sold=sold,
                               fee=fee(sold, n), profit=round(n * (sold - bought) - fee(bought, n) - fee(sold, n), 4)))
    print(f"{ticker} minute {minute}: a {STOP:.0%} stop sells at {sold}", flush=True)


def stop_lines(rows):
    """The same purple picks with and without the stop, for the report."""
    both = [r for r in rows if r["rule"] == "purple" and int(r["close"]) > STOP_SINCE]
    sold = {r["ticker"]: float(r["profit"]) for r in read(STOPS)}
    held, cut = sum(float(r["profit"]) for r in both), sum(sold.get(r["ticker"], float(r["profit"])) for r in both)
    hit = [r for r in both if r["ticker"] in sold]
    money = lambda v: f"{'-' if v < 0 else '+'}${abs(v):.2f}"
    return ["", f"## Side test: sell purple picks at {STOP * 100:.0f}¢", "",
            f"{len(both)} picks since Dec 22. Held to the end: {money(held)}. With the stop: {money(cut)}.",
            f"The stop sold {len(hit)}, and {sum(r['side'] == r['result'] for r in hit)} of those would have won."]


def limit_lines():
    """The live rule, from when it began as a side test, for the report."""
    rows = [r for r in read(LIMITS) if r["filled"]]
    money = lambda v: f"{'-' if v < 0 else '+'}${abs(v):.2f}"
    out = ["", "## Live rule since Dec 26: limit orders in minutes 4 to 8", ""]
    for name, got in (("Live", [r for r in rows if int(r["close"]) > SWITCH]), ("As a side test before that", [r for r in rows if int(r["close"]) <= SWITCH])):
        bets = [r for r in got if r["filled"] == "yes" and r["result"]]
        out.append(f"- {name}: {sum(r['side'] == r['result'] for r in bets)} of {len(bets)} won, {money(sum(float(r['profit']) for r in bets))}. "
                   f"{sum(r['filled'] == 'no' for r in got)} orders didn't fill.")
    return out


def report():
    rows = [r for r in read(PICKS) if r["result"]]
    seen = {r["ticker"] for r in read(MINUTES)}
    out = ["# Bitcoin 15-minute test", "",
           f"Pretend $10 bets only. No real money. {len(seen)} markets watched, updated {datetime.now(timezone.utc):%b %d %H:%M} UTC.", "",
           "| Rule | Bets | Won | Needed to win | Profit after fees | Could just be luck? |", "|---|---|---|---|---|---|"]
    for rule, name in RULES.items():
        got = [r for r in rows if r["rule"] == rule]
        if not got:
            out.append(f"| {name} | 0 | | | | No bets yet |")
            continue
        n = len(got)
        gains = [float(r["profit"]) for r in got]
        total, mean = sum(gains), sum(gains) / n
        won = sum(r["side"] == r["result"] for r in got) / n
        need = sum(float(r["price"]) + float(r["fee"]) / int(r["contracts"]) for r in got) / n
        swing = 1.96 * math.sqrt(sum((g - mean) ** 2 for g in gains) / max(n - 1, 1) * n)
        luck = "Yes, too few bets" if n < 200 else "Yes" if abs(total) <= swing else "Probably not"
        out.append(f"| {name} | {n} | {won:.1%} | {need:.1%} | {'-' if total < 0 else '+'}${abs(total):.2f} (luck alone: ±${swing:.0f}) | {luck} |")
    REPORT.write_text("\n".join(out + limit_lines() + stop_lines(rows) + exchange_lines()) + "\n")


def save(tries=1):
    """Send the record to GitHub."""
    report()
    bet_files()
    git = ["git", "-C", str(DATA)]
    subprocess.run(git + ["add", "."], check=False)
    if subprocess.run(git + ["diff", "--cached", "--quiet"]).returncode:
        subprocess.run(git + ["commit", "-q", "-m", "Bitcoin test record"], check=False)
    for _ in range(tries):
        pulled = subprocess.run(git + ["pull", "-q", "--rebase"], timeout=60).returncode
        if pulled:
            subprocess.run(git + ["rebase", "--abort"], check=False)
        elif subprocess.run(git + ["push", "-q"], timeout=60).returncode == 0:
            return
        time.sleep(3)
    print("Couldn't save the record this time; it goes with the next save", flush=True)


def live_bets():
    """Every bet in our record: the first rule's picks up to the switch, then the limit orders that filled. Those pay no fee."""
    return ([r for r in read(PICKS) if r["rule"] == "purple" and int(r["close"]) <= SWITCH]
            + [dict(r, fee=0) for r in read(LIMITS) if r["filled"] == "yes" and int(r["close"]) > SWITCH])


def bankroll(rows):
    """What the bankroll has grown to, and what it would bet next. It counts markets that end after 12:45 PM New York time Dec 22 2026."""
    bank, won, run = BANK["start"], 0, [BANK["start"]]
    stake = lambda: max(BANK["least"], BANK["share"] * bank) if bank >= BANK["least"] else 0
    for r in rows:
        if not r["result"] or int(r["close"]) <= BANK["since"] or not LIMIT_WHEN[0] <= float(r["minute"]) <= LIMIT_WHEN[1] or not stake():
            continue
        price, paid, win = float(r["price"]), float(r["fee"]) > 0, r["side"] == r["result"]
        n = int(stake() / (price + (FEE * price * (1 - price) if paid else 0)) + 1e-9)
        bank += n * (win - price) - (fee(price, n) if paid else 0)
        won += win
        run.append(round(bank, 2))
    return dict(start=BANK["start"], now=round(bank, 2), bet=round(stake(), 2), n=len(run) - 1, w=won, low=min(run), high=max(run), run=run[::-max(1, len(run) // 200)][::-1])


def order_of(r):
    """A limit order as the page shows it: waiting, filled or missed."""
    return dict(side=r["side"], price=float(r["price"]), p=float(r["shown"]), at=int(r["placed"]), state={"yes": "filled", "no": "missed"}.get(r["filled"], "waiting"))


def past_markets(before, count=24):
    """The last finished markets: where each one started and ended, how our chance moved, and the pick if there was one.
    Kalshi's target for a market is the final value of the one before it, so each market's end is the next one's target."""
    seen = {}
    for r in read(MINUTES)[-(count + 3) * 14:]:
        m = seen.setdefault(close_of(r["ticker"]), dict(t=float(r["target"]), u=[]))
        if r.get("studied"):
            m["u"].append([float(r["minute"]), round((float(r["studied"]) + (float(r["yes_bid"]) + float(r["yes_ask"])) / 2) / 2, 3)])
    picks = {int(r["close"]): r for r in live_bets()}
    missed = {int(r["close"]): order_of(r) for r in read(LIMITS) if r["filled"] == "no" and int(r["close"]) > SWITCH}
    out = []
    for close in sorted(seen):
        after = seen.get(close + WINDOW)
        if close >= before or not after:
            continue
        m, p = seen[close], picks.get(close)
        up, pick = after["t"] >= m["t"], None
        if p:
            won = (p["side"] == "YES") == up
            pick = dict(pick_of(p), won=won, profit=round(int(p["contracts"]) * (won - float(p["price"])) - float(p["fee"]), 4))
        out.append(dict(k=close, t=m["t"], e=after["t"], up=up, u=m["u"], p=pick, o=missed.get(close)))
    return out[-count:]


def close_of(ticker):
    """KXBTC15M-26DEC212300-00 closes Dec 21 2026 at 23:00 in New York."""
    return int(datetime.strptime(ticker.split("-")[1].title(), "%y%b%d%H%M").replace(tzinfo=EAST).timestamp())


def pick_of(r):
    price = float(r["price"])
    return dict(side=r["side"], price=price, p=float(r["shown"]) if r.get("shown") else round((float(r["chance"]) + price) / 2, 3), n=int(r["contracts"]), at=int(r["close"]) - WINDOW + int(60 * float(r["minute"])))


def day_of(r):
    return datetime.fromtimestamp(int(r["close"]) - WINDOW, EAST).strftime("%Y-%m-%d")


def bet_of(r):
    done = bool(r["result"])
    return [int(r["close"]), int(r["side"] == "YES"), float(r["price"]), int(r["side"] == r["result"]) if done else None, float(r["profit"]) if done else None]


def bet_files():
    """Every finished bet, one file a month, for the calendar. The page asks for one when someone opens an older day."""
    months = {}
    for r in live_bets():
        if r["result"]:
            months.setdefault(day_of(r)[:7], {}).setdefault(day_of(r), []).append(bet_of(r))
    for month, days in months.items():
        (DATA / f"bets-{month}.json").write_text(json.dumps(days, separators=(",", ":")) + "\n")


def by_day(rows):
    """Every bet by New York day. The last 7 days carry each pick; older ones only their totals."""
    days = {}
    for r in rows:
        days.setdefault(day_of(r), []).append(r)
    out = []
    for i, d in enumerate(sorted(days)):
        done = [r for r in days[d] if r["result"]]
        item = dict(d=d, n=len(done), w=sum(r["side"] == r["result"] for r in done), p=round(sum(float(r["profit"]) for r in done), 2), b=[])
        if i >= len(days) - 7:
            item["b"] = [bet_of(r) + [pick_of(r)["p"]] for r in days[d]]
        out.append(item)
    return out


def page_data(close, minute, target, bid, ask, shift, studied, trail):
    """Everything the page shows, as of this read."""
    rows = live_bets()
    done = [r for r in rows if r["result"]]
    fresh = [r for r in done if int(r["close"]) > SWITCH]
    open_, middle = 0 < bid < ask < 1 and minute <= LIMIT_WHEN[1], (bid + ask) / 2
    order = next((order_of(r) for r in read(LIMITS) if int(r["close"]) == close and close > SWITCH), None)
    mine = next((r for r in rows if int(r["close"]) == close), None)
    run, total = [0], 0
    for r in done:
        total += float(r["profit"])
        run.append(round(total, 2))
    need = sum(float(r["price"]) + float(r["fee"]) / int(r["contracts"]) for r in done) / len(done) if done else None
    first = read(MINUTES)
    return dict(at=int(time.time()), close=close, minute=minute, target=target, shift=shift, bid=bid, ask=ask,
                up=None if studied is None else round((studied + middle) / 2, 4),
                purple=is_purple({"YES": ask, "NO": 1 - bid}, studied, middle) if studied is not None and open_ else None,
                below=None if studied is None or minute > LIMIT_WHEN[1] else {"YES": buy_below(studied), "NO": buy_below(1 - studied)},
                pick=pick_of(mine) if mine else None, order=order, trail=trail, past=past_markets(close), days=by_day(rows), need=need and round(need, 4),
                bank=bankroll(rows), switch=SWITCH, new=dict(n=len(fresh), w=sum(r["side"] == r["result"] for r in fresh), p=round(sum(float(r["profit"]) for r in fresh), 2)),
                run=run[::-max(1, len(run) // 200)][::-1], start=datetime.fromtimestamp(close_of(first[0]["ticker"]) - WINDOW, EAST).strftime("%Y-%m-%d") if first else None)


def show(close, minute, target, bid, ask, shift, studied, spot, trail):
    """Send this read to the page. Each one gets its own file name, because GitHub holds on to a repeated one for 5 minutes."""
    if not PAGE:
        return
    if studied is not None:
        trail.append([minute, round((studied + (bid + ask) / 2) / 2, 3), round(spot + shift, 2), bid, ask])       # the prices show what our bet would sell for
    out, mark = Path(PAGE), int((close - WINDOW + 60 * minute) // EVERY)
    now = json.dumps(page_data(close, minute, target, bid, ask, shift, studied, trail), separators=(",", ":"))
    (out / f"{mark}.json").write_text(now)
    (DATA / "last.json").write_text(now)               # goes with the record, so the page still has results when the live numbers stop
    for old in out.glob("*.json"):
        if int(old.stem) < mark - 12:
            old.unlink()
    git = ["git", "-C", PAGE]
    for step in (["add", "-A"], ["commit", "-q", "--amend", "--allow-empty", "-m", "Page numbers"], ["push", "-q", "-f", "origin", "HEAD:live"]):
        subprocess.run(git + step, check=True, timeout=20)


# ---- the clock ----

def before_open(opened):
    """Coinbase over the minute before this market, from its finished minutes, for when we started too late to see it."""
    for c in candles(COINBASE):
        if c[0] == opened - 60:
            return sum(c[1:5]) / 4
    return None


def read_market(close, minute, spot, gap, prices, done, so_far=None):
    """One read. On the minute it goes in the record and every rule is tried; in between, only the purple rule the page shows."""
    whole = minute == int(minute)
    m = open_market(close)
    if not m or m.get("floor_strike") is None:
        print(f"minute {minute}: no market or target yet", flush=True)
        return gap
    target, (bid, ask) = float(m["floor_strike"]), quote(m)
    if ask - bid > 0.5:                                # nobody is offering a real price
        print(f"minute {minute}: no prices", flush=True)
        return gap
    try:
        stop_check(close, minute, m["ticker"], bid, ask)
    except Exception as problem:
        print(f"stop test: {type(problem).__name__}", flush=True)
    try:
        exchange_check(close - WINDOW, target, gap["ours"])
    except Exception as problem:
        print(f"exchange test: {type(problem).__name__}", flush=True)
    if gap["ours"] and gap["shift"] is None:
        gap["shift"] = target - gap["ours"]            # Kalshi's index and Coinbase sit a few dollars apart
    chance = studied = None
    if spot and prices and gap["shift"] is not None:
        btc, eth = prices
        chance = yes_chance(spot + gap["shift"], target, swing(btc, 30) / math.sqrt(60), close - time.time())
        studied = our_chance(minute, close - time.time(), spot + gap["shift"], target, btc, eth, so_far and so_far + gap["shift"])
    if whole:
        add(MINUTES, MINUTE_COLS, dict(ticker=m["ticker"], minute=int(minute), btc=spot, target=target, yes_bid=bid, yes_ask=ask,
                                       chance="" if chance is None else round(chance, 4), studied="" if studied is None else round(studied, 4)))
    try:
        limit_order(close, minute, m["ticker"], bid, ask, studied)
    except Exception as problem:
        print(f"limit test: {type(problem).__name__}", flush=True)
    gap["view"] = (close, minute, target, bid, ask, gap["shift"], studied, spot)
    allowed = set()
    if minute <= PURPLE_UNTIL:
        allowed.add("purple")
    if whole and minute <= 13:                         # the other rules stay as they were tested: on the minute, up to minute 13
        allowed |= {"value", "sure", "leader"} | ({"great"} if minute <= max(MODEL) else set())
    fired = {r: s for r, s in rules_now(minute, bid, ask, chance, studied).items() if r in allowed and (m["ticker"], r) not in done}
    if not fired:
        return gap
    time.sleep(1)                                      # a real bet isn't instant: pay whatever is on offer a moment later
    m = open_market(close)
    if not m:
        return gap
    bid2, ask2 = quote(m)
    for rule, side in fired.items():
        price = round(ask2 if side == "YES" else 1 - bid2, 4)
        if not 0 < price < 1:
            continue
        n = int(STAKE / (price + FEE * price * (1 - price)))
        size = m["size"][side]
        ours = studied if rule in ("great", "purple") else chance
        done.add((m["ticker"], rule))
        add(PICKS, PICK_COLS, dict(ticker=m["ticker"], close=close, rule=rule, minute=int(minute) if whole else minute, side=side,
                                   seen=round(ask if side == "YES" else 1 - bid, 4), price=price, size=size,
                                   chance="" if ours is None else round(ours if side == "YES" else 1 - ours, 4),
                                   contracts=n, fee=fee(price, n), result="", profit=""))
        print(f"{m['ticker']} minute {minute}: {rule} {side} at {price}", flush=True)
    return gap


def main():
    DATA.mkdir(exist_ok=True)
    old = read(MINUTES)
    if old and list(old[0]) != MINUTE_COLS:            # a column was added
        write(MINUTES, MINUTE_COLS, [{c: r.get(c) or "" for c in MINUTE_COLS} for r in old])
    old = read(LIMITS)
    if old and list(old[0]) != LIMIT_COLS:
        write(LIMITS, LIMIT_COLS, [{c: r.get(c) or "" for c in LIMIT_COLS} for r in old])
    stop = time.time() + float(sys.argv[1] if len(sys.argv) > 1 else RUN_FOR)
    ticks, handled, saved, graded = deque(maxlen=120), None, 0, False      # 0: save soon after starting, so a broken start shows early
    done = {(r["ticker"], r["rule"]) for r in read(PICKS)}
    gap, window, trail = {"ours": None, "shift": None}, None, []
    for name in OTHERS:
        threading.Thread(target=listen, args=(name,), daemon=True).start()
    while True:
        now = time.time()
        opened = int(now // WINDOW) * WINDOW
        minute = int((now - opened) // EVERY) * EVERY / 60         # 0, 0.25, 0.5 ...
        if opened != window:                           # a new market: compare Kalshi's target with Coinbase over the same minute
            before = [(t, p) for t, p in ticks if t < opened]
            enough = sum(t >= opened - 60 for t, _ in before) >= 8
            window, trail, gap = opened, [], {"ours": average_since(before, opened - 60, opened) if enough else None, "shift": None}
        try:
            ticks.append((now, float(get(f"{COINBASE}/ticker", 1)["price"])))
        except Exception as problem:
            print(f"Coinbase: {type(problem).__name__}", flush=True)
        mark = (opened, minute)
        if mark != handled and minute >= 0.5 and now - opened - minute * 60 < 9:
            handled = mark
            try:
                graded = grade() or graded             # first, so a result reaches the page within a minute of the end
            except Exception as problem:
                print(f"grading: {type(problem).__name__}", flush=True)
            try:
                graded = limit_settle() or graded
            except Exception as problem:
                print(f"limit test: {type(problem).__name__}", flush=True)
            fresh = ticks[-1][1] if ticks and time.time() - ticks[-1][0] < 6 else None
            try:
                prices = closes(COINBASE, now, 240), closes(ETHER, now, 60)
            except Exception as problem:
                prices = None
                print(f"Coinbase minutes: {type(problem).__name__}: {problem}", flush=True)
            try:
                if gap["ours"] is None:
                    gap["ours"] = before_open(opened)
                gap = read_market(opened + WINDOW, minute, fresh, gap, prices, done, average_since(list(ticks), opened + WINDOW - 60, time.time()))
                try:                                   # after the picks, so the page never slows or stops the record
                    if "view" in gap:
                        show(*gap.pop("view"), trail)
                except Exception as problem:
                    print(f"page: {type(problem).__name__}", flush=True)
                if minute == 2:
                    if graded or now - saved > 3300:   # after every market with a pick, so a stopped run loses little
                        save()
                        saved, graded = now, False
            except Exception as problem:
                print(f"minute {minute}: {type(problem).__name__}: {problem}", flush=True)
        if now >= stop and (minute < 1 or len(sys.argv) > 1):      # hand over right after a market ends, so nobody loses its last minutes
            break
        time.sleep(max(0.1, 2 - (time.time() - now)))
    try:
        grade()
    except Exception as problem:
        print(f"grading waits for the next run: {type(problem).__name__}", flush=True)
    save(tries=5)


if __name__ == "__main__":
    main()
