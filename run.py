import requests
import pandas as pd
import main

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

print(f"Running daily check for {main.TODAY_STR} (Thursday Pick'em Lookahead: {main.IS_THURSDAY})...")

# 1. Auto-Grade Yesterday's Paper Bets & Load Running Ledger
ledger_status = main.grade_pending_paper_bets()
print(ledger_status)

# 2. Run Football Models (Thu->Mon window on Thursday; Today-only on all other days)
fb_end = main.LOOKAHEAD_END_STR if main.IS_THURSDAY else main.TODAY_STR
nfl_res = main.run_nfl(main.TODAY_STR, fb_end)
nfl_df, nfl_cands = nfl_res if nfl_res is not None else (pd.DataFrame(), [])
cfb_df, cfb_cands = run_cfb_safe(main.TODAY_STR, fb_end)
football_df = pd.concat([nfl_df, cfb_df], ignore_index=True)

if main.IS_THURSDAY and not football_df.empty:
    pickem_lines = [
        f"**[{r['League']}] {r['Proj_Score']}** ({r['Kickoff_Time']})\nMarket: {r['Home_Short']} {r['Vegas_Spread']:+g} | O/U {r['Vegas_Total']}"
        for _, r in football_df.sort_values(by=["League", "Game_Date", "Kickoff_Time"]).iterrows()
    ]
    main.send_ntfy(
        title=f"Weekend Pick'em Projections ({main.TODAY_STR} to {fb_end})",
        body="\n\n".join(pickem_lines),
        tags="football,clipboard"
    )

# 3. Collect Same-Day Paper-Bet Opportunities Across All 4 Sports
nba_cands = main.run_nba_today() or []
nhl_cands = main.run_nhl_today() or []
all_cands = nfl_cands + cfb_cands + nba_cands + nhl_cands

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

    ai_notes = main.validate_paper_bets(top_cands)
    bet_lines = [f"{i}. [{c['League']}] {c['Summary']}" for i, c in enumerate(top_cands, 1)]
    full_msg = f"**{ledger_status}**\n\n" + "\n\n".join(bet_lines) + "\n\n---\n\n" + ai_notes

    main.send_ntfy(
        title=f"Daily Paper-Bet Log ({len(top_cands)} Plays - {main.TODAY_STR})",
        body=full_msg,
        tags="chart_with_upwards_trend,moneybag",
        priority="high"
    )
