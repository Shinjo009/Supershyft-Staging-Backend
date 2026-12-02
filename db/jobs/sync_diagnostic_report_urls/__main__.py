from __future__ import annotations

from db.jobs._runtime import cli_entry
from db.jobs.sync_diagnostic_report_urls.command import main

if __name__ == "__main__":
    cli_entry(main, source="sync_diagnostic_report_urls")
