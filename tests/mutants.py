"""Fails if the tests let too many of mutmut's faults pass: python tests/mutants.py FLOOR"""

import json
import sys
from pathlib import Path

stats = json.loads(Path("mutants/mutmut-cicd-stats.json").read_text())
# With a "suspicious" one the tests have failed, and pytest ends with an exception of its own on top of that, because
# the faulty program has left a file open.
noticed = stats["killed"] + stats["suspicious"]
share = noticed / stats["total"]
print(f"{noticed} of {stats['total']} faults noticed ({share:.1%})")
sys.exit(share < float(sys.argv[1]))
