"""Test-only PostgreSQL bootstrap.

The bot test suite runs against a real PostgreSQL instance. When no server is
reachable (and ``LKM_BOT_TEST_DATABASE_URL`` is unset) and docker is
available, this module starts one throwaway ``postgres:16-alpine`` container
for the test process and removes it again at exit.

``LKM_TEST_PG_AUTOSTART=0`` disables the docker fallback; DB-backed tests then
skip with a clear message instead of silently passing without database
coverage.
"""

from __future__ import annotations

import atexit
import os
import shutil
import socket
import subprocess
import sys
import time

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

_IMAGE = "postgres:16-alpine"
_PASSWORD = "postgres"
_WAIT_TIMEOUT_S = 90
_POLL_INTERVAL_S = 0.5


def autostart_enabled() -> bool:
    """Return whether starting a throwaway container is allowed."""
    raw = os.environ.get("LKM_TEST_PG_AUTOSTART", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _psycopg_url(url: str):
    return make_url(url).set(drivername="postgresql+psycopg")


def _probe(url: str) -> bool:
    engine = None
    try:
        engine = create_engine(
            _psycopg_url(url),
            pool_pre_ping=True,
            connect_args={"connect_timeout": 2},
        )
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
    finally:
        if engine is not None:
            engine.dispose()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def stop(name: str) -> None:
    """Remove one throwaway container."""
    subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


def resolve_admin_url() -> str | None:
    """Return a PostgreSQL admin URL for tests, or None when unavailable.

    The URL must belong to a role that may CREATE/DROP DATABASE, because the
    fixtures clone a template database per test.
    """
    url = os.environ.get("LKM_BOT_TEST_DATABASE_URL", "").strip()
    if url:
        return url if _probe(url) else None
    if not autostart_enabled() or shutil.which("docker") is None:
        return None

    name = f"lkm-bot-test-pg-{os.getpid()}"
    port = _free_port()
    stop(name)
    run = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-p",
            f"127.0.0.1:{port}:5432",
            "-e",
            f"POSTGRES_PASSWORD={_PASSWORD}",
            "-e",
            "POSTGRES_USER=postgres",
            "-e",
            "POSTGRES_DB=postgres",
            _IMAGE,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if run.returncode != 0:
        print(
            f"[tests] PostgreSQL 不可用，启动临时实例失败：{run.stderr.strip()}",
            file=sys.stderr,
        )
        return None

    url = f"postgresql+psycopg://postgres:{_PASSWORD}@127.0.0.1:{port}/postgres"
    deadline = time.monotonic() + _WAIT_TIMEOUT_S
    while time.monotonic() < deadline:
        if _probe(url):
            atexit.register(stop, name)
            print(
                f"[tests] 未发现可用 PostgreSQL，已启动临时实例 {name}"
                f"（127.0.0.1:{port}，{_IMAGE}）；LKM_TEST_PG_AUTOSTART=0 可关闭",
                file=sys.stderr,
            )
            return url
        time.sleep(_POLL_INTERVAL_S)
    stop(name)
    return None
