import xml.etree.ElementTree as ET
from urllib.parse import quote
import requests
import pandas as pd
from google import genai
import main

def send_compact_ntfy(title, lines, tags="football", priority="default"):
    """Splits long lists into multiple ~1,400-char push notifications so Android never truncates them."""
    url = f"https://ntfy.sh/{main.NTFY_TOPIC}"
    chunks, current = [], ""
    for line in lines:
        if len(current) + len(line) + 1 > 1400 and current:
            chunks.append(current.strip())
            current = line + "\n"
        else:
            current += line + "\n"
    if current.strip():
        chunks.append(current.strip())

    for idx, chunk in enumerate(chunks, 1):
        chunk_title = f"{title} ({idx}/{len(chunks)})" if len(chunks) > 1 else title
        headers = {"Title": chunk_title, "Tags": tags, "Priority": priority, "Markdown": "yes"}
        res = requests.post(url, data=chunk.encode("utf-8"), headers=headers, timeout=15)
        print(f"ntfy push '{chunk_title}': HTTP {res.status_code}")

def run_cfb_safe(start_date, end_date):
    odds_df = main.get_exchange_and_book_odds("americanfootball_ncaaf", "CFB", start_date, end_date)
    if odds_df.empty:
        return pd.DataFrame(), []
    headers = {"Authorization": f"Bearer {main.CFBD_KEY}"}
    fbs_res = requests.get(f"https://api.collegefootballdata.com/teams/fbs?year={main.SEASON}", headers=headers, timeout=15).json()
    fbs_schools = [t['school'] for t in fbs_res]
    fbs_norm_set = {main.normalize_cfb_name(s, fbs_schools) for s in fbs_schools}
    sp_res = requests.get(f"https://api.collegefootballdata.com/ratings/sp?year={main.SEASON}", headers=headers, timeout=15).json()
    sp_map = {main.normalize_cfb_name(t['team'], fbs_schools): t for t in sp_res if t.get('rating') is not None}
    rank_res = requests.get(f"https://api.collegefootballdata.com/rankings?year={main.SEASON}", headers=headers, timeout=15).json()
    top25 = set()
    if rank_res:
        latest_week = max(rank_res, key=lambda x: x['week'])
        for poll in latest_week.get('polls', []):
            if poll['poll'] == 'AP Top 25':
                for r in poll['ranks']:
                    top25.add(main.normalize_cfb_name(r['school'], fbs_schools))
    for extra in main.MUST_INCLUDE_CFB:
        top25.add(main.normalize_cfb_name(extra, fbs_schools))

    projs, cands = [], []
    for _, row in odds_df.iterrows():
        h_norm = main.normalize_cfb_name(row['Home'], fbs_schools)
        a_norm = main.normalize_cfb_name(row['Away'], fbs_schools)
        if h_norm not in top25 and a_norm not in top25:
            continue
        if not main.INCLUDE_FCS_GAMES and (h_norm not in fbs_norm_set or a_norm not in fbs_norm_set):
            continue
        h_match, a_match = sp_map.get(h_norm), sp_map.get(a_norm)
        if not h_match or not a_match:
            continue
        m_spread = round(-((h_match['rating'] - a_match['rating']) * 0.85 + 2.5), 1)
        m_total = round((h_match['offense']['rating'] + a_match['defense']['rating'] + a_match['offense']['rating'] + h_match['defense']['rating']) / 2, 1)
        p, c = main.evaluate_paper_opportunities(row, m_spread, m_total, a_match['team'], h_match['team'], main.SPREAD_EDGE_MIN, main.TOTAL_EDGE_MIN)
        projs.append(p)
        if row['Is_Today']:
            cands.extend(c)
    return pd.DataFrame(projs), cands

def get_b2b_teams(sport_path):
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport_path}/scoreboard?dates={main.YESTERDAY_STR.replace('-', '')}"
    b2b = set()
    try:
        res = requests.get(url, timeout=10).json()
        for ev in res.get("events", []):
            for comp in ev["competitions"][0]["competitors"]:
                b2b.add(comp["team"]["displayName"])
    except Exception:
        pass
    return b2b

def run_nba_safe():
    odds_df = main.get_exchange_and_book_odds("basketball_nba", "NBA", main.TODAY_STR, main.TODAY_STR)
    if odds_df.empty:
        return []
    b2b_teams = get_b2b_teams("basketball/nba")
    team_metrics = {}
    try:
        espn_res = requests.get("https://site.api.espn.com/apis/v2/sports/basketball/nba/standings", timeout=12).json()
        for conf in espn_res.get("children", []):
            for entry in conf.get("standings", {}).get("entries", []):
                name = entry["team"]["displayName"]
                st = {s["name"]: float(s["value"]) for s in entry.get("stats", []) if "value" in s and s["value"] is not None}
                team_metrics[name] = (st.get("avgPointsFor", 114.0), st.get("avgPointsAgainst", 114.0))
    except Exception:
        pass

    cands = []
    for _, row in odds_df.iterrows():
        h_ppg, h_papg = team_metrics.get(row['Home'], (114.0, 114.0))
        a_ppg, a_papg = team_metrics.get(row['Away'], (114.0, 114.0))
        b2b_adj = (-2.5 if row['Home'] in b2b_teams else 0.0) + (2.5 if row['Away'] in b2b_teams else 0.0)
        m_spread = round(-(((h_ppg - h_papg) - (a_ppg - a_papg)) * 0.85 + 2.3 + b2b_adj), 1)
        m_total = round(((h_ppg + a_papg) / 2.0) + ((a_ppg + h_papg) / 2.0), 1)
        _, c = main.evaluate_paper_opportunities(row, m_spread, m_total, row['Away'].split()[-1], row['Home'].split()[-1], main.NBA_SPREAD_MIN, main.NBA_TOTAL_MIN)
        cands.extend(c)
    return cands

def run_nhl_safe():
    odds_df = main.get_exchange_and_book_odds("icehockey_nhl", "NHL", main.TODAY_STR, main.TODAY_STR)
    if odds_df.empty:
        return []
    b2b_teams = get_b2b_teams("hockey/nhl")
    nhl_res = requests.get("https://api-web.nhle.com/v1/standings/now", timeout=15).json()
    team_stats = {}
    for t in nhl_res.get("standings", []):
        name = t.get("teamName", {}).get("default", "")
        gp = max(1, t.get("gamesPlayed", 1))
        gf_pg = t.get("goalFor", 3.0 * gp) / gp
        ga_pg = t.get("goalAgainst", 3.0 * gp) / gp
        pts_pct = t.get("pointPctg", 0.500)
        reg_diff = ((gf_pg - ga_pg) * 0.65) + ((pts_pct - 0.500) * 3.2 * 0.35)
        team_stats[name] = (gf_pg, ga_pg, reg_diff)

    cands = []
    for _, row in odds_df.iterrows():
        h_gf, h_ga, h_diff = next((v for k, v in team_stats.items() if k in row['Home'] or row['Home'].split()[-1] in k), (3.05, 3.05, 0.0))
        a_gf, a_ga, a_diff = next((v for k, v in team_stats.items() if k in row['Away'] or row['Away'].split()[-1] in k), (3.05, 3.05, 0.0))
        b2b_adj = (-0.25 if row['Home'] in b2b_teams else 0.0) + (0.25 if row['Away'] in b2b_teams else 0.0)
        m_spread = round(-((h_diff - a_diff) * 0.8 + 0.22 + b2b_adj), 2)
        m_total = round(((h_gf + a_ga) / 2.0) + ((a_gf + h_ga) / 2.0) - (0.15 if (row['Home'] in b2b_teams or row['Away'] in b2b_teams) else 0.0), 2)
        _, c = main.evaluate_paper_opportunities(row, m_spread, m_total, row['Away'].split()[-1], row['Home'].split()[-1], 1.35, main.NHL_TOTAL_MIN)
        cands.extend(c)
    return cands

def validate_bets_safe(top_cands):
    bundle = ""
    for i, c in enumerate(top_cands, 1):
        query = quote(f"{c['Matchup']} {c['League']} injury OR goalie OR quarterback OR lineup")
        rss_url = f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"
        try:
            res = requests.get(rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
            root = ET.fromstring(res.content)
            hl = "\n".join([f"- {item.find('title').text}" for item in root.findall('.//item')[:3] if item.find('title') is not None]) or "- No major headlines."
        except Exception:
            hl = "- News skipped."
        bundle += f"{i}. [{c['League']}] {c['Matchup']} -> {c['Summary']}\n{hl}\n\n"

    prompt = f"Review these {len(top_cands)} paper-bets against live headlines. Output 1 ultra-short bullet per game with **STRONG LOG** or **FADE WARNING** + key injury/goalie/B2B reason:\n\n{bundle}"
    client = genai.Client(api_key=main.GEMINI_KEY)
    return client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt).text

# ==========================================
# MAIN EXECUTION
# ==========================================
print(f"Running daily check for {main.TODAY_STR} (Thursday Lookahead: {main.IS_THURSDAY})...")
ledger_status = main.grade_pending_paper_bets()
print(ledger_status)

fb_end = main.LOOKAHEAD_END_STR if main.IS_THURSDAY else main.TODAY_STR
nfl_res = main.run_nfl(main.TODAY_STR, fb_end)
nfl_df, nfl_cands = nfl_res if nfl_res is not None else (pd.DataFrame(), [])
cfb_df, cfb_cands = run_cfb_safe(main.TODAY_STR, fb_end)

if main.IS_THURSDAY:
    if not nfl_df.empty:
        nfl_lines = [f"• **{r['Proj_Score']}** ({r['Kickoff_Time'][:3]}) | Mkt: {r['Home_Short']} {r['Vegas_Spread']:+g}" for _, r in nfl_df.sort_values(by=["Game_Date", "Kickoff_Time"]).iterrows()]
        send_compact_ntfy("NFL Weekend Pick'em", nfl_lines, tags="football")
    if not cfb_df.empty:
        cfb_lines = [f"• **{r['Proj_Score']}** ({r['Kickoff_Time'][:3]}) | Mkt: {r['Home_Short']} {r['Vegas_Spread']:+g}" for _, r in cfb_df.sort_values(by=["Game_Date", "Kickoff_Time"]).iterrows()]
        send_compact_ntfy("CFB Top 25 Pick'em", cfb_lines, tags="football")

all_cands = nfl_cands + cfb_cands + run_nba_safe() + run_nhl_safe()

if not all_cands:
    print(f"No +EV paper-bet edges met thresholds today ({main.TODAY_STR}).")
else:
    top_cands = sorted(all_cands, key=lambda x: x['Edge_Metric'], reverse=True)[:main.MAX_DAILY_PAPER_BETS]
    log_df = pd.read_csv(main.LOG_FILE)
    new_rows = []
    for c in top_cands:
        already_logged = ((log_df["Date"] == c["Game_Date"]) & (log_df["Matchup"] == c["Matchup"]) & (log_df["Bet_Type"] == c["Bet_Type"])).any()
        if not already_logged:
            new_rows.append({
                "Date": c["Game_Date"], "League": c["League"], "Matchup": c["Matchup"],
                "Bet_Type": c["Bet_Type"], "Selection": c["Selection"], "Line": c["Line"],
                "Best_Platform": c["Best_Platform"], "Best_Multiplier": c["Best_Multiplier"],
                "Min_Multiplier": c["Min_Multiplier"], "Stake": main.PAPER_UNIT,
                "Status": "PENDING", "Final_Score": "", "PnL": 0.0
            })
    if new_rows:
        log_df = pd.concat([log_df, pd.DataFrame(new_rows)], ignore_index=True)
        log_df.to_csv(main.LOG_FILE, index=False)

    ai_notes = validate_bets_safe(top_cands)
    bet_lines = [f"**{ledger_status}**"] + [f"{i}. [{c['League']}] {c['Summary']}" for i, c in enumerate(top_cands, 1)]
    send_compact_ntfy(f"Paper-Bets ({main.TODAY_STR})", bet_lines, tags="moneybag", priority="high")
    send_compact_ntfy(f"Injury/News Check ({main.TODAY_STR})", ai_notes.splitlines(), tags="rotating_light")
