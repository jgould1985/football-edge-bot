# ============================================================
#  EDGE FINDER SETTINGS  -  the only file you should edit
#  (On GitHub: open this file, click the pencil icon, edit, "Commit changes")
# ============================================================

# --- Money ---
BANKROLL = 300          # total money in Kalshi + Novig + ProphetX (not Underdog)
KELLY_FRACTION = 0.25   # quarter-Kelly sizing
MAX_BET_PCT = 0.02      # never more than 2% of bankroll on one bet
MIN_EDGE = 0.02         # only alert on bets with at least a 2% edge
MIN_FAIR_PROB = 0.20    # skip longshots: only alert if the team/side wins at least 20% of the time
MAX_ALERTS_PER_SCAN = 8 # at most this many bets per alert (best edges first) - protects your balances
MAX_HOURS_BEFORE_ALERT = 6   # only alert on games starting within 6 hours (early-week "edges" lost to the close)
PAPER_MODE = True       # True = alerts are tracked but labeled "don't bet". Set False to bet for real again.

# --- Where you can bet ---
SHARP = "pinnacle"              # the "true price" reference
TARGET_BOOKS = ["kalshi", "novig", "prophetx"]
FEE_RATE = {"kalshi": 0.07, "prophetx": 0.02}   # Kalshi taker fee; ProphetX 2% of winnings (approx.)
UNDERDOG_PREDICT_FEE = 0.02     # dollars per contract

# --- What to scan (Central Time) ---
# Each sport: odds-API key, markets (each costs 1 credit per scan), daily scan hour(s),
# how far ahead a game must be for the daily scan, and whether to also scan before each kickoff slot.
# Turn a sport off by putting # at the start of its line.
SPORTS = {
    "NFL": dict(key="americanfootball_nfl",   markets="h2h,spreads,totals", daily_hours=[], lookahead_days=1, pregame=True),
    "CFB": dict(key="americanfootball_ncaaf", markets="h2h,spreads,totals", daily_hours=[], lookahead_days=1, pregame=True),
    "NBA": dict(key="basketball_nba",         markets="h2h",                daily_hours=[16, 18], lookahead_days=1, pregame=False),
    "NHL": dict(key="icehockey_nhl",          markets="h2h",                daily_hours=[16, 18], lookahead_days=1, pregame=False),
    # "CBB": dict(key="basketball_ncaab",     markets="h2h",                daily_hours=[16], lookahead_days=1, pregame=False),
}
PREGAME_MIN, PREGAME_MAX = 20, 95   # (old setting, kept for compatibility)
# Two scans per kickoff slot: one 1.5-3 hours out (alerts + Underdog check), one 10-60 min out (alerts + closing line)
PREGAME_WINDOWS = [(90, 180), (10, 60)]
RESULTS_HOUR_CT = 8                 # grade finished games at 8 AM
DIGEST_WEEKDAY, DIGEST_HOUR_CT = 1, 9   # weekly report: Tuesday (0=Mon) at 9 AM
REALERT_HOURS = 12                  # don't repeat the same alert within this many hours

# --- Safety ---
CREDIT_RESERVE = 80     # stop scanning if Odds API credits fall below this (protects your other notebook)

# --- Underdog Predict reminders ---
# Before each NFL kickoff slot, you get a push with the "buy if <= %" numbers to compare in the Underdog app.
UNDERDOG_REMINDER_LEAGUES = ["NFL"]   # add "CFB" if you want them for college too (can be long)

# --- Player props tracker (paper) ---
PROPS = dict(
    enabled=True,
    paper=True,                       # alerts are labeled "don't bet" while we gather data
    sports={
        "NFL": dict(key="americanfootball_nfl",
                    markets=["player_pass_yds", "player_pass_tds", "player_rush_yds",
                             "player_receptions", "player_reception_yds"]),
        "NBA": dict(key="basketball_nba",
                    markets=["player_points", "player_rebounds", "player_assists", "player_threes"]),
    },
    sharp_books=["pinnacle", "fanduel", "draftkings"],   # where the "fair" chance comes from
    dfs_books=["underdog"],
    exchange_books=["novig", "prophetx", "kalshi"],
    alert_min=0.60,                   # alert Underdog legs with a 60%+ fair chance (pairs get a "play if app shows >= X" number)
    track_min=0.57,                   # log Underdog legs at 57%+ for data, even if not alerted
    windows=[(90, 180), (10, 60)],    # scan 1.5-3 h before start (alerts), and 10-60 min before (closing line)
    max_alerts=10,
)
