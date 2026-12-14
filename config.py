"""Central settings. Override with environment variables."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("MCPCONNECT_DATA", BASE_DIR / "data"))
MIN_BUDGET, MAX_BUDGET = 1.0, 10000.0      # safety bounds for any budget (INR)
CONFIRM_TTL_SEC = 300                      # a proposal expires after 5 minutes
SIM_SPEED = float(os.getenv("MCPCONNECT_SIM_SPEED", "30"))  # demo: 30x real time for live tracking
VEHICLE_TYPES = {"Bike", "Auto", "Mini", "Sedan", "SUV"}
APP_TIMEOUT_SEC = float(os.getenv("MCPCONNECT_APP_TIMEOUT", "4"))   # one slow app must not block the comparison
APP_RETRIES = 1                                                   # extra attempts for READ calls (WRITE only with idempotency key)
DEFAULT_DAILY_CAP = float(os.getenv("MCPCONNECT_DAILY_CAP", "2000"))
RATE_LIMIT_PER_MIN = int(os.getenv("MCPCONNECT_RATE_LIMIT", "40"))
