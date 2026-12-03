import requests
import pandas as pd
import main

POWER4_CONFS = {"SEC", "Big Ten", "ACC", "Big 12"}

def run_cfb_expanded(start_date, end_date):
    odds_df = main.get_exchange_and_book_odds("americanfootball_ncaaf", "CFB", start_date, end_date)
    if odds_df.empty:
        return pd.DataFrame(), []
    headers = {"Authorization": f"Bearer {main.CFBD_KEY}"}
    fbs_res = requests.get(f"https://api.collegefootballdata.com/teams/fbs?year={main.SEASON}", headers=headers, timeout=15).json()
    fbs_schools = [t['school'] for t in fbs_res]
    fbs_norm_set = {main.normalize_cfb_name(s, fbs_schools) for s in fbs_schools}
    p4_norm_set = {main.normalize_cfb_name(t['school'], fbs_schools) for t in fbs_res if t.get('conference') in POWER4_CONFS}

    sp_res = requests.get(f"https://api.collegefootballdata.com/ratings/sp?year={main.SEASON}", headers=headers, timeout=15).json()
    sp_map = {main.normalize_cfb_name(t['team'], fbs_schools): t for t in sp_res if t.get('rating') is not None}

    rank_res = requests.get(f"https://api.collegefootballdata.com/rankings?year={main.SEASON}", headers=headers, timeout=15).json()
    top_poll = set()
    if rank_res:
        latest_week = max(rank_res, key=lambda x: x['week'])
        for poll in latest_week.get('polls', []):
            if poll['poll'] == 'AP Top 25':
                for r in poll['ranks']:
                    top_poll.add(main.normalize_cfb_name(r['school'], fbs_schools))
    for extra in main.MUST_INCLUDE_CFB:
        top_poll.add(main.normalize_cfb_name(extra, fbs_schools))

    is_postseason = (main.NOW_LOCAL.month in (12, 1))
    projs, cands = [], []
    for _, row in odds_df.iterrows():
        h_norm = main.normalize_cfb_name(row['Home'], fbs_schools)
        a_norm = main.normalize_cfb_name(row['Away'], fbs_schools)
        if not main.INCLUDE_FCS_GAMES and (h_norm not in fbs_norm_set or a_norm not in fbs_norm_set):
            continue
        h_match, a_match = sp_map.get(h_norm), sp_map.get(a_norm)
        if not h_match or not a_match:
            continue
        is_ranked = (h_norm in top_poll or a_norm in top_poll)
        is_p4 = (h_norm in p4_norm_set and a_norm in p4_norm_set)
        is_strong_g5 = ((h_match['rating'] + a_match['rating']) / 2.0 >= 7.5)
        if not (is_postseason or is_ranked or is_p4 or is_strong_g5):
            continue
        m_spread = round(-((h_match['rating'] - a_match['rating']) * 0.85 + 2.5), 1)
        m_total = round((h_match['offense']['rating'] + a_match['defense']['rating'] + a_match['offense']['rating'] + h_match['defense']['rating']) / 2, 1)
        p, c = main.evaluate_paper_opportunities(row, m_spread, m_total, a_match['team'], h_match['team'], main.SPREAD_EDGE_MIN, main.TOTAL_EDGE_MIN)
        projs.append(p)
        if row['Is_Today']:
            cands.extend(c)
    return pd.DataFrame(projs), cands
