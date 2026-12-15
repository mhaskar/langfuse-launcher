#!/usr/bin/env python3
"""Launch a fresh Claude Code or Copilot session with local Langfuse tracing."""

import argparse
import base64
import fcntl
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

# Keep the original Compose identity and state so existing traces remain accessible.
STATE = (
    Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state").resolve() / "claude-langfuse"
)
STACK = f"claude-langfuse-{os.getuid()}"
DEFAULT_PROJECT = "shared-projects"
STACK_ENV = STATE / "stack.env"
HOST = "http://127.0.0.1:8378"
PLUGIN = "langfuse-observability"
MARKETPLACE = "https://github.com/langfuse/Claude-Observability-Plugin.git"
SKILL_DIRS = {"claude": ".claude/skills", "copilot": ".github/skills"}

COMPOSE = """\
services:
  postgres:
    image: postgres:17
    environment:
      POSTGRES_PASSWORD: ${CCLF_POSTGRES:?}
    volumes: [pg:/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD", "pg_isready", "-U", "postgres"]
      interval: 3s
      retries: 30

  clickhouse:
    image: clickhouse/clickhouse-server:26.3.62.3
    user: "101:101"
    environment:
      CLICKHOUSE_USER: clickhouse
      CLICKHOUSE_PASSWORD: ${CCLF_CLICKHOUSE:?}
    volumes: [ch:/var/lib/clickhouse]
    healthcheck:
      test: ["CMD", "wget", "-q", "--spider", "http://127.0.0.1:8123/ping"]
      interval: 3s
      retries: 30

  redis:
    image: redis:7-alpine
    command: ["--requirepass", "${CCLF_REDIS:?}", "--maxmemory-policy", "noeviction"]
    volumes: [queue:/data]
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 3s
      retries: 30

  minio:
    image: cgr.dev/chainguard/minio:latest
    entrypoint: sh
    command: -c 'mkdir -p /data/langfuse && exec minio server /data'
    environment:
      MINIO_ROOT_USER: minio
      MINIO_ROOT_PASSWORD: ${CCLF_MINIO:?}
    volumes: [objects:/data]
    ports: ["127.0.0.1:8379:9000"]
    healthcheck:
      test: ["CMD", "mc", "ready", "local"]
      interval: 3s
      retries: 30

  worker:
    image: docker.langfuse.com/langfuse/langfuse-worker:4
    depends_on:
      web: {condition: service_healthy}
    healthcheck:
      test: ["CMD", "wget", "-qO-", "http://worker:3030/api/health"]
      interval: 5s
      retries: 24
    environment: &common
      NEXTAUTH_URL: http://127.0.0.1:8378
      DATABASE_URL: postgresql://postgres:${CCLF_POSTGRES:?}@postgres:5432/postgres
      SALT: ${CCLF_SALT:?}
      ENCRYPTION_KEY: ${CCLF_ENCRYPTION:?}
      TELEMETRY_ENABLED: "false"
      CLICKHOUSE_MIGRATION_URL: clickhouse://clickhouse:9000
      CLICKHOUSE_URL: http://clickhouse:8123
      CLICKHOUSE_USER: clickhouse
      CLICKHOUSE_PASSWORD: ${CCLF_CLICKHOUSE:?}
      CLICKHOUSE_CLUSTER_ENABLED: "false"
      REDIS_HOST: redis
      REDIS_PORT: "6379"
      REDIS_AUTH: ${CCLF_REDIS:?}
      LANGFUSE_S3_EVENT_UPLOAD_BUCKET: langfuse
      LANGFUSE_S3_EVENT_UPLOAD_REGION: auto
      LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID: minio
      LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY: ${CCLF_MINIO:?}
      LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT: http://minio:9000
      LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE: "true"
      LANGFUSE_S3_EVENT_UPLOAD_PREFIX: events/
      LANGFUSE_S3_MEDIA_UPLOAD_BUCKET: langfuse
      LANGFUSE_S3_MEDIA_UPLOAD_REGION: auto
      LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID: minio
      LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY: ${CCLF_MINIO:?}
      LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT: http://minio:9000
      LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE: "true"
      LANGFUSE_S3_MEDIA_UPLOAD_PREFIX: media/

  web:
    image: docker.langfuse.com/langfuse/langfuse:4
    depends_on:
      postgres: {condition: service_healthy}
      clickhouse: {condition: service_healthy}
      redis: {condition: service_healthy}
      minio: {condition: service_healthy}
    healthcheck:
      test: ["CMD", "wget", "-qO-", "http://web:3000/api/public/health"]
      interval: 5s
      retries: 30
    ports: ["127.0.0.1:8378:3000"]
    environment:
      <<: *common
      NEXTAUTH_SECRET: ${CCLF_NEXTAUTH:?}
      AUTH_DISABLE_SIGNUP: "true"
      LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT: http://127.0.0.1:8379
      LANGFUSE_S3_MEDIA_UPLOAD_INTERNAL_ENDPOINT: http://minio:9000
      LANGFUSE_INIT_ORG_ID: local
      LANGFUSE_INIT_ORG_NAME: Local
      LANGFUSE_INIT_PROJECT_ID: ${CCLF_PROJECT_ID:-}
      LANGFUSE_INIT_PROJECT_NAME: ${CCLF_PROJECT_ID:-}
      LANGFUSE_INIT_PROJECT_PUBLIC_KEY: ${CCLF_PROJECT_PUBLIC:-}
      LANGFUSE_INIT_PROJECT_SECRET_KEY: ${CCLF_PROJECT_SECRET:-}
      LANGFUSE_INIT_USER_EMAIL: admin@langfuse.local
      LANGFUSE_INIT_USER_NAME: Local Admin
      LANGFUSE_INIT_USER_PASSWORD: ${CCLF_ADMIN:?}

volumes:
  pg:
  ch:
  queue:
  objects:

# Docker's automatic address pools may be exhausted on development hosts.
networks:
  default:
    ipam:
      config:
        - subnet: ${CCLF_SUBNET:-10.233.87.0/28}
"""


def project_id(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
        raise argparse.ArgumentTypeError(
            "use 1 to 128 letters, digits, dots, hyphens or underscores, starting with a letter or digit"
        )
    return value


def project_env(project):
    legacy = STATE / "shared-project.env"
    if project == "shared-project" and legacy.exists():
        return legacy
    return STATE / "projects" / f"{project}.env"


def proxy_url(value):
    try:
        url = urlsplit(value)
        if (
            url.scheme == "http"
            and url.hostname
            and url.port
            and url.username is None
            and url.path in ("", "/")
            and not url.query
            and not url.fragment
            and not any(c.isspace() or not c.isprintable() for c in value)
        ):
            return f"http://{url.netloc}"
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected http://HOST:PORT without credentials")


def skill_sources(value):
    root = Path(value).expanduser().resolve()
    if not root.is_dir():
        raise argparse.ArgumentTypeError(f"not a skills directory: {root}")
    folders = (
        [root]
        if (root / "SKILL.md").is_file()
        else sorted(p for p in root.iterdir() if (p / "SKILL.md").is_file())
    )
    if not folders:
        raise argparse.ArgumentTypeError("expected SKILL.md or <skill-name>/SKILL.md")
    for folder in folders:
        if folder == Path("/tmp"):
            raise argparse.ArgumentTypeError("choose a skill directory, not /tmp itself")
        if folder.is_symlink() or any(p.is_symlink() for p in folder.rglob("*")):
            raise argparse.ArgumentTypeError(f"skill contains a symbolic link: {folder}")
    return folders


def arguments():
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
        epilog="Pass provider arguments after --, for example: copilot --skills ./skills -- -p 'Hello'",
    )
    parser.add_argument("provider", choices=SKILL_DIRS)
    parser.add_argument(
        "--project",
        type=project_id,
        default=DEFAULT_PROJECT,
        metavar="ID",
        help=f"create or reuse a Langfuse project (default: {DEFAULT_PROJECT})",
    )
    parser.add_argument(
        "--skills",
        type=skill_sources,
        default=[],
        metavar="DIR",
        help="copy a skill or a folder of skills into this workspace only",
    )
    parser.add_argument(
        "--proxy",
        type=proxy_url,
        metavar="http://HOST:PORT",
        help="use an existing HTTP proxy for this provider session",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--up", action="store_true", help="start or reuse Langfuse only")
    action.add_argument("--down", action="store_true", help="stop Langfuse, keeping its volumes")
    argv = sys.argv[1:]
    split = argv.index("--") if "--" in argv else len(argv)
    args, extra = parser.parse_known_args(argv[:split])
    args.extra = extra + argv[split + 1 :]
    if (args.up or args.down) and (args.skills or args.proxy or args.extra):
        parser.error("--up and --down do not accept session options")
    blocked = {"--continue", "-r", "--resume", "--session-id", "--worktree"}
    if args.provider == "claude":
        blocked.update(
            {
                "-c",
                "-w",
                "--fork-session",
                "--from-pr",
                "--teleport",
                "--no-session-persistence",
                "--bare",
                "--safe-mode",
            }
        )
    else:
        blocked.update({"-C", "--connect"})
    for arg in args.extra:
        if arg == "--":
            break
        flag = arg.partition("=")[0]
        if flag in blocked:
            parser.error(f"{flag} is incompatible with a fresh traced session")
    return args


def compose(*args, project=None):
    command = [
        "docker",
        "compose",
        "--progress",
        "quiet",
        "--project-directory",
        STATE,
        "--env-file",
        STACK_ENV,
    ]
    if project:
        command.extend(["--env-file", project_env(project)])
    command.extend(["-p", STACK, "-f", "-", *args])
    env = os.environ.copy()
    for key in ("CCLF_PROJECT_PUBLIC", "CCLF_PROJECT_SECRET"):
        env.pop(key, None)
    env["CCLF_PROJECT_ID"] = project or ""
    return subprocess.run(
        command,
        input=COMPOSE,
        text=True,
        check=True,
        stdout=subprocess.PIPE,
        env=env,
    ).stdout


def local_api(endpoint, authorization=None):
    # Never send local credentials through a proxy or follow redirects.
    conn = http.client.HTTPConnection(urlsplit(HOST).netloc, timeout=3)
    try:
        headers = {"Authorization": authorization} if authorization else {}
        conn.request("GET", f"/api/public/{endpoint}", headers=headers)
        response = conn.getresponse()
        if response.status == 200:
            return json.load(response)
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        conn.close()
    return {}


def create_env(path, values):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        for key, value in values.items():
            tmp.write(f"CCLF_{key}={value}\n")
    os.replace(tmp.name, path)


def project_keys(project):
    path = project_env(project)
    if not path.exists():
        create_env(
            path,
            {
                "PROJECT_PUBLIC": "pk-lf-" + secrets.token_hex(16),
                "PROJECT_SECRET": "sk-lf-" + secrets.token_hex(32),
            },
        )
    path.chmod(0o600)
    values = dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)
    public, secret = values.get("CCLF_PROJECT_PUBLIC"), values.get("CCLF_PROJECT_SECRET")
    if not public or not secret:
        raise RuntimeError(f"missing project keys in {path}")
    return public, secret


def ensure_project(project, public, secret):
    auth = "Basic " + base64.b64encode(f"{public}:{secret}".encode()).decode()

    def ready():
        projects = local_api("projects", auth).get("data", [])
        if not projects:
            return False
        if not any(p["id"] == project for p in projects):
            raise RuntimeError(f"keys in {project_env(project)} belong to a different project")
        return True

    if ready():
        return

    # Langfuse reads LANGFUSE_INIT_* only at startup. Run its initializer on the
    # shared databases without publishing ports or interrupting the active web UI.
    print(f"Provisioning Langfuse project {project} ...", file=sys.stderr)
    container = compose(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "-d",
        "-e",
        "LANGFUSE_AUTO_POSTGRES_MIGRATION_DISABLED=true",
        "-e",
        "LANGFUSE_AUTO_CLICKHOUSE_MIGRATION_DISABLED=true",
        "web",
        project=project,
    ).strip()
    try:
        deadline = time.monotonic() + 60
        while not ready():
            if time.monotonic() >= deadline:
                raise RuntimeError(f"project {project} not ready; check {project_env(project)}")
            time.sleep(1)
    finally:
        subprocess.run(
            ["docker", "stop", "-t", "5", container], stdout=subprocess.DEVNULL, check=False
        )


def ensure_stack(project):
    web_ready = local_api("health").get("status") == "OK"
    if web_ready and not STACK_ENV.is_file():
        raise RuntimeError(f"Langfuse is running at {HOST}, but {STACK_ENV} is missing")
    if not STACK_ENV.exists():
        names = [
            "POSTGRES",
            "CLICKHOUSE",
            "REDIS",
            "MINIO",
            "SALT",
            "ENCRYPTION",
            "NEXTAUTH",
            "ADMIN",
        ]
        create_env(STACK_ENV, {key: secrets.token_hex(32) for key in names})
    STACK_ENV.chmod(0o600)
    services = dict(
        line.split(" ", 1)
        for line in compose("ps", "--format", "{{.Service}} {{.Health}}").splitlines()
    )
    if web_ready and "web" not in services:
        raise RuntimeError(f"Langfuse at {HOST} is not managed by {STACK}")
    public, secret = project_keys(project)
    # The web endpoint can still be healthy while the ingestion worker is down.
    required = ("web", "worker", "postgres", "clickhouse", "redis", "minio")
    reuse = web_ready and all(services.get(s) == "healthy" for s in required)
    if not reuse:
        print("Starting Langfuse services ...", file=sys.stderr)
        compose(
            "up",
            "-d",
            "--no-recreate",
            "--quiet-pull",
            "--wait",
            "--wait-timeout",
            "180",
            project=project,
        )
    ensure_project(project, public, secret)
    return "reused" if reuse else "started", public, secret


def claude_command(env, public, secret):
    # Register the plugin outside the user's profile and load it only for this run.
    profile = {**os.environ, "CLAUDE_CONFIG_DIR": str(STATE / "plugin-profile")}
    install = subprocess.run(
        ["claude", "plugin", "install", PLUGIN, "--marketplace", MARKETPLACE, "--json"],
        cwd=STATE,
        env=profile,
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if install.returncode:
        raise RuntimeError(install.stdout.strip() or "failed to install Claude's Langfuse plugin")
    plugins = json.loads(
        subprocess.check_output(["claude", "plugin", "list", "--json"], cwd=STATE, env=profile)
    )
    plugin = next((p.get("installPath") for p in plugins if p["id"] == f"{PLUGIN}@{PLUGIN}"), None)
    if not plugin:
        raise RuntimeError("Claude's Langfuse plugin was not installed")
    env.update(
        LANGFUSE_PUBLIC_KEY=public,
        LANGFUSE_SECRET_KEY=secret,
        LANGFUSE_BASE_URL=HOST,
        CC_LANGFUSE_STATE_DIR=str(STATE / "hooks"),
    )
    subprocess.run(
        ["uv", "run", "--quiet", "--script", Path(plugin) / "hooks/langfuse_hook.py"],
        input=b"{}\n",
        cwd=STATE,
        env=env,
        stdout=sys.stderr,
        check=True,
    )
    return ["claude-code", "--plugin-dir", plugin]


def copilot_command(env, project, secret):
    env.pop("COPILOT_OTEL_FILE_EXPORTER_PATH", None)
    for signal in ("TRACES", "METRICS", "LOGS"):
        for key in ("ENDPOINT", "HEADERS"):
            env.pop(f"OTEL_EXPORTER_OTLP_{signal}_{key}", None)
    env.update(
        COPILOT_OTEL_ENABLED="true",
        COPILOT_OTEL_EXPORTER_TYPE="otlp-http",
        OTEL_EXPORTER_OTLP_ENDPOINT=f"{HOST}/api/public/otel",
        OTEL_EXPORTER_OTLP_HEADERS=f"Authorization=Bearer {secret},langfuse-project-id={project},x-langfuse-ingestion-version=4",
    )
    if "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT" not in env:
        env.setdefault("OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT", "SPAN_ONLY")
    return ["copilot"]


def status(rows):
    width = max(map(len, rows))
    value_width = max(len(str(value)) for value in rows.values())
    print(f"| {'Setting':<{width}} | {'Value':<{value_width}} |", file=sys.stderr)
    print(f"| {'-' * width} | {'-' * value_width} |", file=sys.stderr)
    for key, value in rows.items():
        print(f"| {key:<{width}} | {value!s:<{value_width}} |", file=sys.stderr)
    sys.stderr.flush()


def main():
    args = arguments()
    if not (args.up or args.down):
        commands = ("claude", "claude-code", "uv") if args.provider == "claude" else ("copilot",)
        for cmd in commands:
            if not shutil.which(cmd):
                raise RuntimeError(f"missing dependency: {cmd}")

    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    STATE.chmod(0o700)
    env = os.environ.copy()
    with (STATE / "setup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.down:
            if not STACK_ENV.exists():
                raise RuntimeError(f"no stack configuration in {STATE}")
            compose("down")
            print("Langfuse stopped; volumes retained.", file=sys.stderr)
            return
        action, public, secret = ensure_stack(args.project)
        sessions = f"{HOST}/project/{args.project}/sessions"
        rows = {
            "Langfuse": action,
            "Host": HOST,
            "Project": args.project,
            "Provider": args.provider,
            "Admin": "admin@langfuse.local",
            "Credentials": STACK_ENV,
            "Project keys": project_env(args.project),
        }
        if args.up:
            status({**rows, "Sessions": sessions})
            return
        command = (
            claude_command(env, public, secret)
            if args.provider == "claude"
            else copilot_command(env, args.project, secret)
        )

    if args.proxy:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = args.proxy
    bypass = ["127.0.0.1", "localhost", "::1", env.get("NO_PROXY", ""), env.get("no_proxy", "")]
    env["NO_PROXY"] = env["no_proxy"] = ",".join(filter(None, bypass))

    session = str(uuid.uuid4())
    workspace = Path(tempfile.mkdtemp(prefix=f"{args.provider}-langfuse.", dir="/tmp"))
    for source in args.skills:
        shutil.copytree(source, workspace / SKILL_DIRS[args.provider] / source.name)
    os.chdir(workspace)
    env["PWD"] = str(workspace)
    status(
        {
            **rows,
            "Workspace": workspace,
            "Session": f"{sessions}/{session}",
            "Skills": ", ".join(p.name for p in args.skills) or "none added",
            "Proxy": args.proxy or "environment default",
        }
    )
    if sys.stdin.isatty():
        print("\nPress Enter to start the session...", end=" ", file=sys.stderr, flush=True)
        if not sys.stdin.readline():
            sys.exit("\nSession cancelled.")
    os.execvpe(command[0], [*command, "--session-id", session, *args.extra], env)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"langfuse-launcher: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)
