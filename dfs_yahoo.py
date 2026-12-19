import io
import os
import re
import requests
import pandas as pd
import pulp
from playwright.sync_api import sync_playwright

# --- Config ---
URL = "https://www.rotowire.com/daily/nfl/optimizer.php?site=Yahoo"
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "your-ntfy-topic-here")
SALARY_CAP = 200


def fetch_yahoo_pool() -> pd.DataFrame:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()
        page.goto(URL, wait_until="domcontentloaded", timeout=30000)

        # Wait for Cloudflare/JS to clear and the optimizer table to appear
        page.wait_for_selector("table", timeout=25000)
        page.wait_for_timeout(3000)
        html = page.content()
        browser.close()

    tables = pd.read_html(io.StringIO(html))
    if not tables:
        raise ValueError("No tables found after Playwright render.")

    df = tables[0].copy()
    df.columns = [str(c).strip().upper() for c in df.columns]

    def parse_status(val):
        text = str(val)
        for tag in ["OUT", "IR", "DOU", "SUS", "QUE"]:
            if re.search(rf"\b{tag}\b", text):
                return text.replace(tag, "").strip(), tag
        return text.strip(), "HEALTHY"

    parsed = df["PLAYER"].apply(parse_status)
    df["NAME"] = [p[0] for p in parsed]
    df["STATUS"] = [p[1] for p in parsed]

    df = df[~df["STATUS"].isin(["OUT", "IR", "DOU", "SUS"])].copy()

    df["SAL"] = df["SAL"].astype(str).str.replace("$", "", regex=False).str.replace(",", "", regex=False)
    df["SAL"] = pd.to_numeric(df["SAL"], errors="coerce")
    df["VAL"] = pd.to_numeric(df["VAL"], errors="coerce")
    df["PROJ"] = (df["VAL"] * df["SAL"]) / 1000.0

    df["POS"] = df["POS"].astype(str).str.strip().str.upper().replace({"DST": "DEF", "D/ST": "DEF"})
    df = df.dropna(subset=["SAL", "PROJ"])
    return df.reset_index(drop=True)