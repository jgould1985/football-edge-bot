import xml.etree.ElementTree as ET
from urllib.parse import quote
import requests
import pandas as pd
from google import genai
import main

POWER4_CONFS = {"SEC", "Big Ten", "ACC", "Big 12"}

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
    headers = {"Authorization
