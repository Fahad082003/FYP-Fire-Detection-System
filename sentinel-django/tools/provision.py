"""The parts of setup.ps1 that touch .env and the database. Run by setup.ps1, setup_check.py and control.py (start.ps1).

    python sentinel-django\\tools\\provision.py env        create .env from .env.example if there is none, fill EMPTY keys only
    python sentinel-django\\tools\\provision.py target     JSON: which SQL Server .env points to (never a user name or password)
    python sentinel-django\\tools\\provision.py status     JSON: what is in the database (reads only)
    python sentinel-django\\tools\\provision.py database   create the database if it is missing, the tables only if it is empty

env and target need only Python; status and database need sentinel-django\\.venv (Django, pyodbc) and the ODBC driver.

Database safety: nothing here deletes, drops, restores or alters anything. A database is created only when SQL Server says that
name does not exist, on this PC only. Tables are created only when the database was verified to hold no object at all, in one
transaction. A complete Sentinel database is left as it is; a partial or unknown one is reported and left as it is.
Values from .env are never printed, only their names.
"""
import json
import os
import re
import secrets
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONNECTION = "Server=localhost;Database=SentinelDb;Trusted_Connection=True;TrustServerCertificate=True"  # as config/settings.py
DEFAULT_DRIVER = "ODBC Driver 18 for SQL Server"
CONNECTION = "ConnectionStrings__Sentinel"
SYSTEM_DATABASES = ("master", "model", "msdb", "tempdb")
CONNECT_SECONDS = 15
SECRETS = {"Jwt__SigningKey": lambda: secrets.token_urlsafe(48), "Device__ApiKey": lambda: secrets.token_urlsafe(36),
           "Device__SensorApiKey": lambda: secrets.token_urlsafe(36)}
ADMIN_PASSWORD = "Seed__AdminPassword"
# QueryServiceStatus() dwCurrentState
SERVICE_STATES = {1: "stopped", 2: "starting", 3: "stopping", 4: "running", 5: "resuming", 6: "pausing", 7: "paused"}


def say(message: str) -> None:
    print(message, flush=True)


# ---------------------------------------------------------------- .env

def read_env(root: Path = ROOT) -> dict:
    """The settings as config/settings.py reads them: the first line of a key counts, real environment variables win."""
    values = {}
    path = root / ".env"
    if os.environ.get("SENTINEL_NO_DOTENV") != "1" and path.is_file():
        for raw in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values.setdefault(key.strip(), value.strip().strip('"'))
    for key in [*values, *SECRETS, ADMIN_PASSWORD, CONNECTION, "SENTINEL_ODBC_DRIVER"]:
        if key in os.environ:
            values[key] = os.environ[key]
    return values


def fill_text(text: str, makers: dict) -> tuple[str, list[str]]:
    """text with each key of makers given a new value where it is empty or absent. Every other character stays as it was."""
    filled = []
    for key, make in makers.items():
        match = re.search(rf"^[ \t]*{re.escape(key)}[ \t]*=([^\r\n]*)", text, flags=re.MULTILINE)
        if match and match.group(1).strip().strip('"'):
            continue
        if match:
            text = text[:match.start(1)] + make() + text[match.end(1):]
        else:
            newline = "\r\n" if "\r\n" in text else "\n"
            text += ("" if not text or text.endswith("\n") else newline) + f"{key}={make()}{newline}"
        filled.append(key)
    return text, filled


def fill_env(path: Path, makers: dict) -> list[str]:
    """fill_text() on the file, replaced in one step: an interruption leaves the old file, never half of one."""
    makers = {key: make for key, make in makers.items() if not os.environ.get(key)}
    raw = path.read_bytes()
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    text, filled = fill_text(raw[len(bom):].decode("utf-8"), makers)
    if filled:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(bom + text.encode("utf-8"))
        os.replace(tmp, path)
    return filled


def use_default_instance(text: str) -> str:
    """The example names .\\SQLEXPRESS; for a PC that only has the default instance the new .env gets Server=localhost."""
    return re.sub(rf"^({re.escape(CONNECTION)}=Server=localhost)\\SQLEXPRESS;", r"\1;", text, flags=re.MULTILINE)


def prepare_env(root: Path = ROOT) -> int:
    path, example = root / ".env", root / ".env.example"
    if not path.exists():
        if not example.is_file():
            say("ERROR: .env.example is missing from the project folder, so .env cannot be created.")
            return 1
        text = example.read_bytes().decode("utf-8-sig")
        if service_state("MSSQL$SQLEXPRESS") is None and service_state("MSSQLSERVER") is not None:
            text = use_default_instance(text)
            say("This PC already has a default SQL Server instance: the new .env uses it (Server=localhost).")
        with open(path, "xb") as out:  # "x": never replaces a .env that appeared meanwhile
            out.write(text.encode("utf-8"))
        say("Created .env from .env.example.")
    else:
        say(".env exists: its settings are kept.")
    try:
        filled = fill_env(path, SECRETS)
    except UnicodeDecodeError:
        say("ERROR: .env is not saved as UTF-8. Open it in Notepad, File > Save as, Encoding: UTF-8, then run .\\setup.ps1 again.")
        return 1
    if filled:
        say(f"Generated the empty settings: {', '.join(filled)} (the values are only in .env).")
    return 0


# ---------------------------------------------------------------- which SQL Server

def service_state(name: str) -> str | None:
    """The state of a Windows service, or None when there is no such service."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    for function in (advapi.OpenSCManagerW, advapi.OpenServiceW):
        function.restype = wintypes.HANDLE
    advapi.OpenSCManagerW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    advapi.OpenServiceW.argtypes = (wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD)
    advapi.QueryServiceStatus.argtypes = (wintypes.HANDLE, wintypes.LPVOID)
    advapi.CloseServiceHandle.argtypes = (wintypes.HANDLE,)
    manager = advapi.OpenSCManagerW(None, None, 0x0001)  # SC_MANAGER_CONNECT
    if not manager:
        return None
    try:
        service = advapi.OpenServiceW(manager, name, 0x0004)  # SERVICE_QUERY_STATUS
        if not service:
            return None
        try:
            status = (wintypes.DWORD * 7)()  # SERVICE_STATUS
            return SERVICE_STATES.get(status[1], "unknown") if advapi.QueryServiceStatus(service, status) else "unknown"
        finally:
            advapi.CloseServiceHandle(service)
    finally:
        advapi.CloseServiceHandle(manager)


def parse_connection(connection_string: str) -> dict:
    parts = {}
    for item in connection_string.split(";"):
        if "=" in item:
            key, value = item.split("=", 1)
            parts[key.strip().lower()] = value.strip()
    return {"server": parts.get("server", parts.get("data source", "localhost")),
            "database": parts.get("database", parts.get("initial catalog", "SentinelDb"))}


def sql_target(values: dict) -> dict:
    """Where the connection string points. kind: "service" (a SQL Server instance installed on this PC: "service" names it),
    "localdb", "port" (this PC, by port: the service is not known) or "remote"."""
    target = parse_connection(values.get(CONNECTION) or DEFAULT_CONNECTION)
    server = re.sub(r"^(tcp|np|lpc):", "", target["server"], flags=re.IGNORECASE)
    address, _, port = server.partition(",")
    host, _, instance = address.strip().partition("\\")
    here = host.lower() in ("", ".", "(local)", "localhost", "127.0.0.1", "::1", socket.gethostname().lower())
    target.update(instance="", service="", driver=values.get("SENTINEL_ODBC_DRIVER") or DEFAULT_DRIVER)
    if host.lower() == "(localdb)":
        target["kind"] = "localdb"
    elif not here:
        target["kind"] = "remote"
    elif port and not instance:
        target["kind"] = "port"
    else:
        instance = instance or "MSSQLSERVER"
        service = "MSSQLSERVER" if instance.upper() == "MSSQLSERVER" else f"MSSQL${instance}"
        target.update(kind="service", instance=instance, service=service)
    return target


# ---------------------------------------------------------------- the database

HINTS = {  # SQL Server error number, or ODBC SQLSTATE, found in a driver message -> what to do. The message itself is not shown.
    "18456": "SQL Server refused this Windows user or login. Run setup as the user who installed SQL Server, or have that person "
             "add your Windows user as a login with the dbcreator role.",
    "4060": "This login may not open the database.",
    "IM002": "The ODBC driver named in .env (SENTINEL_ODBC_DRIVER, default 'ODBC Driver 18 for SQL Server') is not installed.",
    "08001": "SQL Server did not answer at the Server= address in .env.",
    "HYT00": "SQL Server did not answer in time.",
    "262": "This login may not create databases. Run setup as the user who installed SQL Server, or have that person give your "
           "login the dbcreator role.",
    "5170": "A database file with this name is already on the disk (a detached or older SentinelDb?). It was not touched: attach "
            "it in SQL Server Management Studio, or move it away yourself if you do not need it.",
}


def hint(error: BaseException) -> str:
    text = " ".join(str(e) for e in (error, error.__cause__) if e)
    return next((advice for code, advice in HINTS.items() if re.search(rf"(?<!\w){code}(?!\w)", text)), "")


def _django():
    sys.path.insert(0, str(ROOT / "sentinel-django"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django
    django.setup()
    from django.db import connections
    return connections["default"]  # the connection itself, not the django.db.connection proxy: _connect() needs its class


def _connect(connection, name: str):
    """A second connection with the server's own settings, to database `name`; one short attempt."""
    settings = {**connection.settings_dict, "NAME": name}
    settings["OPTIONS"] = {**settings["OPTIONS"], "connection_timeout": CONNECT_SECONDS, "connection_retries": 0}
    other = connection.__class__(settings, alias=f"provision_{name}")
    other.ensure_connection()
    return other


def _look(connection, name: str) -> dict:
    """One look at the server. Raises django.db.Error when it cannot connect."""
    from sentinel.schema import inspect_schema
    master = _connect(connection, "master")
    try:
        with master.cursor() as cursor:
            cursor.execute("SELECT state_desc, HAS_DBACCESS(name) FROM sys.databases WHERE name = %s", [name])
            row = cursor.fetchone()
    finally:
        master.close()
    if row is None:
        return {"state": "missing"}
    if row[0] != "ONLINE":
        return {"state": "offline", "detail": row[0]}
    if row[1] != 1:
        return {"state": "no-access"}
    target = _connect(connection, name)
    try:
        return inspect_schema(target)
    finally:
        target.close()


def status(wait: float = 0) -> dict:
    """{"state": ..., "database": name, ...}. States: config, unavailable, system, missing, offline, no-access, and those of
    sentinel/schema.py: empty, ready, partial, foreign, unreadable. wait: how long a SQL Server service on this PC that is
    running or starting may take to answer (just installed, or just after a reboot)."""
    try:
        connection = _django()
    except Exception as e:  # noqa: BLE001 - any settings problem is reported, not raised
        return {"state": "config", "database": "", "error": f"configuration error ({type(e).__name__}: {e})"}
    from django.db import Error
    name = connection.settings_dict["NAME"]
    result = {"database": name}
    if name.lower() in SYSTEM_DATABASES:
        return {**result, "state": "system"}
    service = sql_target(read_env()).get("service")
    end = time.monotonic() + (wait if service and service_state(service) in ("running", "starting") else 0)
    while True:
        try:
            found = _look(connection, name)
        except Error as e:
            found = {"state": "unavailable", "error": f"cannot connect ({type(e).__name__})", "hint": hint(e)}
        busy = found["state"] == "unavailable" or found.get("detail") in ("RECOVERING", "STARTING")
        if not busy or time.monotonic() >= end:
            return {**result, **found}
        time.sleep(2)


def explain(found: dict) -> str | None:
    """Why this database cannot be used yet, and what to do; None when it is ready."""
    name, state = found.get("database"), found["state"]
    untouched = "Nothing was changed."
    if state == "ready":
        return None
    if state == "config":
        return found["error"]
    if state == "unavailable":
        return (f"Database unavailable: {found['error']}. Is SQL Server running and {CONNECTION} in .env correct? "
                f"{found.get('hint', '')}").strip()
    listed = ", ".join(found.get("missing", [])[:15]) or "-"
    other = ", ".join(found.get("other", [])[:15]) or "-"
    return {
        "system": f"{CONNECTION} in .env names '{name}', a SQL Server system database. Use Database=SentinelDb.",
        "missing": f"Database '{name}' does not exist on this SQL Server. Run .\\setup.ps1: it creates it.",
        "empty": f"Database '{name}' exists but is empty: it has no Sentinel tables. Run .\\setup.ps1: it creates them.",
        "offline": f"Database '{name}' exists but is {found.get('detail', 'not online')}. Bring it online in SQL Server Management "
                   f"Studio (or wait if it is recovering). {untouched}",
        "no-access": f"Database '{name}' exists but this Windows user or login may not open it. Have its owner give you access. "
                     f"{untouched}",
        "unreadable": f"Database '{name}' looks empty, but this login may not list what is in it, so that is not certain. Use a "
                      f"login that owns it. {untouched}",
        "partial": f"Database '{name}' has only part of the Sentinel schema. Missing: {listed}. {untouched} Restore it from a "
                   "backup, or set another Database= name in .env to start with a new empty one.",
        "foreign": f"Database '{name}' is not empty and has no Sentinel tables (it has: {other}). {untouched} It may belong to "
                   "another program: set another Database= name in .env.",
    }.get(state, f"Database '{name}' is in an unknown state ({state}). {untouched}")


def _create(name: str) -> str | None:
    """CREATE DATABASE and nothing else; None, or why it failed. SQL Server itself refuses a name that exists."""
    connection = _django()
    from django.db import Error
    try:
        master = _connect(connection, "master")
        try:
            with master.cursor() as cursor:
                cursor.execute("CREATE DATABASE [" + name.replace("]", "]]") + "]")
        finally:
            master.close()
    except Error as e:
        return f"Could not create database '{name}' ({type(e).__name__}). {hint(e)}".strip()
    return None


def prepare_database(wait: float = 90) -> int:
    found = status(wait)
    if found["state"] == "missing":
        if sql_target(read_env())["kind"] == "remote":
            say(f"ERROR: Database '{found['database']}' does not exist on the remote SQL Server in .env. Setup creates databases "
                "only on this PC: have the server's administrator create it.")
            return 1
        say(f"Database '{found['database']}' does not exist: creating it...")
        if problem := _create(found["database"]):
            say(f"ERROR: {problem}")
            return 1
        found = status(wait)
    if found["state"] == "empty":
        say(f"Database '{found['database']}' is empty: creating the Sentinel tables (one transaction)...")
        from django.core.management import CommandError, call_command
        from django.db import Error
        try:
            call_command("create_schema")
        except CommandError as e:
            say(f"ERROR: {e}")
            return 1
        except Error as e:
            say(f"ERROR: The tables could not be created ({type(e).__name__}); the transaction was rolled back. {hint(e)}")
            return 1
        found = status()
    if problem := explain(found):
        say(f"ERROR: {problem}")
        return 1
    say(f"Database '{found['database']}' is ready: all required tables are there.")
    if found["other"]:
        say(f"  (It also has: {', '.join(found['other'][:15])}. Left as they are.)")
    return prepare_admin()


def prepare_admin() -> int:
    """The server makes the first admin when Users is empty, but only with a password from .env (under the supervisor it
    refuses to print a generated one into a log). So an EMPTY Seed__AdminPassword is filled in, once, while nobody can log in."""
    from django.conf import settings
    from django.db import Error, connection
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM [Users]")
            users = cursor.fetchone()[0]
    except Error as e:
        say(f"ERROR: The Users table could not be read ({type(e).__name__}). {hint(e)}")
        return 1
    finally:
        connection.close()
    if users:
        say(f"The database already has {users} user account(s): log in with one of those. {ADMIN_PASSWORD} in .env is not used.")
        return 0
    email = settings.SENTINEL["SEED_ADMIN_EMAIL"]
    if not settings.SENTINEL["SEED_ADMIN_PASSWORD"] and settings.ENV_FILE:
        fill_env(settings.ENV_FILE, {ADMIN_PASSWORD: lambda: secrets.token_urlsafe(12)})
    say(f"First login: {email}. The password is the value of {ADMIN_PASSWORD} in the .env file.")
    return 0


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) == 2 else ""
    if command == "env":
        return prepare_env()
    if command == "target":
        target = sql_target(read_env())
        say(json.dumps({**target, "state": service_state(target["service"]) if target["service"] else None}))
        return 0
    if command == "status":
        say(json.dumps(status(30)))
        return 0
    if command == "database":
        return prepare_database()
    say(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
