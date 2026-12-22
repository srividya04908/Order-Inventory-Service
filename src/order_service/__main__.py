"""Support running via `python -m order_service`."""

import sys

from .server import main

if __name__ == "__main__":
    sys.exit(main())
