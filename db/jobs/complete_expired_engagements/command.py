"""Complete running engagements whose end_date has passed."""

from __future__ import annotations

import argparse
import asyncio
from datetime import date

from db.engine import create_job_engine, job_session_factory
from core.config import settings
from modules.engagements.repository import EngagementsRepository


async def run_complete_expired(*, yes: bool, dry_run: bool, as_of: date | None) -> dict:
    settings.validate()
    if not yes and not dry_run:
        raise SystemExit(
            "Refusing to run without explicit confirmation. Re-run with --yes to apply changes, "
            "or --dry-run to preview."
        )

    effective_as_of = as_of or date.today()
    engine = create_job_engine()
    session_factory = job_session_factory(engine)
    repo = EngagementsRepository()

    async with session_factory() as session:
        async with session.begin():
            if dry_run:
                completed_count = await repo.count_running_engagements_past_end_date(
                    session,
                    as_of=effective_as_of,
                )
            else:
                completed_count = await repo.bulk_complete_expired_engagements(
                    session,
                    as_of=effective_as_of,
                )

    await engine.dispose()
    return {
        "as_of": effective_as_of.isoformat(),
        "completed_count": completed_count,
        "dry_run": dry_run,
    }


def _parse_as_of(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid date '{value}'. Expected YYYY-MM-DD.") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Complete running engagements whose end_date is before the reference date."
    )
    parser.add_argument("--yes", action="store_true", help="Apply changes.")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing.")
    parser.add_argument("--as-of", type=_parse_as_of, default=None, metavar="YYYY-MM-DD")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    result = asyncio.run(
        run_complete_expired(yes=args.yes, dry_run=args.dry_run, as_of=args.as_of)
    )
    mode = "dry-run" if result["dry_run"] else "applied"
    print(f"Complete expired engagements ({mode}): as_of={result['as_of']}, completed_count={result['completed_count']}")
    return 0