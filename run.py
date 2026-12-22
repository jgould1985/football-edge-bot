import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import quote
import requests
import pandas as pd
import nflreadpy as nfl
import main
from cfb_filter import run_cfb_expanded

MIN_MULTIPLIER = 1.50     # Floor at -200 odds (stop risking $5 to win pennies)
MAX_MULTIPLIER = 2.40     # Cap at +140 odds (eliminates longshot variance traps)
NFL_ML_ENABLED = False    # Restrict NFL automation to Spreads & Totals only

def clean_team_str(name):
    return re.sub(r'\.', '', str(name)).strip().lower()

def fetch_cfb_scores_all(d_clean):
    """Fetches all FBS/bowl scores via groups=80 so neutral-site games like Army-Navy grade cleanly."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard?dates={d_clean}&groups=80&limit=500"
    scores = {}
    try:
        for ev in requests.get(url, timeout=12).json().get("events", []):
            comp = ev["competitions"][0]
            if not comp["status"]["type"].get("completed", False):
                continue
            teams = comp["competitors"]
            away = next(t for t in teams if t["homeAway"] == "away")
            home = next(t for t in teams if t["homeAway"] == "home")
            scores[(away["team"]["displayName"], home["team"]["displayName"])] = (float(away["score"]), float(home["score"]))
    except Exception:
        pass
    return scores

def grade_pending_clean():
    """Upgraded auto-grader with punctuation normalization and full FBS/bowl CFB score lookup."""
    df = pd.read_csv(main.LOG_FILE)
    df["Status"] = df["Status"].astype(object)
    df["Final_Score"] = df["Final_Score"].fillna("").astype(object)
    if df.empty or "PENDING" not in df["Status"].values:
        return main.grade_pending_paper_bets()

    sport_paths = {"NFL": "football/nfl", "CFB": "football/college-football", "NBA": "basketball/nba", "NHL": "hockey/nhl"}
    score_lookup = {}
    for d in df[df["Status"] == "PENDING"]["Date"].unique():
        d_clean = str(d).replace("-", "")
        for lg, path in sport_paths.items():
            raw_scores = fetch_cfb_scores_all(d_clean) if lg == "CFB" else main.fetch_completed_scores(path, d_clean)
            score_lookup[(lg, str(d))] = {(clean_team_str(a), clean_team_str(h)): sc for (a, h), sc in raw_scores.items()}

    for idx, row in df[df["Status"] == "PENDING"].iterrows():
        games = score_lookup.get((row["League"], str(row["Date"])), {})
        away_team, home_team = row["Matchup"].split(" @ ")
        matched = games.get((clean_team_str(away_team), clean_team_str(home_team)))
        if not matched:
            continue
        a_pts, h_pts = matched
        df.at[idx, "Final_Score"] = f"{int(a_pts)}-{int(h_pts)}"
        mult, stake = float(row["Best_Multiplier"]), float(row["Stake"])
        if row["Bet_Type"] == "ML":
            winner = home_team if h_pts > a_pts else (away_team if a_pts > h_pts else "TIE")
            df.at[idx, "Status"], df.at[idx, "PnL"] = ("PUSH", 0.0) if winner == "TIE" else (("WIN", round(stake * (mult - 1.0), 2)) if row["Selection"] == winner else ("LOSS", -stake))
        elif row["Bet_Type"] == "SPREAD":
            cover = ((h_pts - a_pts) if row["Selection"] == home_team else (a_pts - h_pts)) + float(row["Line"])
            df.at[idx, "Status"], df.at[idx, "PnL"] = ("WIN", round(stake * (mult - 1.0), 2)) if cover > 0 else (("LOSS", -stake) if cover < 0 else ("PUSH", 0.0))
        elif row["Bet_Type"] == "TOTAL":
            tot = a_pts + h_pts
            line = float(row["Line"])
            won = (row["Selection"] == "OVER" and tot > line) or (row["Selection"] == "UNDER" and tot < line)
            df.at[idx, "Status"], df.at[idx, "PnL"] = ("WIN", round(stake * (mult - 1.0), 2)) if won else (("PUSH", 0.0) if tot == line else ("LOSS", -stake))

    df.to_csv(main.LOG_FILE, index=False)
    settled = df[df["Status"].isin(["WIN", "LOSS", "PUSH"])]
    wins, losses, pushes = (settled["Status"] == "WIN").sum(), (settled["Status"] == "LOSS").sum(), (settled["Status"] == "PUSH").sum()
    pnl = settled["PnL"].sum() if not settled.empty else 0.0
    roi = (pnl / (len(settled) * main.PAPER_UNIT) * 100) if len(settled) > 0 else 0.0
    return f"Paper Record: {wins}W-{losses}L-{pushes}P | Net P&L: ${pnl:+.2f} ({roi:+.1f}% ROI)"

def send_compact_ntfy(title, lines, tags="football", priority="default"):
    url = f"https://ntfy.sh/{main.NTFY_TOPIC}"
    chunks, current = [], ""
    for line in lines:
        clean_line = str(line).strip()
        if not clean_line:
            continue
        if len(current) + len(clean_line) + 1 > 900 and current:
            chunks.append(current.strip())
            current = clean_line + "\n"
        else:
            current += clean_line + "\n"
    if current.strip():
        chunks.append(current.strip())
    for idx, chunk in enumerate(chunks, 1):
        chunk_title = f"{title} ({idx}/{len(chunks)})" if len(chunks) > 1 else title
        headers = {"Title": chunk_title, "Tags": tags, "Priority": priority, "Markdown": "yes"}
        requests.post(url, data=chunk.encode("utf-8"), headers=headers, timeout=15)
        time.sleep(1.5)

def get_nfl_injury_data():
    """Returns (all_out_by_team, teams_with_qb_out) from nflverse via nflreadpy."""
    try:
        inj = nfl.load_injuries([main.SEASON]).to_pandas()
        latest_wk = inj["week"].max()
        cur = inj[(inj["week"] == latest_wk) & (inj["report_status"].isin(["Out", "Doubtful", "Injured Reserve"]))]
        by_team, qb_out_teams = {}, set()
        for _, r in cur.iterrows():
            by_team.setdefault(r["team"], []).append(f"{r['full_name']} ({r['position']} - {r['report_status']})")
            if str(r.get("position", "")).upper() == "QB" and r["report_status"] in ("Out", "Injured Reserve"):
                qb_out_teams.add(r["team"])
        return by_team, qb_out_teams
    except Exception:
        return {}, set()

def run_nfl_v2(start_date, end_date, qb_out_teams):
    """45% season / 55% recent 3-wk EPA + 2.4 December HFA + -3.5 pt penalty if starting QB is OUT."""
    odds_df = main.get_exchange_and_book_odds("americanfootball_nfl", "NFL", start_date, end_date)
    if odds_df.empty:
        return pd.DataFrame(), []
    pbp = nfl.load_pbp([main.SEASON]).to_pandas()
    pbp = pbp[(pbp['pass'] == 1) | (pbp['rush'] == 1)].dropna(subset=['epa', 'posteam', 'defteam'])
    recent_pbp = pbp[pbp['week'] >= max(1, pbp['week'].max() - 3)]
    off_epa = (0.45 * pbp.groupby('posteam')['epa'].mean() + 0.55 * recent_pbp.groupby('posteam')['epa'].mean()).to_dict()
    def_epa = (0.45 * pbp.groupby('defteam')['epa'].mean() + 0.55 * recent_pbp.groupby('defteam')['epa'].mean()).to_dict()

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
        qb_adj = (-3.5 if h_abbr in qb_out_teams else 0.0) + (3.5 if a_abbr in qb_out_teams else 0.0)
        tot_adj = (-2.5 if h_abbr in qb_out_teams else 0.0) + (-2.5 if a_abbr in qb_out_teams else 0.0)

        m_spread = round(-((h_net - a_net) * 55 + 2.4 + qb_adj), 1)
        m_total = round(44.5 + (off_epa.get(h_abbr, 0) + off_epa.get(a_abbr, 0) + def_epa.get(h_abbr, 0) + def_epa.get(a_abbr, 0)) * 28 + tot_adj, 1)
        p, c = main.evaluate_paper_opportunities(row, m_spread, m_total, row['Away'].split()[-1], row['Home'].split()[-1], main.SPREAD_EDGE_MIN, main.TOTAL_EDGE_MIN)
        projs.append(p)
        if row['Is_Today']:
            cands.extend(c)
    return pd.DataFrame(projs), cands

def get_b2b_teams(sport_path):
    url = f"https://site.api.espn.com/apis/site/v2/sports/{sport_path}/scoreboard?dates={main.YESTERDAY_STR.replace('-', '')}"
    b2b = set()
    try:
        for ev in requests.get(url, timeout=10).json().get("events", []):
            for comp in ev["competitions"][0]["competitors"]:
                b2b.add(comp["team"]["displayName"])
    except Exception:
        pass
    return b2b

def run_nba_safe():
    odds_df = main.get_exchange_and_book_odds("basketball_nba", "NBA", main.TODAY_STR, main.TODAY_STR)
    if odds_df.empty:
        return []
    b2b = get_b2b_teams("basketball/nba")
    metrics = {}
    try:
        for conf in requests.get("https://site.api.espn.com/apis/v2/sports/basketball/nba/standings", timeout=12).json().get("children", []):
            for entry in conf.get("standings", {}).get("entries", []):
                st = {s["name"]: float(s["value"]) for s in entry.get("stats", []) if "value" in s and s["value"] is not None}
                metrics[entry["team"]["displayName"]] = (st.get("avgPointsFor", 114.0), st.get("avgPointsAgainst", 114.0))
    except Exception:
        pass
    cands = []
    for _, row in odds_df.iterrows():
        h_ppg, h_papg = metrics.get(row['Home'], (114.0, 114.0))
        a_ppg, a_papg = metrics.get(row['Away'], (114.0, 114.0))
        b2b_adj = (-2.5 if row['Home'] in b2b else 0.0) + (2.5 if row['Away'] in b2b else 0.0)
        m_spread = round(-(((h_ppg - h_papg) - (a_ppg - a_papg)) * 0.85 + 2.3 + b2b_adj), 1)
        m_total = round(((h_ppg + a_papg) / 2.0) + ((a_ppg + h_papg) / 2.0), 1)
        _, c = main.evaluate_paper_opportunities(row, m_spread, m_total, row['Away'].split()[-1], row['Home'].split()[-1], main.NBA_SPREAD_MIN, main.NBA_TOTAL_MIN)
        cands.extend(c)
    return cands

def run_nhl_safe():
    odds_df = main.get_exchange_and_book_odds("icehockey_nhl", "NHL", main.TODAY_STR, main.TODAY_STR)
    if odds_df.empty:
        return []
    b2b = get_b2b_teams("hockey/nhl")
    stats = {}
    for t in requests.get("https://api-web.nhle.com/v1/standings/now", timeout=15).json().get("standings", []):
        gp = max(1, t.get("gamesPlayed", 1))
        gf, ga = t.get("goalFor", 3.0 * gp) / gp, t.get("goalAgainst", 3.0 * gp) / gp
        stats[t.get("teamName", {}).get("default", "")] = (gf, ga, ((gf - ga) * 0.65) + ((t.get("pointPctg", 0.5) - 0.5) * 3.2 * 0.35))
    cands = []
    for _, row in odds_df.iterrows():
        h_gf, h_ga, h_diff = next((v for k, v in stats.items() if k in row['Home'] or row['Home'].split()[-1] in k), (3.05, 3.05, 0.0))
        a_gf, a_ga, a_diff = next((v for k, v in stats.items() if k in row['Away'] or row['Away'].split()[-1] in k), (3.05, 3.05, 0.0))
        b2b_adj = (-0.25 if row['Home'] in b2b else 0.0) + (0.25 if row['Away'] in b2b else 0.0)
        m_spread = round(-((h_diff - a_diff) * 0.8 + 0.22 + b2b_adj), 2)
        m_total = round(((h_gf + a_ga) / 2.0) + ((a_gf + h_ga) / 2.0) - (0.15 if (row['Home'] in b2b or row['Away'] in b2b) else 0.0), 2)
        _, c = main.evaluate_paper_opportunities(row, m_spread, m_total, row['Away'].split()[-1], row['Home'].split()[-1], 1.35, main.NHL_TOTAL_MIN)
        cands.extend(c)
    return cands

def validate_bets_safe(top_cands, nfl_injuries):
    bundle = ""
    for i, c in enumerate(top_cands, 1):
        query = quote(f"{c['Matchup']} {c['League']} injury OR goalie OR quarterback OR lineup")
        rss_url = f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"
        try:
            root = ET.fromstring(requests.get(rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6).content)
            hl = "\n".join([f"- {it.find('title').text}" for it in root.findall('.//item')[:3] if it.find('title') is not None]) or "- No major headlines."
        except Exception:
            hl = "- News skipped."
        inj_note = f"\nOfficial NFL Out/IR: {nfl_injuries}" if (c['League'] == "NFL" and nfl_injuries) else ""
        bundle += f"{i}. [{c['League']}] {c['Matchup']} -> {c['Summary']}{inj_note}\n{hl}\n\n"

    prompt = (
        "Output EXACTLY 1 ultra-short line per game (max 12 words). "
        "Format: `1. [LEAGUE] Team: STRONG` or `FADE` + 3-6 word injury reason. "
        "No intro, no outro, no markdown paragraphs. If a starter is OUT, mark FADE.\n\n" + bundle
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": 320, "temperature": 0.1}
    }
    for model_name in ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-2.5-flash"]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={main.GEMINI_KEY}"
        try:
            res = requests.post(url, json=payload, timeout=20).json()
            if "candidates" in res:
                return res["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception:
            pass
        time.sleep(1.5)
    return "Injury check unavailable (API busy) — verify manually before live plays."

# ==========================================
# MAIN EXECUTION
# ==========================================
ledger_status = grade_pending_clean()
print(ledger_status)

nfl_inj, qb_out_teams = get_nfl_injury_data()
fb_end = main.LOOKAHEAD_END_STR if main.IS_THURSDAY else main.TODAY_STR
nfl_df, nfl_cands = run_nfl_v2(main.TODAY_STR, fb_end, qb_out_teams)
cfb_df, cfb_cands = run_cfb_expanded(main.TODAY_STR, fb_end)

if main.IS_THURSDAY:
    if not nfl_df.empty:
        send_compact_ntfy("NFL Weekend Pick'em", [f"• **{r['Proj_Score']}** ({r['Kickoff_Time'][:3]}) | Mkt: {r['Home_Short']} {r['Vegas_Spread']:+g}" for _, r in nfl_df.sort_values(by=["Game_Date", "Kickoff_Time"]).iterrows()], tags="football")
    if not cfb_df.empty:
        send_compact_ntfy("CFB Pick'em Slate", [f"• **{r['Proj_Score']}** ({r['Kickoff_Time'][:3]}) | Mkt: {r['Home_Short']} {r['Vegas_Spread']:+g}" for _, r in cfb_df.sort_values(by=["Game_Date", "Kickoff_Time"]).iterrows()], tags="football")

raw_cands = nfl_cands + cfb_cands + run_nba_safe() + run_nhl_safe()
all_cands = []
for c in raw_cands:
    if c["Best_Multiplier"] > MAX_MULTIPLIER or c["Best_Multiplier"] < MIN_MULTIPLIER:
        continue
    if c["League"] == "NFL" and c["Bet_Type"] == "ML" and not NFL_ML_ENABLED:
        continue
    c["Rank_Score"] = round(c["Edge_Metric"] * (0.75 if c["Bet_Type"] == "ML" else 1.15), 2)
    all_cands.append(c)

if not all_cands:
    print(f"No +EV edges met v4 thresholds today ({main.TODAY_STR}).")
else:
    top_cands = sorted(all_cands, key=lambda x: x["Rank_Score"], reverse=True)[:main.MAX_DAILY_PAPER_BETS]
    log_df = pd.read_csv(main.LOG_FILE)
    new_rows = []
    for c in top_cands:
        already = ((log_df["Date"] == c["Game_Date"]) & (log_df["Matchup"] == c["Matchup"]) & (log_df["Bet_Type"] == c["Bet_Type"])).any()
        if not already:
            new_rows.append({
                "Date": c["Game_Date"], "League": c["League"], "Matchup": c["Matchup"],
                "Bet_Type": c["Bet_Type"], "Selection": c["Selection"], "Line": c["Line"],
                "Best_Platform": c["Best_Platform"], "Best_Multiplier": c["Best_Multiplier"],
                "Min_Multiplier": c["Min_Multiplier"], "Stake": main.PAPER_UNIT,
                "Status": "PENDING", "Final_Score": "", "PnL": 0.0
            })
    if new_rows:
        pd.concat([log_df, pd.DataFrame(new_rows)], ignore_index=True).to_csv(main.LOG_FILE, index=False)

    ai_notes = validate_bets_safe(top_cands, nfl_inj)
    bet_lines = [f"**{ledger_status}**"]
    for i, c in enumerate(top_cands, 1):
        mode_tag = "[LIVE $5]" if c["League"] == "NBA" else "[PAPER]"
        bet_lines.append(f"{i}. **{mode_tag}** [{c['League']}] {c['Summary']}")
    send_compact_ntfy(f"v4 Picks ({main.TODAY_STR})", bet_lines, tags="moneybag", priority="high")
    send_compact_ntfy(f"Injury/News Check ({main.TODAY_STR})", ai_notes.splitlines(), tags="rotating_light", priority="high")