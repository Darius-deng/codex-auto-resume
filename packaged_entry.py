"""Entrypoint for the frozen service and its first-run helper."""
import asyncio
import os
from pathlib import Path
import sys

import release_agent
import serve


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--install-agent":
        release_agent.setup(Path(sys.argv[2]))
    elif sys.argv[1:] == ["--stop-agent"]:
        release_agent.stop()
    else:
        asyncio.run(serve.main(serve.parse()))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
