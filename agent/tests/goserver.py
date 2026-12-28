"""Starts the real Go server (mock planner) on a fresh *_test database, for
integration tests and the bench. Synthetic data only."""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

REPO = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def reset_db(url: str) -> None:
    name = urlsplit(url).path.lstrip("/")
    if not name.endswith("_test"):
        raise RuntimeError(f"refusing to wipe database {name!r}: its name must end in _test")
    subprocess.run(["psql", url, "-q", "-v", "ON_ERROR_STOP=1", "-c",
                    "DROP SCHEMA IF EXISTS app, iapi, iapi_snap CASCADE"], check=True, capture_output=True)


class GoServer:
    def __init__(self, db_url: str):
        self.db_url = db_url
        self.token = secrets.token_hex(24)
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.dir = tempfile.TemporaryDirectory(prefix="iapi-agent-it-")
        self.proc: subprocess.Popen | None = None

    def start(self) -> "GoServer":
        reset_db(self.db_url)
        binary = os.environ.get("IAPI_AGENT_GO_BIN")
        if not binary:
            binary = str(Path(self.dir.name) / "intelligent-api")
            subprocess.run(["go", "build", "-o", binary, "./cmd/intelligent-api"], cwd=REPO, check=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("IAPI_")}
        env["IAPI_ADMIN_TOKEN"] = self.token
        self.log = open(Path(self.dir.name) / "server.log", "w")
        self.proc = subprocess.Popen(
            [binary, "-listen", f"127.0.0.1:{self.port}", "-db", self.db_url, "-planner", "mock",
             "-token-file", str(Path(self.dir.name) / "admin-token")],
            env=env, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                if httpx.get(self.url + "/healthz", timeout=0.5).status_code == 200:
                    return self
            except httpx.TransportError:
                pass
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        self.stop()
        raise RuntimeError("Go server did not start; see " + str(Path(self.dir.name) / "server.log"))

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        self.dir.cleanup()

    def data(self, method: str, path: str, body=None) -> httpx.Response:
        """The data plane (/api), which the agent has no tool for."""
        return httpx.request(method, self.url + path, json=body, timeout=5)
