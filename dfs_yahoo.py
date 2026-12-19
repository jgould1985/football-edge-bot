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
        page.wait_for_timeout(4000)
        html = page.content()
        browser.close()

    tables = pd.read_html(io.StringIO(html))
    if not tables:
        raise ValueError("No tables found after Playwright render.")

    # Pick the largest table that actually looks like the player pool
    df = None
    best_len = 0
    for t in tables:
        cols = [str(c).strip().upper() for c in t.columns]
        has_player = any("PLAYER" in c for c in cols)
        has_sal = any("SAL" in c for c in cols)
        if has_player and has_sal and len(t) > best_len:
            best_len = len(t)
            df = t.copy()
            df.columns = cols

    if df is None:
        all_cols = [[str(c).strip() for c in t.columns] for t in tables]
        raise ValueError(f"Could not find player pool table. Found {len(tables)} tables with columns: {all_cols}")

    # Log raw columns and sample for easy debugging in GitHub Actions
    print(f"Selected table: {len(df)} rows | Columns: {list(df.columns)}")
    print(df.head(3).to_string())

    # Rename any slightly different column names if needed
    rename_map = {}
    for c in df.columns:
        if "PLAYER" in c and c != "PLAYER":
            rename_map[c] = "PLAYER"
        elif "SAL" in c and c != "SAL":
            rename_map[c] = "SAL"
        elif "VAL" in c and c != "VAL":
            rename_map[c] = "VAL"
        elif "POS" in c and c != "POS":
            rename_map[c] = "POS"
        elif "TEAM" in c and c != "TEAM":
            rename_map[c] = "TEAM"
        elif "OPP" in c and c != "OPP":
            rename_map[c] = "OPP"
    df = df.rename(columns=rename_map)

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

    # Drop ruled-out players
    df = df[~df["STATUS"].isin(["OUT", "IR", "DOU", "SUS"])].copy()

    # Clean salary & compute implied projected points from VAL (Points per $1,000)
    df["SAL"] = df["SAL"].astype(str).str.replace("$", "", regex=False).str.replace(",", "", regex=False)
    df["SAL"] = pd.to_numeric(df["SAL"], errors="coerce")

    if "PROJ" in df.columns or "PTS" in df.columns or "FPTS" in df.columns:
        proj_col = next(c for c in ["PROJ", "PTS", "FPTS"] if c in df.columns)
        df["PROJ"] = pd.to_numeric(df[proj_col], errors="coerce")
    elif "VAL" in df.columns:
        df["VAL"] = pd.to_numeric(df["VAL"], errors="coerce")
        df["PROJ"] = (df["VAL"] * df["SAL"]) / 1000.0
    else:
        raise ValueError(f"No PROJ/PTS/VAL column found. Columns: {list(df.columns)}")

    # Normalize Defense position label
    df["POS"] = (
        df["POS"]
        .astype(str)
        .str.strip()
        .str.upper()
        .replace({"DST": "DEF", "D/ST": "DEF", "D": "DEF", "TEAM": "DEF"})
    )

    df = df.dropna(subset=["SAL", "PROJ"])
    print("Position counts after cleaning:\n", df["POS"].value_counts().to_dict())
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