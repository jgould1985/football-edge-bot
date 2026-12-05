"""Edge Finder - automatic scanner. Runs every hour on GitHub Actions.
Decides on its own whether it's a good time to scan, pushes bets to your phone via ntfy,
tracks every alert's closing line value and result, and sends a weekly report."""
import os, sys, json, csv, math, requests
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import config as C

CT = ZoneInfo("America/Chicago")
BASE = "https://api.the-odds-api.com/v4"
API_KEY = os.environ["ODDS_API_KEY"]
TOPIC = os.environ["NTFY_TOPIC"]
MODE = (os.environ.get("MODE") or "normal").strip()
REPO = os.environ.get("GITHUB_REPOSITORY", "")
NOW = datetime.now(timezone.utc)
NOW_CT = NOW.astimezone(CT)
STATE_PATH, BETS_PATH = "state.json", "bets.csv"
BET_COLS = ["alerted_at", "league", "sport_key", "event_id", "game", "kickoff_utc", "market", "name",
            "point", "bet", "app", "price_cents", "decimal_taken", "fair_at_bet", "edge_pct", "stake",
            "closing_fair", "clv_pct", "result", "profit"]


# ---------- helpers ----------
def parse_ko(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))

def mins_until(iso):
    return (parse_ko(iso) - NOW).total_seconds() / 60

def ct_str(iso):
    return parse_ko(iso).astimezone(CT).strftime("%a %-I:%M %p")

def to_pt(v):
    return None if v in (None, "") else float(v)

def american(d):
    if d <= 1:
        return "n/a"
    return f"+{round((d - 1) * 100)}" if d >= 2 else f"{round(-100 / (d - 1))}"

def bet_label(mkey, name, point):
    if mkey == "h2h":
        return f"{name} ML"
    if mkey == "spreads":
        return f"{name} {point:+g}"
    return f"{name} {point:g}"

def short(team):
    return team.split()[-1]

def notify(title, body, priority="default", tags="", click=None):
    headers = {"Title": title.encode("ascii", "ignore").decode(), "Priority": priority}
    if tags:
        headers["Tags"] = tags
    if click:
        headers["Click"] = click
    try:
        requests.post(f"https://ntfy.sh/{TOPIC}", data=body.encode("utf-8"), headers=headers, timeout=15)
    except Exception as e:
        print("notify failed:", e)
    print(f"[PUSH] {title}\n{body}\n")

def api(path, params, state):
    r = requests.get(f"{BASE}{path}", params={"apiKey": API_KEY, **params}, timeout=30)
    rem = r.headers.get("x-requests-remaining")
    if rem is not None:
        try:
            state["credits_left"] = float(rem)
        except ValueError:
            pass
    if r.status_code != 200:
        raise RuntimeError(f"Odds API {r.status_code}: {r.text[:200]}")
    return r.json()

def devig_power(inv):
    """Power method: removes more of the book's cut from longshots than favorites,
    because books overprice longshots. (Proportional de-vig overstates longshot chances.)"""
    if sum(inv) <= 1:
        return [i / sum(inv) for i in inv]
    lo, hi = 1.0, 3.0
    for _ in range(60):
        k = (lo + hi) / 2
        if sum(i ** k for i in inv) > 1:
            lo = k
        else:
            hi = k
    return [i ** hi for i in inv]

def fair_probs(book):
    out = {}
    for m in book.get("markets", []):
        outs = m.get("outcomes", [])
        if len(outs) != 2:
            continue
        probs = devig_power([1 / o["price"] for o in outs])
        for o, q in zip(outs, probs):
            out[(m["key"], o["name"], o.get("point"))] = q
    return out

def fee_adjusted_decimal(book, d):
    p = 1 / d
    return 1 / (p + C.FEE_RATE.get(book, 0) * p * (1 - p))

def bet_key(event_id, market, name, point):
    return f"{event_id}|{market}|{name}|{'' if point is None else float(point)}"


# ---------- storage ----------
def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            s = json.load(f)
    else:
        s = {}
    for k in ("scanned_slots", "daily_done", "alerted"):
        s.setdefault(k, {})
    return s

def save_state(s):
    cutoff = NOW - timedelta(days=3)
    s["alerted"] = {k: v for k, v in s["alerted"].items() if parse_ko(v) > cutoff}
    for sk in s["scanned_slots"]:
        s["scanned_slots"][sk] = [x for x in s["scanned_slots"][sk] if parse_ko(x.split("|")[0]) > NOW - timedelta(days=1)]
    with open(STATE_PATH, "w") as f:
        json.dump(s, f, indent=1)

def load_bets():
    if not os.path.exists(BETS_PATH):
        return []
    with open(BETS_PATH, newline="") as f:
        return list(csv.DictReader(f))

def save_bets(bets):
    with open(BETS_PATH, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=BET_COLS)
        w.writeheader()
        for b in bets:
            w.writerow({c: b.get(c, "") for c in BET_COLS})


# ---------- scanning ----------
def scan_sport(league, sk, state, bets, new_slots):
    events = api(f"/sports/{sk}/odds", {"bookmakers": ",".join([C.SHARP] + C.TARGET_BOOKS),
                                        "markets": C.SPORTS[league]["markets"], "oddsFormat": "decimal"}, state)
    tracked = {bet_key(b["event_id"], b["market"], b["name"], to_pt(b["point"])): b for b in bets}
    best = {}
    sheet = [f"# {league} fair price sheet\n", f"Updated {NOW_CT.strftime('%a %b %-d, %-I:%M %p')} CT. "
             "If Underdog's % for the **same line** is at or below the last column, it's a bet.\n",
             "| Kickoff | Game | Bet | Fair win % | Underdog: buy if ≤ % |", "|---|---|---|---|---|"]
    ud_slots = {}

    for ev in events:
        ko = ev["commence_time"]
        if parse_ko(ko) <= NOW:
            continue
        books = {b["key"]: b for b in ev.get("bookmakers", [])}
        if C.SHARP not in books:
            continue
        fair = fair_probs(books[C.SHARP])
        game = f'{ev["away_team"]} @ {ev["home_team"]}'

        for (mk, name, pt), q in sorted(fair.items(), key=lambda x: ["h2h", "spreads", "totals"].index(x[0][0])
                                         if x[0][0] in ("h2h", "spreads", "totals") else 9):
            # closing line for alerts we're tracking
            b = tracked.get(bet_key(ev["id"], mk, name, pt))
            if b and not b.get("result"):
                b["closing_fair"] = f"{q:.4f}"
                b["clv_pct"] = f"{(q * float(b['decimal_taken']) - 1) * 100:.2f}"
            # fair sheet
            max_c = q / (1 + C.MIN_EDGE) - C.UNDERDOG_PREDICT_FEE
            buy = str(round(max_c * 100)) if max_c > 0 else "-"
            sheet.append(f"| {ct_str(ko)} | {game} | {bet_label(mk, name, pt)} | {q * 100:.1f} | {buy} |")
            if ko in new_slots:
                lbl = {"h2h": f"{short(name)} ML", "spreads": f"{short(name)} {pt:+g}" if pt is not None else name,
                       "totals": f"{name} {pt:g}" if pt is not None else name}.get(mk, name)
                ud_slots.setdefault(ko, {}).setdefault(game, []).append(f"{lbl} ≤{buy}%")

        # edges at the apps you can bet
        for bk in C.TARGET_BOOKS:
            if bk not in books:
                continue
            for m in books[bk].get("markets", []):
                for o in m.get("outcomes", []):
                    key = (m["key"], o["name"], o.get("point"))
                    if key not in fair or o["price"] <= 1:
                        continue
                    q, d = fair[key], fee_adjusted_decimal(bk, o["price"])
                    edge = q * d - 1
                    if edge < C.MIN_EDGE or q < getattr(C, "MIN_FAIR_PROB", 0.20):
                        continue
                    if mins_until(ko) > getattr(C, "MAX_HOURS_BEFORE_ALERT", 999) * 60:
                        continue
                    k = bet_key(ev["id"], *key)
                    if k in best and best[k]["edge"] >= edge:
                        continue
                    kelly = (q * d - 1) / (d - 1)
                    stake = max(1, round(min(C.KELLY_FRACTION * kelly, C.MAX_BET_PCT) * C.BANKROLL))
                    price = 1 / o["price"]
                    cost_per = price + C.FEE_RATE.get(bk, 0) * price * (1 - price)
                    best[k] = dict(league=league, sk=sk, ev=ev, game=game, ko=ko, market=key[0], name=key[1],
                                   point=key[2], app=bk, price=price, d=d, q=q, edge=edge, stake=stake,
                                   contracts=math.floor(stake / cost_per))

    with open(f"fair_sheet_{league.lower()}.md", "w") as f:
        f.write("\n".join(sheet) + "\n")

    # push new alerts
    lines = []
    for k, e in sorted(best.items(), key=lambda x: -x[1]["edge"]):
        if len(lines) >= getattr(C, "MAX_ALERTS_PER_SCAN", 8):
            break
        repeat = ""
        if k in tracked:
            # already alerted once: only repeat if the price got clearly better (edge up 2+ points)
            if e["edge"] < float(tracked[k]["edge_pct"]) / 100 + 0.02:
                continue
            repeat = "REPEAT at a better price - skip if you already bet this\n"
        else:
            last = state["alerted"].get(k)
            if last and NOW - parse_ko(last) < timedelta(hours=C.REALERT_HOURS):
                continue
        state["alerted"][k] = NOW.isoformat()
        warn = "\n⚠ Unusually big edge - double-check the line in the app" if e["edge"] > 0.10 else ""
        lines.append(repeat + f"{bet_label(e['market'], e['name'], e['point'])} on {e['app'].title()}\n"
                     f"Buy at {round(e['price'] * 100)}¢ or less (payout {(1 + C.MIN_EDGE) / e['q']:.2f}x or more) | ${e['stake']}\n"
                     f"Fair {e['q'] * 100:.1f}% | Edge {e['edge'] * 100:.1f}%\n"
                     f"{e['game']}, {ct_str(e['ko'])}{warn}")
        if k not in tracked:
            bets.append({"alerted_at": NOW.isoformat(), "league": league, "sport_key": sk,
                         "event_id": e["ev"]["id"], "game": e["game"], "kickoff_utc": e["ko"],
                         "market": e["market"], "name": e["name"],
                         "point": "" if e["point"] is None else e["point"],
                         "bet": bet_label(e["market"], e["name"], e["point"]), "app": e["app"],
                         "price_cents": round(e["price"] * 100), "decimal_taken": f"{e['d']:.4f}",
                         "fair_at_bet": f"{e['q']:.4f}", "edge_pct": f"{e['edge'] * 100:.2f}",
                         "stake": e["stake"]})
    if lines:
        if getattr(C, "PAPER_MODE", False):
            notify(f"PAPER - don't bet: {len(lines)} {league} test alert{'s' if len(lines) > 1 else ''}",
                   "Tracking only (PAPER_MODE is on).\n\n" + "\n\n".join(lines), priority="low", tags="test_tube")
        else:
            notify(f"{len(lines)} {league} bet{'s' if len(lines) > 1 else ''} to make", "\n\n".join(lines),
                   priority="high", tags="moneybag")

    # Underdog Predict reminder for this kickoff slot
    if league in C.UNDERDOG_REMINDER_LEAGUES:
        for ko, games in sorted(ud_slots.items()):
            body = "\n\n".join(f"{g}\n" + "\n".join(v) for g, v in games.items())
            notify(f"Underdog check: {league} {ct_str(ko)} games", body + "\n\nBet only if Underdog's % for the same line is at or below these.",
                   tags="mag", click=f"https://github.com/{REPO}/blob/main/fair_sheet_{league.lower()}.md" if REPO else None)
    print(f"{league}: {len(events)} games, {len(best)} edges, {len(lines)} new alerts")


# ---------- results & reports ----------
def grade(b, scores):
    s = {x["name"]: float(x["score"]) for x in scores}
    if b["name"] in ("Over", "Under"):
        diff = sum(s.values()) - float(b["point"])
        if b["name"] == "Under":
            diff = -diff
    else:
        other = [v for k, v in s.items() if k != b["name"]][0]
        diff = s[b["name"]] - other + (float(b["point"]) if b["market"] == "spreads" else 0)
    return "W" if diff > 0 else ("P" if diff == 0 else "L")

def settle(bets, state):
    due = [b for b in bets if not b.get("result") and parse_ko(b["kickoff_utc"]) < NOW - timedelta(hours=4)]
    settled = []
    for sk in sorted({b["sport_key"] for b in due}):
        try:
            games = api(f"/sports/{sk}/scores", {"daysFrom": 3}, state)
        except Exception as e:
            print("scores failed:", e)
            continue
        done = {g["id"]: g["scores"] for g in games if g.get("completed") and g.get("scores")}
        for b in due:
            if b["sport_key"] == sk and b["event_id"] in done:
                r = grade(b, done[b["event_id"]])
                st, d = float(b["stake"]), float(b["decimal_taken"])
                b["result"] = r
                b["profit"] = f"{st * (d - 1) if r == 'W' else (-st if r == 'L' else 0):.2f}"
                settled.append(b)
            elif b["sport_key"] == sk and parse_ko(b["kickoff_utc"]) < NOW - timedelta(days=3):
                b["result"] = "X"   # couldn't grade (game data missing) - excluded from stats
                b["profit"] = "0"
    if settled:
        w = sum(b["result"] == "W" for b in settled)
        l = sum(b["result"] == "L" for b in settled)
        p = sum(float(b["profit"]) for b in settled)
        notify("Results graded", "\n".join(f"{b['result']}  {b['bet']} ({b['profit']})" for b in settled)
               + f"\n\n{w}-{l}, {'+' if p >= 0 else ''}${p:.2f} at recommended stakes", priority="low", tags="clipboard")

def digest(bets):
    s = [b for b in bets if b.get("result") in ("W", "L", "P")]
    clv = [float(b["clv_pct"]) for b in bets if b.get("clv_pct")]
    if not bets:
        notify("Weekly report", "No alerts yet. Quiet weeks are normal - the system only fires when the price is wrong.", tags="bar_chart")
        return
    staked = sum(float(b["stake"]) for b in s)
    profit = sum(float(b["profit"]) for b in s)
    body = (f"All-time alerts: {len(bets)}  |  Graded: {len(s)}\n"
            f"Record: {sum(b['result'] == 'W' for b in s)}-{sum(b['result'] == 'L' for b in s)}-{sum(b['result'] == 'P' for b in s)}\n")
    if staked:
        body += f"Profit: ${profit:.2f} on ${staked:.0f} staked (ROI {profit / staked * 100:.1f}%)\n"
    if clv:
        body += (f"Avg CLV: {sum(clv) / len(clv):+.2f}%  |  Beat the close: {sum(c > 0 for c in clv) / len(clv) * 100:.0f}%\n"
                 "Positive CLV over 50+ alerts = a real edge, even if the record lags.\n")
    wk = [b for b in s if parse_ko(b["alerted_at"]) > NOW - timedelta(days=7)]
    wk_clv = [float(b["clv_pct"]) for b in bets if b.get("clv_pct") and parse_ko(b["alerted_at"]) > NOW - timedelta(days=7)]
    if wk:
        wst, wpr = sum(float(b["stake"]) for b in wk), sum(float(b["profit"]) for b in wk)
        body += (f"\nLAST 7 DAYS: {len(wk)} graded, ${wpr:.2f} (ROI {wpr / wst * 100:.1f}%)"
                 + (f", avg CLV {sum(wk_clv) / len(wk_clv):+.2f}% on {len(wk_clv)}" if wk_clv else "") + "\n")
    body += f"\nRemember to update BANKROLL in config.py (now ${C.BANKROLL})."
    notify("Weekly Edge Finder report", body, tags="bar_chart",
           click=f"https://github.com/{REPO}/blob/main/bets.csv" if REPO else None)


# ---------- main ----------
def main():
    state, bets = load_state(), load_bets()
    print(f"Run at {NOW_CT:%a %b %d %I:%M %p} CT, mode={MODE}")

    if MODE == "test":
        notify("Edge Finder is online", "Test alert. You'll get pushes like this when a bet clears the bar.",
               tags="white_check_mark")
        save_state(state)
        return

    for league, cfg in C.SPORTS.items():
        sk = cfg["key"]
        try:
            events = api(f"/sports/{sk}/events", {}, state)   # free call: what games are coming up
        except Exception as e:
            print(f"{league} events failed:", e)
            continue
        upcoming = [e for e in events if mins_until(e["commence_time"]) > 0]
        if not upcoming:
            continue
        done_slots = state["scanned_slots"].setdefault(sk, [])
        windows = getattr(C, "PREGAME_WINDOWS", [(C.PREGAME_MIN, C.PREGAME_MAX)]) if cfg.get("pregame") else []
        slot_tags, ud_slot_list = [], set()
        for wi, (lo, hi) in enumerate(windows):
            for e in upcoming:
                tag = f'{e["commence_time"]}|{wi}'
                if lo <= mins_until(e["commence_time"]) <= hi and tag not in done_slots:
                    slot_tags.append(tag)
                    if wi == 0:
                        ud_slot_list.add(e["commence_time"])
        slot_tags = sorted(set(slot_tags))
        new_slots = sorted(ud_slot_list)
        # daily scan: first run at/after each scan hour (GitHub runs can start 30+ min late)
        due_hours = [h for h in cfg["daily_hours"] if h <= NOW_CT.hour < h + 3]
        stamp = f"{NOW_CT.date()}-{due_hours[-1]}" if due_hours else None
        daily = (stamp is not None and state["daily_done"].get(sk) != stamp
                 and any(mins_until(e["commence_time"]) <= cfg["lookahead_days"] * 1440 for e in upcoming))
        if not (slot_tags or daily or MODE == "scan"):
            continue
        if state.get("credits_left", 999) < C.CREDIT_RESERVE:
            if not state.get("low_warned"):
                notify("Edge Finder paused", f"Odds API credits are down to {state['credits_left']:.0f}. "
                       "Scanning paused until they reset next month.", priority="high", tags="warning")
                state["low_warned"] = True
            continue
        state["low_warned"] = False
        try:
            scan_sport(league, sk, state, bets, new_slots)
            done_slots.extend(slot_tags)
            if daily:
                state["daily_done"][sk] = stamp
        except Exception as e:
            print(f"{league} scan failed:", e)

    try:
        import props
        props.run(sys.modules[__name__], state)
    except ModuleNotFoundError as e:
        if e.name != "props":
            print("props failed:", e)
    except Exception as e:
        print("props failed:", e)

    today = str(NOW_CT.date())
    if (C.RESULTS_HOUR_CT <= NOW_CT.hour < C.RESULTS_HOUR_CT + 3 and state.get("results_done") != today) or MODE == "scan":
        settle(bets, state)
        state["results_done"] = today
    if (NOW_CT.weekday() == C.DIGEST_WEEKDAY and C.DIGEST_HOUR_CT <= NOW_CT.hour < C.DIGEST_HOUR_CT + 3
            and state.get("digest_done") != today):
        digest(bets)
        state["digest_done"] = today

    save_bets(bets)
    save_state(state)
    print("Credits left:", state.get("credits_left"))


if __name__ == "__main__":
    main()
