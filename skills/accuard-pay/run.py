"""Run the bundled Accuard client: python3 skills/accuard-pay/run.py status"""

import os
import sys
from pathlib import Path

# Leave no __pycache__ in the repository: the run commits what it writes.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from accuard.cli import main  # noqa: E402

# Say which secret did not arrive. Without a URL the client would try a server on this machine,
# which never exists on a hosted runner.
missing = [name for name in ("ACCUARD_URL", "ACCUARD_KEY") if not os.environ.get(name)]
if missing and sys.argv[1:2] not in (["--version"], ["--help"], ["-h"]):
    print(f"accuard: Set {' and '.join(missing)} first: the repository secret, and its name in "
          "ALL_SECRETS (see the pack's README).", file=sys.stderr)
    sys.exit(2)

sys.exit(main())
