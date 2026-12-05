"""Player props tracker (paper mode). Called by scan.py on every run.

For each game ~1.5-3 hours before start it pulls player props from sharp books (Pinnacle, FanDuel,
DraftKings), works out the fair chance of each Over/Under, and compares it to:
  - Underdog pick'em lines (a leg must beat the break-even % for your Champions payouts)
  - Novig / ProphetX / Kalshi prop prices (single bets, same math as game bets)
A second pass 10-60 min before start records the closing fair chance (CLV) for everything logged.
"""
import os, json, csv
from datetime import timedelta
import config as C

STATE_PATH, LOG_PATH = "props_state.json", "props.csv"
COLS = ["alerted_at", "league", "event_id", "game", "kickoff_utc", "market", "player", "side", "point",
        "app", "kind", "alerted", "price_decimal", "fair_at_alert", "edge_pct", "source",
        "closing_fair", "clv_pts", "close_ev_pct"]
LABEL = {"player_pass_yds": "Pass Yds", "player_pass_tds": "Pass TDs", "player_rush_yds": "Rush Yds",
         "player_receptions": "Receptions", "player_reception_yds": "Rec Yds", "player_points": "Points",
         "player_rebounds": "Rebounds", "player_assists": "Assists", "player_threes": "3PM",
         "player_points_rebounds_assists": "PRA"}


def _load():
    st = json.load(open(STATE_PATH)) if os.path.exists(STATE_PATH) else {}
    st.setdefault("done", [])
    rows = list(csv.DictReader(open(LOG_PATH, newline=""))) if os.path.exists(LOG_PATH) else []
    return st, rows

def _save(st, rows, S):
    st["done"] = [t for t in st["done"] if S.parse_ko(t.split("|")[1]) > S.NOW - timedelta(days=2)]
    json.dump(st, open(STATE_PATH, "w"), indent=1)
    with open(LOG_PATH, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in COLS})

def _lines(book):
    out = {}
    for m in book.get("markets", []):
        for o in m.get("outcomes", []):
            player, side, pt = o.get("description"), o.get("name"), o.get("point")
            if player is None or pt is None or side not in ("Over", "Under"):
                continue
            out.setdefault((m["key"], player, float(pt)), {})[side] = o.get("price")
    return out

def _fair_over(key, sharp, S):
    """Fair chance of the Over at this exact line. Pinnacle if it has both sides, else average of others."""
    vals = {}
    for bk, lines in sharp.items():
        s = lines.get(key)
        if s and (s.get("Over") or 0) > 1 and (s.get("Under") or 0) > 1:
            vals[bk] = S.devig_power([1 / s["Over"], 1 / s["Under"]])[0]
    if not vals:
        return None, None
    if "pinnacle" in vals:
        return vals["pinnacle"], "pinnacle"
    return sum(vals.values()) / len(vals), "+".join(sorted(vals))

def _label(r):
    return f'{r["player"]} {r["side"]} {float(r["point"]):g} {LABEL.get(r["market"], r["market"])}'


def run(S, scan_state):
    P = getattr(C, "PROPS", None)
    if not P or not P.get("enabled"):
        return
    st, rows = _load()
    logged = {(r["event_id"], r["market"], r["player"], r["side"], r["point"], r["app"]): r for r in rows}
    leg_alert = P.get("alert_min", 0.60)   # Underdog payouts vary by player, so legs are judged in pairs (below)
    books = P["sharp_books"] + P["dfs_books"] + P["exchange_books"]
    ud_hits, ex_hits = [], []

    for league, cfg in P["sports"].items():
        sk = cfg["key"]
        try:
            events = S.api(f"/sports/{sk}/events", {}, scan_state)
        except Exception as e:
            print(f"props {league} events failed:", e)
            continue
        for ev in events:
            mins = S.mins_until(ev["commence_time"])
            for wi, (lo, hi) in enumerate(P["windows"]):
                tag = f'{ev["id"]}|{ev["commence_time"]}|{wi}'
                if not (lo <= mins <= hi) or tag in st["done"]:
                    continue
                if scan_state.get("credits_left", 999) < C.CREDIT_RESERVE:
                    print("props skipped: low credits")
                    continue
                try:
                    data = S.api(f"/sports/{sk}/events/{ev['id']}/odds",
                                 {"bookmakers": ",".join(books), "markets": ",".join(cfg["markets"]),
                                  "oddsFormat": "decimal"}, scan_state)
                except Exception as e:
                    print(f"props {league} event failed:", e)
                    continue
                st["done"].append(tag)
                bks = {b["key"]: b for b in data.get("bookmakers", [])}
                sharp = {k: _lines(b) for k, b in bks.items() if k in P["sharp_books"]}
                game = f'{ev["away_team"]} @ {ev["home_team"]}'
                fair_cache = {}

                def fair(key):
                    if key not in fair_cache:
                        fair_cache[key] = _fair_over(key, sharp, S)
                    return fair_cache[key]

                # closing pass for anything already logged in this game
                for r in rows:
                    if r["event_id"] == ev["id"]:
                        fo, _ = fair((r["market"], r["player"], float(r["point"])))
                        if fo is not None:
                            q = fo if r["side"] == "Over" else 1 - fo
                            r["closing_fair"] = f"{q:.4f}"
                            r["clv_pts"] = f"{(q - float(r['fair_at_alert'])) * 100:.2f}"
                            if r["kind"] == "exchange":
                                r["close_ev_pct"] = f"{(q * float(r['price_decimal']) - 1) * 100:.2f}"

                if wi != 0:
                    print(f"props {league}: closing pass {game}")
                    continue

                n_found = 0
                for app, b in bks.items():
                    if app not in P["dfs_books"] + P["exchange_books"]:
                        continue
                    for key, sides in _lines(b).items():
                        fo, src = fair(key)
                        if fo is None:
                            continue
                        for side, price in sides.items():
                            q = fo if side == "Over" else 1 - fo
                            k = (ev["id"], key[0], key[1], side, str(key[2]), app)
                            if k in logged:
                                continue
                            if app in P["dfs_books"]:
                                if q < P.get("track_min", 0.57):
                                    continue
                                hit = q >= leg_alert
                                row = dict(kind="dfs", alerted="yes" if hit else "no", price_decimal="",
                                           edge_pct="")
                            else:
                                if not price or price <= 1 or q < C.MIN_FAIR_PROB:
                                    continue
                                d = S.fee_adjusted_decimal(app, price)
                                ev_pct = q * d - 1
                                if ev_pct < C.MIN_EDGE:
                                    continue
                                hit = True
                                row = dict(kind="exchange", alerted="yes", price_decimal=f"{d:.4f}",
                                           edge_pct=f"{ev_pct * 100:.2f}")
                            row.update(alerted_at=S.NOW.isoformat(), league=league, event_id=ev["id"], game=game,
                                       kickoff_utc=ev["commence_time"], market=key[0], player=key[1], side=side,
                                       point=str(key[2]), app=app, fair_at_alert=f"{q:.4f}", source=src)
                            rows.append(row)
                            logged[k] = row
                            n_found += 1
                            if hit:
                                (ud_hits if row["kind"] == "dfs" else ex_hits).append((q, row, price))
                print(f"props {league}: {game} | {n_found} logged")

    # one push per run
    if ud_hits or ex_hits:
        mx = P.get("max_alerts", 10)
        parts = []
        if ex_hits:
            parts.append("SINGLE PROPS (Novig/ProphetX/Kalshi):")
            for q, r, price in sorted(ex_hits, key=lambda x: -float(x[1]["edge_pct"]))[:mx]:
                warn = "  ⚠ big edge - double-check" if float(r["edge_pct"]) > 10 else ""
                parts.append(f'{_label(r)} on {r["app"].title()}\n  payout {price:.2f}x or more | fair {q * 100:.1f}% | edge {r["edge_pct"]}%{warn}')
        if ud_hits:
            top = sorted(ud_hits, key=lambda x: -x[0])[:mx]
            parts.append("UNDERDOG LEGS (fair chance to hit):")
            for q, r, _ in top:
                parts.append(f'{_label(r)}  {q * 100:.1f}%  ({r["game"]})')
            pairs = sorted(((a, b) for i, a in enumerate(top) for b in top[i + 1:]
                            if a[1]["event_id"] != b[1]["event_id"]), key=lambda p: -(p[0][0] * p[1][0]))[:3]
            if pairs:
                parts.append("2-PICK ENTRIES - play only if the app shows at least:")
                for a, b in pairs:
                    need = (1 + C.MIN_EDGE) / (a[0] * b[0])
                    parts.append(f"  {a[1]['player']} + {b[1]['player']}: {need:.2f}x")
            else:
                parts.append("(No 2-pick from different games yet - same-game pairs are skipped.)")
        title = ("PROPS PAPER - don't bet" if P.get("paper", True) else "Props to play") + f": {len(ex_hits) + len(ud_hits)}"
        S.notify(title, "\n".join(parts), priority="default" if P.get("paper", True) else "high", tags="dart")

    # weekly props report alongside the main one
    today = str(S.NOW_CT.date())
    if (S.NOW_CT.weekday() == C.DIGEST_WEEKDAY and C.DIGEST_HOUR_CT <= S.NOW_CT.hour < C.DIGEST_HOUR_CT + 3
            and st.get("digest_done") != today and rows):
        st["digest_done"] = today
        def summ(sub, name):
            c = [float(r["clv_pts"]) for r in sub if r.get("clv_pts")]
            if not sub:
                return f"{name}: none yet"
            s = f"{name}: {len(sub)} logged"
            if c:
                s += f", avg line move {sum(c) / len(c):+.2f} pts, moved our way {sum(x > 0 for x in c) / len(c) * 100:.0f}% ({len(c)} measured)"
            return s
        ex = [r for r in rows if r["kind"] == "exchange"]
        ud = [r for r in rows if r["kind"] == "dfs"]
        S.notify("Weekly PROPS report", "\n".join([
            summ(ex, "Single props (exchanges)"),
            summ([r for r in ud if r["alerted"] == "yes"], f"Underdog legs alerted ({int(leg_alert * 100)}%+)"),
            summ(ud, "All Underdog legs tracked (57%+)"),
            "\nPositive line move = the sharp market moved toward our side before start (that's CLV)."]),
            tags="bar_chart")

    _save(st, rows, S)
