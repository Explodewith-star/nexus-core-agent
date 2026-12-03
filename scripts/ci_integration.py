"""Run platform or Windows channel integration checks with disposable Docker services."""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree

from testcontainers.core.container import DockerContainer

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports" / "ci"


def endpoint(container: DockerContainer, port: int) -> str:
    return f"{container.get_container_host_ip()}:{container.get_exposed_port(port)}"


def run_tests(name: str, args: list[str], env: dict[str, str], *, channel: bool = False) -> None:
    report = REPORTS / f"{name}.xml"
    report.unlink(missing_ok=True)
    command = ["uv", "run", "--locked", "pytest"] if channel else [sys.executable, "-m", "pytest"]
    subprocess.run(
        [*command, *args, f"--junitxml={report}"],
        cwd=ROOT / "channels/wechat_desktop" if channel else ROOT,
        env=env,
        check=True,
    )
    cases = ElementTree.parse(report).findall(".//testcase")  # noqa: S314 - local pytest report
    if not cases or any(case.find("skipped") is not None for case in cases):
        raise RuntimeError(f"Missing or skipped tests in {name}. See {report}")


def wait_for_windows_docker() -> None:
    """Wait for the Docker server after the Windows agent connects at login."""
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            subprocess.run(
                ["docker", "version", "--format", "{{.Server.Version}}"],
                capture_output=True,
                check=True,
                timeout=5,
            )
            if not os.environ.get("DOCKER_HOST"):
                host = subprocess.check_output(
                    ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=5,
                ).strip()
                if host.startswith("npipe:"):
                    os.environ["DOCKER_HOST"] = host
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            time.sleep(3)
    raise RuntimeError("Windows Docker server did not become ready within 120 seconds")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", action="store_true")
    args = parser.parse_args()
    if args.channel and sys.platform == "win32":
        wait_for_windows_docker()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("NEXUS_")}
    REPORTS.mkdir(parents=True, exist_ok=True)
    if (ROOT / ".env").exists() or (ROOT / "channels/wechat_desktop/.env").exists():
        # Test settings load .env from cwd. Use tracked worktree contents including edits.
        tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
        with tempfile.TemporaryDirectory(prefix="nexus-ci-") as directory:
            checkout = Path(directory)
            for name in filter(None, tracked):
                source = ROOT / name
                if source.is_file() and source.name not in {".env", ".env.cloud"}:
                    dest = checkout / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, dest)
            env["PYTHONPATH"] = str(checkout / "src")
            try:
                subprocess.run(
                    [sys.executable, "scripts/ci_integration.py", *sys.argv[1:]],
                    cwd=checkout,
                    env=env,
                    check=True,
                )
            finally:
                for report in (checkout / "reports/ci").glob("*.xml"):
                    shutil.copy2(report, REPORTS)
        return
    password = secrets.token_hex(20)
    redis = DockerContainer("redis:7.4-alpine").with_exposed_ports(6379)
    with redis.with_command(["redis-server", "--requirepass", password]):
        redis_url = f"redis://:{password}@{endpoint(redis, 6379)}/0"
        env.update(NEXUS_REDIS_URL=redis_url, NEXUS_CHANNEL_TEST_REDIS_URL=redis_url)
        if args.channel:
            run_tests("channel", ["tests"], env, channel=True)
            return
        postgres = (
            DockerContainer("pgvector/pgvector:pg17")
            .with_env("POSTGRES_PASSWORD", password)
            .with_exposed_ports(5432)
        )
        with postgres:
            for _ in range(120):
                if postgres.exec("pg_isready -h 127.0.0.1 -U postgres").exit_code == 0:
                    break
                time.sleep(0.5)
            else:
                raise RuntimeError("PostgreSQL startup timed out")
            for database, name, paths in (
                (
                    "nexus_episode_verify_ci",
                    "platform",
                    ["tests/integration", "--ignore=tests/integration/test_social_storage.py"],
                ),
                (
                    "nexus_social_verify_4770",
                    "social",
                    ["tests/integration/test_social_storage.py"],
                ),
            ):
                if postgres.exec(["createdb", "-U", "postgres", database]).exit_code:
                    raise RuntimeError(f"Could not create {database}")
                host_port = endpoint(postgres, 5432)
                url = f"postgresql+asyncpg://postgres:{password}@{host_port}/{database}"
                env.update(NEXUS_DATABASE_URL=url, NEXUS_TEST_DATABASE_URL=url)
                subprocess.run(
                    [sys.executable, "-m", "alembic", "upgrade", "head"],
                    cwd=ROOT,
                    env=env,
                    check=True,
                )
                run_tests(name, [*paths, "-m", "not live"], env)


if __name__ == "__main__":
    main()
