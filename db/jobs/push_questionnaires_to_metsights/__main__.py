from __future__ import annotations

from db.jobs._runtime import cli_entry
from db.jobs.push_questionnaires_to_metsights.command import main

if __name__ == "__main__":
    cli_entry(main, source="push_questionnaires_to_metsights")
