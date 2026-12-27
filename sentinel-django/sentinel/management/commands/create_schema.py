from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from sentinel.schema import EMPTY, PARTIAL, READY, SCRIPT, UNREADABLE, inspect_schema, run_schema_script


class Command(BaseCommand):
    help = "Creates the Sentinel tables in an EMPTY database (fresh install). Refuses if it holds anything at all."

    def handle(self, *args, **options):
        name = connection.settings_dict["NAME"]
        if name.lower() in ("master", "model", "msdb", "tempdb"):
            raise CommandError(f"'{name}' is a SQL Server system database; nothing was changed.")
        found = inspect_schema(connection)
        if found["state"] == READY:
            raise CommandError(f"Database '{name}' already has the Sentinel tables; nothing was changed.")
        if found["state"] == PARTIAL:
            raise CommandError(f"Database '{name}' has only part of the Sentinel schema (missing: {', '.join(found['missing'])}); "
                               "nothing was changed.")
        if found["state"] == UNREADABLE:
            raise CommandError(f"This login may not list the objects in '{name}', so it cannot be verified as empty; "
                               "nothing was changed.")
        if found["state"] != EMPTY:
            raise CommandError(f"Database '{name}' is not empty (it has: {', '.join(found['other'][:10])}); nothing was changed.")
        run_schema_script(connection)  # one transaction: all the tables or none
        after = inspect_schema(connection)
        if after["state"] != READY:
            raise CommandError(f"The schema script ran but '{name}' is not complete (missing: {', '.join(after['missing'])}).")
        self.stdout.write(self.style.SUCCESS(f"Created the Sentinel tables in '{name}' from {SCRIPT.name}."))
