#!/usr/bin/env python3
"""Run the whole system as local processes (no Docker). SQLite by default.

  python scripts/run_local.py            # run until Ctrl+C
  python scripts/run_local.py --test     # start, run the end-to-end test, stop

Set DB_URL_TEMPLATE (e.g. postgresql+psycopg://user:pw@localhost:5432/{name}) to use Postgres.
Run "pip install -r requirements-dev.txt" first.
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORTS = {"auth": 8001, "metadata": 8002, "registry": 8003, "replication": 8004,
         "storage-0": 8010, "storage-1": 8011, "storage-2": 8012}


def url(name: str) -> str:
    return f"http://127.0.0.1:{PORTS[name]}"


def start(name: str, work: Path) -> subprocess.Popen:
    service = name.split("-")[0]
    env = os.environ | {
        "PYTHONPATH": os.pathsep.join([str(ROOT / "common"), str(ROOT / "services" / service)]),
        "INTERNAL_TOKEN": "local-internal-token",
        "JWT_SECRET": "local-jwt-secret-at-least-32-bytes-long",
        "AUTH_URL": url("auth"), "METADATA_URL": url("metadata"),
        "REGISTRY_URL": url("registry"), "REPLICATION_URL": url("replication"),
        "DATABASE_URL": os.getenv("DB_URL_TEMPLATE", f"sqlite:///{work}/{{name}}.db").format(name=service),
    }
    if service == "storage":
        env |= {"NODE_NAME": name, "NODE_BASE_URL": url(name), "DATA_DIR": str(work / name)}
    log = open(work / f"{name}.log", "a")
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", f"{service}_service.main:create_app", "--factory",
         "--host", "127.0.0.1", "--port", str(PORTS[name])],
        env=env, stdout=log, stderr=subprocess.STDOUT, cwd=work)


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="dfs-"))
    procs = {name: start(name, work) for name in PORTS}
    print(f"started {len(procs)} processes, logs in {work}")
    pid_file = work / "storage-2.pid"
    pid_file.write_text(str(procs["storage-2"].pid))
    try:
        if "--test" not in sys.argv:
            print("\n".join(f"  {n:12} {url(n)}/docs" for n in PORTS))
            signal.pause() if hasattr(signal, "pause") else time.sleep(10**8)
            return 0
        restart = work / "restart.flag"
        env = os.environ | {
            "AUTH_URL": url("auth"), "METADATA_URL": url("metadata"), "REGISTRY_URL": url("registry"),
            "STOP_NODE_CMD": f"kill $(cat {pid_file})", "START_NODE_CMD": f"touch {restart}",
        }
        test = subprocess.Popen(
            [sys.executable, "-m", "pytest", "-v", "-c", "/dev/null", "--rootdir", str(ROOT),
             str(ROOT / "tests" / "integration")], env=env)
        while test.poll() is None:
            if restart.exists():
                restart.unlink()
                procs["storage-2"] = start("storage-2", work)
            time.sleep(0.5)
        return test.returncode
    except KeyboardInterrupt:
        return 0
    finally:
        for p in procs.values():
            p.terminate()


if __name__ == "__main__":
    sys.exit(main())
