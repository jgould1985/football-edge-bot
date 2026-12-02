import os
import re
import math
import datetime
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET
from urllib.parse import quote
import requests
import numpy as np
import pandas as pd
import nflreadpy as nfl
from google import genai

# ==========================================
# CONFIGURATION & GITHUB SECRETS
# ==========================================
ODDS_KEY = "".join(os.environ["ODDS_API_KEY"].split())
CFBD_KEY = "".join(os.environ["CFBD_API_KEY"].split())
GEMINI_KEY = "".join(os.environ["GEMINI_API_KEY"].split())
NTFY_TOPIC = "".join(os.environ["NTFY_TOPIC"].split())

SEASON = 2026
LOCAL_TZ = ZoneInfo("America/Chicago")
NOW_LOCAL = datetime.datetime.now(LOCAL_TZ)
TODAY_STR = NOW_LOCAL.strftime("%Y-%m-%d")
YESTERDAY_STR = (NOW_LOCAL - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
IS_THURSDAY = (NOW_LOCAL.weekday() == 3)
LOOKAHEAD_END_STR = (NOW_LOCAL + datetime.timedelta(days=4)).strftime("%Y-%m-%d")

PAPER_UNIT = 5.00          # Simulated $5 flat paper-bet unit
SPREAD_EDGE_MIN = 3.0      # Football spread edge (pts)
TOTAL_EDGE_MIN = 3.5       # Football total edge (pts)
NBA_SPREAD_MIN = 3.5       # NBA spread edge (pts)
NBA_TOTAL_MIN = 4.5        # NBA total edge (pts)
NHL_TOTAL_MIN = 0.65       # NHL total edge (goals)
ML_EV_EDGE_MIN = 0.045     # +4.5% minimum true EV edge after exchange fees
MAX_DAILY_PAPER_BETS = 5   # Caps daily paper-bets to top 5 highest-conviction edges
INCLUDE_FCS_GAMES = False
MUST_INCLUDE_CFB = ["Miami", "Alabama", "Auburn"]
LOG_FILE = "paper_bets_log.csv"

EXCHANGE_LABELS = {
    "novig": "Novig",
    "prophetx": "ProphetX",
    "kalshi": "Kalshi",
    "draftkings": "US Book (Underdog Ref)",
    "fanduel": "US Book (Underdog Ref)"
}

# ==========================================
# 1. NTFY PUSH HELPER (AUTO-CHUNKING)
# ==========================================
def send_ntfy(title, body, tags="football", priority="default"):
    url = f"https://ntfy.sh/{NTFY_TOPIC}"
    chunks, current = [], ""
    for block in body.split("\n\n"):
        if len(current) + len(block) + 2 > 3600:
            chunks.append(current.strip())
            current = block + "\n\n"
        else:
            current += block + "\n\n"
    if current.strip():
        chunks.append(current.strip())

    for idx, chunk in enumerate(chunks, 1):
        chunk_title = f"{title} ({idx}/{len(chunks)})" if len(chunks) > 1 else title
        headers = {"Title": chunk_title, "Tags": tags, "Priority": priority, "Markdown": "yes"}
        res = requests.post(url, data=chunk.encode("utf-8"), headers=headers, timeout=15)
        print(f"ntfy push '{chunk_title}': HTTP {res.status_code}")

# ==========================================
# 2. ODDS CONVERSION, EXCHANGE FEES & SCORE SNAPPING
# ==========================================
COMMON_SCORES = [
    0, 3, 6, 7, 10, 13, 14, 16, 17, 20, 21, 23, 24, 27, 28,
    30, 31, 34, 35, 37, 38, 41, 42, 44, 45, 48, 49, 51, 52, 55, 56
]

def snap_football_score(raw_away, raw_home, model_spread):
    def nearest_valid(val):
        return min(COMMON_SCORES, key=lambda x: abs(x - max(0.0, val)))
    away_snap, home_snap = nearest_valid(raw_away), nearest_valid(raw_home)
    if away_snap == home_snap:
        if model_spread < 0:
            cands = [s for s in COMMON_SCORES if s > away_snap]
            home_snap = cands[0] if cands else home_snap + 3
        else:
            cands = [s for s in COMMON_SCORES if s > home_snap]
            away_snap = cands[0] if cands else away_snap + 3
    if model_spread < 0 and home_snap <= away_snap:
        cands = [s for s in COMMON_SCORES if s > away_snap]
        home_snap = cands[0] if cands else away_snap + 3
    elif model_spread > 0 and away_snap <= home_snap:
        cands = [s for s in COMMON_SCORES if s > home_snap]
        away_snap = cands[0] if cands else home_snap + 3
    return away_snap, home_snap

def american_to_decimal(odds):
    if odds is None:
        return None
    return round(1.0 + (odds / 100.0), 3) if odds > 0 else round(1.0 + (100.0 / abs(odds)), 3)

def effective_decimal_after_fee(dec_odds, book_key):
    """Adjusts decimal multiplier for exchange commission (ProphetX 2% on net profit; Novig ~1.5% taker)."""
    if dec_odds is None:
        return 0.0
    profit = dec_odds - 1.0
    if book_key == "prophetx":
        return 1.0 + (profit * 0.98)
    elif book_key == "novig":
        return 1.0 + (profit * 0.985)
    return dec_odds

def american_to_implied_prob(odds):
    if odds is None:
        return None
    return abs(odds) / (abs(odds) + 100.0) if odds < 0 else 100.0 / (odds + 100.0)

def margin_to_win_prob(model_spread, league):
    std_map = {"NFL": 13.5, "CFB": 16.5, "NBA": 11.5, "NHL": 1.55}
    std_dev = std_map.get(league, 13.5)
    z = -model_spread / (std_dev * math.sqrt(2))
    return 0.5 * (1.0 + math.erf(z))

# ==========================================
# 3. AUTO-GRADING PAPER-BET LEDGER
# ==========================================
def fetch_completed_scores(sport_path, date_yyyymmdd):
    """Pulls final scores from ESPN public scoreboard for auto-grading yesterday's paper bets."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport_path}/scoreboard?dates={date_yyyymmdd}"
    scores = {}
    try:
        res = requests.get(url, timeout=12).json()
        for ev in res.get("events", []):
            status = ev.get("status", {}).get("type", {}).get("completed", False)
            if not status:
                continue
            comps = ev["competitions"][0]["competitors"]
            home = next(c for c in comps if c["homeAway"] == "home")
            away = next(c for c in comps if c["homeAway"] == "away")
            h_name = home["team"]["displayName"]
            a_name = away["team"]["displayName"]
            scores[(a_name, h_name)] = (float(away["score"]), float(home["score"]))
    except Exception as e:
        print(f"Score grade fetch warning ({sport_path}): {e}")
    return scores

def grade_pending_paper_bets():
    if not os.path.exists(LOG_FILE):
        cols = [
            "Date", "League", "Matchup", "Bet_Type", "Selection", "Line",
            "Best_Platform", "Best_Multiplier", "Min_Multiplier", "Stake",
            "Status", "Final_Score", "PnL"
        ]
        pd.DataFrame(columns=cols).to_csv(LOG_FILE, index=False)
        return "Ledger initialized ($0.00 P&L)."

    df = pd.read_csv(LOG_FILE)
    if df.empty or "PENDING" not in df["Status"].values:
        settled = df[df["Status"].isin(["WIN", "LOSS", "PUSH"])]
        wins = (settled["Status"] == "WIN").sum()
        losses = (settled["Status"] == "LOSS").sum()
        pnl = settled["PnL"].sum() if not settled.empty else 0.0
        return f"Paper Record: {wins}W-{losses}L | Net P&L: ${pnl:+.2f}"

    sport_paths = {
        "NFL": "football/nfl",
        "CFB": "football/college-football",
        "NBA": "basketball/nba",
        "NHL": "hockey/nhl"
    }

    pending_dates = df[df["Status"] == "PENDING"]["Date"].unique()
    score_lookup = {}
    for d in pending_dates:
        d_clean = str(d).replace("-", "")
        for lg, path in sport_paths.items():
            score_lookup[(lg, str(d))] = fetch_completed_scores(path, d_clean)

    for idx, row in df[df["Status"] == "PENDING"].iterrows():
        games = score_lookup.get((row["League"], str(row["Date"])), {})
        away_team, home_team = row["Matchup"].split(" @ ")
        matched_score = games.get((away_team, home_team))
        if not matched_score:
            continue

        a_pts, h_pts = matched_score
        df.at[idx, "Final_Score"] = f"{int(a_pts)}-{int(h_pts)}"
        mult = float(row["Best_Multiplier"])
        stake = float(row["Stake"])

        if row["Bet_Type"] == "ML":
            winner = home_team if h_pts > a_pts else (away_team if a_pts > h_pts else "TIE")
            if winner == "TIE":
                df.at[idx, "Status"], df.at[idx, "PnL"] = "PUSH", 0.0
            elif row["Selection"] == winner:
                df.at[idx, "Status"], df.at[idx, "PnL"] = "WIN", round(stake * (mult - 1.0), 2)
            else:
                df.at[idx, "Status"], df.at[idx, "PnL"] = "LOSS", -stake

        elif row["Bet_Type"] == "SPREAD":
            line = float(row["Line"])
            # Selection is either home_team or away_team; Line is that team's spread
            margin = (h_pts - a_pts) if row["Selection"] == home_team else (a_pts - h_pts)
            cover = margin + line
            if cover > 0:
                df.at[idx, "Status"], df.at[idx, "PnL"] = "WIN", round(stake * (mult - 1.0), 2)
            elif cover < 0:
                df.at[idx, "Status"], df.at[idx, "PnL"] = "LOSS", -stake
            else:
                df.at[idx, "Status"], df.at[idx, "PnL"] = "PUSH", 0.0

        elif row["Bet_Type"] == "TOTAL":
            line = float(row["Line"])
            total_pts = a_pts + h_pts
            if (row["Selection"] == "OVER" and total_pts > line) or (row["Selection"] == "UNDER" and total_pts < line):
                df.at[idx, "Status"], df.at[idx, "PnL"] = "WIN", round(stake * (mult - 1.0), 2)
            elif total_pts == line:
                df.at[idx, "Status"], df.at[idx, "PnL"] = "PUSH", 0.0
            else:
                df.at[idx, "Status"], df.at[idx, "PnL"] = "LOSS", -stake

    df.to_csv(LOG_FILE, index=False)
    settled = df[df["Status"].isin(["WIN", "LOSS", "PUSH"])]
    wins = (settled["Status"] == "WIN").sum()
    losses = (settled["Status"] == "LOSS").sum()
    pushes = (settled["Status"] == "PUSH").sum()
    pnl = settled["PnL"].sum() if not settled.empty else 0.0
    roi = (pnl / (len(settled) * PAPER_UNIT) * 100) if len(settled) > 0 else 0.0
    return f"Paper Record: {wins}W-{losses}L-{pushes}P | Net P&L: ${pnl:+.2f} ({roi:+.1f}% ROI)"

# ==========================================
# 4. FETCH ODDS ACROSS EXCHANGES (NOVIG, PROPHETX, KALSHI) & US BOOKS
# ==========================================
def get_exchange_and_book_odds(sport_key, league_label, start_date_str, end_date_str):
    url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds"
    params = {
        "apiKey": ODDS_KEY,
        "regions": "us,us_ex",
        "bookmakers": "novig,prophetx,kalshi,draftkings,fanduel",
        "markets": "spreads,totals,h2h",
        "oddsFormat": "american"
    }
    res = requests.get(url, params=params, timeout=15).json()
    if isinstance(res, dict) and "message" in res:
        print(f"Odds API Warning ({sport_key}): {res['message']}")
        return pd.DataFrame()

    games = []
    for g in res:
        utc_dt = datetime.datetime.fromisoformat(g['commence_time'].replace("Z", "+00:00"))
        local_dt = utc_dt.astimezone(LOCAL_TZ)
        game_date = local_dt.strftime("%Y-%m-%d")
        if not (start_date_str <= game_date <= end_date_str):
            continue

        home, away = g['home_team'], g['away_team']
        best_home_ml = {"book": None, "odds": None, "eff_dec": 0.0, "raw_dec": None}
        best_away_ml = {"book": None, "odds": None, "eff_dec": 0.0, "raw_dec": None}
        best_home_sp = {"book": None, "point": None, "odds": None, "eff_dec": 0.0, "raw_dec": None}
        best_away_sp = {"book": None, "point": None, "odds": None, "eff_dec": 0.0, "raw_dec": None}
        best_over = {"book": None, "point": None, "odds": None, "eff_dec": 0.0, "raw_dec": None}
        best_under = {"book": None, "point": None, "odds": None, "eff_dec": 0.0, "raw_dec": None}

        # Consensus market anchor (median across available books)
        consensus_spreads, consensus_totals = [], []

        for bm in g.get('bookmakers', []):
            b_key = bm['key']
            for m in bm.get('markets', []):
                if m['key'] == 'h2h':
                    for o in m['outcomes']:
                        dec = american_to_decimal(o['price'])
                        eff = effective_decimal_after_fee(dec, b_key)
                        if o['name'] == home and eff > best_home_ml['eff_dec']:
                            best_home_ml = {"book": b_key, "odds": o['price'], "eff_dec": eff, "raw_dec": dec}
                        elif o['name'] == away and eff > best_away_ml['eff_dec']:
                            best_away_ml = {"book": b_key, "odds": o['price'], "eff_dec": eff, "raw_dec": dec}

                elif m['key'] == 'spreads':
                    for o in m['outcomes']:
                        dec = american_to_decimal(o['price'])
                        eff = effective_decimal_after_fee(dec, b_key)
                        if o['name'] == home:
                            consensus_spreads.append(o['point'])
                            if eff > best_home_sp['eff_dec']:
                                best_home_sp = {"book": b_key, "point": o['point'], "odds": o['price'], "eff_dec": eff, "raw_dec": dec}
                        elif o['name'] == away:
                            if eff > best_away_sp['eff_dec']:
                                best_away_sp = {"book": b_key, "point": o['point'], "odds": o['price'], "eff_dec": eff, "raw_dec": dec}

                elif m['key'] == 'totals':
                    for o in m['outcomes']:
                        dec = american_to_decimal(o['price'])
                        eff = effective_decimal_after_fee(dec, b_key)
                        if o['name'] == 'Over':
                            consensus_totals.append(o['point'])
                            if eff > best_over['eff_dec']:
                                best_over = {"book": b_key, "point": o['point'], "odds": o['price'], "eff_dec": eff, "raw_dec": dec}
                        elif o['name'] == 'Under':
                            if eff > best_under['eff_dec']:
                                best_under = {"book": b_key, "point": o['point'], "odds": o['price'], "eff_dec": eff, "raw_dec": dec}

        if not consensus_totals and best_home_ml['odds'] is None:
            continue

        games.append({
            "League": league_label,
            "Game_Date": game_date,
            "Is_Today": (game_date == TODAY_STR),
            "Kickoff_Time": local_dt.strftime("%a %I:%M %p CST"),
            "Away": away,
            "Home": home,
            "Vegas_Spread": float(np.median(consensus_spreads)) if consensus_spreads else 0.0,
            "Vegas_Total": float(np.median(consensus_totals)) if consensus_totals else 0.0,
            "Best_Home_ML": best_home_ml,
            "Best_Away_ML": best_away_ml,
            "Best_Home_SP": best_home_sp,
            "Best_Away_SP": best_away_sp,
            "Best_Over": best_over,
            "Best_Under": best_under
        })
    return pd.DataFrame(games)

# ==========================================
# 5. PAPER-BET & PLATFORM EVALUATOR
# ==========================================
def evaluate_paper_opportunities(row, model_spread, model_total, away_short, home_short, spread_min, total_min):
    league = row['League']
    if league in ("NFL", "CFB"):
        raw_home = (model_total - model_spread) / 2
        raw_away = (model_total + model_spread) / 2
        away_s, home_s = snap_football_score(raw_away, raw_home, model_spread)
        proj_score = f"{away_short} {away_s} - {home_short} {home_s}"
    else:
        proj_score = f"{away_short} {round((model_total + model_spread)/2, 1)} - {home_short} {round((model_total - model_spread)/2, 1)}"

    candidates = []
    home_win_prob = margin_to_win_prob(model_spread, league)
    away_win_prob = 1.0 - home_win_prob

    # 1. Check Moneyline +EV across exchanges (minimum multiplier = 1 / model_prob + 4.5% edge)
    for side_name, full_name, win_prob, best_ml in [
        (home_short, row['Home'], home_win_prob, row['Best_Home_ML']),
        (away_short, row['Away'], away_win_prob, row['Best_Away_ML'])
    ]:
        if best_ml['odds'] is not None and win_prob > 0.05:
            eff_implied = 1.0 / best_ml['eff_dec']
            ev_edge = win_prob - eff_implied
            min_req_mult = round(1.0 / max(0.05, win_prob - ML_EV_EDGE_MIN), 2)
            if ev_edge >= ML_EV_EDGE_MIN and best_ml['raw_dec'] >= min_req_mult:
                plat = EXCHANGE_LABELS.get(best_ml['book'], best_ml['book'])
                candidates.append({
                    "League": league, "Game_Date": row['Game_Date'], "Kickoff_Time": row['Kickoff_Time'],
                    "Matchup": f"{row['Away']} @ {row['Home']}",
                    "Bet_Type": "ML", "Selection": full_name, "Selection_Short": f"{side_name} ML",
                    "Line": 0.0, "Best_Platform": plat,
                    "Best_Multiplier": best_ml['raw_dec'], "Min_Multiplier": min_req_mult,
                    "Edge_Metric": round(ev_edge * 100, 1),
                    "Summary": f"Paper-Bet ${PAPER_UNIT:.0f} on **{side_name} ML** via **{plat}** (Current: {best_ml['raw_dec']:.2f}x | Min: {min_req_mult:.2f}x | +{ev_edge*100:.1f}% EV)"
                })

    # 2. Check Spread / Puck Line Edge
    for side_name, full_name, best_sp, is_home in [
        (home_short, row['Home'], row['Best_Home_SP'], True),
        (away_short, row['Away'], row['Best_Away_SP'], False)
    ]:
        if best_sp['point'] is not None:
            sp_line = best_sp['point']
            # Positive edge means team covers by more than spread_min
            edge_pts = round((sp_line - model_spread) if is_home else (sp_line + model_spread), 2)
            if edge_pts >= spread_min and best_sp['raw_dec'] >= 1.87:
                plat = EXCHANGE_LABELS.get(best_sp['book'], best_sp['book'])
                candidates.append({
                    "League": league, "Game_Date": row['Game_Date'], "Kickoff_Time": row['Kickoff_Time'],
                    "Matchup": f"{row['Away']} @ {row['Home']}",
                    "Bet_Type": "SPREAD", "Selection": full_name, "Selection_Short": f"{side_name} {sp_line:+g}",
                    "Line": sp_line, "Best_Platform": plat,
                    "Best_Multiplier": best_sp['raw_dec'], "Min_Multiplier": 1.87,
                    "Edge_Metric": round((edge_pts / spread_min) * 5.0, 1),
                    "Summary": f"Paper-Bet ${PAPER_UNIT:.0f} on **{side_name} {sp_line:+g}** via **{plat}** (Current: {best_sp['raw_dec']:.2f}x | Min: 1.87x | +{edge_pts:g} pt edge)"
                })

    # 3. Check Totals (Over / Under) Edge
    if row['Best_Over']['point'] is not None:
        o_line = row['Best_Over']['point']
        over_edge = round(model_total - o_line, 2)
        if over_edge >= total_min and row['Best_Over']['raw_dec'] >= 1.87:
            plat = EXCHANGE_LABELS.get(row['Best_Over']['book'], row['Best_Over']['book'])
            candidates.append({
                "League": league, "Game_Date": row['Game_Date'], "Kickoff_Time": row['Kickoff_Time'],
                "Matchup": f"{row['Away']} @ {row['Home']}",
                "Bet_Type": "TOTAL", "Selection": "OVER", "Selection_Short": f"OVER {o_line}",
                "Line": o_line, "Best_Platform": plat,
                "Best_Multiplier": row['Best_Over']['raw_dec'], "Min_Multiplier": 1.87,
                "Edge_Metric": round((over_edge / total_min) * 5.0, 1),
                "Summary": f"Paper-Bet ${PAPER_UNIT:.0f} on **{away_short}/{home_short} OVER {o_line}** via **{plat}** (Current: {row['Best_Over']['raw_dec']:.2f}x | Min: 1.87x | +{over_edge:g} edge)"
            })

    if row['Best_Under']['point'] is not None:
        u_line = row['Best_Under']['point']
        under_edge = round(u_line - model_total, 2)
        if under_edge >= total_min and row['Best_Under']['raw_dec'] >= 1.87:
            plat = EXCHANGE_LABELS.get(row['Best_Under']['book'], row['Best_Under']['book'])
            candidates.append({
                "League": league, "Game_Date": row['Game_Date'], "Kickoff_Time": row['Kickoff_Time'],
                "Matchup": f"{row['Away']} @ {row['Home']}",
                "Bet_Type": "TOTAL", "Selection": "UNDER", "Selection_Short": f"UNDER {u_line}",
                "Line": u_line, "Best_Platform": plat,
                "Best_Multiplier": row['Best_Under']['raw_dec'], "Min_Multiplier": 1.87,
                "Edge_Metric": round((under_edge / total_min) * 5.0, 1),
                "Summary": f"Paper-Bet ${PAPER_UNIT:.0f} on **{away_short}/{home_short} UNDER {u_line}** via **{plat}** (Current: {row['Best_Under']['raw_dec']:.2f}x | Min: 1.87x | +{under_edge:g} edge)"
            })

    proj_row = {
        **row, "Away_Short": away_short, "Home_Short": home_short,
        "Model_Spread": model_spread, "Model_Total": model_total, "Proj_Score": proj_score
    }
    return proj_row, candidates

# ==========================================
# 6. SPORT EFFICIENCY ENGINES (NFL, CFB, NBA, NHL)
# ==========================================
CFB_ALIASES = {
    "ole miss": "mississippi", "mississippi state": "mississippi state",
    "uconn": "connecticut", "umass": "massachusetts", "pitt": "pittsburgh",
    "nc state": "north carolina state", "north carolina st": "north carolina state",
    "miami hurricanes": "miami", "miami (fl)": "miami",
    "miami (oh)": "miami oh", "miami redhawks": "miami oh",
    "usc": "southern california", "ucf": "central florida",
    "unlv": "nevada las vegas", "utep": "texas el paso",
    "utsa": "texas san antonio", "smu": "southern methodist",
    "tcu": "texas christian", "byu": "brigham young",
    "lsu": "louisiana state", "ul monroe": "louisiana monroe",
    "app state": "appalachian state", "san jose st": "san jose state",
    "san diego st": "san diego state", "fresno st": "fresno state",
    "boise st": "boise state", "colorado st": "colorado state",
    "utah st": "utah state", "oregon st": "oregon state",
    "washington st": "washington state", "arizona st": "arizona state",
    "michigan st": "michigan state", "ohio st": "ohio state",
    "penn st": "penn state", "iowa st": "iowa state",
    "kansas st": "kansas state", "oklahoma st": "oklahoma state",
    "florida st": "florida state", "mississippi st": "mississippi state"
}

def normalize_cfb_name(raw_name, known_schools):
    name = re.sub(r'\s+', ' ', re.sub(r'[()&\'.,-]', ' ', re.sub(r'\bst\.?\b', 'state', raw_name.lower().strip()))).strip()
    for alias, canonical in CFB_ALIASES.items():
        if name == alias or name.startswith(alias + " "):
            return canonical
    for school in sorted(known_schools, key=len, reverse=True):
        s_clean = re.sub(r'\s+', ' ', re.sub(r'[()&\'.,-]', ' ', school.lower())).strip()
        if name == s_clean or name.startswith(s_clean + " "):
            return s_clean
    return name

def run_nfl(start_date, end_date):
    odds_df = get_exchange_and_book_odds("americanfootball_nfl", "NFL", start_date, end_date)
    if odds_df.empty:
        return pd.DataFrame(), []
    pbp = nfl.load_pbp([SEASON]).to_pandas()
    pbp = pbp[(pbp['pass'] == 1) | (pbp['rush'] == 1)].dropna(subset=['epa', 'posteam', 'defteam'])
    recent_pbp = pbp[pbp['week'] >= max(1, pbp['week'].max() - 3)]
    off_epa = (0.7 * pbp.groupby('posteam')['epa'].mean() + 0.3 * recent_pbp.groupby('posteam')['epa'].mean()).to_dict()
    def_epa = (0.7 * pbp.groupby('defteam')['epa'].mean() + 0.3 * recent_pbp.groupby('defteam')['epa'].mean()).to_dict()

    teams_info = nfl.load_teams().to_pandas()
    name_to_abbr = dict(zip(teams_info['team_name'], teams_info['team_abbr']))
    name_to_abbr.update({"Washington Commanders": "WAS", "Los Angeles Rams": "LA", "Los Angeles Chargers": "LAC"})

    projs, cands = [], []
    for _, row in odds_df.iterrows():
        h_abbr, a_abbr = name_to_abbr.get(row['Home']), name_to_abbr.get(row['Away'])
        if not h_abbr or not a_abbr:
            continue
        h_net = off_epa.get(h_abbr, 0) - def_epa.get(h_abbr, 0)
        a_net = off_epa.get(a_abbr, 0) - def_epa.get(a_abbr, 0)
        m_spread = round(-((h_net - a_net) * 55 + 2.0), 1)
        m_total = round(44.5 + (off_epa.get(h_abbr, 0) + off_epa.get(a_abbr, 0) + def_epa.get(h_abbr, 0) + def_epa.get(a_abbr, 0)) * 28, 1)
        p, c = evaluate_paper_opportunities(row, m_spread, m_total, row['Away'].split()[-1], row['Home'].split()[-1], SPREAD_EDGE_MIN, TOTAL_EDGE_MIN)
        projs.append(p)
        if row['Is_Today']:
            cands.extend(c)
    return pd.DataFrame(projs), cands

def run_cfb(start_date, end_date):
    odds_df = get_exchange_and_book_odds("americanfootball_ncaaf", "CFB", start_date, end_date)
    if odds_df.empty:
        return pd.DataFrame(), []
    headers = {"Authorization": f"Bearer {CFBD_KEY}"}
    fbs_res = requests.get(f"https://api.collegefootballdata.com/teams/fbs?year={SEASON}", headers=headers, timeout=15).json()
    fbs_schools = [t['school'] for t in fbs_res]
    fbs_norm_set = {normalize_cfb_name(s, fbs_schools) for s in fbs_schools}
    sp_res = requests.get(f"https://api.collegefootballdata.com/ratings/sp?year={SEASON}", headers=headers, timeout=15).json()
    sp_map = {normalize_cfb_name(t['team'], fbs_schools): t for t in sp_res if t.get('rating') is not None}
    rank_res = requests.get(f"https://api.collegefootballdata.com/rankings?year={SEASON}", headers=headers, timeout=15).json()
    top25 = set()
    if rank_res:
        latest_week = max(rank_res, key=lambda x: x['week'])
        for poll in latest_week.get('polls', []):
            if poll['poll'] == 'AP Top 25':
                for r in poll['ranks']:
                    top25.add(normalize_cfb_name(r['school'], fbs_schools))
    for extra in MUST_INCLUDE_CFB:
        top25.add(normalize_cfb_name(extra, fbs_schools))

    projs, cands = [], []
    for _, row in odds_df.iterrows():
        h_norm, a_norm = normalize_cfb_name(row['Home'], fbs_schools), normalize_cfb_name(row['Away'], fbs_schools)
        if h_norm not in top25 and a_norm not in top25:
            continue
        if not INCLUDE_FCS_GAMES and (h_norm not in fbs_norm_set or a_norm not in fbs_norm_set):
            continue
        h_match, a_match = sp_map.get(h_norm), sp_map.get(a_norm)
        if not h_match or not a_match:
            continue
        m_spread = round(-((h_match['rating'] - a_match['rating']) * 0.85 + 2.5), 1)
        m_total = round((h_match['offense']['rating'] + a_match['defense']['rating'] + a_match['offense']['rating'] + h_match['defense']['rating']) / 2, 1)
        p, c = evaluate_paper_opportunities(row, m_spread, m_total, a_match['team'], h_match['team'], SPREAD_EDGE_MIN, TOTAL_EDGE_MIN)
        projs.append(p)
        if row['Is_Today']:
            cands.extend(c)
    return pd.DataFrame(projs), cands

def get_yesterdays_teams(sport_path):
    """Identifies teams that played yesterday to apply Back-to-Back fatigue penalties."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport_path}/scoreboard?dates={YESTERDAY_STR.replace('-', '')}"
    b2b_teams = set()
    try:
        res = requests.get(url, timeout=10).json()
        for ev in res.get("events", []):
            for comp in ev["competitions"][0]["competitors"]:
                b2b_teams.add(comp["team"]["displayName"])
    except Exception:
        pass
    return b2b_teams

def run_nba_today():
    odds_df = get_exchange_and_book_odds("basketball_nba", "NBA", TODAY_STR, TODAY_STR)
    if odds_df.empty:
        return []
    b2b_teams = get_yesterdays_teams("basketball/nba")

    # Pull NBA Net Rating & Pace via nba_api (fallback to ESPN standings if NBA.com rate-limits cloud IPs)
    team_metrics = {}
    try:
        from nba_api.stats.endpoints import leaguedashteamstats
        stats_df = leaguedashteamstats.LeagueDashTeamStats(measure_type_detailed_defense='Advanced', timeout=10).get_data_frames()[0]
        for _, r in stats_df.iterrows():
            team_metrics[r['TEAM_NAME']] = (float(r['OFF_RATING']), float(r['DEF_RATING']), float(r['PACE']))
    except Exception:
                espn_res = requests.get("https://site.api.espn.com/apis/v2/sports/basketball/nba/standings", timeout=12).json()
        for conf in espn_res.get("children", []):
            for entry in conf.get("standings", {}).get("entries", []):
                name = entry["team"]["displayName"]
                st = {s["name"]: float(s["value"]) for s in entry.get("stats", []) if "value" in s and s["value"] is not None}
                team_metrics[name] = (st.get("avgPointsFor", 114.0), st.get("avgPointsAgainst", 114.0), 99.5)

    cands = []
    for _, row in odds_df.iterrows():
        h_off, h_def, h_pace = team_metrics.get(row['Home'], (114.0, 114.0, 99.5))
        a_off, a_def, a_pace = team_metrics.get(row['Away'], (114.0, 114.0, 99.5))
        avg_pace = (h_pace + a_pace) / 200.0
        h_net = (h_off - h_def) * avg_pace
        a_net = (a_off - a_def) * avg_pace

        # Apply -2.5 pt Back-to-Back fatigue adjustment + 2.3 pt Home Court Advantage
        b2b_adj = (-2.5 if row['Home'] in b2b_teams else 0.0) + (2.5 if row['Away'] in b2b_teams else 0.0)
        m_spread = round(-((h_net - a_net) * 0.85 + 2.3 + b2b_adj), 1)
        m_total = round((((h_off + a_def) / 2.0) + ((a_off + h_def) / 2.0)) * avg_pace, 1)
        _, c = evaluate_paper_opportunities(row, m_spread, m_total, row['Away'].split()[-1], row['Home'].split()[-1], NBA_SPREAD_MIN, NBA_TOTAL_MIN)
        cands.extend(c)
    return cands

def run_nhl_today():
    odds_df = get_exchange_and_book_odds("icehockey_nhl", "NHL", TODAY_STR, TODAY_STR)
    if odds_df.empty:
        return []
    b2b_teams = get_yesterdays_teams("hockey/nhl")

    # Pull NHL standings + shot/goal differential from official NHL API
    nhl_res = requests.get("https://api-web.nhle.com/v1/standings/now", timeout=15).json()
    team_stats = {}
    for t in nhl_res.get("standings", []):
        name = t.get("teamName", {}).get("default", "")
        gp = max(1, t.get("gamesPlayed", 1))
        gf_pg = t.get("goalFor", 3.0 * gp) / gp
        ga_pg = t.get("goalAgainst", 3.0 * gp) / gp
        # Blend actual goals with point-percentage strength to regress shooting-percentage luck
        pts_pct = t.get("pointPctg", 0.500)
        regressed_diff = ((gf_pg - ga_pg) * 0.65) + ((pts_pct - 0.500) * 3.2 * 0.35)
        team_stats[name] = (gf_pg, ga_pg, regressed_diff)

    cands = []
    for _, row in odds_df.iterrows():
        h_gf, h_ga, h_diff = next((v for k, v in team_stats.items() if k in row['Home'] or row['Home'].split()[-1] in k), (3.05, 3.05, 0.0))
        a_gf, a_ga, a_diff = next((v for k, v in team_stats.items() if k in row['Away'] or row['Away'].split()[-1] in k), (3.05, 3.05, 0.0))

        # Apply -0.25 goal Back-to-Back fatigue penalty + 0.22 goal Home Ice Advantage
        b2b_adj = (-0.25 if row['Home'] in b2b_teams else 0.0) + (0.25 if row['Away'] in b2b_teams else 0.0)
        m_spread = round(-((h_diff - a_diff) * 0.8 + 0.22 + b2b_adj), 2)
        m_total = round(((h_gf + a_ga) / 2.0) + ((a_gf + h_ga) / 2.0) - (0.15 if (row['Home'] in b2b_teams or row['Away'] in b2b_teams) else 0.0), 2)
        _, c = evaluate_paper_opportunities(row, m_spread, m_total, row['Away'].split()[-1], row['Home'].split()[-1], 1.35, NHL_TOTAL_MIN)
        cands.extend(c)
    return cands

# ==========================================
# 7. LIVE NEWS & PAPER-BET CONTEXT VALIDATION
# ==========================================
def fetch_game_news(matchup, league):
    query = quote(f'{matchup} {league} injury OR starting goalie OR quarterback OR lineup OR weather')
    rss_url = f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"
    try:
        res = requests.get(rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        root = ET.fromstring(res.content)
        headlines = [f"- {item.find('title').text}" for item in root.findall('.//item')[:4] if item.find('title') is not None]
        return "\n".join(headlines) if headlines else "- No major injury/lineup headlines found."
    except Exception:
        return "- News check skipped."

def validate_paper_bets(top_cands):
    bundle = ""
    for i, c in enumerate(top_cands, 1):
        headlines = fetch_game_news(c['Matchup'], c['League'])
        bundle += f"{i}. [{c['League']}] {c['Matchup']} -> {c['Summary']}\n   Headlines:\n{headlines}\n\n"

    prompt = f"""
    You are a sharp multi-sport risk analyst evaluating paper-bets across Novig, ProphetX, Kalshi, and US books.
    Check these top {len(top_cands)} simulated $5 paper-bets against today's live headlines:

    {bundle}

    For each numbered play, provide 2 crisp lines:
    - **Context:** Key injuries, starting QB/goalie confirmation, rest/B2B, or weather from the headlines.
    - **Confidence:** **STRONG LOG** (edge holds up) or **FADE WARNING** (headline explains why the exchange price is cheap).
    """
    client = genai.Client(api_key=GEMINI_KEY)
    return client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt).text

# ==========================================
# MAIN EXECUTION
# ==========================================
print(f"Running daily check for {TODAY_STR} (Thursday Pick'em Lookahead: {IS_THURSDAY})...")

# 1. Auto-Grade Yesterday's Paper Bets & Load Running Ledger
ledger_status = grade_pending_paper_bets()
print(ledger_status)

# 2. Run Football Models (Thu->Mon window on Thursday; Today-only on all other days)
fb_end = LOOKAHEAD_END_STR if IS_THURSDAY else TODAY_STR
nfl_df, nfl_cands = run_nfl(TODAY_STR, fb_end)
cfb_df, cfb_cands = run_cfb(TODAY_STR, fb_end)
football_df = pd.concat([nfl_df, cfb_df], ignore_index=True)

if IS_THURSDAY and not football_df.empty:
    pickem_lines = [
        f"**[{r['League']}] {r['Proj_Score']}** ({r['Kickoff_Time']})\nMarket: {r['Home_Short']} {r['Vegas_Spread']:+g} | O/U {r['Vegas_Total']}"
        for _, r in football_df.sort_values(by=["League", "Game_Date", "Kickoff_Time"]).iterrows()
    ]
    send_ntfy(
        title=f"Weekend Pick'em Projections ({TODAY_STR} to {fb_end})",
        body="\n\n".join(pickem_lines),
        tags="football,clipboard"
    )

# 3. Collect Same-Day Paper-Bet Opportunities Across All 4 Sports
all_cands = nfl_cands + cfb_cands + run_nba_today() + run_nhl_today()

if not all_cands:
    print(f"No +EV paper-bet edges met thresholds today ({TODAY_STR}).")
else:
    top_cands = sorted(all_cands, key=lambda x: x['Edge_Metric'], reverse=True)[:MAX_DAILY_PAPER_BETS]

    # Append new paper-bets to paper_bets_log.csv (avoid duplicates if run twice in one day)
    log_df = pd.read_csv(LOG_FILE)
    new_rows = []
    for c in top_cands:
        already_logged = ((log_df["Date"] == c["Game_Date"]) & (log_df["Matchup"] == c["Matchup"]) & (log_df["Bet_Type"] == c["Bet_Type"])).any()
        if not already_logged:
            new_rows.append({
                "Date": c["Game_Date"], "League": c["League"], "Matchup": c["Matchup"],
                "Bet_Type": c["Bet_Type"], "Selection": c["Selection"], "Line": c["Line"],
                "Best_Platform": c["Best_Platform"], "Best_Multiplier": c["Best_Multiplier"],
                "Min_Multiplier": c["Min_Multiplier"], "Stake": PAPER_UNIT,
                "Status": "PENDING", "Final_Score": "", "PnL": 0.0
            })
    if new_rows:
        log_df = pd.concat([log_df, pd.DataFrame(new_rows)], ignore_index=True)
        log_df.to_csv(LOG_FILE, index=False)

    ai_notes = validate_paper_bets(top_cands)
    bet_lines = [f"{i}. [{c['League']}] {c['Summary']}" for i, c in enumerate(top_cands, 1)]
    full_msg = f"**{ledger_status}**\n\n" + "\n\n".join(bet_lines) + "\n\n---\n\n" + ai_notes

    send_ntfy(
        title=f"Daily Paper-Bet Log ({len(top_cands)} Plays - {TODAY_STR})",
        body=full_msg,
        tags="chart_with_upwards_trend,moneybag",
        priority="high"
    )