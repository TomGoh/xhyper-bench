"""Entry point for the local supervisor and its isolated worker."""

import sys
from pathlib import Path


def main(argv):
    mode, location, *args = argv
    directory = Path(location).resolve()
    if mode == "execute":
        from .worker import execute
        execute(directory, int(args[0]))
    elif mode == "supervise":
        from .supervisor import supervise
        supervise(directory)
    else:
        raise ValueError(f"unknown receiver mode: {mode}")


if __name__ == "__main__":
    main(sys.argv[1:])
