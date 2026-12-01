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
IS_THURSDAY = (NOW_LOCAL.weekday() == 3)  # Monday=0 ... Thursday=3
LOOKAHEAD_END_STR = (NOW_LOCAL + datetime.timedelta(days=4)).strftime("%Y-%m-%d")  # Thu -> Mon

# Edge Thresholds
SPREAD_EDGE_MIN = 3.0      # Football spread edge (pts)
TOTAL_EDGE_MIN = 3.5       # Football/NBA total edge (pts)
NBA_SPREAD_MIN = 3.5       # NBA spread edge (pts)
NHL_TOTAL_MIN = 0.6        # NHL total edge (goals)
ML_EV_EDGE_MIN = 0.045     # +4.5% win-probability edge over de-vigged book line
MAX_RESEARCH_GAMES = 6
INCLUDE_FCS_GAMES = False
MUST_INCLUDE_CFB = ["Miami", "Alabama", "Auburn"]

# ==========================================
# 1. NTFY PUSH HELPER (AUTO-SPLITS LONG MESSAGES)
# ==========================================
def send_ntfy(title, body, tags="football", priority="default"):
    url = f"https://ntfy.sh/{NTFY_TOPIC}"
    # ntfy caps message bodies around 4096 bytes; chunk safely if Thursday slate is large
    chunks = []
    current = ""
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
        headers = {
            "Title": chunk_title,
            "Tags": tags,
            "Priority": priority,
            "Markdown": "yes"
        }
        res = requests.post(url, data=chunk.encode("utf-8"), headers=headers, timeout=15)
        print(f"ntfy push '{chunk_title}': HTTP {res.status_code}")

# ==========================================
# 2. SCORE SNAPPER & PROBABILITY HELPERS
# ==========================================
COMMON_SCORES = [
    0, 3, 6, 7, 10, 13, 14, 16, 17, 20, 21, 23, 24, 27, 28,
    30, 31, 34, 35, 37, 38, 41, 42, 44, 45, 48, 49, 51, 52, 55, 56
]

def snap_football_score(raw_away, raw_home, model_spread):
    def nearest_valid(val):
        return min(COMMON_SCORES, key=lambda x: abs(x - max(0.0, val)))

    away_snap = nearest_valid(raw_away)
    home_snap = nearest_valid(raw_home)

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
# 3. TEAM NAME NORMALIZER (CFB)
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
    "louisiana-monroe": "louisiana monroe", "louisiana ragin' cajuns": "louisiana",
    "app state": "appalachian state", "appalachian st": "appalachian state",
    "san jose st": "san jose state", "san diego st": "san diego state",
    "fresno st": "fresno state", "boise st": "boise state",
    "colorado st": "colorado state", "utah st": "utah state",
    "oregon st": "oregon state", "washington st": "washington state",
    "arizona st": "arizona state", "michigan st": "michigan state",
    "ohio st": "ohio state", "penn st": "penn state",
    "iowa st": "iowa state", "kansas st": "kansas state",
    "oklahoma st": "oklahoma state", "florida st": "florida state",
    "mississippi st": "mississippi state", "georgia st": "georgia state",
    "arkansas st": "arkansas state", "texas st": "texas state",
    "ball st": "ball state", "kent st": "kent state"
}

def normalize_cfb_name(raw_name, known_schools):
    name = raw_name.lower().strip()
    name = re.sub(r'\bst\.?\b', 'state', name)
    name = re.sub(r'[()&\'.,-]', ' ', name)
    name = re.sub(r'\s+', ' ', name).strip()

    for alias, canonical in CFB_ALIASES.items():
        if name == alias or name.startswith(alias + " "):
            return canonical

    for school in sorted(known_schools, key=len, reverse=True):
        s_clean = re.sub(r'[()&\'.,-]', ' ', school.lower())
        s_clean = re.sub(r'\s+', ' ', s_clean).strip()
        if name == s_clean or name.startswith(s_clean + " "):
            return s_clean
    return name

# ==========================================
# 4. FETCH LIVE ODDS (SUPPORTS DATE WINDOW)
# ==========================================
def get_odds_window(sport_key, league_label, start_date_str, end_date_str):
    url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds"
    params = {
        "apiKey": ODDS_KEY,
        "regions": "us",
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
        spread, total, home_ml, away_ml = None, None, None, None
        if g.get('bookmakers'):
            markets = {m['key']: m for m in g['bookmakers'][0]['markets']}
            if 'spreads' in markets:
                for o in markets['spreads']['outcomes']:
                    if o['name'] == home:
                        spread = o['point']
            if 'totals' in markets:
                total = markets['totals']['outcomes'][0]['point']
            if 'h2h' in markets:
                for o in markets['h2h']['outcomes']:
                    if o['name'] == home:
                        home_ml = o['price']
                    elif o['name'] == away:
                        away_ml = o['price']

        if total is not None and (spread is not None or home_ml is not None):
            games.append({
                "League": league_label,
                "Game_Date": game_date,
                "Is_Today": (game_date == TODAY_STR),
                "Kickoff_Time": local_dt.strftime("%a %I:%M %p CST"),
                "Away": away,
                "Home": home,
                "Vegas_Spread": spread if spread is not None else 0.0,
                "Vegas_Total": total,
                "Away_ML": away_ml,
                "Home_ML": home_ml
            })
    return pd.DataFrame(games)

# ==========================================
# 5. UNIFIED PROJECTION & +EV EVALUATOR
# ==========================================
def evaluate_game(row, model_spread, model_total, away_short, home_short, spread_min, total_min):
    league = row['League']
    proj_score = ""
    if league in ("NFL", "CFB"):
        raw_home = (model_total - model_spread) / 2
        raw_away = (model_total + model_spread) / 2
        away_s, home_s = snap_football_score(raw_away, raw_home, model_spread)
        proj_score = f"{away_short} {away_s} - {home_short} {home_s}"
    else:
        raw_home = round((model_total - model_spread) / 2, 1)
        raw_away = round((model_total + model_spread) / 2, 1)
        proj_score = f"{away_short} {raw_away} - {home_short} {raw_home}"

    # Spread / Puck Line Edge
    spread_diff = round(row['Vegas_Spread'] - model_spread, 2)
    spread_edge_abs = abs(spread_diff)
    if spread_diff >= spread_min:
        spread_play = f"{home_short} ({row['Vegas_Spread']:+g}) [+{spread_edge_abs:g}]"
    elif spread_diff <= -spread_min:
        spread_play = f"{away_short} ({-row['Vegas_Spread']:+g}) [+{spread_edge_abs:g}]"
    else:
        spread_play = "-"

    # Total (O/U) Edge
    total_diff = round(model_total - row['Vegas_Total'], 2)
    total_edge_abs = abs(total_diff)
    if total_diff >= total_min:
        total_play = f"OVER {row['Vegas_Total']} [+{total_edge_abs:g}]"
    elif total_diff <= -total_min:
        total_play = f"UNDER {row['Vegas_Total']} [+{total_edge_abs:g}]"
    else:
        total_play = "-"

    # Moneyline +EV
    home_win_prob = margin_to_win_prob(model_spread, league)
    away_win_prob = 1.0 - home_win_prob
    ml_play = "-"
    ml_edge_pct = 0.0

    raw_h_imp = american_to_implied_prob(row['Home_ML'])
    raw_a_imp = american_to_implied_prob(row['Away_ML'])
    if raw_h_imp and raw_a_imp:
        vig_sum = raw_h_imp + raw_a_imp
        h_edge = home_win_prob - (raw_h_imp / vig_sum)
        a_edge = away_win_prob - (raw_a_imp / vig_sum)
        if h_edge >= ML_EV_EDGE_MIN and h_edge >= a_edge:
            ml_edge_pct = round(h_edge * 100, 1)
            ml_play = f"{home_short} ML ({row['Home_ML']:+d}) [+{ml_edge_pct}% EV]"
        elif a_edge >= ML_EV_EDGE_MIN:
            ml_edge_pct = round(a_edge * 100, 1)
            ml_play = f"{away_short} ML ({row['Away_ML']:+d}) [+{ml_edge_pct}% EV]"

    norm_spread_score = (spread_edge_abs / spread_min) if spread_edge_abs >= spread_min else 0
    norm_total_score = (total_edge_abs / total_min) if total_edge_abs >= total_min else 0
    edge_score = round(norm_spread_score + norm_total_score + (ml_edge_pct * 0.15), 2)

    return {
        **row,
        "Away_Short": away_short,
        "Home_Short": home_short,
        "Model_Spread": model_spread,
        "Model_Total": model_total,
        "Proj_Score": proj_score,
        "Spread_Play": spread_play,
        "Total_Play": total_play,
        "ML_Play": ml_play,
        "Edge_Score": edge_score
    }

# ==========================================
# 6. SPORT MODELS (NFL, CFB, NBA, NHL)
# ==========================================
def run_nfl(start_date, end_date):
    odds_df = get_odds_window("americanfootball_nfl", "NFL", start_date, end_date)
    if odds_df.empty:
        return pd.DataFrame()

    pbp = nfl.load_pbp([SEASON]).to_pandas()
    pbp = pbp[(pbp['pass'] == 1) | (pbp['rush'] == 1)].dropna(subset=['epa', 'posteam', 'defteam'])
    max_week = pbp['week'].max()
    recent_pbp = pbp[pbp['week'] >= max(1, max_week - 3)]

    off_epa = (0.7 * pbp.groupby('posteam')['epa'].mean() + 0.3 * recent_pbp.groupby('posteam')['epa'].mean()).to_dict()
    def_epa = (0.7 * pbp.groupby('defteam')['epa'].mean() + 0.3 * recent_pbp.groupby('defteam')['epa'].mean()).to_dict()

    teams_info = nfl.load_teams().to_pandas()
    name_to_abbr = dict(zip(teams_info['team_name'], teams_info['team_abbr']))
    name_to_abbr.update({"Washington Commanders": "WAS", "Los Angeles Rams": "LA", "Los Angeles Chargers": "LAC"})

    results = []
    for _, row in odds_df.iterrows():
        h_abbr, a_abbr = name_to_abbr.get(row['Home']), name_to_abbr.get(row['Away'])
        if not h_abbr or not a_abbr:
            continue
        h_net = off_epa.get(h_abbr, 0) - def_epa.get(h_abbr, 0)
        a_net = off_epa.get(a_abbr, 0) - def_epa.get(a_abbr, 0)
        model_spread = round(-((h_net - a_net) * 55 + 2.0), 1)
        model_total = round(44.5 + (off_epa.get(h_abbr, 0) + off_epa.get(a_abbr, 0) + def_epa.get(h_abbr, 0) + def_epa.get(a_abbr, 0)) * 28, 1)
        results.append(evaluate_game(row, model_spread, model_total, row['Away'].split()[-1], row['Home'].split()[-1], SPREAD_EDGE_MIN, TOTAL_EDGE_MIN))
    return pd.DataFrame(results)

def run_cfb(start_date, end_date):
    odds_df = get_odds_window("americanfootball_ncaaf", "CFB", start_date, end_date)
    if odds_df.empty:
        return pd.DataFrame()

    headers = {"Authorization": f"Bearer {CFBD_KEY}"}
    fbs_res = requests.get(f"https://api.collegefootballdata.com/teams/fbs?year={SEASON}", headers=headers, timeout=15).json()
    fbs_schools = [t['school'] for t in fbs_res]
    fbs_norm_set = {normalize_cfb_name(s, fbs_schools) for s in fbs_schools}

    sp_res = requests.get(f"https://api.collegefootballdata.com/ratings/sp?year={SEASON}", headers=headers, timeout=15).json()
    sp_map = {normalize_cfb_name(t['team'], fbs_schools): t for t in sp_res if t.get('rating') is not None}

    rank_res = requests.get(f"https://api.collegefootballdata.com/rankings?year={SEASON}", headers=headers, timeout=15).json()
    top25_schools = set()
    if rank_res:
        latest_week = max(rank_res, key=lambda x: x['week'])
        for poll in latest_week.get('polls', []):
            if poll['poll'] == 'AP Top 25':
                for r in poll['ranks']:
                    top25_schools.add(normalize_cfb_name(r['school'], fbs_schools))

    for extra in MUST_INCLUDE_CFB:
        top25_schools.add(normalize_cfb_name(extra, fbs_schools))

    results = []
    for _, row in odds_df.iterrows():
        h_norm = normalize_cfb_name(row['Home'], fbs_schools)
        a_norm = normalize_cfb_name(row['Away'], fbs_schools)
        if h_norm not in top25_schools and a_norm not in top25_schools:
            continue
        if not INCLUDE_FCS_GAMES and (h_norm not in fbs_norm_set or a_norm not in fbs_norm_set):
            continue
        h_match, a_match = sp_map.get(h_norm), sp_map.get(a_norm)
        if not h_match or not a_match:
            continue
        model_spread = round(-((h_match['rating'] - a_match['rating']) * 0.85 + 2.5), 1)
        model_total = round((h_match['offense']['rating'] + a_match['defense']['rating'] + a_match['offense']['rating'] + h_match['defense']['rating']) / 2, 1)
        results.append(evaluate_game(row, model_spread, model_total, a_match['team'], h_match['team'], SPREAD_EDGE_MIN, TOTAL_EDGE_MIN))
    return pd.DataFrame(results)

def run_nba_today():
    odds_df = get_odds_window("basketball_nba", "NBA", TODAY_STR, TODAY_STR)
    if odds_df.empty:
        return pd.DataFrame()

    # Pull live NBA team scoring/allowed stats from public ESPN API (no key required)
    espn_url = "https://site.api.espn.com/apis/v2/sports/basketball/nba/standings"
    res = requests.get(espn_url, timeout=15).json()
    team_stats = {}
    for conf in res.get("children", []):
        for entry in conf.get("standings", {}).get("entries", []):
            name = entry["team"]["displayName"]
            stats = {s["name"]: s["value"] for s in entry.get("stats", [])}
            ppg = stats.get("avgPointsFor", 114.0)
            papg = stats.get("avgPointsAgainst", 114.0)
            team_stats[name] = (ppg, papg)

    results = []
    for _, row in odds_df.iterrows():
        h_ppg, h_papg = team_stats.get(row['Home'], (114.0, 114.0))
        a_ppg, a_papg = team_stats.get(row['Away'], (114.0, 114.0))
        h_net = h_ppg - h_papg
        a_net = a_ppg - a_papg
        # Regress net rating (0.85x) + 2.3 pt Home Court Advantage
        model_spread = round(-((h_net - a_net) * 0.85 + 2.3), 1)
        model_total = round(((h_ppg + a_papg) / 2.0) + ((a_ppg + h_papg) / 2.0), 1)
        results.append(evaluate_game(row, model_spread, model_total, row['Away'].split()[-1], row['Home'].split()[-1], NBA_SPREAD_MIN, TOTAL_EDGE_MIN))
    return pd.DataFrame(results)

def run_nhl_today():
    odds_df = get_odds_window("icehockey_nhl", "NHL", TODAY_STR, TODAY_STR)
    if odds_df.empty:
        return pd.DataFrame()

    # Pull live NHL team goals for/against per game from official NHL API (no key required)
    nhl_res = requests.get("https://api-web.nhle.com/v1/standings/now", timeout=15).json()
    team_stats = {}
    for t in nhl_res.get("standings", []):
        name = t.get("teamName", {}).get("default", "")
        gp = max(1, t.get("gamesPlayed", 1))
        gf_pg = t.get("goalFor", 3.0 * gp) / gp
        ga_pg = t.get("goalAgainst", 3.0 * gp) / gp
        team_stats[name] = (gf_pg, ga_pg)

    results = []
    for _, row in odds_df.iterrows():
        # Match by mascot/city substring if needed
        h_gf, h_ga = next((v for k, v in team_stats.items() if k in row['Home'] or row['Home'].split()[-1] in k), (3.05, 3.05))
        a_gf, a_ga = next((v for k, v in team_stats.items() if k in row['Away'] or row['Away'].split()[-1] in k), (3.05, 3.05))
        # Expected goals with 0.25 goal home-ice advantage
        exp_home = ((h_gf + a_ga) / 2.0) + 0.125
        exp_away = ((a_gf + h_ga) / 2.0) - 0.125
        model_spread = round(-(exp_home - exp_away), 2)
        model_total = round(exp_home + exp_away, 2)
        results.append(evaluate_game(row, model_spread, model_total, row['Away'].split()[-1], row['Home'].split()[-1], 1.2, NHL_TOTAL_MIN))
    return pd.DataFrame(results)

# ==========================================
# 7. LIVE NEWS & BETTING VALIDATION
# ==========================================
def fetch_game_news(away_team, home_team, league):
    query = quote(f'{away_team} {home_team} {league} injury OR goalie OR lineup OR weather')
    rss_url = f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        res = requests.get(rss_url, headers=headers, timeout=6)
        root = ET.fromstring(res.content)
        headlines = [f"- {item.find('title').text}" for item in root.findall('.//item')[:4] if item.find('title') is not None]
        return "\n".join(headlines) if headlines else "- No major recent headlines found."
    except Exception:
        return "- News fetch skipped."

def validate_todays_bets(actionable_df):
    top_plays = actionable_df.sort_values(by="Edge_Score", ascending=False).head(MAX_RESEARCH_GAMES)
    games_bundle = ""
    for i, (_, g) in enumerate(top_plays.iterrows(), 1):
        headlines = fetch_game_news(g['Away'], g['Home'], g['League'])
        games_bundle += (
            f"{i}. [{g['League']}] {g['Away_Short']} @ {g['Home_Short']} ({g['Kickoff_Time']})\n"
            f"   Vegas: {g['Home_Short']} {g['Vegas_Spread']:+g} | O/U {g['Vegas_Total']} | MLs: {g['Away_ML']}/{g['Home_ML']}\n"
            f"   Edges -> Spread: {g['Spread_Play']} | Total: {g['Total_Play']} | ML: {g['ML_Play']}\n"
            f"   Headlines:\n{headlines}\n\n"
        )

    prompt = f"""
    You are a sharp multi-sport betting analyst (NFL, CFB, NBA, NHL). Review today's top {len(top_plays)} model edges against live headlines:

    {games_bundle}

    Keep it ultra-concise for a mobile push notification. For each numbered game, output 2 short lines:
    - **Context:** Key injuries, starting QB/goalie/star news, back-to-backs, or weather from the headlines.
    - **Verdict:** **FIRE** or **PASS** + 1 sentence on why.
    """
    client = genai.Client(api_key=GEMINI_KEY)
    response = client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt)
    return response.text

# ==========================================
# MAIN EXECUTION
# ==========================================
print(f"Running daily check for {TODAY_STR} (Thursday Lookahead Active: {IS_THURSDAY})...")

# 1. Football Window: Thu -> Mon on Thursdays; Today-only on all other days
fb_end_date = LOOKAHEAD_END_STR if IS_THURSDAY else TODAY_STR
nfl_df = run_nfl(TODAY_STR, fb_end_date)
cfb_df = run_cfb(TODAY_STR, fb_end_date)
football_df = pd.concat([nfl_df, cfb_df], ignore_index=True)

# 2. If Thursday, push the full Thu-Mon Pick'em Score Sheet first
if IS_THURSDAY and not football_df.empty:
    pickem_lines = []
    for _, r in football_df.sort_values(by=["League", "Game_Date", "Kickoff_Time"]).iterrows():
        pickem_lines.append(
            f"**[{r['League']}] {r['Proj_Score']}** ({r['Kickoff_Time']})\n"
            f"Vegas: {r['Home_Short']} {r['Vegas_Spread']:+g} | O/U {r['Vegas_Total']}"
        )
    send_ntfy(
        title=f"Weekend Pick'em Projections ({TODAY_STR} to {fb_end_date})",
        body="\n\n".join(pickem_lines),
        tags="football,clipboard"
    )

# 3. Same-Day +EV Betting Scanner across NFL, CFB, NBA, and NHL
todays_fb = football_df[football_df['Is_Today']] if not football_df.empty else pd.DataFrame()
todays_nba = run_nba_today()
todays_nhl = run_nhl_today()

todays_all_sports = pd.concat([todays_fb, todays_nba, todays_nhl], ignore_index=True)

if todays_all_sports.empty:
    print(f"No NFL, AP Top 25 CFB, NBA, or NHL games kicking off today ({TODAY_STR}).")
else:
    actionable = todays_all_sports[
        (todays_all_sports['Spread_Play'] != "-") |
        (todays_all_sports['Total_Play'] != "-") |
        (todays_all_sports['ML_Play'] != "-")
    ].sort_values(by="Edge_Score", ascending=False)

    if not actionable.empty:
        bet_summary = []
        for _, r in actionable.iterrows():
            edges = [x for x in [r['Spread_Play'], r['Total_Play'], r['ML_Play']] if x != "-"]
            bet_summary.append(f"**[{r['League']}] {r['Away_Short']} @ {r['Home_Short']}** ({r['Kickoff_Time']}): " + " | ".join(edges))

        ai_briefing = validate_todays_bets(actionable)
        full_bet_msg = "\n".join(bet_summary) + "\n\n---\n\n" + ai_briefing
        send_ntfy(
            title=f"Today's +EV Betting Edges ({len(actionable)} Plays - {TODAY_STR})",
            body=full_bet_msg,
            tags="moneybag,rotating_light",
            priority="high"
        )
    else:
        print(f"Scanned {len(todays_all_sports)} games today ({TODAY_STR}); none exceeded +EV thresholds.")