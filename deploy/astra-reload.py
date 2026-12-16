#!/usr/bin/env python3
"""Reload Uvicorn workers one by one while the supervisor keeps its socket."""

import http.client
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path


def children(parent):
    child_list = Path(f"/proc/{parent}/task/{parent}/children").read_text().split()
    workers = set()
    for pid in map(int, child_list):
        try:
            command = Path(f"/proc/{pid}/cmdline").read_bytes()
        except FileNotFoundError:
            continue
        if b"multiprocessing.spawn" in command:
            workers.add(pid)
    return workers


def healthy_worker(host, port):
    """Match the health response to the process holding that TCP connection."""
    conn = http.client.HTTPConnection(host, port, timeout=1.5)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        response.read()
        if response.status != 200 or conn.sock is None:
            return None
        peer_port = conn.sock.getsockname()[1]
        sockets = subprocess.run(
            ["ss", "-Htnp", "sport", "=", f":{port}", "dport", "=", f":{peer_port}"],
            check=True, capture_output=True, text=True, timeout=2,
        ).stdout
        match = re.search(r"pid=(\d+)", sockets)
        return int(match.group(1)) if match else None
    except (OSError, http.client.HTTPException, subprocess.SubprocessError):
        return None
    finally:
        conn.close()


def wait_for_worker(host, port, candidates):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        worker = healthy_worker(host, port)
        if worker in candidates():
            return
        time.sleep(0.15)
    raise RuntimeError("No replacement worker passed its health check; remaining workers were left running")


def reload_workers(parent, host, port):
    original_workers = children(parent)
    if len(original_workers) < 2:
        raise RuntimeError("Rolling reload requires at least two Uvicorn workers")
    for retiring in sorted(original_workers):
        current = children(parent)
        if retiring not in current:
            continue
        # A healthy survivor is required before retiring any live worker.
        wait_for_worker(host, port, lambda: children(parent) - {retiring})
        if retiring not in children(parent):
            continue
        try:
            os.kill(retiring, signal.SIGTERM)
        except ProcessLookupError:
            pass
        wait_for_worker(host, port, lambda: children(parent) - current)
        print(f"Astra worker {retiring} replaced and health checked", flush=True)


if __name__ == "__main__":
    try:
        reload_workers(int(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
    except (IndexError, ValueError, OSError, RuntimeError) as error:
        sys.exit(f"Astra rolling reload: {error}")
