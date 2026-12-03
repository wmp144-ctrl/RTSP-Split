"""Entry point for the desktop app (and for the PyInstaller build)."""

import sys

from app.main import main

if __name__ == "__main__":
    sys.exit(main())
