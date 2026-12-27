"""Fixed-duration I/O-bound calculator for the worker-scaling gate."""
import sys
import time
from pathlib import Path

time.sleep(0.35)
Path(sys.argv[1]).write_text('{"z": 1.0, "acceptance": true}\n')
