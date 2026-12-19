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
    collected_rows = []
    headers_list = None

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1440, "height": 1200},
        )
        page = context.new_page()
        page.goto(URL, wait_until="domcontentloaded", timeout=30000)

        # Wait for Cloudflare/JS to clear and the optimizer table to appear
        page.wait_for_selector("table", timeout=25000)
        page.wait_for_timeout(4000)

        # Helper to scrape whatever rows are currently rendered in the table
        def grab_visible_table():
            nonlocal headers_list
            html = page.content()
            try:
                tables = pd.read_html(io.StringIO(html))
            except Exception:
                return
            best_t = None
            best_len = 0
            for t in tables:
                cols = [str(c).strip().upper() for c in t.columns]
                if any("PLAYER" in c for c in cols) and any("SAL" in c for c in cols):
                    if len(t) > best_len:
                        best_len = len(t)
                        best_t = t.copy()
                        best_t.columns = cols
            if best_t is not None:
                headers_list = list(best_t.columns)
                collected_rows.append(best_t)

        # 1. Grab the initial view ("ALL")
        grab_visible_table()

        # 2. Click each position tab so virtual scrolling loads every position
        for pos_label in ["QB", "RB", "WR", "TE", "DEF", "D", "DST"]:
            try:
                # Look for filter buttons/tabs matching the exact position text
                tab = page.locator(f"button:text-is('{pos_label}'), a:text-is('{pos_label}'), div[role='tab']:text-is('{pos_label}'), label:text-is('{pos_label}')").first
                if tab.count() > 0 and tab.is_visible():
                    tab.click(timeout=2000)
                    page.wait_for_timeout(1200)
                    grab_visible_table()
            except Exception:
                continue

        # 3. Also scroll the main table area down in chunks to catch deeper rows
        try:
            page.locator("table").first.hover()
            for _ in range(15):
                page.mouse.wheel(0, 800)
                page.wait_for_timeout(400)
                grab_visible_table()
        except Exception:
            pass

        browser.close()

    if not collected_rows:
        raise ValueError("No player pool rows found after Playwright render.")

    df = pd.concat(collected_rows, ignore_index=True)

    # Clean injury status from PLAYER column (e.g., "Joe Burrow QUE", "Player OUT")
    def parse_status(val):
        text = str(val)
        for tag in ["OUT", "IR", "DOU", "SUS", "QUE"]:
            if re.search(rf"\b{tag}\b", text):
                return text.replace(tag, "").strip(), tag
        return text.strip(), "HEALTHY"

    parsed = df["PLAYER"].apply(parse_status)
    df["NAME"] = [p[0] for p in parsed]
    df["STATUS"] = [p[1] for p in parsed]

    # Deduplicate players collected across tabs/scrolls
    df = df.drop_duplicates(subset=["NAME", "TEAM"]).copy()

    # Drop ruled-out players
    df = df[~df["STATUS"].isin(["OUT", "IR", "DOU", "SUS"])].copy()

    # Clean salary & compute projected points from VAL (Points per $1,000)
    df["SAL"] = df["SAL"].astype(str).str.replace("$", "", regex=False).str.replace(",", "", regex=False)
    df["SAL"] = pd.to_numeric(df["SAL"], errors="coerce")
    df["VAL"] = pd.to_numeric(df["VAL"], errors="coerce")
    df["PROJ"] = (df["VAL"] * df["SAL"]) / 1000.0

    # Normalize Defense position label
    df["POS"] = (
        df["POS"]
        .astype(str)
        .str.strip()
        .str.upper()
        .replace({"DST": "DEF", "D/ST": "DEF", "D": "DEF", "TEAM": "DEF"})
    )

    df = df.dropna(subset=["SAL", "PROJ"])
    print(f"Loaded {len(df)} unique players | Positions: {df['POS'].value_counts().to_dict()}")
    return df.reset_index(drop=True)


def solve_lineup(df: pd.DataFrame):
    prob = pulp.LpProblem("Yahoo_DFS_Optimizer", pulp.LpMaximize)
    players = list(df.index)
    x = pulp.LpVariable.dicts("player", players, cat="Binary")

    # Objective: Maximize projected points
    prob += pulp.lpSum(df.loc[i, "PROJ"] * x[i] for i in players)

    # Salary cap
    prob += pulp.lpSum(df.loc[i, "SAL"] * x[i] for i in players) <= SALARY_CAP

    # Yahoo Classic Roster: 9 players (1 QB, 2 RB, 3 WR, 1 TE, 1 FLEX, 1 DEF)
    prob += pulp.lpSum(x[i] for i in players) == 9
    prob += pulp.lpSum(x[i] for i in players if df.loc[i, "POS"] == "QB") == 1
    prob += pulp.lpSum(x[i] for i in players if df.loc[i, "POS"] == "DEF") == 1
    prob += pulp.lpSum(x[i] for i in players if df.loc[i, "POS"] == "RB") >= 2
    prob += pulp.lpSum(x[i] for i in players if df.loc[i, "POS"] == "RB") <= 3
    prob += pulp.lpSum(x[i] for i in players if df.loc[i, "POS"] == "WR") >= 3
    prob += pulp.lpSum(x[i] for i in players if df.loc[i, "POS"] == "WR") <= 4
    prob += pulp.lpSum(x[i] for i in players if df.loc[i, "POS"] == "TE") >= 1
    prob += pulp.lpSum(x[i] for i in players if df.loc[i, "POS"] == "TE") <= 2

    status = prob.solve(pulp.PULP_CBC_CMD(msg=0))
    if pulp.LpStatus[status] != "Optimal":
        raise RuntimeError(
            f"Optimization failed: {pulp.LpStatus[status]} | "
            f"Pool size: {len(df)} | Positions: {df['POS'].value_counts().to_dict()}"
        )

    chosen = df[[pulp.value(x[i]) == 1 for i in players]].copy()
    pos_order = {"QB": 0, "RB": 1, "WR": 2, "TE": 3, "DEF": 4}
    chosen["ORDER"] = chosen["POS"].map(pos_order).fillna(5)
    return chosen.sort_values(["ORDER", "PROJ"], ascending=[True, False])


def send_ntfy(message: str):
    if not NTFY_TOPIC or NTFY_TOPIC == "your-ntfy-topic-here":
        print(message)
        return
    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": "Yahoo DFS Optimal Lineup", "Priority": "default"},
        timeout=15,
    )


def main():
    df = fetch_yahoo_pool()
    lineup = solve_lineup(df)

    total_sal = int(lineup["SAL"].sum())
    total_proj = lineup["PROJ"].sum()

    lines = [f"Total Salary: ${total_sal}/{SALARY_CAP} | Proj: {total_proj:.1f} pts", ""]
    for _, row in lineup.iterrows():
        flag = f" [{row['STATUS']}]" if row["STATUS"] != "HEALTHY" else ""
        team = row.get("TEAM", "")
        opp = row.get("OPP", "")
        lines.append(
            f"{row['POS']:3} | {row['NAME']}{flag} ({team} {opp}) "
            f"- ${int(row['SAL'])} | {row['PROJ']:.1f} pts"
        )

    output = "\n".join(lines)
    print(output)
    send_ntfy(output)


if __name__ == "__main__":
    main()