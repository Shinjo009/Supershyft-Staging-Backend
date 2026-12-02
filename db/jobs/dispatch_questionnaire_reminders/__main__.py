from __future__ import annotations

from db.jobs._runtime import cli_entry
from db.jobs.dispatch_questionnaire_reminders.command import main

if __name__ == "__main__":
    cli_entry(main, source="dispatch_questionnaire_reminders")
