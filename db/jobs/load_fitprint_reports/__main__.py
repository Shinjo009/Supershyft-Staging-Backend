from __future__ import annotations

from db.jobs._runtime import cli_entry
from db.jobs.load_fitprint_reports.command import main

if __name__ == "__main__":
    cli_entry(main, source="load_fitprint_reports")
