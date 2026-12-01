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
ODDS_KEY = os.environ["ODDS_API_KEY"].strip()
CFBD_KEY = os.environ["CFBD_API_KEY"].strip()
GEMINI_KEY = os.environ["GEMINI_API_KEY"].strip()
NTFY_TOPIC = os.environ["NTFY_TOPIC"].strip()

SEASON = 2026
LOCAL_TZ = ZoneInfo("America/Chicago")  # US Central Time (Huntsville, AL)
TODAY_STR = datetime.datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")

SPREAD_EDGE_MIN = 3.0
TOTAL_EDGE_MIN = 3.5
ML_EV_EDGE_MIN = 0.045
MAX_RESEARCH_GAMES = 5
INCLUDE_FCS_GAMES = False
MUST_INCLUDE_CFB = ["Miami", "Alabama", "Auburn"]

# ==========================================
# 1. NTFY PUSH NOTIFICATION HELPER
# ==========================================
def send_ntfy(title, body, tags="football", priority="default"):
    """Sends a Markdown-formatted push notification to your phone via ntfy.sh."""
    url = f"https://ntfy.sh/{NTFY_TOPIC}"
    headers = {
        "Title": title,
        "Tags": tags,
        "Priority": priority,
        "Markdown": "yes"
    }
    res = requests.post(url, data=body.encode("utf-8"), headers=headers, timeout=15)
    print(f"ntfy push '{title}': HTTP {res.status_code}")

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

def spread_to_win_prob(model_spread, league):
    std_dev = 13.5 if league == "NFL" else 16.5
    z = -model_spread / (std_dev * math.sqrt(2))
    return 0.5 * (1.0 + math.erf(z))

# ==========================================
# 3. TEAM NAME NORMALIZER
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
# 4. FETCH LIVE ODDS FILTERED TO TODAY (CST)
# ==========================================
def get_todays_odds(sport_key):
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
        # Convert UTC commence_time to US Central Time and check if kickoff is TODAY
        utc_dt = datetime.datetime.fromisoformat(g['commence_time'].replace("Z", "+00:00"))
        local_dt = utc_dt.astimezone(LOCAL_TZ)
        if local_dt.strftime("%Y-%m-%d") != TODAY_STR:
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

        if spread is not None and total is not None:
            games.append({
                "League": "NFL" if "nfl" in sport_key else "CFB",
                "Kickoff_Time": local_dt.strftime("%I:%M %p CST"),
                "Away": away,
                "Home": home,
                "Vegas_Spread": spread,
                "Vegas_Total": total,
                "Away_ML": away_ml,
                "Home_ML": home_ml
            })
    return pd.DataFrame(games)

# ==========================================
# 5. ANALYZE GAME ANGLES (SCORES + +EV BETS)
# ==========================================
def build_game_projection(row, model_spread, model_total, away_short, home_short):
    raw_home = (model_total - model_spread) / 2
    raw_away = (model_total + model_spread) / 2
    away_score, home_score = snap_football_score(raw_away, raw_home, model_spread)

    # Spread Edge
    spread_diff = round(row['Vegas_Spread'] - model_spread, 1)
    spread_edge_abs = abs(spread_diff)
    if spread_diff >= SPREAD_EDGE_MIN:
        spread_play = f"{home_short} ({row['Vegas_Spread']:+g}) [+{spread_edge_abs} pts]"
    elif spread_diff <= -SPREAD_EDGE_MIN:
        spread_play = f"{away_short} ({-row['Vegas_Spread']:+g}) [+{spread_edge_abs} pts]"
    else:
        spread_play = "-"

    # Total Edge
    total_diff = round(model_total - row['Vegas_Total'], 1)
    total_edge_abs = abs(total_diff)
    if total_diff >= TOTAL_EDGE_MIN:
        total_play = f"OVER {row['Vegas_Total']} [+{total_edge_abs} pts]"
    elif total_diff <= -TOTAL_EDGE_MIN:
        total_play = f"UNDER {row['Vegas_Total']} [+{total_edge_abs} pts]"
    else:
        total_play = "-"

    # Moneyline +EV
    home_win_prob = spread_to_win_prob(model_spread, row['League'])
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

    edge_score = round(max(0, spread_edge_abs - 1.5) + max(0, total_edge_abs - 2.0) + (ml_edge_pct * 0.4), 2)

    return {
        **row,
        "Away_Short": away_short,
        "Home_Short": home_short,
        "Model_Spread": model_spread,
        "Model_Total": model_total,
        "Proj_Score": f"{away_short} {away_score} - {home_short} {home_score}",
        "Spread_Play": spread_play,
        "Total_Play": total_play,
        "ML_Play": ml_play,
        "Edge_Score": edge_score
    }

# ==========================================
# 6. NFL & CFB DAILY SLATE RUNNERS
# ==========================================
def run_todays_nfl():
    odds_df = get_todays_odds("americanfootball_nfl")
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
    name_to_abbr["Washington Commanders"] = "WAS"
    name_to_abbr["Los Angeles Rams"] = "LA"
    name_to_abbr["Los Angeles Chargers"] = "LAC"

    results = []
    for _, row in odds_df.iterrows():
        h_abbr = name_to_abbr.get(row['Home'])
        a_abbr = name_to_abbr.get(row['Away'])
        if not h_abbr or not a_abbr:
            continue

        h_net = off_epa.get(h_abbr, 0) - def_epa.get(h_abbr, 0)
        a_net = off_epa.get(a_abbr, 0) - def_epa.get(a_abbr, 0)

        model_spread = round(-((h_net - a_net) * 55 + 2.0), 1)
        model_total = round(44.5 + (off_epa.get(h_abbr, 0) + off_epa.get(a_abbr, 0) + def_epa.get(h_abbr, 0) + def_epa.get(a_abbr, 0)) * 28, 1)

        results.append(build_game_projection(row, model_spread, model_total, row['Away'].split()[-1], row['Home'].split()[-1]))
    return pd.DataFrame(results)

def run_todays_cfb():
    odds_df = get_todays_odds("americanfootball_ncaaf")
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

        h_match = sp_map.get(h_norm)
        a_match = sp_map.get(a_norm)
        if not h_match or not a_match:
            continue

        model_spread = round(-((h_match['rating'] - a_match['rating']) * 0.85 + 2.5), 1)
        model_total = round((h_match['offense']['rating'] + a_match['defense']['rating'] + a_match['offense']['rating'] + h_match['defense']['rating']) / 2, 1)

        results.append(build_game_projection(row, model_spread, model_total, a_match['team'], h_match['team']))
    return pd.DataFrame(results)

# ==========================================
# 7. LIVE NEWS & BETTING VALIDATION
# ==========================================
def fetch_game_news(away_team, home_team, league):
    query = quote(f'{away_team} {home_team} {league} injury OR weather OR quarterback OR lineup')
    rss_url = f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        res = requests.get(rss_url, headers=headers, timeout=6)
        root = ET.fromstring(res.content)
        headlines = []
        for item in root.findall('.//item')[:4]:
            title = item.find('title').text if item.find('title') is not None else ""
            if title:
                headlines.append(f"- {title}")
        return "\n".join(headlines) if headlines else "- No major recent headlines found."
    except Exception:
        return "- News fetch skipped."

def validate_top_bets(actionable_df):
    top_plays = actionable_df.sort_values(by="Edge_Score", ascending=False).head(MAX_RESEARCH_GAMES)
    games_bundle = ""

    for i, (_, g) in enumerate(top_plays.iterrows(), 1):
        headlines = fetch_game_news(g['Away'], g['Home'], g['League'])
        games_bundle += (
            f"{i}. [{g['League']}] {g['Away_Short']} @ {g['Home_Short']} ({g['Kickoff_Time']})\n"
            f"   Vegas: {g['Home_Short']} {g['Vegas_Spread']:+g} | O/U {g['Vegas_Total']} | Model: {g['Home_Short']} {g['Model_Spread']:+g} | Total {g['Model_Total']}\n"
            f"   Edges -> Spread: {g['Spread_Play']} | Total: {g['Total_Play']} | ML: {g['ML_Play']}\n"
            f"   Headlines:\n{headlines}\n\n"
        )

    prompt = f"""
    You are a sharp sports betting analyst. Review today's top {len(top_plays)} model betting edges against the live headlines below:

    {games_bundle}

    Keep it ultra-concise for a mobile push notification. For each numbered game, output 2 short lines:
    - **Context:** Key injuries, QB news, or weather from the headlines.
    - **Verdict:** **FIRE** or **PASS** + 1 sentence on why.
    """

    client = genai.Client(api_key=GEMINI_KEY)
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt
    )
    return response.text

# ==========================================
# MAIN EXECUTION
# ==========================================
print(f"Checking games for {TODAY_STR} (CST)...")
nfl_today = run_todays_nfl()
cfb_today = run_todays_cfb()
todays_slate = pd.concat([nfl_today, cfb_today], ignore_index=True)

if todays_slate.empty:
    print(f"No NFL or AP Top 25 CFB games kicking off today ({TODAY_STR}). Exiting cleanly.")
else:
    # 1. Push Notification #1: Today's Snapped Score Predictions (Pick'em Card)
    score_lines = []
    for _, r in todays_slate.iterrows():
        score_lines.append(
            f"**[{r['League']}] {r['Proj_Score']}** ({r['Kickoff_Time']})\n"
            f"Vegas: {r['Home_Short']} {r['Vegas_Spread']:+g} | O/U {r['Vegas_Total']}"
        )
    send_ntfy(
        title=f"Today's Football Projections ({TODAY_STR})",
        body="\n\n".join(score_lines),
        tags="football,clipboard"
    )

    # 2. Push Notification #2: Actionable +EV Betting Edges & AI Injury/Weather Check
    actionable = todays_slate[
        (todays_slate['Spread_Play'] != "-") |
        (todays_slate['Total_Play'] != "-") |
        (todays_slate['ML_Play'] != "-")
    ].sort_values(by="Edge_Score", ascending=False)

    if not actionable.empty:
        bet_summary = []
        for _, r in actionable.iterrows():
            edges = [x for x in [r['Spread_Play'], r['Total_Play'], r['ML_Play']] if x != "-"]
            bet_summary.append(f"**[{r['League']}] {r['Away_Short']} @ {r['Home_Short']}**: " + " | ".join(edges))

        ai_briefing = validate_top_bets(actionable)
        full_bet_msg = "\n".join(bet_summary) + "\n\n---\n\n" + ai_briefing
        send_ntfy(
            title=f"Top Betting Edges & Injury Check ({len(actionable)} Plays)",
            body=full_bet_msg,
            tags="moneybag,rotating_light",
            priority="high"
        )
    else:
        print("Games found today, but no spreads/totals/MLs exceeded edge thresholds.")
