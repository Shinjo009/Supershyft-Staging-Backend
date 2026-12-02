"""Shared CLI entry wrappers for db/jobs (platform emergency on job-level failure)."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from typing import Any

from dotenv import load_dotenv

from modules.notifications.emergency import raise_emergency


def cli_entry(main: Callable[..., Any], *, source: str) -> None:
    """Run a job main(); on unexpected failure emit system.emergency then exit 1."""
    load_dotenv(override=False)
    try:
        result = main()
        if isinstance(result, int):
            raise SystemExit(result)
        raise SystemExit(0)
    except SystemExit:
        raise
    except Exception as exc:
        asyncio.run(
            raise_emergency(
                title=f"Job failed: {source}",
                source=source,
                summary=str(exc),
                severity="critical",
                exc=exc,
            )
        )
        print(f"Job {source} failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc