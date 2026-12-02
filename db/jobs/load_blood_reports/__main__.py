from __future__ import annotations

from db.jobs._runtime import cli_entry
from db.jobs.load_blood_reports.command import main

if __name__ == "__main__":
    cli_entry(main, source="load_blood_reports")
