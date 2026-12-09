"""Entry point: python -m db.jobs.reconcile_bioai_registration"""

from db.jobs._runtime import cli_entry

from .command import main

cli_entry(main, source="reconcile_bioai_registration")
