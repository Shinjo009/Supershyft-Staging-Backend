"""Reconcile an uncertain Bio-AI Hostinger registration from an audit row.

Entrypoint::

    python -m db.jobs.reconcile_bioai_registration \\
      --sync-log-id 12345 \\
      --verified-report-url 'https://bio-ai-reports.supershyft.com/r/abc123' \\
      --operator alice@supershyft \\
      --dry-run

Before ``--yes``:
1. Open the verified URL in a browser and confirm the PDF is the correct report.
2. Confirm the audit row is the uncertain create for that participant.
3. Never use this command to invent a URL or to trigger Hostinger create/regenerate.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

from core.config import settings
from core.exceptions import AppError
from db.engine import create_job_engine, job_session_factory
from modules.bioai_report.reconcile_registration import reconcile_bioai_registration_from_audit

logger = logging.getLogger(__name__)


async def run_reconcile(
    *,
    sync_log_id: int,
    verified_report_url: str,
    operator: str,
    yes: bool,
    dry_run: bool,
) -> dict:
    settings.validate()

    if not yes and not dry_run:
        raise SystemExit(
            "Refusing to apply without confirmation. Re-run with --yes after verifying "
            "the Hostinger PDF URL in a browser, or use --dry-run to preview."
        )

    engine = create_job_engine()
    session_factory = job_session_factory(engine)
    try:
        async with session_factory() as session:
            try:
                result = await reconcile_bioai_registration_from_audit(
                    session,
                    sync_log_id=sync_log_id,
                    verified_report_url=verified_report_url,
                    operator=operator,
                    dry_run=dry_run,
                )
                if not dry_run:
                    await session.commit()
                else:
                    await session.rollback()
            except AppError as exc:
                await session.rollback()
                print(f"ERROR [{exc.error_code}]: {exc.message}", file=sys.stderr)
                if exc.details:
                    print(json.dumps(exc.details, indent=2, default=str), file=sys.stderr)
                raise SystemExit(2) from exc
    finally:
        await engine.dispose()

    print(json.dumps(result, indent=2, default=str))
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Mark an uncertain Bio-AI create audit as reconciled and persist a "
            "verified Hostinger permanent report URL. Does not call Hostinger."
        )
    )
    parser.add_argument("--sync-log-id", type=int, required=True)
    parser.add_argument(
        "--verified-report-url",
        type=str,
        required=True,
        help="Permanent Hostinger URL already verified in a browser (/r/<slug>).",
    )
    parser.add_argument(
        "--operator",
        type=str,
        required=True,
        help="Operator identity recorded on the audit row (email or username).",
    )
    parser.add_argument("--yes", action="store_true", help="Apply changes.")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing.")
    args = parser.parse_args()

    asyncio.run(
        run_reconcile(
            sync_log_id=args.sync_log_id,
            verified_report_url=args.verified_report_url,
            operator=args.operator,
            yes=args.yes,
            dry_run=args.dry_run,
        )
    )


if __name__ == "__main__":
    main()
