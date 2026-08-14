#!/usr/bin/env python3
"""Smoke checks for threaded server + STATE_LOCK.

1) Slow body drain must not block GET /
2) @exclusive + dbcon route (GET /api/bands) returns 200
3) @exclusive must serialize critical sections (no interleaving)
4) Concurrent _write_remote_command under exclusive produce whole lines
"""

from __future__ import annotations

import os
import pathlib
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time


def _http_raw(host: str, port: int, req: bytes, read_pause: float = 0.0, max_read: int = 0):
    s = socket.create_connection((host, port), timeout=5)
    s.sendall(req)
    chunks = []
    total = 0
    s.settimeout(5)
    try:
        while True:
            if read_pause and total == 0:
                data = s.recv(64)
                if not data:
                    break
                chunks.append(data)
                total += len(data)
                time.sleep(read_pause)
                continue
            data = s.recv(8192)
            if not data:
                break
            chunks.append(data)
            total += len(data)
            if max_read and total >= max_read:
                break
    except socket.timeout:
        pass
    finally:
        s.close()
    return b"".join(chunks)


def main() -> int:
    root = pathlib.Path(__file__).resolve().parents[1]
    src = root / "src"
    sys.path.insert(0, str(src))

    with tempfile.TemporaryDirectory() as td:
        td_path = pathlib.Path(td)
        db = td_path / "params.db"
        con = sqlite3.connect(db)
        con.execute(
            "CREATE TABLE bands (id INTEGER PRIMARY KEY, name TEXT, "
            "start_freq INTEGER, stop_freq INTEGER, type INTEGER)"
        )
        con.execute(
            "CREATE TABLE band_params ("
            "bands_id INTEGER, name TEXT, val TEXT)"
        )
        con.execute(
            "CREATE TABLE digital_modes (id INTEGER PRIMARY KEY, name TEXT, "
            "freq INTEGER, mode INTEGER)"
        )
        con.commit()
        con.close()

        files_root = td_path / "files"
        files_root.mkdir()
        big = files_root / "big.bin"
        big.write_bytes(os.urandom(2 * 1024 * 1024))

        fifo = td_path / "remote_ctrl"
        os.mkfifo(fifo)

        env = os.environ.copy()
        env["PYTHONPATH"] = str(src)
        port = 18080
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "x6100_webserver",
                "--db",
                str(db),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--filebrowser-path",
                str(files_root),
            ],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

        try:
            for _ in range(50):
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                out = proc.stdout.read() if proc.stdout else b""
                print("server failed to start:\n", out.decode(errors="replace"))
                return 1

            home_ok = {"status": None, "elapsed": None}

            def fetch_home_during_slow():
                t0 = time.time()
                body = _http_raw(
                    "127.0.0.1",
                    port,
                    b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n",
                )
                home_ok["elapsed"] = time.time() - t0
                home_ok["status"] = b"200" in body.split(b"\r\n", 1)[0]

            slow = threading.Thread(
                target=_http_raw,
                args=(
                    "127.0.0.1",
                    port,
                    b"GET /files/big.bin?raw HTTP/1.0\r\nHost: localhost\r\n\r\n",
                ),
                kwargs={"read_pause": 1.5, "max_read": 128},
            )
            slow.start()
            time.sleep(0.3)
            t_home = threading.Thread(target=fetch_home_during_slow)
            t_home.start()
            t_home.join(timeout=5)
            slow.join(timeout=10)

            if not home_ok["status"]:
                print("FAIL: GET / did not return 200 during slow download")
                return 1
            if home_ok["elapsed"] is None or home_ok["elapsed"] > 2.0:
                print(
                    f"FAIL: GET / too slow while download in flight: {home_ok['elapsed']}"
                )
                return 1
            print(f"OK: GET / during slow download in {home_ok['elapsed']:.3f}s")

            # @exclusive + dbcon path: sqlite must run under STATE_LOCK (plugin wrap order).
            bands_body = _http_raw(
                "127.0.0.1",
                port,
                b"GET /api/bands HTTP/1.0\r\nHost: localhost\r\n\r\n",
            )
            if b"200" not in bands_body.split(b"\r\n", 1)[0]:
                print("FAIL: GET /api/bands did not return 200")
                return 1
            print("OK: GET /api/bands (@exclusive + dbcon) returned 200")

            from x6100_webserver import settings
            from x6100_webserver.apps import _write_remote_command
            from x6100_webserver.exclusive import STATE_LOCK

            # Lock serialization: critical sections must not interleave.
            order: list[str] = []

            def section_a():
                with STATE_LOCK:
                    order.append("a1")
                    time.sleep(0.05)
                    order.append("a2")

            def section_b():
                with STATE_LOCK:
                    order.append("b1")
                    time.sleep(0.05)
                    order.append("b2")

            ta = threading.Thread(target=section_a)
            tb = threading.Thread(target=section_b)
            ta.start()
            tb.start()
            ta.join(timeout=5)
            tb.join(timeout=5)
            if order not in (["a1", "a2", "b1", "b2"], ["b1", "b2", "a1", "a2"]):
                print(f"FAIL: exclusive sections interleaved: {order}")
                return 1
            print(f"OK: exclusive sections serialized: {order}")

            # FIFO whole lines under STATE_LOCK (small burst + dedicated reader).
            settings.REMOTE_INPUT_PATH = str(fifo)
            received = bytearray()
            stop = threading.Event()

            def reader():
                with open(fifo, "rb") as f:
                    idle = 0
                    while True:
                        chunk = f.read(4096)
                        if chunk:
                            received.extend(chunk)
                            idle = 0
                        else:
                            if stop.is_set():
                                idle += 1
                                if idle > 10:
                                    break
                            time.sleep(0.01)

            def write_cmds(prefix: str, n: int = 20):
                with STATE_LOCK:
                    for i in range(n):
                        for _ in range(20):
                            r = _write_remote_command(f"KEY {prefix}{i:03d} click")
                            if isinstance(r, dict) and r.get("status") == "OK":
                                break
                            time.sleep(0.01)

            rt = threading.Thread(target=reader, daemon=True)
            rt.start()
            time.sleep(0.05)
            t1 = threading.Thread(target=write_cmds, args=("A",))
            t2 = threading.Thread(target=write_cmds, args=("B",))
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)
            time.sleep(0.2)
            stop.set()
            # Unblock reader: open writer side briefly then close.
            try:
                fd = os.open(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
            except OSError:
                pass
            rt.join(timeout=2)

            lines = [ln for ln in received.decode("utf-8", errors="replace").splitlines() if ln]
            if len(lines) < 40:
                print(f"FAIL: expected >=40 FIFO lines, got {len(lines)}")
                return 1
            for ln in lines:
                if not (
                    ln.startswith("KEY A") or ln.startswith("KEY B")
                ) or not ln.endswith(" click"):
                    print(f"FAIL: interleaved/corrupt line: {ln!r}")
                    return 1
            print(f"OK: FIFO lines intact ({len(lines)} lines)")
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    sys.exit(main())
