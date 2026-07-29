"""The run loop. Telegram's long-poll doubles as the sleep, so button taps get
handled within seconds while portal polling sticks to its jittered interval.
"""

from __future__ import annotations

import logging
import random
import sys
import time

from .approvals import process_updates
from .chat import apply_overrides, is_paused
from .config import Config
from .http import PoliteSession
from .notify import Telegram
from .pipeline import Pipeline
from .store import Store

log = logging.getLogger("flatfind.scheduler")


def build_runtime(cfg: Config) -> tuple[Store, Pipeline, Telegram | None]:
    store = Store(cfg.db_path)
    # Captures the config.yaml baseline and applies any stored chat overrides,
    # so status/chat answers are truthful from the first message, not the
    # first cycle.
    apply_overrides(cfg, store)
    session = PoliteSession(artifacts_dir=cfg.artifacts_dir)
    telegram = None
    if cfg.secrets.telegram_bot_token and cfg.secrets.telegram_chat_id:
        telegram = Telegram(cfg.secrets.telegram_bot_token, cfg.secrets.telegram_chat_id)
    pipeline = Pipeline(cfg, store, session, telegram)
    return store, pipeline, telegram


def run_once(cfg: Config) -> int:
    """Single cycle for cron/Task Scheduler/CI. Processes pending button taps too."""
    store, pipeline, telegram = build_runtime(cfg)
    try:
        if telegram:
            process_updates(cfg, store, telegram, timeout=0, llm=pipeline.llm)
        if is_paused(store):
            log.info("Paused (via Telegram) — skipping this cycle.")
            return 0
        count = pipeline.run_cycle()
        if telegram:
            process_updates(cfg, store, telegram, timeout=0, llm=pipeline.llm)
        return count
    finally:
        store.close()


def run_loop(cfg: Config) -> None:
    store, pipeline, telegram = build_runtime(cfg)
    interval = cfg.schedule.poll_minutes * 60
    next_poll = time.time()  # poll immediately on startup
    log.info(
        "flatfind running: %d search(es), polling every ~%d min%s",
        len(cfg.searches),
        cfg.schedule.poll_minutes,
        ", Telegram connected" if telegram else " (no Telegram — alerts go to the log only)",
    )
    try:
        while True:
            if time.time() >= next_poll:
                started = time.time()
                if is_paused(store):
                    log.info("Paused (via Telegram) — skipping cycle")
                else:
                    try:
                        pipeline.run_cycle()
                    except Exception:  # noqa: BLE001 — the loop must survive anything
                        log.exception("Cycle failed; continuing")
                jitter = random.uniform(-0.1, 0.25) * interval
                next_poll = started + interval + jitter
            if telegram:
                # Long-poll caps at the time remaining before the next cycle.
                # Windows: KeyboardInterrupt can't break a blocking socket read,
                # so cap lower there to keep Ctrl-C responsive.
                cap = 10 if sys.platform == "win32" else 25
                timeout = max(1, min(cap, int(next_poll - time.time())))
                try:
                    process_updates(cfg, store, telegram, timeout=timeout, llm=pipeline.llm)
                except Exception:  # noqa: BLE001 — the loop must survive anything
                    log.exception("Telegram update processing failed; continuing")
                    time.sleep(2)
            else:
                time.sleep(min(30.0, max(1.0, next_poll - time.time())))
    except KeyboardInterrupt:
        log.info("Stopped.")
    finally:
        store.close()
