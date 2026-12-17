"""Run the bundled Accuard client: python3 skills/accuard-pay/run.py status"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from accuard.cli import main  # noqa: E402

sys.exit(main())
