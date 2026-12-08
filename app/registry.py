"""In-memory cache of compiled rule sets so pricing never waits on the database.

Every replica polls the one-row `active_ruleset` pointer every POLL seconds (and refreshes immediately after
a local publish). Compiled versions are immutable, so a quote can never mix rules from two versions; the worst
case is a replica pricing with the previous version for <= POLL seconds after a publish (the quote says which).
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict

from . import db
from .rules import CompiledRuleSet

log = logging.getLogger("registry")
POLL = 0.25


class Registry:
    def __init__(self):
        self._lock = threading.Lock()
        self._cache: OrderedDict[int, CompiledRuleSet] = OrderedDict()
        self._active: tuple[int, CompiledRuleSet] | None = None

    def get(self, version: int) -> CompiledRuleSet:
        with self._lock:
            if version in self._cache:
                self._cache.move_to_end(version)
                return self._cache[version]
        rules = db.load_rules(version)
        if rules is None:
            raise KeyError(version)
        rs = CompiledRuleSet(rules)
        with self._lock:
            self._cache[version] = rs
            while len(self._cache) > 32:
                self._cache.popitem(last=False)
        return rs

    def refresh(self):
        v = db.active_version()
        if self._active is None or self._active[0] != v:
            self._active = (v, self.get(v))  # single assignment: atomic switch

    def active(self) -> tuple[int, CompiledRuleSet]:
        return self._active

    def start(self):
        self.refresh()

        def loop():
            while True:
                time.sleep(POLL)
                try:
                    self.refresh()
                except Exception:  # keep serving the last good version
                    log.exception("ruleset refresh failed")

        threading.Thread(target=loop, daemon=True, name="ruleset-poller").start()


registry = Registry()
