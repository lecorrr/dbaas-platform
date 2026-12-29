"""The clock on the wall of whoever runs this may show anything. Here it shows something else than UTC."""

import os
import time

os.environ["TZ"] = "AWAY-3"
time.tzset()
