"""PyInstaller entry point (the package uses relative imports)."""

import sys

from statistarr.cli import main

if __name__ == "__main__":
    sys.exit(main())
