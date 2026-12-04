"""Put the acbuild directory on sys.path so `common`, `realms` and `portal.*`
resolve when the tests run from anywhere. Import this first in every test."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
