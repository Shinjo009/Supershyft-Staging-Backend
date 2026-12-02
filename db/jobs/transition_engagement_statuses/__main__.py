from __future__ import annotations

from db.jobs._runtime import cli_entry
from db.jobs.transition_engagement_statuses.command import main

if __name__ == "__main__":
    cli_entry(main, source="transition_engagement_statuses")
