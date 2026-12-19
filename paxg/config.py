"""All PAXG ladder settings. Values come from environment variables / .env, with defaults below."""
import os
from pathlib import Path


def _load_dotenv(path=".env"):
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split(" #", 1)[0].split("\t#", 1)[0]       # drop inline comments
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv(os.environ.get("BOT_ENV_FILE", Path(__file__).with_name(".env")))


def _get(name, default, cast=str):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    if cast is bool:
        return v.lower() in ("1", "true", "yes", "on")
    return cast(v)


# Lots SOLD at each step (step 0 = the opening market short). The buy that closes the cycle is
# always the whole short: 1, 4, 11, 26, 58, 127, 274, 588, 1259, 2693, 5757, 12303, 26288.
DEFAULT_LADDER = "1,3,7,15,32,69,147,314,671,1434,3064,6546,13985"


class Config:
    # --- account / exchange --------------------------------------------------
    API_KEY = _get("DELTA_API_KEY", "")
    API_SECRET = _get("DELTA_API_SECRET", "")
    ACCOUNT_LABEL = _get("ACCOUNT_LABEL", "")             # whose Delta account the key belongs to (shown in logs)
    DELTA_ENV = _get("DELTA_ENV", "testnet")              # testnet | prod
    SYMBOL = _get("SYMBOL", "PAXGUSD")
    LOT_SIZE = _get("LOT_SIZE", 0.001, float)             # PAXG per contract (Delta: 0.001)

    # --- the LIVE strategy ($8 fixed step) -----------------------------------
    LIVE_MODE = _get("LIVE_MODE", "live")                 # live = real orders | paper = simulated | off
    LIVE_STEP = _get("LIVE_STEP", 8.0, float)             # sell this far above the last sell fill
    LIVE_TARGET = _get("LIVE_TARGET", 8.0, float)         # buy everything back this far below it
    TARGET_FROM = _get("TARGET_FROM", "planned")          # planned: below the last sell's planned level; fill: below its fill
    LEVERAGE = _get("LEVERAGE", 100, int)
    LADDER = [int(x) for x in _get("LADDER", DEFAULT_LADDER).split(",")]
    LADDER_MULT = _get("LADDER_MULT", 1, int)             # 2 = every step doubled

    # --- optional entry filter (OFF by default): start a new cycle only if the last completed 15m
    #     Heikin Ashi candle is NOT bullish (backtest: avoided the Apr-2024 spike). Applies to all three.
    HA_FILTER = _get("HA_FILTER", False, bool)
    HA_RESOLUTION = _get("HA_RESOLUTION", "15m")

    # --- shadow paper strategies (simulated fills on live prices, never send orders) ----
    PAPER_FIXED7 = _get("PAPER_FIXED7", True, bool)       # $7 fixed step, same ladder
    PAPER7_STEP = _get("PAPER7_STEP", 7.0, float)
    PAPER_WIDEN = _get("PAPER_WIDEN", True, bool)         # $8 first step, each step 15% wider,
    WIDEN_STEP = _get("WIDEN_STEP", 8.0, float)           #   buy target $6 below the AVERAGE short price
    WIDEN_SCALE = _get("WIDEN_SCALE", 1.15, float)
    WIDEN_TARGET = _get("WIDEN_TARGET", 6.0, float)

    # --- fees (Delta India PAXG futures: 0.01% maker, 0.01% taker, + 18% GST) --------
    MAKER_FEE = _get("MAKER_FEE", 0.0001, float)
    TAKER_FEE = _get("TAKER_FEE", 0.0001, float)
    GST = _get("GST", 0.18, float)

    # --- partial fills -------------------------------------------------------
    PARTIAL_CLOSE_SECONDS = _get("PARTIAL_CLOSE_SECONDS", 120, int)  # half-filled buy: market the rest after this

    # --- loop / files --------------------------------------------------------
    POLL_SECONDS = _get("POLL_SECONDS", 3, float)
    ORDER_RETRY_SECONDS = _get("ORDER_RETRY_SECONDS", 60, int)       # after a rejected order
    DATA_DIR = _get("DATA_DIR", str(Path(__file__).with_name("data")))
    CLIENT_ID_PREFIX = _get("CLIENT_ID_PREFIX", "pxl")

    # --- optional Telegram alerts --------------------------------------------
    TELEGRAM_BOT_TOKEN = _get("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_CHAT_ID = _get("TELEGRAM_CHAT_ID", "")

    @classmethod
    def ladder(cls):
        return [x * cls.LADDER_MULT for x in cls.LADDER]

    @classmethod
    def validate(cls):
        errs = []
        if cls.LIVE_MODE not in ("live", "paper", "off"):
            errs.append("LIVE_MODE must be live, paper or off")
        if cls.TARGET_FROM not in ("planned", "fill"):
            errs.append("TARGET_FROM must be planned or fill")
        if cls.DELTA_ENV not in ("testnet", "prod"):
            errs.append("DELTA_ENV must be testnet or prod")
        if cls.LIVE_MODE == "live" and not (cls.API_KEY and cls.API_SECRET):
            errs.append("LIVE_MODE=live needs DELTA_API_KEY and DELTA_API_SECRET in .env")
        if not cls.LADDER or any(x <= 0 for x in cls.LADDER):
            errs.append("LADDER must be positive whole numbers")
        if min(cls.LIVE_STEP, cls.LIVE_TARGET, cls.PAPER7_STEP, cls.WIDEN_STEP, cls.WIDEN_TARGET) <= 0:
            errs.append("steps and targets must be above 0")
        if errs:
            raise SystemExit("Config error: " + "; ".join(errs))
