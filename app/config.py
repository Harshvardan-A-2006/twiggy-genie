"""All settings and business constants live here, so nothing is hidden in the code."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
WEB_DIR = ROOT / "web"


def _load_dotenv() -> None:
    """Read .env for local runs. Real environment variables always win."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if value.strip():
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_dotenv()


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip() or f"sqlite:///{ROOT / 'twiggy.db'}"
    # Neon and Supabase hand out postgres:// URLs; SQLAlchemy needs the driver name in there.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


DATABASE_URL = _database_url()
PORT = int(os.getenv("PORT", "8000"))
# Genie is an ordinary MCP client: it calls this server's own /mcp over HTTP.
MCP_URL = os.getenv("MCP_URL", f"http://127.0.0.1:{PORT}/mcp")

# --- Business rules ---
HIGH_VALUE_LIMIT = 2000          # rupees: above this the user is asked a second time
CONFIRMATION_TTL_SECONDS = 600   # a preview is valid for 10 minutes
MAX_QUANTITY = 50                # per dish

# --- Delivery ETA = prep_minutes + travel ---
ROAD_FACTOR = 1.3                # roads are longer than the straight line
SPEED_KMPH = 25

# --- Order simulator (real seconds). Cooking and travel run at 1 second per minute. ---
SIM_ACCEPT_AFTER = 15
SIM_PREPARE_AFTER = 60           # orders can be cancelled until this moment
SIM_SECONDS_PER_MINUTE = float(os.getenv("SIM_SECONDS_PER_MINUTE", "1"))

TOKEN_TTL_SECONDS = 30 * 24 * 3600
