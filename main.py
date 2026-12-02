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
            current = block