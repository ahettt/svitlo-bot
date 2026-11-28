"""Entry point: `python -m svitlo`."""

import asyncio
import logging
import sys
from contextlib import suppress

from pydantic import ValidationError

from svitlo.app import run
from svitlo.config import Settings
from svitlo.logging_setup import setup_logging

log = logging.getLogger("svitlo")


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        fields = ", ".join(".".join(str(p) for p in err["loc"]) for err in exc.errors())
        print(
            f"Configuration error: missing or invalid {fields}. "
            "Set it in .env (see .env.example) or the environment.",
            file=sys.stderr,
        )
        sys.exit(2)


def main() -> None:
    settings = load_settings()
    setup_logging(settings.LOG_LEVEL)
    log.info("Settings loaded (db=%s)", settings.DB_PATH)
    # aiogram stops polling cleanly on SIGINT/SIGTERM; this covers Ctrl+C before that.
    with suppress(KeyboardInterrupt):
        asyncio.run(run(settings))
    log.info("Stopped")


if __name__ == "__main__":
    main()
