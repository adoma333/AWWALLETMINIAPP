"""Zohra Wallet — environment configuration (read once at import).

Every secret lives in backend/.env (chmod 600), written by setup.sh. Nothing here is ever sent to the client.
"""
import os


def _env(key: str, default: str) -> str:
    """An empty value in .env (e.g. `RPC_BSC=`) means \"use the default\", not \"use nothing\"."""
    return (os.getenv(key) or "").strip() or default


from pathlib import Path  # noqa: E402

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:  # pragma: no cover
    pass


def _list(name: str) -> list[int]:
    out = []
    for part in os.getenv(name, "").replace(" ", "").split(","):
        if part.lstrip("-").isdigit():
            out.append(int(part))
    return out


BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("AW_DATA_DIR", str(BASE_DIR.parent / "data")))
DB_PATH = Path(os.getenv("AW_DB_PATH", str(DATA_DIR / "aw_wallet.db")))
UPLOAD_DIR = Path(os.getenv("AW_UPLOAD_DIR", str(DATA_DIR / "uploads")))
KEY_FILE = Path(os.getenv("AW_KEY_FILE", str(DATA_DIR / "keys" / "master.enc")))

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
BOT_USERNAME = os.getenv("BOT_USERNAME", "").lstrip("@")
WEBAPP_URL = os.getenv("WEBAPP_URL", "").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
OWNER_IDS = _list("ADMIN_IDS")  # super-admins from setup (cannot be removed from the panel)
ADMIN_CHANNEL_ID = os.getenv("ADMIN_CHANNEL_ID", "")  # optional: alerts channel/group
SESSION_SECRET = os.getenv("SESSION_SECRET", "") or WEBHOOK_SECRET
SECRETS_KEY = os.getenv("SECRETS_KEY", "")  # encrypts sensitive DB fields + the master seed file
INIT_DATA_MAX_AGE = int(_env("INIT_DATA_MAX_AGE", "86400"))

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
AI_MODEL = _env("AI_MODEL", "claude-opus-5-5")

# Chain providers (all optional; public endpoints are used when empty)
RPC = {
    "eth": _env("RPC_ETH", "https://ethereum-rpc.publicnode.com"),
    "bsc": _env("RPC_BSC", "https://bsc-rpc.publicnode.com"),
    "polygon": _env("RPC_POLYGON", "https://polygon-bor-rpc.publicnode.com"),
    "arbitrum": _env("RPC_ARBITRUM", "https://arb1.arbitrum.io/rpc"),  # publicnode refuses eth_getLogs here
    "base": _env("RPC_BASE", "https://base-rpc.publicnode.com"),
    "avax": _env("RPC_AVAX", "https://avalanche-c-chain-rpc.publicnode.com"),
    "optimism": _env("RPC_OPTIMISM", "https://optimism-rpc.publicnode.com"),
    "linea": _env("RPC_LINEA", "https://linea-rpc.publicnode.com"),
    "scroll": _env("RPC_SCROLL", "https://scroll-rpc.publicnode.com"),
    "unichain": _env("RPC_UNICHAIN", "https://unichain-rpc.publicnode.com"),
    "opbnb": _env("RPC_OPBNB", "https://opbnb-rpc.publicnode.com"),
    "mantle": _env("RPC_MANTLE", "https://mantle-rpc.publicnode.com"),
    "gnosis": _env("RPC_GNOSIS", "https://gnosis-rpc.publicnode.com"),
    "sonic": _env("RPC_SONIC", "https://sonic-rpc.publicnode.com"),
    "cronos": _env("RPC_CRONOS", "https://cronos-evm-rpc.publicnode.com"),
    "sol": _env("RPC_SOL", "https://api.mainnet-beta.solana.com"),  # publicnode refuses getTokenAccountBalance
}
TRON_API = _env("TRON_API", "https://api.trongrid.io").rstrip("/")
TRON_API_KEY = _env("TRON_API_KEY", "")
TONCENTER_API = _env("TONCENTER_API", "https://toncenter.com/api/v3").rstrip("/")
TONCENTER_V2 = _env("TONCENTER_V2", "https://toncenter.com/api/v2").rstrip("/")
TONCENTER_KEY = _env("TONCENTER_API_KEY", "")
BTC_API = _env("BTC_API", "https://mempool.space/api").rstrip("/")
# optional NEAR Intents (1Click) token for the real Gram → Litecoin conversion; without one the public access is used
ONECLICK_JWT = _env("ONECLICK_JWT", "")
LTC_API = _env("LTC_API", "https://litecoinspace.org/api").rstrip("/")

# tried in order when the first provider fails; none of them needs a key
RPC_FALLBACK = {
    "eth": ["https://eth.drpc.org", "https://1rpc.io/eth"],
    "bsc": ["https://bsc-dataseed.bnbchain.org", "https://1rpc.io/bnb"],
    "polygon": ["https://polygon.drpc.org", "https://1rpc.io/matic"],
    "arbitrum": ["https://arb1.arbitrum.io/rpc", "https://arbitrum-one-rpc.publicnode.com"],
    "base": ["https://mainnet.base.org", "https://1rpc.io/base"],
    "avax": ["https://api.avax.network/ext/bc/C/rpc"],
    "sol": ["https://solana-rpc.publicnode.com"],
}
TRON_FALLBACK = ["https://tron-rpc.publicnode.com", "https://api.tronstack.io"]  # full-node calls only (no history)
TESTING = os.getenv("AW_TESTING") == "1"
