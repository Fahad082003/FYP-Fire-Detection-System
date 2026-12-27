"""Setup check for a Windows PC. setup.ps1 runs it last; it can also be run on its own, any time. From the project folder:

    python sentinel-django\\tools\\setup_check.py                    everything
    python sentinel-django\\tools\\setup_check.py packages FOLDER    only the packages in FOLDER\\.venv (sentinel-django or ai-service)

Checks, in order, and says what to do for each problem: Python 3.10 to 3.14, 64-bit (x64); sentinel-django\\.venv and
ai-service\\.venv, with every package of requirements.txt in its pinned version and loading without an error (run on its own it
offers to create a venv or install the packages, only after a "y"); .env (offers to copy .env.example when there is none, never
overwrites one, never prints a value); the ODBC driver; SQL Server, the database and every table and column of
schema\\sentinel.sql (reads only: nothing is created, restored or written); the model files against models.json (sha256; never
downloaded here). Exit code 0 = ready for .\\start.ps1, 1 = something to fix. Standard library only.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import control
import provision
import supervisor as sv

MIN_PYTHON = (3, 10)
MAX_PYTHON = (3, 14)
PYTHON = sys.version_info[:2]
VENVS = {"sentinel-django": control.DJANGO_PACKAGES, "ai-service": control.AI_PACKAGES}
ODBC = "ODBC Driver 18 for SQL Server"

INSTALL_PYTHON = (
    "Install Python 3.10 to 3.14 (64-bit) from "
    "https://www.python.org/downloads/windows/ "
    "(tick 'Add python.exe to PATH' and install the py launcher), "
    "open a new PowerShell window and run .\\setup.ps1 again."
)
# Run by a venv's own Python: every line of requirements.txt that applies to it (markers such as python_version included),
# compared with what is installed, then every module imported for real: a package can be there and still not load, e.g. when
# the Visual C++ runtime is missing. argv: requirements.txt, modules.
PACKAGES_CHECK = """
import importlib, sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from pip._vendor.packaging.requirements import Requirement
for line in Path(sys.argv[1]).read_text(encoding="utf-8-sig").splitlines():
    line = line.split("#")[0].strip()
    if not line:
        continue
    r = Requirement(line)
    if r.marker and not r.marker.evaluate():
        continue
    try:
        have = version(r.name)
    except PackageNotFoundError:
        print(f"{r.name} is not installed")
        continue
    if have not in r.specifier:
        print(f"{r.name} is {have}, not {r.specifier}")
for name in sys.argv[2:]:
    try:
        importlib.import_module(name)
    except Exception as e:
        print(f"{name} does not load ({type(e).__name__}: {' '.join(str(e).split())[:200]})")
"""


def ask(question: str) -> bool:
    """Yes only for an explicit y/yes typed by a person; no console (a script, a test) = no."""
    if not sys.stdin.isatty():
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def check_python(version=sys.version_info, platform=None) -> str | None:
    current = tuple(version[:2])

    if not (MIN_PYTHON <= current <= MAX_PYTHON):
        return (
            f"This is Python {version[0]}.{version[1]}; "
            f"Sentinel supports Python 3.10 to 3.14. "
            f"{INSTALL_PYTHON}"
        )

    platform = platform or sysconfig.get_platform()
    if platform != "win-amd64":
        return f"This Python is built for {platform}; Sentinel needs 64-bit (x64) Python for Windows. {INSTALL_PYTHON}"

    return None


def package_problems(python: Path, requirements: Path, modules) -> list[str]:
    """Pinned versions that differ and modules that do not load, in that venv."""
    try:
        out = subprocess.run([str(python), "-c", PACKAGES_CHECK, str(requirements), *modules], capture_output=True, text=True,
                             timeout=300)  # the first import on a slow disk, with a virus scanner, takes long
    except subprocess.TimeoutExpired:
        return ["the packages did not load within 300 s"]
    problems = out.stdout.splitlines()[:12]
    if out.returncode:
        problems.append(f"the package check failed (exit code {out.returncode}): "
                        f"{(out.stderr.strip().splitlines() or ['no message'])[-1]}")
    if any("does not load" in p and "DLL" in p for p in problems):
        problems.append("a DLL is missing: install the Microsoft Visual C++ Redistributable (x64), "
                        "https://aka.ms/vc14/vc_redist.x64.exe, or run .\\setup.ps1 (it installs it)")
    return problems


def check_venv(root: Path, name: str, packages, ask=ask) -> str | None:
    venv, requirements = root / name / ".venv", root / name / "requirements.txt"
    python = venv / "Scripts" / "python.exe"
    if not python.is_file():
        if not ask(f"{name}\\.venv is missing. Create it now with this Python {PYTHON[0]}.{PYTHON[1]}? (a local folder, no download)"):
            return f"{name}\\.venv is missing. Create it: py -{PYTHON[0]}.{PYTHON[1]} -m venv {name}\\.venv   (or run .\\setup.ps1)"
        if subprocess.run([sys.executable, "-m", "venv", str(venv)]).returncode or not python.is_file():
            return f"Could not create {name}\\.venv (see the error above). Check the disk space and that the folder is writable."
    found = subprocess.run([str(python), "-c", "import sys, sysconfig; print('%d.%d' % sys.version_info[:2], sysconfig.get_platform())"],
                           capture_output=True, text=True)
    version, _, platform = found.stdout.strip().partition(" ")
    if found.returncode or platform != "win-amd64" or not MIN_PYTHON <= tuple(map(int, version.split("."))) <= MAX_PYTHON:
        what = f"Python {version} ({platform})" if found.returncode == 0 else "a Python that no longer runs"
        return (f"{name}\\.venv was made with {what}, not a 64-bit Python 3.10 to 3.14. Run .\\setup.ps1: it makes the "
                "environment again (or delete that .venv folder yourself first).")
    missing = control.missing_packages(python, packages)
    if missing:
        install = f"{name}\\.venv\\Scripts\\python -m pip install -r {name}\\requirements.txt"
        if not ask(f"{name}: packages missing ({', '.join(missing)}). Install {name}\\requirements.txt now? (downloads from the internet)"):
            return f"{name}: packages missing ({', '.join(missing)}). Install them: {install}"
        subprocess.run([str(python), "-m", "pip", "install", "-r", str(requirements)])  # pip's own progress and errors are shown
        if missing := control.missing_packages(python, packages):
            return f"{name}: still missing after pip ({', '.join(missing)}): read pip's error above (internet connection?), then: {install}"
    if requirements.is_file() and (problems := package_problems(python, requirements, packages)):
        return f"{name}: {'; '.join(problems)}. Run .\\setup.ps1, or: {name}\\.venv\\Scripts\\python -m pip install -r {name}\\requirements.txt"
    return None


def check_odbc(root: Path) -> str | None:
    wanted = provision.read_env(root).get("SENTINEL_ODBC_DRIVER") or ODBC
    out = subprocess.run([str(root / "sentinel-django" / ".venv" / "Scripts" / "python.exe"), "-c",
                          "import pyodbc; print('\\n'.join(pyodbc.drivers()))"], capture_output=True, text=True)
    if wanted not in out.stdout.splitlines():
        return (f"'{wanted}' is not installed. Install the Microsoft ODBC Driver 18 for SQL Server (x64) with .\\setup.ps1, or from "
                "https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server")
    return None


def env_values(root: Path, ask=ask) -> tuple:
    """The settings the server will read: .env, or the environment with SENTINEL_NO_DOTENV=1 (as config/settings.py does)."""
    if os.environ.get("SENTINEL_NO_DOTENV") == "1":
        return os.environ, None  # not dict(): on Windows its keys are upper-cased, os.environ ignores case
    path, example = root / ".env", root / ".env.example"
    if not path.is_file():
        if not example.is_file() or not ask("There is no .env. Copy .env.example to .env now? (you fill in the values yourself)"):
            return None, "No .env file in the project folder. Copy-Item .env.example .env, then fill in the values listed below."
        with open(example, "rb") as src, open(path, "xb") as dst:  # "x": never replaces a .env that appeared meanwhile
            shutil.copyfileobj(src, dst)
        control.say(f"Created {path.name} from .env.example. Open it in Notepad and fill in the values listed below.")
    if (root / "sentinel-django" / ".env").is_file():
        return None, "sentinel-django\\.env exists and would be read instead of the .env in the project folder. Keep only one."
    try:
        return provision.read_env(root), None
    except UnicodeDecodeError:
        return None, ".env is not saved as UTF-8. Open it in Notepad, File > Save as, Encoding: UTF-8."


def check_env(values: dict) -> list[str]:
    """Only what the server needs to start; names are shown, never values."""
    v = {k: values.get(k, "") for k in ("Jwt__SigningKey", "Device__ApiKey", "Device__SensorApiKey")}
    problems = []
    if len(v["Jwt__SigningKey"]) < 32:
        problems.append("Jwt__SigningKey must be at least 32 characters of random text. Make one in PowerShell: "
                        "[Convert]::ToBase64String((1..48 | % {Get-Random -Max 256})), or leave it empty: .\\setup.ps1 fills it")
    if not v["Device__ApiKey"]:
        problems.append("Device__ApiKey is empty: the AI service needs it. Use another random text (same command as above).")
    if v["Device__SensorApiKey"] and v["Device__SensorApiKey"] == v["Device__ApiKey"]:
        problems.append("Device__SensorApiKey must differ from Device__ApiKey (or stay empty: sensor gateways disabled).")
    return problems


def check_database(root: Path, secrets=()) -> str | None:
    """SQL Server, the database, and every table and column of schema\\sentinel.sql. Reads only."""
    python = root / "sentinel-django" / ".venv" / "Scripts" / "python.exe"
    if problem := control.service_problem(provision.read_env(root)):
        return problem
    found = control.database_status(python, root)
    problem = provision.explain(found)
    if problem and found["state"] == "unavailable":
        problem += (" 1) Is the SQL Server service running? (Win+R, services.msc, 'SQL Server (SQLEXPRESS)', Start.) 2) Is Server= in "
                    ".env right for this PC (instance name, LocalDB)?")
    if problem and found["state"] in ("missing", "empty"):
        problem += (" To use the database from another PC instead: .\\database\\load.ps1 (it OVERWRITES a local SentinelDb; read it "
                    "first).")
    return control.redact(problem, secrets) if problem else None


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_models(root: Path) -> list[str]:
    models = root / "ai-service" / "models"
    problems = []
    try:
        manifest = json.loads((models / "models.json").read_text(encoding="utf-8"))["models"]
    except (OSError, ValueError, KeyError) as e:
        return [f"ai-service\\models\\models.json cannot be read ({type(e).__name__}): copy it again from the project."]
    for spec in manifest:
        path = models / spec["file"]
        get = (f"download it (from {spec['url'].split('/')[2]}, sha256-checked): ai-service\\.venv\\Scripts\\python "
               "ai-service\\tools\\download_models.py" if spec.get("url") else
               f"it is not in git and has no download: copy ai-service\\models\\{spec['file']} from the other PC "
               "(or train it: ai-service\\training\\README.md)")
        if not path.is_file():
            problems.append(f"Model {spec['name']}: {spec['file']} is missing; {get}")
        elif sha256(path) != spec["sha256"]:
            problems.append(f"Model {spec['name']}: {spec['file']} is not the expected file (sha256 mismatch, damaged or another "
                            f"version); replace it: {get}. Do not edit models.json.")
    return problems


def main(root: Path = sv.ROOT, ask=ask) -> int:
    problems = []

    def report(name, found):
        found = [found] if isinstance(found, str) else found or []
        control.say(f"[{'FIX' if found else 'OK '}] {name}")
        for p in found:
            control.say(f"      {p}")
        problems.extend(found)
        return not found

    if not report(f"Python {PYTHON[0]}.{PYTHON[1]} (64-bit)", check_python()):
        return 1
    ready = {name: report(f"{name}\\.venv and packages", check_venv(root, name, packages, ask)) for name, packages in VENVS.items()}
    values, missing_env = env_values(root, ask)
    env_ok = report(".env (required settings)", missing_env or check_env(values))
    if ready["sentinel-django"]:
        if report("ODBC driver for SQL Server", check_odbc(root)) and env_ok:
            report("SQL Server, database and all tables (read-only check)", check_database(root, control.env_secrets(root)))
        elif env_ok:
            control.say("[-- ] SQL Server check skipped: install the ODBC driver first")
    else:
        control.say("[-- ] ODBC driver and SQL Server checks skipped: sentinel-django\\.venv is not ready")
    report("AI model files (sha256 from models.json)", check_models(root))
    if problems:
        control.say(f"\n{len(problems)} thing(s) to fix (above). Then run .\\setup.ps1 again.")
        return 1
    control.say("\nSetup complete. Start Sentinel: .\\start.ps1   (it waits until Django and the AI models are ready)   Stop: .\\stop.ps1")
    return 0


def packages_only(root: Path, name: str) -> int:
    """For setup.ps1, right after pip. Exit code 0 = every package is there, in the pinned version, and loads."""
    folder = root / name
    problems = package_problems(folder / ".venv" / "Scripts" / "python.exe", folder / "requirements.txt", VENVS[name])
    for p in problems:
        control.say(f"  {name}: {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "packages" and sys.argv[2] in VENVS:
        sys.exit(packages_only(sv.ROOT, sys.argv[2]))
    sys.exit(main())
