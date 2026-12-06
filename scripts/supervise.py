"""A minimal, independent supervisor: restarts a command (the backend, the recovery executor) when it exits.

The backend cannot restart itself once it is gone. This script is the outside mechanism for that, and it is deliberately dumb:

* it only starts the ONE command it was given (no shell, no Docker, no other processes) and never touches anything else;
* restarts are rate-limited: more than ``--max-restarts`` exits within ``--window-s`` seconds means the program is crash-looping, so the supervisor gives up
  (exit code 3) instead of hammering it; pauses between restarts grow (``--backoff-s`` doubling up to 60 s);
* it never prints the environment or the command's arguments beyond its program name.

  python scripts/supervise.py --name backend -- backend/.venv/Scripts/python.exe -m uvicorn app.main:app --app-dir backend
  python scripts/supervise.py --name executor -- python -m uvicorn executor.app:app --app-dir recovery-executor

After a restart the backend resumes interrupted runs by itself (durable runs, checkpoints, action ledger): the supervisor does not need to know about them.
The supervisor itself is not supervised; on a server use systemd (``Restart=on-failure``) or a Docker ``restart: unless-stopped`` policy for the same purpose.
"""

from __future__ import annotations

import argparse
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path


def supervise(cmd: Sequence[str], *, name: str = "service", max_restarts: int = 5, window_s: float = 120.0, backoff_s: float = 2.0,
              popen: Callable[..., subprocess.Popen] = subprocess.Popen, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
              log: Callable[[str], None] = lambda m: print(m, flush=True), stop: Callable[[], bool] = lambda: False) -> int:
    exits: deque[float] = deque()
    pause = backoff_s
    while not stop():
        started = clock()
        log(f"[supervisor] starting {name} ({Path(cmd[0]).name})")
        proc = popen(list(cmd))
        code = proc.wait()
        if stop():
            return 0
        now = clock()
        exits.append(now)
        while exits and now - exits[0] > window_s:
            exits.popleft()
        log(f"[supervisor] {name} exited with code {code} after {now - started:.0f}s")
        if code == 0:
            return 0  # a clean exit is a decision, not a crash
        if len(exits) > max_restarts:
            log(f"[supervisor] {name} exited {len(exits)} times within {window_s:.0f}s: crash loop, giving up (a person must look)")
            return 3
        if now - started > window_s:
            pause = backoff_s  # it ran for a long time: the earlier trouble is over
        log(f"[supervisor] restarting {name} in {pause:.0f}s")
        sleep(pause)
        pause = min(60.0, pause * 2)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default="service")
    ap.add_argument("--max-restarts", type=int, default=5)
    ap.add_argument("--window-s", type=float, default=120.0)
    ap.add_argument("--backoff-s", type=float, default=2.0)
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    cmd = [c for c in args.cmd if c != "--"] if args.cmd and args.cmd[0] == "--" else args.cmd
    if not cmd:
        ap.error("give the command after --")
    stopping = {"flag": False}
    signal.signal(signal.SIGINT, lambda *_: stopping.update(flag=True))
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: stopping.update(flag=True))
    return supervise(cmd, name=args.name, max_restarts=args.max_restarts, window_s=args.window_s, backoff_s=args.backoff_s, stop=lambda: stopping["flag"])


if __name__ == "__main__":
    sys.exit(main())
