import pandas as pd
import main

print(f"Running daily check for {main.TODAY_STR} (Thursday Pick'em Lookahead: {main.IS_THURSDAY})...")

# 1. Auto-Grade Yesterday's Paper Bets & Load Running Ledger
ledger_status = main.grade_pending_paper_bets()
print(ledger_status)

# 2. Run Football Models (Thu->Mon window on Thursday; Today-only on all other days)
fb_end = main.LOOKAHEAD_END_STR if main.IS_THURSDAY else main.TODAY_STR
nfl_df, nfl_cands = main.run_nfl(main.TODAY_STR, fb_end)
cfb_df, cfb_cands = main.run_cfb(main.TODAY_STR, fb_end)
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
all_cands = nfl_cands + cfb_cands + main.run_nba_today() + main.run_nhl_today()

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
