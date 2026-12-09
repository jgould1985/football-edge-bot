import re
import xml.etree.ElementTree as ET
from urllib.parse import quote
import requests
import pandas as pd
import nflreadpy as nfl
import main
from cfb_filter import run_cfb_expanded

MAX_MULTIPLIER = 3.50  # Cap at +250 odds to eliminate tail-illusion lottery tickets

def clean_team_str(name):
    return re.sub(r'\.', '', str(name)).strip().lower()

def grade_pending_clean():
    """Upgraded auto-grader that normalizes punctuation (e.g. St. Louis vs St Louis)."""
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
            raw_scores = main.fetch_completed_scores(path, d_clean)
            score_lookup[(lg, str(d))] = {(clean_team_str(a), clean_team_str(h)): sc for (a,
