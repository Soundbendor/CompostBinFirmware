#!/usr/bin/env python3
"""Manual wrapper invoking the guided NAU7802 bench calibration CLI."""

import os
import sys

from tools.calibrate_load_cell import main

if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    raise SystemExit(main(["--data-dir", "../../data", *sys.argv[1:]]))
