"""Telling an outage from a lost message (DESIGN_LOG 23).

The reconciler can't see why a stage stopped moving: a lost message and a dependency that is
down look alike to it, and a long outage would fail every waiting file. So the stage's own
workers, which hold the dependency's connection anyway, report it: when a message fails
transiently, the worker asks its dependencies whether they're up (a ping each) and, while one
isn't, keeps a flag "stage S: down since T" in the database. The reconciler and the dead-letter
counter don't count attempts for a stage with a fresh flag. A failure while every dependency
answers is the file's own problem and still counts (invariant 2).
"""
from __future__ import annotations

import logging
import time
from typing import Callable, Mapping

from .config import Settings
from .ports import StageHealthRepo

log = logging.getLogger(__name__)

Ping = Callable[[float], None]  # raises when the dependency isn't reachable (the readiness checks' shape)

PING_TIMEOUT_S = 2.0


def stale_after_s(settings: Settings) -> float:
    """A flag counts only while refreshed this recently. During an outage a waiting file's message
    is re-sent (and fails, refreshing the flag) once per STUCK_AFTER_S plus the reconciler's interval,
    so twice STUCK_AFTER_S outlasts the quiet gap after its retry tiers while the interval stays below
    STUCK_AFTER_S (compose: 15 s against 900 s). If every worker of a stage is gone, nobody refreshes
    it, and counting resumes (a dead worker is the reconciler's main case)."""
    return 2 * settings.stuck_after_s


class OutageWatch:
    """One stage worker's view: `failing()` after a transient failure, `ok()` after a success."""

    def __init__(self, stage: str, repo: StageHealthRepo, pings: Mapping[str, Ping], stale_after: float,
                 clock: Callable[[], float] = time.time):
        self.stage = stage
        self.repo = repo
        self.pings = dict(pings)
        self.stale_after = stale_after
        self.clock = clock
        self.raised = False  # this worker set the flag: only then does a success clear it

    def failing(self) -> None:
        down = [name for name, ping in self.pings.items() if not answers(ping)]
        if not down:
            return  # every dependency answers: the message's own problem
        try:
            now = self.clock()
            self.repo.mark_stage_down(self.stage, now, fresh_after=now - self.stale_after)
            self.raised = True
            log.warning("stage %s: %s not answering; not counting attempts meanwhile",
                        self.stage, ", ".join(down))
        except Exception:  # noqa: BLE001 - the flag only pauses counting; never break message handling
            log.warning("stage %s: couldn't record the outage", self.stage, exc_info=True)

    def ok(self) -> None:
        if not self.raised:
            return  # normal traffic writes nothing; another worker's flag goes stale on its own
        try:
            self.repo.clear_stage_down(self.stage)
            self.raised = False
            log.info("stage %s: dependencies answering again", self.stage)
        except Exception:  # noqa: BLE001
            log.warning("stage %s: couldn't clear the outage", self.stage, exc_info=True)


def answers(ping: Ping) -> bool:
    try:
        ping(PING_TIMEOUT_S)
        return True
    except Exception:  # noqa: BLE001 - any failure to answer is "down" here
        return False
