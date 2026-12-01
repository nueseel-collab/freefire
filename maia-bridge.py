#!/usr/bin/env python3
"""HTTP bridge in front of the Maia-3 UCI engine.

Maia-3 is a PyTorch transformer, so it cannot run in the extension's worker the
way Stockfish does. This script keeps one `maia3-uci` process alive and answers
JSON questions about a position:

    GET /health
    GET /analyze?fen=<fen>&elo=1500&multipv=3

Run it:

    python tools/maia-bridge.py --model maia3-5m --port 8787

Install prerequisites first:

    python -m pip install torch
    python -m pip install "git+https://github.com/CSSLab/maia3"
    maia3-cache --model maia3-5m
"""

from __future__ import annotations

import argparse
import hmac
import json
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

FEN_RE = re.compile(r"^[rnbqkpRNBQKP1-8/]+ [wb] [KQkq-]+ [a-h1-8-]+ \d+ \d+$")
SCORE_CP_RE = re.compile(r"\bscore cp (-?\d+)")
SCORE_MATE_RE = re.compile(r"\bscore mate (-?\d+)")
MULTIPV_RE = re.compile(r"\bmultipv (\d+)")
PV_RE = re.compile(r"\bpv ((?:[a-h][1-8][a-h][1-8][qrbn]?)(?: [a-h][1-8][a-h][1-8][qrbn]?)*)")


class EngineGone(RuntimeError):
    pass


class MaiaEngine:
    """One `maia3-uci` subprocess, driven over stdin/stdout."""

    def __init__(self, cmd: list[str], model: str, ready_timeout: float):
        self.model = model
        self.ready_timeout = ready_timeout
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.loading = False
        self.load_error = ""
        self._cmd = cmd
        self._proc = None
        self._lines: queue.Queue[str] = queue.Queue()
        self._reader = None
        self._start()

    # -- process plumbing -------------------------------------------------

    def _start(self) -> None:
        self._proc = subprocess.Popen(
            self._cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

        self._send("uci")
        self._wait_for(lambda line: line.startswith("uciok"), 30)
        threading.Thread(target=self._warmup, daemon=True).start()

    def _pump(self) -> None:
        assert self._proc and self._proc.stdout
        for line in self._proc.stdout:
            self._lines.put(line.strip())

    def _send(self, command: str) -> None:
        if not self._proc or self._proc.poll() is not None:
            raise EngineGone("maia3 process is not running")
        assert self._proc.stdin
        self._proc.stdin.write(command + "\n")
        self._proc.stdin.flush()

    def _readline(self, timeout: float) -> str | None:
        try:
            return self._lines.get(timeout=max(0.01, timeout))
        except queue.Empty:
            return None

    def _wait_for(self, predicate, timeout: float) -> str:
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError("engine did not answer in time")
            line = self._readline(remaining)
            if line is None:
                continue
            if predicate(line):
                return line

    def _warmup(self) -> None:
        """`isready` is what loads the checkpoint (and downloads it on first run)."""
        self.loading = True
        try:
            self._send("isready")
            self._wait_for(lambda line: line.startswith("readyok"), self.ready_timeout)
            self.ready.set()
        except Exception as err:  # noqa: BLE001 - surfaced over HTTP
            self.load_error = str(err)
        finally:
            self.loading = False

    def health(self) -> dict:
        return {
            "ok": True,
            "engine": "maia3",
            "model": self.model,
            "ready": self.ready.is_set(),
            "loading": self.loading,
            "error": self.load_error,
        }

    # -- analysis ---------------------------------------------------------

    def _alive(self) -> bool:
        return bool(self._proc) and self._proc.poll() is None

    def _recover(self) -> None:
        """Kill whatever is left and boot a fresh engine process."""
        with self.lock:
            try:
                if self._proc and self._proc.poll() is None:
                    self._proc.kill()
            except Exception:  # noqa: BLE001 - best effort
                pass
            self._proc = None
            self._lines = queue.Queue()
            self.ready.clear()
            self.loading = False
            self.load_error = ""
        self._start()

    def analyze(self, fen: str, elo: int, multipv: int, temperature: float) -> dict:
        if not self.ready.is_set():
            if self.load_error:
                raise EngineGone("model failed to load: " + self.load_error)
            raise EngineGone("model still loading")

        try:
            return self._analyze_once(fen, elo, multipv, temperature)
        except EngineGone:
            # The model process can die on its own (OOM, torch crash). One
            # respawn is cheaper than making the user restart the bridge.
            sys.stderr.write("[bridge] engine died — respawning\n")
            self._recover()
            if not self.ready.wait(timeout=self.ready_timeout):
                raise
            return self._analyze_once(fen, elo, multipv, temperature)

    def _analyze_once(self, fen: str, elo: int, multipv: int, temperature: float) -> dict:
        with self.lock:
            self._send(f"setoption name Elo value {elo}")
            self._send("setoption name SelfElo value " + str(elo))
            self._send("setoption name OppoElo value " + str(elo))
            self._send(f"setoption name MultiPV value {multipv}")
            self._send(f"setoption name Temperature value {temperature}")
            self._send("position fen " + fen)
            self._send("go nodes 1")

            bestmove = None
            found: dict[int, dict] = {}
            deadline = time.time() + 30
            while time.time() < deadline:
                line = self._readline(deadline - time.time())
                if line is None:
                    continue
                if line.startswith("info "):
                    parsed = _parse_info(line)
                    if parsed:
                        found[parsed["multipv"]] = parsed
                elif line.startswith("bestmove"):
                    parts = line.split()
                    bestmove = parts[1] if len(parts) > 1 else None
                    break

            if bestmove in (None, "(none)"):
                raise EngineGone("no move returned for this position")

            lines = [found[key] for key in sorted(found)]
            if not lines:
                lines = [{"multipv": 1, "uci": bestmove, "pv": [bestmove], "score": None}]

            return {
                "ok": True,
                "engine": "maia3",
                "model": self.model,
                "elo": elo,
                "lines": [
                    {
                        "uci": entry["uci"],
                        "pv": entry["pv"],
                        "score": entry["score"] or {"type": "cp", "value": 0},
                    }
                    for entry in lines
                ],
            }


def _parse_info(line: str) -> dict | None:
    pv_match = PV_RE.search(line)
    if not pv_match:
        return None

    moves = pv_match.group(1).split()
    multi_match = MULTIPV_RE.search(line)
    mate_match = SCORE_MATE_RE.search(line)
    cp_match = SCORE_CP_RE.search(line)

    if mate_match:
        score = {"type": "mate", "value": int(mate_match.group(1))}
    elif cp_match:
        score = {"type": "cp", "value": int(cp_match.group(1))}
    else:
        score = {"type": "cp", "value": 0}

    return {
        "multipv": int(multi_match.group(1)) if multi_match else 1,
        "uci": moves[0],
        "pv": moves,
        "score": score,
    }


class BridgeServer(ThreadingHTTPServer):
    """A browser that navigates away mid-request resets the socket. That is
    normal traffic, not a fault, so it must not print a traceback or kill the
    server."""

    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):  # noqa: D102 - see docstring
        import sys as _sys

        exc = _sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def make_handler(engine: MaiaEngine, token: str = ""):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep the console readable
            sys.stderr.write("[bridge] " + (fmt % args) + "\n")

        def _json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.send_header("access-control-allow-origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def _authorised(self, params) -> bool:
            """No token configured means open. A token protects a public tunnel."""
            if not token:
                return True
            supplied = (params.get("token") or [""])[0]
            if not supplied:
                header = self.headers.get("authorization", "")
                if header.lower().startswith("bearer "):
                    supplied = header[7:].strip()
            return hmac.compare_digest(supplied, token)

        def do_OPTIONS(self):  # noqa: N802 - http.server API
            self.send_response(204)
            self.send_header("access-control-allow-origin", "*")
            self.send_header("access-control-allow-headers", "content-type")
            self.send_header("access-control-allow-methods", "GET, OPTIONS")
            self.send_header("content-length", "0")
            self.end_headers()

        def do_GET(self):  # noqa: N802
            url = urlparse(self.path)
            params = parse_qs(url.query)

            if not self._authorised(params):
                self._json(401, {"ok": False, "error": "unauthorized — token missing or wrong"})
                return

            if url.path == "/health":
                payload = engine.health()
                self._json(200 if payload["ready"] else 503, payload)
                return

            if url.path != "/analyze":
                self._json(404, {"ok": False, "error": "use /health or /analyze"})
                return

            fen = (params.get("fen") or [""])[0].strip()
            if not FEN_RE.match(fen):
                self._json(400, {"ok": False, "error": "malformed fen"})
                return

            try:
                elo = int((params.get("elo") or ["1500"])[0])
                multipv = int((params.get("multipv") or ["1"])[0])
                temperature = float((params.get("temperature") or ["0"])[0])
            except ValueError:
                self._json(400, {"ok": False, "error": "elo/multipv/temperature must be numbers"})
                return

            elo = max(600, min(2600, elo))
            multipv = max(1, min(5, multipv))

            try:
                self._json(200, engine.analyze(fen, elo, multipv, temperature))
            except EngineGone as err:
                self._json(503, {"ok": False, "error": str(err), **engine.health()})
            except Exception as err:  # noqa: BLE001 - the caller wants JSON
                self._json(500, {"ok": False, "error": str(err)})

    return Handler


class _Tee:
    """Console plus append-only log file, so a hidden bridge still leaves proof."""

    def __init__(self, stream, path: str):
        self._stream = stream
        self._file = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
        self._lock = threading.Lock()

    def write(self, data: str) -> int:
        with self._lock:
            try:
                self._stream.write(data)
                self._stream.flush()
            except Exception:  # noqa: BLE001 - no console under Task Scheduler
                pass
            self._file.write(data)
        return len(data)

    def flush(self) -> None:
        with self._lock:
            try:
                self._stream.flush()
            except Exception:  # noqa: BLE001
                pass
            self._file.flush()


def _disable_quickedit() -> None:
    """Windows consoles stop all output while text is selected, and a keystroke
    then fires Ctrl+C — the usual reason a long-running bridge 'just stops'.
    Turning QuickEdit off removes that trap."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return
        ENABLE_QUICK_EDIT_MODE = 0x0040
        ENABLE_EXTENDED_FLAGS = 0x0080
        kernel32.SetConsoleMode(
            handle, (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
        )
    except Exception:  # noqa: BLE001 - cosmetic, never fatal
        pass


def main() -> None:
    _disable_quickedit()
    parser = argparse.ArgumentParser(description="Maia-3 HTTP bridge")
    parser.add_argument("--model", default="maia3-5m", help="maia3-5m | maia3-23m | maia3-79m")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--device", default="cpu", help="cpu or cuda")
    parser.add_argument("--use-amp", action="store_true", help="enable mixed precision")
    parser.add_argument("--ready-timeout", type=float, default=600.0, help="seconds allowed for the first load")
    parser.add_argument("--engine-cmd", default="", help="override the engine command (quoted shell string)")
    parser.add_argument("--token", default="", help="require ?token=… on every request (for public tunnels)")
    parser.add_argument("--log", default="", help="append console output to this file")
    args = parser.parse_args()

    if args.log:
        sys.stdout = _Tee(sys.stdout, args.log)
        sys.stderr = _Tee(sys.stderr, args.log)

    if args.engine_cmd:
        cmd = shlex.split(args.engine_cmd)
    else:
        cmd = [sys.executable, "-m", "maia3.uci", "--model", args.model, "--device", args.device]
        if not args.use_amp:
            cmd.append("--no-use-amp")

    print(f"[bridge] engine: {' '.join(cmd)}")
    print(f"[bridge] listening on http://{args.host}:{args.port}")
    print(f"[bridge] token required: {'yes' if args.token else 'no'}")
    print("[bridge] running — close this window to stop (or Stop-ScheduledTask if installed as a service)")
    engine = MaiaEngine(cmd, args.model, args.ready_timeout)
    server = BridgeServer((args.host, args.port), make_handler(engine, args.token))
    server.daemon_threads = True

    # A stray Ctrl+C in a focused console (or a QuickEdit selection plus a
    # keystroke) used to kill the bridge mid-session. Ignore it; closing the
    # window is the deliberate way to stop.
    def _ignore_signal(signum, _frame):
        sys.stderr.write(f"\n[bridge] ignored signal {signum} — close the window to stop\n")

    for name in ("SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), _ignore_signal)
            except (ValueError, OSError):  # not the main thread, or unsupported
                pass

    while True:
        try:
            server.serve_forever()
            break
        except KeyboardInterrupt:
            sys.stderr.write("\n[bridge] ignored Ctrl+C — close the window to stop\n")
        except Exception as err:  # noqa: BLE001 - keep serving
            sys.stderr.write(f"\n[bridge] server error: {err} — restarting in 2 s\n")
            time.sleep(2)


if __name__ == "__main__":
    main()
