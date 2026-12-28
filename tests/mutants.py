"""Fails if the tests let too many of mutmut's faults pass: python tests/mutants.py FLOOR"""

import json
import sys
from pathlib import Path

stats = json.loads(Path("mutants/mutmut-cicd-stats.json").read_text())
share = stats["killed"] / stats["total"]
print(f"{stats['killed']} of {stats['total']} faults noticed ({share:.1%})")
sys.exit(share < float(sys.argv[1]))
