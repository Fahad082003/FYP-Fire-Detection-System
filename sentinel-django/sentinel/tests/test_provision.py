"""tools/provision.py and sentinel/schema.py: .env is only ever filled in, and a database is only written to when it was verified
to be missing or empty. The server is replaced by a fake that records every statement; the last class reads the real test database."""
import io
import json
import os
import shutil
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from django.core.management import CommandError, call_command
from django.db import OperationalError, connection
from django.test import SimpleTestCase, TestCase

from sentinel import schema

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS))
import provision  # noqa: E402

EXAMPLE = ("# comment \u2014 Jwt__SigningKey=in a comment\r\nConnectionStrings__Sentinel=Server=localhost\\SQLEXPRESS;Database=SentinelDb;"
           "Trusted_Connection=True\r\nJwt__SigningKey=\r\nDevice__ApiKey=\r\nDevice__SensorApiKey=\r\nSeed__AdminPassword=\r\n")


def all_columns(expected):
    return [(table, column) for table, columns in expected.items() for column in columns]


class EnvTests(SimpleTestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="sentinel-provision-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        clean = {k: v for k, v in os.environ.items() if "__" not in k and k != "SENTINEL_NO_DOTENV"}
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.root / ".env.example").write_bytes(EXAMPLE.encode())

    def prepare(self, services=()):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(provision, "service_state", lambda n: "running" if n in services else None):
            code = provision.prepare_env(self.root)
        return code, out.getvalue()

    def test_a_new_env_gets_secrets_that_are_never_printed_and_a_second_run_changes_nothing(self):
        code, out = self.prepare(["MSSQL$SQLEXPRESS", "MSSQLSERVER"])
        self.assertEqual(code, 0)
        values = provision.read_env(self.root)
        self.assertGreaterEqual(len(values["Jwt__SigningKey"]), 32)
        self.assertNotEqual(values["Jwt__SigningKey"], values["Device__ApiKey"])
        self.assertGreaterEqual(len(values["Device__SensorApiKey"]), 32)
        self.assertNotIn(values["Device__SensorApiKey"], (values["Device__ApiKey"], values["Jwt__SigningKey"]))
        self.assertEqual(values["Seed__AdminPassword"], "")
        self.assertIn("SQLEXPRESS", values["ConnectionStrings__Sentinel"])
        for key in ("Jwt__SigningKey", "Device__ApiKey", "Device__SensorApiKey"):
            self.assertIn(key, out)
            self.assertNotIn(values[key], out)
        before = (self.root / ".env").read_bytes()
        self.assertEqual(self.prepare()[0], 0)
        self.assertEqual((self.root / ".env").read_bytes(), before)

    def test_existing_settings_are_kept_byte_for_byte_and_only_empty_keys_are_filled(self):
        original = b"\xef\xbb\xbf# mine\r\nJwt__SigningKey=short\r\nMy__Own = x \r\nDevice__SensorApiKey=mine\r\nDevice__ApiKey=\r\nConnectionStrings__Sentinel=Server=box\\ONE\r\n"
        (self.root / ".env").write_bytes(original)
        self.assertEqual(self.prepare(["MSSQLSERVER"])[0], 0)
        now = (self.root / ".env").read_bytes()
        key = provision.read_env(self.root)["Device__ApiKey"].encode()
        self.assertTrue(key)
        self.assertEqual(now, original.replace(b"Device__ApiKey=", b"Device__ApiKey=" + key))  # even the short key is not replaced
        self.assertEqual([p.name for p in self.root.glob(".env*")].count(".env.tmp"), 0)

    def test_a_missing_key_is_added_at_the_end(self):
        text, filled = provision.fill_text("A=1", {"B": lambda: "2"})
        self.assertEqual((text, filled), ("A=1\nB=2\n", ["B"]))

    def test_only_a_new_env_follows_the_instance_on_this_pc(self):
        self.prepare(["MSSQLSERVER"])
        self.assertIn("Server=localhost;Database=SentinelDb", provision.read_env(self.root)["ConnectionStrings__Sentinel"])

    def test_a_utf_16_env_is_reported_and_not_touched(self):
        raw = "Jwt__SigningKey=".encode("utf-16")
        (self.root / ".env").write_bytes(raw)
        code, out = self.prepare()
        self.assertEqual((code, "not saved as UTF-8" in out), (1, True))
        self.assertEqual((self.root / ".env").read_bytes(), raw)

    def test_the_sql_server_named_by_the_connection_string(self):
        def target(server):
            t = provision.sql_target({"ConnectionStrings__Sentinel": f"Server={server};Database=X;User Id=u;Password=p"})
            self.assertNotIn("password", json.dumps(t).lower())
            return t["kind"], t["service"]
        self.assertEqual(target("localhost\\SQLEXPRESS"), ("service", "MSSQL$SQLEXPRESS"))
        self.assertEqual(target(".\\sqlexpress"), ("service", "MSSQL$sqlexpress"))
        self.assertEqual(target("tcp:localhost\\SQLEXPRESS,1433"), ("service", "MSSQL$SQLEXPRESS"))
        self.assertEqual(target("localhost"), ("service", "MSSQLSERVER"))
        self.assertEqual(target("(local)"), ("service", "MSSQLSERVER"))
        self.assertEqual(target("127.0.0.1,1433"), ("port", ""))
        self.assertEqual(target("(localdb)\\MSSQLLocalDB"), ("localdb", ""))
        self.assertEqual(target("db.example.com"), ("remote", ""))


class ClassifyTests(SimpleTestCase):
    def setUp(self):
        self.expected = schema.expected_tables()

    def test_the_script_has_the_eleven_tables_with_their_columns(self):
        self.assertEqual(set(self.expected), {
            "CameraFeeds", "SensorNodes", "SmartSprinklers", "Users", "IncidentAlerts", "SensorReadings", "PushSubscriptions",
            "FloorPlans", "IncidentLogs", "FloorPlanElements", "__EFMigrationsHistory"})
        self.assertIn("Calibration", self.expected["CameraFeeds"])  # added later in the script by ALTER TABLE

    def test_states(self):
        names, columns = list(self.expected), all_columns(self.expected)
        self.assertEqual(schema.classify([], [])["state"], schema.EMPTY)
        self.assertEqual(schema.classify(names, columns), {"state": schema.READY, "missing": [], "other": []})
        self.assertEqual(schema.classify([n.upper() for n in names], [(t.upper(), c) for t, c in columns])["state"], schema.READY)
        extra = schema.classify([*names, "sysdiagrams"], columns)
        self.assertEqual((extra["state"], extra["other"]), (schema.READY, ["sysdiagrams"]))
        only_cameras = schema.classify(["CameraFeeds"], [c for c in columns if c[0] == "CameraFeeds"])
        self.assertEqual((only_cameras["state"], len(only_cameras["missing"])), (schema.PARTIAL, 10))
        old = schema.classify(names, [c for c in columns if c != ("CameraFeeds", "Calibration")])
        self.assertEqual((old["state"], old["missing"]), (schema.PARTIAL, ["CameraFeeds.Calibration"]))
        self.assertEqual(schema.classify(["Invoices"], [("Invoices", "Id")])["state"], schema.FOREIGN)
        self.assertEqual(schema.classify(["some_procedure"], [])["state"], schema.FOREIGN)  # no table, but not empty either


class DatabaseSafetyTests(SimpleTestCase):
    """prepare_database() for every state the database can be in."""

    def run_with(self, *states, kind="service", create=None, command=None):
        """states: what each look at the server finds, in turn. Returns the exit code, the output and what was written."""
        written, looks = [], [{"database": "SentinelDb", "missing": [], "other": [], **s} for s in states]
        out = io.StringIO()

        def create_schema(name):
            written.append(name)
            if command:
                raise command
        with redirect_stdout(out), \
                mock.patch.object(provision, "status", side_effect=lambda wait=0: looks.pop(0)), \
                mock.patch.object(provision, "sql_target", return_value={"kind": kind}), \
                mock.patch.object(provision, "_create", side_effect=lambda name: written.append(f"CREATE {name}") or create), \
                mock.patch("django.core.management.call_command", side_effect=create_schema), \
                mock.patch.object(provision, "prepare_admin", return_value=0):
            code = provision.prepare_database()
        self.assertEqual(looks, [])
        return code, out.getvalue(), written

    def test_a_missing_database_is_created_and_then_its_tables(self):
        code, _, written = self.run_with({"state": "missing"}, {"state": "empty"}, {"state": "ready"})
        self.assertEqual((code, written), (0, ["CREATE SentinelDb", "create_schema"]))

    def test_an_empty_database_gets_only_the_tables(self):
        self.assertEqual(self.run_with({"state": "empty"}, {"state": "ready"})[::2], (0, ["create_schema"]))

    def test_nothing_is_written_to_any_other_database(self):
        self.assertEqual(self.run_with({"state": "ready", "other": ["sysdiagrams"]})[::2], (0, []))
        for state in ("partial", "foreign", "unreadable", "offline", "no-access", "system", "something-new"):
            code, out, written = self.run_with({"state": state})
            self.assertEqual((code, written), (1, []), state)
            self.assertIn("ERROR: ", out)
        self.assertEqual(self.run_with({"state": "unavailable", "error": "cannot connect (E)"})[::2], (1, []))
        self.assertEqual(self.run_with({"state": "config", "error": "configuration error"})[::2], (1, []))

    def test_a_database_is_never_created_on_a_remote_server(self):
        self.assertEqual(self.run_with({"state": "missing"}, kind="remote")[::2], (1, []))

    def test_failures_stop_the_setup(self):
        code, out, written = self.run_with({"state": "missing"}, create="Could not create it.")
        self.assertEqual((code, written), (1, ["CREATE SentinelDb"]))
        code, out, _ = self.run_with({"state": "empty"}, command=CommandError("refused"))
        self.assertEqual((code, "ERROR: refused" in out), (1, True))
        code, out, _ = self.run_with({"state": "empty"}, command=OperationalError("('42000', 'secret text (262)')"))
        self.assertEqual((code, "rolled back" in out, "dbcreator" in out, "secret text" in out), (1, True, True, False))

    def test_no_tool_contains_a_statement_that_destroys_data(self):
        for path in (TOOLS / "provision.py", schema.SCRIPT, Path(schema.__file__)):
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"\b(DROP|TRUNCATE|DELETE FROM|RESTORE|REPLACE)\s+[A-Z\[]", path.name)

    def test_the_command_refuses_everything_that_is_not_empty(self):
        for state in (schema.READY, schema.PARTIAL, schema.FOREIGN, schema.UNREADABLE):
            with mock.patch("sentinel.management.commands.create_schema.inspect_schema",
                            return_value={"state": state, "missing": ["FloorPlans"], "other": ["Invoices"]}), \
                    mock.patch("sentinel.management.commands.create_schema.run_schema_script") as script:
                with self.assertRaisesRegex(CommandError, "nothing was changed"):
                    call_command("create_schema")
                script.assert_not_called()


class RealDatabaseTests(TestCase):
    """On the throwaway test database, which the test runner builds from schema/sentinel.sql."""

    def test_the_test_database_is_complete_and_the_command_leaves_it_alone(self):
        found = schema.inspect_schema(connection)
        self.assertEqual((found["state"], found["missing"]), (schema.READY, []))
        with self.assertRaisesRegex(CommandError, "already has the Sentinel tables; nothing was changed"):
            call_command("create_schema")
