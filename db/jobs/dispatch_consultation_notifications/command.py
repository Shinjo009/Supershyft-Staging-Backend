"""Dispatch consultation readiness notifications.

Finds participants in running engagements whose type is BioAI with consultation
or blood test with consultation, where the blood test report is ready on the
blood booking, consultation is offered/unbooked, and (for offline mode)
consultation slots are enabled. Dispatches via engagement_notifications for
``reminders.consultation_ready_to_book``. Intended for an external scheduler.

Production example (Linux cron):

    */30 * * * * cd /path/to/dev-api && /path/to/venv/bin/python -m db.jobs.dispatch_consultation_notifications --yes >> /var/log/supershyft/consultation-notifications.log 2>&1

Entrypoint: ``python -m db.jobs.dispatch_consultation_notifications --yes``

Optional single-engagement run::

    python -m db.jobs.dispatch_consultation_notifications --yes --engagement-id 123 --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import date

from sqlalchemy.ext.asyncio import async_sessionmaker

from core.config import settings
from db.engine import create_job_engine, job_session_factory
from modules.engagements.repository import EngagementsRepository
from modules.notifications.consultation_notifications import dispatch_consultation_notifications
from modules.notifications.repository import NotificationsRepository
from modules.notifications.service import NotificationsService


async def run_dispatch_consultation_notifications(
    *,
    yes: bool,
    dry_run: bool,
    as_of: date | None,
    engagement_id: int | None,
) -> dict:
    settings.validate()

    if not yes and not dry_run:
        raise SystemExit(
            "Refusing to run without explicit confirmation. Re-run with --yes to apply changes, "
            "or --dry-run to preview."
        )

    engine = create_job_engine()
    session_factory = job_session_factory(engine)

    notifications_service = NotificationsService(NotificationsRepository())
    engagements_repository = EngagementsRepository()

    if engagement_id is not None:
        print(
            f"Dispatching consultation readiness notifications for engagement_id={engagement_id}...",
            flush=True,
        )

    async with session_factory() as session:
        async with session.begin():
            result = await dispatch_consultation_notifications(
                session,
                notifications_service=notifications_service,
                engagements_repository=engagements_repository,
                as_of=as_of,
                dry_run=dry_run,
                engagement_id=engagement_id,
            )

    await engine.dispose()
    return result


def _parse_as_of(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Invalid date '{value}'. Expected YYYY-MM-DD.") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Dispatch consultation readiness notifications for participants in scheduled/running "
            "BioAI/blood-with-consultation engagements whose blood test report is ready, "
            "using each engagement's notify_users_for_consultation service keys."
        )
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Apply changes. Without this flag (and without --dry-run), the command exits without writing.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report how many participants would be notified without dispatching.",
    )
    parser.add_argument(
        "--as-of",
        type=_parse_as_of,
        default=None,
        metavar="YYYY-MM-DD",
        help="Reference date stamped into the result payload (default: today in IST). Useful for testing.",
    )
    parser.add_argument(
        "--engagement-id",
        type=int,
        default=None,
        metavar="ID",
        help="Optional: limit to one engagement_id.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    result = asyncio.run(
        run_dispatch_consultation_notifications(
            yes=args.yes,
            dry_run=args.dry_run,
            as_of=args.as_of,
            engagement_id=args.engagement_id,
        )
    )
    mode = "dry-run" if result["dry_run"] else "applied"
    engagement_suffix = (
        f", engagement_id={args.engagement_id}" if args.engagement_id is not None else ""
    )
    print(
        f"Dispatch consultation notifications ({mode}): "
        f"as_of={result['as_of']}{engagement_suffix}, matched={result['matched']}, sent={result['sent']}, "
        f"skipped={result['skipped']}, failed={result['failed']}"
    )
    return 0
