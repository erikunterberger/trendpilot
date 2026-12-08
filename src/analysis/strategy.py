"""Trading rules, plus the investor's own constraints.

The constraints come from profile/investor-one-pager.md (YAML frontmatter),
read locally. Only the generic rules (excluded vehicles, position cap,
horizon, risk tolerance) are ever sent to the model; nothing identifying
from the profile leaves this machine.
"""
import json
import re
from datetime import datetime

import yaml

from src import config

PROFILE_PATH = config.PROFILE_DIR / "investor-one-pager.md"

CATEGORIES = {
    "core_high_conviction": "Core / High Conviction",
    "growth_momentum": "Growth & Momentum",
    "defensive_income": "Defensive & Income",
    "speculative": "Speculative",
    "diversified_etf": "Diversified / ETF",
}

# Expected hold. Trades are NOT sold on a schedule or at a profit target:
# every position is held as long as its trend lasts and exits on its
# trailing stop. The expected hold only sets how much room a trade gets —
# a "long" idea gets a wider stop and trail so a lasting uptrend isn't
# shaken out. "short_medium" and "medium" exist only for pre-rebuild picks.
HORIZONS = {"swing": 14, "short": 30, "short_medium": 90, "medium": 180, "long": 365}
SELECTABLE_HORIZONS = ["swing", "short", "long"]
HORIZON_LABELS = {
    "swing": "Swing (tight trail)", "short": "Short-term (normal trail)",
    "short_medium": "Short-term (legacy)", "medium": "Medium (legacy)", "long": "Long trend (wide trail)",
}
HORIZON_DESCRIPTIONS = {
    "swing": "a quick move (dip-buy, oversold bounce, breakout, catalyst pop): tight stop and trail",
    "short": "a move expected to build over weeks: normal stop and trail",
    "long": "a durable uptrend you'd ride for months: wide stop and trail so dips don't shake it out",
}

# Exit rules, the same for every position ("let winners run, cut losers fast"):
#   initial stop   entry - init_atr x ATR, bounded per category
#   breakeven      once the high reaches entry + 1R, the stop moves to entry
#   trailing       from +1R, stop = highest high x (1 - trail%), trail% =
#                  trail_atr x ATR%, bounded; it only ever moves up
#   flat trade     on the first day >= 14 calendar days after entry, a trade
#                  that's below entry + 0.5R is sold to free the cash
# No profit targets, no partial sells, no holding-period exits.
EXIT_RULES = {
    "init_atr": {"swing": 1.5, "short": 2.0, "short_medium": 2.0, "medium": 2.5, "long": 2.5},
    "trail_atr": {"swing": 2.5, "short": 3.0, "short_medium": 3.0, "medium": 3.5, "long": 3.5},
    "trail_bounds_pct": (6, 25),
    "breakeven_r": 1.0,
    "trail_start_r": 1.0,
    "no_progress_days": 14,
    "no_progress_min_r": 0.5,
}

# Why a stock was picked. The model must choose one, and the track record is
# broken down by it — that's how the agent learns which kinds of picks work.
SETUPS = {
    "momentum_trend": "established uptrend with strong relative strength vs the S&P 500",
    "breakout": "breaking out to new highs on above-average volume",
    "pullback_in_uptrend": "dip within a stock that remains in a long-term uptrend",
    "oversold_bounce": "sharp short-term drop (RSI under ~35) in a stock still above its 200-day average — buy the dip, sell the bounce",
    "earnings_catalyst": "dated earnings or event catalyst expected to re-rate the stock",
    "value_rerating": "undervalued vs fundamentals or analyst targets, with a reason to re-rate",
    "quality_compounder": "durable high-margin grower held for compounding",
    "turnaround_rebound": "beaten-down name, betting on recovery",
    "same_day_mover": "picked mainly because of a large move today",
    "defensive_income": "dividend / low-beta ballast",
    "diversified_etf": "broad or sector ETF exposure",
    # Legacy-only labels, used when classifying pre-rebuild picks.
    "leveraged_etf": "leveraged or inverse fund (excluded going forward)",
    "unclassified": "pre-rebuild pick that couldn't be classified",
}
SELECTABLE_SETUPS = [s for s in SETUPS if s not in ("leveraged_etf", "unclassified")]

# Setups where buying below falling averages is the point, not a red flag.
COUNTER_TREND_SETUPS = {"turnaround_rebound", "value_rerating", "defensive_income", "diversified_etf"}

DEFAULTS = {
    # Sizing. Risk per trade is the % of the portfolio lost if the stop hits.
    # At 1.0%, typical 7-10% stops always exceeded the 10% cap, so every
    # position came out the same size and conviction/volatility did nothing.
    "risk_per_trade_pct": 0.75,
    "max_position_pct": 10.0,
    "min_position_pct": 2.0,
    # Profile: ~30% of the portfolio stays in cash for living costs.
    "max_total_exposure_pct": 70.0,
    "bucket_max_pct": {
        "core_high_conviction": 15, "growth_momentum": 55, "defensive_income": 15,
        "speculative": 20, "diversified_etf": 20,
    },
    # Initial stops: a multiple of the average true range (EXIT_RULES),
    # bounded per category.
    "stop_atr_mult": dict(EXIT_RULES["init_atr"]),
    "stop_bounds_pct": {
        "core_high_conviction": (5, 12), "growth_momentum": (6, 18),
        "defensive_income": (4, 10), "speculative": (8, 25), "diversified_etf": (4, 10),
    },
    # Entry timing.
    "extended_rsi": 75,            # RSI above this = overbought, wait
    "extended_atr_mult": 2.0,      # this many ATRs above the 20-day avg = extended
    "spike_atr_mult": 3.0,         # a one-day move this big = chasing a spike
    "pending_days": 14,            # how long a WAIT limit order stays live
    "reentry_cooldown_days": 10,   # no re-buying a stock right after its stop hit
    "earnings_buffer_days": 5,     # half size when earnings are this close
    "max_new_ideas": 5,
    # Pre-rebuild picks: how many to backfill per run, and how often to re-check.
    "legacy_backfill_per_run": 25,
    "legacy_check_days": 7,
    "excluded_vehicles": ["margin", "options", "leveraged_etfs"],
    "risk_tolerance": "unspecified",
    "tactical_months": None,
}


def _frontmatter(path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if not text.startswith("---"):
        return {}
    end = text.find("---", 3)
    if end == -1:
        return {}
    try:
        return yaml.safe_load(text[3:end]) or {}
    except yaml.YAMLError:
        return {}


def load() -> dict:
    """Default rules overlaid with the investor profile's own constraints."""
    s = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    fm = _frontmatter(PROFILE_PATH)
    if fm.get("max_single_position_pct"):
        s["max_position_pct"] = float(fm["max_single_position_pct"])
    guard = fm.get("allocation_guardrails_pct") or {}
    for bucket, rng in guard.items():
        if bucket in s["bucket_max_pct"] and isinstance(rng, (list, tuple)) and rng:
            s["bucket_max_pct"][bucket] = float(max(rng))
    if fm.get("excluded_vehicles"):
        s["excluded_vehicles"] = list(fm["excluded_vehicles"])
    if fm.get("risk_tolerance"):
        s["risk_tolerance"] = str(fm["risk_tolerance"])
    th = fm.get("time_horizon") or {}
    if isinstance(th, dict) and th.get("tactical_months"):
        s["tactical_months"] = th["tactical_months"]
    s["profile_loaded"] = bool(fm)
    if paper_autotrade_on():
        apply_risk_level(s, paper_risk_level())
    else:
        s["risk_level"] = 1
    return s


# --------------------------------------------------------------------------
# Paper-test risk levels
# --------------------------------------------------------------------------
# Set from the dashboard slider (saved to profile/risk_level.json) and read
# once at the start of each run; it sizes that run's NEW buys only. Open
# positions keep their size and stops, and exits are the same at every level.
# Only the paper account with auto-trading on uses it: live and advice-only
# runs always get level 1, the profile's own limits. No level lowers the
# quality bar (price/market-cap floors, anti-chase rules, excluded vehicles).
#
# max_total < 100%: buys are limit orders up to 1% above the price and only
# whole shares are bought. category_min None = no category limit beyond the
# total cap.
RISK_LEVELS = {
    1: {"name": "Cautious", "risk_per_trade_pct": 0.75, "max_position_pct": 10.0,
        "max_total_exposure_pct": 70.0, "max_new_ideas": 5, "category_min_pct": 0.0},
    2: {"name": "Moderate", "risk_per_trade_pct": 1.0, "max_position_pct": 15.0,
        "max_total_exposure_pct": 85.0, "max_new_ideas": 6, "category_min_pct": 30.0},
    3: {"name": "Aggressive", "risk_per_trade_pct": 1.5, "max_position_pct": 20.0,
        "max_total_exposure_pct": 95.0, "max_new_ideas": 8, "category_min_pct": 40.0},
    4: {"name": "Very aggressive", "risk_per_trade_pct": 2.25, "max_position_pct": 25.0,
        "max_total_exposure_pct": 98.0, "max_new_ideas": 8, "category_min_pct": 50.0},
    5: {"name": "Max", "risk_per_trade_pct": 3.0, "max_position_pct": 33.0,
        "max_total_exposure_pct": 98.0, "max_new_ideas": 10, "category_min_pct": None},
    # Two picks can fill the account; a stopped-out trade costs ~5% (more on a gap).
    6: {"name": "Concentrated", "risk_per_trade_pct": 5.0, "max_position_pct": 50.0,
        "max_total_exposure_pct": 98.0, "max_new_ideas": 4, "category_min_pct": None},
}
MAX_RISK_LEVEL = max(RISK_LEVELS)

# Kept for callers and tests from before the slider: the old
# PAPER_SIZING=aggressive mode is level 3.
AGGRESSIVE_PAPER = {k: RISK_LEVELS[3][k] for k in
                    ("risk_per_trade_pct", "max_position_pct", "max_total_exposure_pct", "max_new_ideas")}
AGGRESSIVE_CATEGORY_MIN_PCT = RISK_LEVELS[3]["category_min_pct"]


def paper_autotrade_on() -> bool:
    return config.ALPACA_ENV == "paper" and config.ALPACA_AUTOTRADE == "paper"


def risk_level_path():
    """Resolved at call time, next to the investor profile (git-ignored)."""
    return PROFILE_PATH.parent / "risk_level.json"


def valid_risk_level(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n in RISK_LEVELS and str(value).strip() == str(n) else None


def saved_risk_level() -> int | None:
    """The level saved from the dashboard, or None if none/invalid."""
    try:
        data = json.loads(risk_level_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return valid_risk_level((data or {}).get("level")) if isinstance(data, dict) else None


def save_risk_level(level) -> int:
    n = valid_risk_level(level)
    if n is None:
        raise ValueError(f"risk level must be a whole number from 1 to {MAX_RISK_LEVEL}")
    path = risk_level_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"level": n, "set_at": datetime.now().isoformat(timespec="seconds")}),
                   encoding="utf-8")
    tmp.replace(path)
    return n


def paper_risk_level() -> int:
    """Dashboard setting, else the older PAPER_SIZING=aggressive (= 3), else 1."""
    saved = saved_risk_level()
    if saved:
        return saved
    return 3 if config.PAPER_SIZING == "aggressive" else 1


def paper_sizing_active() -> bool:
    """Whether this run sizes above the profile's cautious limits."""
    return paper_autotrade_on() and paper_risk_level() > 1


def apply_risk_level(s: dict, level: int) -> dict:
    """Overlay one RISK_LEVELS row. Category caps widen by the same factor as
    the total-invested cap and to at least the level's minimum, so one pricey
    whole share still fits next to an existing holding; never above the total
    cap. Level 1 leaves the profile's limits as they are."""
    level = valid_risk_level(level) or 1
    row = RISK_LEVELS[level]
    if level > 1:
        scale = row["max_total_exposure_pct"] / s["max_total_exposure_pct"]
        s.update({k: row[k] for k in AGGRESSIVE_PAPER})
        total = s["max_total_exposure_pct"]
        cmin = total if row["category_min_pct"] is None else row["category_min_pct"]
        s["bucket_max_pct"] = {k: round(min(max(v * scale, cmin), total), 1)
                               for k, v in s["bucket_max_pct"].items()}
    s["risk_level"] = level
    s["sizing_mode"] = (f"risk level {level} of {MAX_RISK_LEVEL} ({row['name']}): "
                        f"{s['risk_per_trade_pct']}% risk per trade, "
                        f"up to {s['max_position_pct']:.0f}% per position, "
                        f"up to {s['max_total_exposure_pct']:.0f}% invested")
    return s


def apply_aggressive_paper(s: dict) -> dict:
    return apply_risk_level(s, 3)


def risk_levels_table() -> list[dict]:
    """For the dashboard slider."""
    return [{"level": n, **row} for n, row in RISK_LEVELS.items()]
    return s


def prompt_constraints(s: dict) -> dict:
    """The generic subset of the rules that the model is told about."""
    return {
        "risk_tolerance": s["risk_tolerance"],
        "tactical_horizon_months": s["tactical_months"],
        "trading_approach": ("short-term entries held as long as the move lasts: no profit targets, "
                             "exits only on a trailing stop, a broken thesis, or a trade that's gone "
                             "nowhere after two weeks. A stock that keeps rising is simply held longer."),
        "excluded_vehicles": s["excluded_vehicles"],
        "max_single_position_pct": s["max_position_pct"],
        "category_max_pct": s["bucket_max_pct"],
        "benchmark": "S&P 500 (SPY)",
    }


def normalize_category(text: str | None) -> str:
    t = (text or "").lower()
    if "core" in t or "conviction" in t:
        return "core_high_conviction"
    if "growth" in t or "momentum" in t:
        return "growth_momentum"
    if "defen" in t or "income" in t or "dividend" in t:
        return "defensive_income"
    if "spec" in t or "risk-reward" in t:
        return "speculative"
    if "etf" in t or "divers" in t or "fund" in t:
        return "diversified_etf"
    return "speculative"  # unknown risk is treated as the riskiest bucket


def normalize_horizon(text: str | None) -> str:
    """Maps free text to a horizon key. Pre-rebuild labels keep their old
    keys (short_medium, medium) so their records stay as they were."""
    t = (text or "").lower().replace("-", " ").replace("_", " ")
    if "swing" in t or "week" in t or "day" in t:
        return "swing"
    if "short" in t and ("medium" in t or "mid" in t):
        return "short_medium"
    if "trend" in t or "core" in t:
        return "long"
    if "short" in t:
        return "short"
    if "long" in t:
        return "long"
    if "medium" in t or "mid" in t:
        return "medium"
    return "medium"


def normalize_setup(text: str | None) -> str:
    t = (text or "").strip().lower().replace("-", "_").replace(" ", "_")
    return t if t in SETUPS else "unclassified"


_SAME_DAY_RE = re.compile(
    r"\d+(\.\d+)?%.{0,25}today|today.{0,40}\d+(\.\d+)?%|surg|gain(ed|ing)? over|up (over|nearly) \d",
    re.IGNORECASE,
)
_LEVERAGED_TEXT_RE = re.compile(r"\b[1-9]x\b|leveraged (daily|inverse|exposure)|daily target|inverse", re.IGNORECASE)
_REBOUND_RE = re.compile(r"rebound|despite .{0,30}(drop|decline|fall)|beaten|turnaround|recovery", re.IGNORECASE)


def classify_legacy_setup(thesis: str | None, category: str) -> str:
    """Best-effort setup label for a pick made before setups were recorded.
    Only confident patterns get a label; everything else is 'unclassified'
    rather than a guess."""
    t = thesis or ""
    if _LEVERAGED_TEXT_RE.search(t):
        return "leveraged_etf"
    if _SAME_DAY_RE.search(t):
        return "same_day_mover"
    if _REBOUND_RE.search(t):
        return "turnaround_rebound"
    if category == "defensive_income":
        return "defensive_income"
    if category == "diversified_etf":
        return "diversified_etf"
    return "unclassified"
