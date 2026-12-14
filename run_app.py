# -*- coding: utf-8 -*-
"""Top-level launcher used for both `python run_app.py` and PyInstaller entry point."""

import multiprocessing
from app.main import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
