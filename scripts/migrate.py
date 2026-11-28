"""Migrate the dedicated practice stack on the runner's Docker Desktop daemon."""

from hashlib import sha256
from http.client import HTTPException
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time
from urllib.request import ProxyHandler, build_opener, urlopen

ROOT = Path(__file__).resolve().parents[1]
LEGACY = ("compose", "-f", "legacy/docker-compose.yml")
TARGET = ("compose", "-f", "docker-compose.prod.yml")
NETWORK = "pr4-mattermost_mattermost_network"
HELPER_LABEL = "devops.practice4.mattermost=true"
ASSIST = "pr4-migration-assist:v0.8"
ASSIST_URL = (
    "https://github.com/mattermost/migration-assist/releases/download/v0.8/"
    "migration-assist-Linux-x86_64.tar.gz"
)
ASSIST_SHA256 = "d17e41e38762e79c17324da0dd10dcb9fd0755d97fecd5315bfabbb295b7211b"
MATTERMOST_SOURCE = "https://github.com/mattermost/mattermost.git"
POSTGRES_MIGRATIONS = "server/channels/db/migrations/postgres"
PGLOADER = "mattermost/mattermost-pgloader:latest"
VERSIONS = ("9.5.0", "9.11.0", "10.5.0", "10.11.0", "11.7.0", "12.0.1")
SECRET_NAMES = ("DB_MYSQL_ROOT_PASSWORD", "DB_MYSQL_APP_PASSWORD", "DB_POSTGRES_PASSWORD")
PG_EXEC = (*TARGET, "exec", "-T", "db-postgres")
MYSQL_EXEC = (*LEGACY, "exec", "-T", "db-mysql")
POST_FILTER = """
FROM posts p JOIN channels c ON c.id = p.channelid
WHERE c.type = 'P' AND c.name = 'migration-check' AND p.deleteat = 0
  AND LEFT(p.type, 7) <> 'system_'
"""
# Mattermost's MySQL table names have uppercase initials on Linux.
MYSQL_QUERY = """
SELECT p.Id, LOWER(HEX(p.Message))
FROM Posts p JOIN Channels c ON c.Id = p.ChannelId
WHERE c.Type = 'P' AND c.Name = 'migration-check' AND p.DeleteAt = 0
  AND LEFT(p.Type, 7) <> 'system_'
"""
POSTGRES_QUERY = "SELECT p.id, encode(convert_to(p.message, 'UTF8'), 'hex') " + POST_FILTER
POSTS_FILE = ".pr4-migration-posts"
UPGRADE_FILE = ".pr4-upgrade-version"
COMPLETE_FILE = ".migration_completed"


def redact(text):
    for name in SECRET_NAMES:
        secret = os.environ.get(name)
        if secret:
            text = text.replace(secret, "***")
    return text


def run(command, *args, input_text=None, output_file=None):
    result = subprocess.run(
        [command, *args],
        cwd=ROOT,
        input=input_text,
        stdout=output_file if output_file is not None else subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode:
        detail = "\n".join(filter(None, (result.stdout, result.stderr)))
        raise RuntimeError(redact(detail)[-3500:] or f"{command} exited with {result.returncode}")
    return (result.stdout or "").strip()


def docker(*args, input_text=None, output_file=None):
    return run("docker", *args, input_text=input_text, output_file=output_file)


def build_assist():
    with TemporaryDirectory(prefix="pr4-assist-", dir=os.environ.get("RUNNER_TEMP") or ROOT) as temporary:
        directory = Path(temporary)
        context = directory / "image"
        context.mkdir()
        with urlopen(ASSIST_URL, timeout=60) as response:
            payload = response.read()
        if sha256(payload).hexdigest() != ASSIST_SHA256:
            raise RuntimeError("The migration-assist release checksum is invalid.")
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
            binary = archive.extractfile("migration-assist")
            if binary is None:
                raise RuntimeError("The migration-assist release contains no executable.")
            with binary, (context / "migration-assist").open("wb") as destination:
                shutil.copyfileobj(binary, destination)
        source = directory / "source"
        run(
            "git", "clone", "--depth", "1", "--filter=blob:none", "--sparse", "--single-branch",
            "--branch", f"v{VERSIONS[0]}", MATTERMOST_SOURCE, str(source),
        )
        run("git", "-C", str(source), "sparse-checkout", "set", POSTGRES_MIGRATIONS)
        shutil.copytree(source / POSTGRES_MIGRATIONS, context / "migrations")
        docker("build", "--network", "none", "-t", ASSIST, "-f", "scripts/Dockerfile.assist", str(context))


def psql(query):
    return docker(
        *PG_EXEC, "sh", "-ec",
        'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -X -h 127.0.0.1 '
        '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -v ON_ERROR_STOP=1 -c "$1"',
        "sh", query,
    )


def read_state(name):
    return docker(
        *PG_EXEC, "sh", "-ec",
        'if [ -f "$PGDATA/$1" ]; then cat "$PGDATA/$1"; fi',
        "sh", name,
    )


def write_state(name, value):
    docker(
        *PG_EXEC, "sh", "-ec",
        'cat > "$PGDATA/$1.tmp"; mv "$PGDATA/$1.tmp" "$PGDATA/$1"',
        "sh", name,
        input_text=value + "\n",
    )


def backup_mysql():
    run_id = os.environ.get("PR4_RUN_ID", time.strftime("%Y%m%d-%H%M%S"))
    if not re.fullmatch(r"[0-9-]+", run_id):
        raise RuntimeError("Invalid run ID.")
    directory = Path(os.environ.get("PR4_BACKUP_DIR", ""))
    if not directory.is_absolute() or directory.resolve().is_relative_to(ROOT):
        raise RuntimeError("Set PR4_BACKUP_DIR to an absolute path outside the Git checkout.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = directory / f"mattermost_mysql_{run_id}.sql"
    temporary = backup.with_suffix(".sql.tmp")
    try:
        with temporary.open("wb") as stream:
            docker(
                *MYSQL_EXEC, "sh", "-ec",
                'MYSQL_PWD=$(cat); export MYSQL_PWD; exec mysqldump -uroot '
                '--single-transaction --no-tablespaces --set-gtid-purged=OFF mattermost',
                input_text=os.environ["DB_MYSQL_ROOT_PASSWORD"],
                output_file=stream,
            )
        if temporary.stat().st_size == 0:
            raise RuntimeError("The MySQL backup is empty.")
        temporary.replace(backup)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"MySQL backup saved: {backup.name} ({backup.stat().st_size} bytes).")


def source_posts():
    rows = docker(
        *MYSQL_EXEC, "sh", "-ec",
        'MYSQL_PWD=$(cat); export MYSQL_PWD; exec mysql -uroot '
        '--batch --skip-column-names mattermost -e "$1"',
        "sh", MYSQL_QUERY,
        input_text=os.environ["DB_MYSQL_ROOT_PASSWORD"],
    )
    posts = sorted(line.replace("\t", "|", 1) for line in rows.splitlines())
    if not 3 <= len(posts) <= 5:
        raise RuntimeError("Create 3–5 messages in the private channel migration-check first.")
    return posts


def verify_posts(baseline):
    current = set(psql(POSTGRES_QUERY).splitlines())
    if not baseline or not set(baseline).issubset(current):
        raise RuntimeError("PostgreSQL is missing one or more original posts or their exact text.")
    print(f"PostgreSQL: {len(baseline)}/{len(baseline)} original private-channel posts verified.")


def transfer():
    if not docker(*LEGACY, "ps", "-q", "db-mysql"):
        raise RuntimeError("The source MySQL container is unavailable. Start and seed the legacy stack.")
    source_posts()
    docker(*LEGACY, "stop", "mattermost")
    baseline = source_posts()
    backup_mysql()

    print("Preparing Mattermost's PostgreSQL schema and loading data.")
    build_assist()
    assist = ("run", "--rm", "--label", HELPER_LABEL, "--network", NETWORK, ASSIST)
    mysql_dsn = f"mmuser:{os.environ['DB_MYSQL_APP_PASSWORD']}@tcp(db-mysql:3306)/mattermost"
    pg_dsn = (
        f"postgres://mmuser:{os.environ['DB_POSTGRES_PASSWORD']}"
        "@db-postgres:5432/mattermost?sslmode=disable"
    )
    docker(*assist, "mysql", mysql_dsn, "--fix-artifacts")
    # pgloader temporarily renames public to the source schema name.
    psql(
        "BEGIN; DROP SCHEMA IF EXISTS mattermost CASCADE; DROP SCHEMA IF EXISTS public CASCADE; "
        "CREATE SCHEMA public AUTHORIZATION mmuser; COMMIT;"
    )
    docker(
        *assist, "postgres", pg_dsn, "--run-migrations",
        "--migrations-dir=/migrations",
    )
    config = docker(
        *assist, "pgloader", f"--mysql={mysql_dsn}", f"--postgres={pg_dsn}", "--remove-null-chars",
    )
    if not config.lstrip().upper().startswith("LOAD DATABASE"):
        raise RuntimeError("migration-assist did not return a pgloader configuration.")
    docker(
        "run", "--rm", "-i", "--label", HELPER_LABEL, "--network", NETWORK,
        "--entrypoint", "/bin/sh", PGLOADER,
        "-ec", "umask 077; cat > /tmp/migration.load; exec pgloader --on-error-stop /tmp/migration.load",
        input_text=config + "\n",
    )
    print("pgloader completed the MySQL-to-PostgreSQL data transfer.")
    docker(*assist, "postgres", "post-migrate", "--create-indexes", pg_dsn)
    verify_posts(baseline)
    write_state(POSTS_FILE, "\n".join(baseline))
    return baseline


def deploy(version, remove_orphans=False):
    os.environ["MM_VERSION"] = version
    up = (*TARGET, "up", "-d")
    if remove_orphans:
        up += ("--remove-orphans",)
    docker(*up, "mattermost")
    container = docker(*TARGET, "ps", "-q", "mattermost")
    image = docker("inspect", "--format", "{{.Config.Image}}", container)
    if image != f"mattermost/mattermost-team-edition:{version}":
        raise RuntimeError(f"Unexpected Mattermost image for version {version}: {image}")

    deadline = time.monotonic() + 360
    url = "http://127.0.0.1:8065/api/v4/system/ping"
    local_http = build_opener(ProxyHandler({}))
    while time.monotonic() < deadline:
        try:
            with local_http.open(url, timeout=5) as response:
                if response.status == 200 and json.load(response).get("status", "").lower() == "ok":
                    print(f"Mattermost {version}: HTTP 200, status OK.")
                    return
        except (OSError, HTTPException, ValueError):
            pass
        time.sleep(4)
    raise RuntimeError(f"Mattermost {version} did not pass /api/v4/system/ping within six minutes.")


def main():
    for name in SECRET_NAMES:
        if not re.fullmatch(r"[0-9a-f]{32,128}", os.environ.get(name, "")):
            raise RuntimeError(f"Set {name} to a lowercase hex secret of 32–128 characters.")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::add-mask::{os.environ[name]}")

    docker(*TARGET, "up", "-d", "--wait", "--wait-timeout", "240", "db-postgres")
    baseline = read_state(POSTS_FILE).splitlines()
    completed = read_state(COMPLETE_FILE)
    if completed:
        if completed != VERSIONS[-1] or not baseline:
            raise RuntimeError("Invalid migration state in the PostgreSQL volume.")
        print("Migration already completed. Skipping MySQL backup and pgloader.")
    else:
        if baseline:
            print("Transfer already verified. Resuming the Mattermost upgrade.")
            verify_posts(baseline)
        else:
            baseline = transfer()
        previous = read_state(UPGRADE_FILE)
        if previous and previous not in VERSIONS[:-1]:
            raise RuntimeError("Unrecognized upgrade checkpoint.")
        start = VERSIONS.index(previous) + 1 if previous else 0
        for version in VERSIONS[start:-1]:
            deploy(version)
            write_state(UPGRADE_FILE, version)

    deploy(VERSIONS[-1], remove_orphans=True)
    verify_posts(baseline)
    orphan = docker(
        "ps", "-aq",
        "--filter", "label=com.docker.compose.project=pr4-mattermost",
        "--filter", "label=com.docker.compose.service=db-mysql",
    )
    if orphan:
        raise RuntimeError("The legacy MySQL container was not removed.")
    print("Legacy MySQL container removed. Its named volume is retained.")
    print(docker(*TARGET, "ps", "-a"))
    print(f"PostgreSQL version: {psql('SHOW server_version')}")
    if not completed:
        write_state(COMPLETE_FILE, VERSIONS[-1])
        print("Migration completed. The checkpoint was saved in the PostgreSQL volume.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError) as error:
        sys.exit(redact(str(error)))
