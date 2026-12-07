#!/usr/bin/env python3
"""Relance bot.py si le processus Python s'arrête anormalement.

Ce superviseur ne peut pas réparer une panne de l'hébergeur, du nœud ou du réseau.
Dans ce cas, il faut qu'un autre hébergeur prenne le relais.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BOT_FILE = ROOT / "bot.py"
MIN_BACKOFF = 5.0
MAX_BACKOFF = 120.0
STABLE_RUNTIME = 300.0
CRASH_WINDOW = 600.0
MAX_CRASHES_IN_WINDOW = 5

stopping = False
child: subprocess.Popen | None = None


def log(message: str) -> None:
    print(f"[SUPERVISOR] {time.strftime('%Y-%m-%d %H:%M:%S')} | {message}", flush=True)


def request_stop(signum=None, frame=None) -> None:
    global stopping
    stopping = True
    log(f"Arrêt demandé (signal={signum}).")
    if child is not None and child.poll() is None:
        try:
            child.terminate()
        except OSError as exc:
            log(f"Impossible d'envoyer terminate au bot : {exc}")


def stop_child() -> None:
    global child
    if child is None or child.poll() is not None:
        return
    try:
        child.terminate()
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        log("Le bot ne s'arrête pas proprement : arrêt forcé du processus enfant.")
        child.kill()
        child.wait(timeout=5)
    except OSError as exc:
        log(f"Erreur pendant l'arrêt du bot : {exc}")


def main() -> int:
    global child
    if not BOT_FILE.is_file():
        log(f"Fichier introuvable : {BOT_FILE}")
        return 2

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    backoff = MIN_BACKOFF
    crash_times: deque[float] = deque()
    log(f"Supervision activée. Python={sys.executable}; script={BOT_FILE.name}")

    while not stopping:
        started = time.monotonic()
        try:
            child = subprocess.Popen(
                [sys.executable, "-u", str(BOT_FILE)],
                cwd=str(ROOT),
                env=os.environ.copy(),
            )
        except OSError as exc:
            log(f"Impossible de démarrer bot.py : {exc}")
            exit_code = 127
        else:
            log(f"bot.py lancé (pid={child.pid}).")
            while not stopping and child.poll() is None:
                time.sleep(1.0)
            if stopping:
                stop_child()
                break
            exit_code = child.returncode

        runtime = time.monotonic() - started
        now = time.monotonic()
        crash_times.append(now)
        while crash_times and now - crash_times[0] > CRASH_WINDOW:
            crash_times.popleft()

        if runtime >= STABLE_RUNTIME:
            backoff = MIN_BACKOFF
            crash_times.clear()
        else:
            backoff = min(max(backoff * 2, MIN_BACKOFF), MAX_BACKOFF)

        if len(crash_times) >= MAX_CRASHES_IN_WINDOW:
            backoff = max(backoff, MAX_BACKOFF)
            log(f"{len(crash_times)} arrêts en 10 minutes : pause de sécurité avant la reprise.")

        log(f"bot.py arrêté (code={exit_code}, durée={runtime:.0f}s). Nouvelle tentative dans {backoff:.0f}s.")
        deadline = time.monotonic() + backoff
        while not stopping and time.monotonic() < deadline:
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))

    stop_child()
    log("Superviseur arrêté proprement.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
