from __future__ import annotations

from db.jobs._runtime import cli_entry
from db.jobs.complete_expired_engagements.command import main

if __name__ == "__main__":
    cli_entry(main, source="complete_expired_engagements")
