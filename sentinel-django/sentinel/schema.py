import re

from django.conf import settings
from django.db import transaction

SCRIPT = settings.BASE_DIR / "schema" / "sentinel.sql"

# inspect_schema() states. Only EMPTY may ever be written to.
EMPTY, READY, PARTIAL, FOREIGN, UNREADABLE = "empty", "ready", "partial", "foreign", "unreadable"


def run_schema_script(connection) -> None:
    """Creates the Sentinel tables (and EF Core's migration history, so the .NET API accepts the database too).
    All or nothing: one transaction (the script's own per-migration transactions span batches, which MARS connections refuse)."""
    batches = re.split(r"^\s*GO\s*$", SCRIPT.read_text(encoding="utf-8-sig"), flags=re.MULTILINE)
    with transaction.atomic(using=connection.alias), connection.cursor() as cursor:
        for batch in batches:
            if batch.strip() not in ("", "BEGIN TRANSACTION;", "COMMIT;"):
                cursor.execute(batch)


def expected_tables() -> dict[str, list[str]]:
    """{table: [columns]} that sentinel.sql creates, read from the script itself so there is no second list to keep up to date."""
    sql = SCRIPT.read_text(encoding="utf-8-sig")
    tables = {name: re.findall(r"^\s*\[(\w+)\] \w", body, flags=re.MULTILINE)
              for name, body in re.findall(r"CREATE TABLE \[(\w+)\] \((.*?)^\s*\);", sql, flags=re.MULTILINE | re.DOTALL)}
    for table, column in re.findall(r"ALTER TABLE \[(\w+)\] ADD \[(\w+)\]", sql):
        tables[table].append(column)
    return tables


def classify(objects, columns, expected=None) -> dict:
    """objects: names of everything a user made in the database; columns: (table, column) of its tables. Names are compared
    without case, as SQL Server does by default. Pure, so it is tested without a server."""
    expected = expected or expected_tables()
    have = {}
    for table, column in columns:
        have.setdefault(table.lower(), set()).add(column.lower())
    known = {name.lower() for name in expected}
    found = sorted(name for name in expected if name.lower() in have)
    missing = sorted(name for name in expected if name.lower() not in have)
    missing += sorted(f"{name}.{column}" for name in found for column in expected[name] if column.lower() not in have[name.lower()])
    other = sorted({name for name in objects if name.lower() not in known})
    if not objects and not have:
        state = EMPTY
    elif not found:
        state, other = FOREIGN, other or sorted(objects)
    else:
        state = PARTIAL if missing else READY
    return {"state": state, "missing": missing, "other": other}


def inspect_schema(connection) -> dict:
    """What is in the connected database, compared with sentinel.sql. Reads the catalog only."""
    with connection.cursor() as cursor:
        # SQL Server hides objects a login may not see: without this permission a full database could look empty.
        cursor.execute("SELECT HAS_PERMS_BY_NAME(NULL, 'DATABASE', 'VIEW DEFINITION')")
        can_see_all = cursor.fetchone()[0] == 1
        cursor.execute("SELECT CASE WHEN s.name IN ('dbo', SCHEMA_NAME()) THEN o.name ELSE s.name + '.' + o.name END "
                       "FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id "
                       "WHERE o.is_ms_shipped = 0 AND o.parent_object_id = 0")
        objects = [row[0] for row in cursor.fetchall()]
        cursor.execute("SELECT t.name, c.name FROM sys.tables t JOIN sys.columns c ON c.object_id = t.object_id "
                       "JOIN sys.schemas s ON s.schema_id = t.schema_id "
                       "WHERE t.is_ms_shipped = 0 AND s.name IN ('dbo', SCHEMA_NAME())")
        found = classify(objects, cursor.fetchall())
    if found["state"] == EMPTY and not can_see_all:
        found["state"] = UNREADABLE
    return found
