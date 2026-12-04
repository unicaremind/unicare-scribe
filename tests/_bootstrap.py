"""让 tests 在不装包的情况下也能 import unicare_scribe。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "services" / "core"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
