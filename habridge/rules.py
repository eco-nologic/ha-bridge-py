"""Time-based automation rules.

A rule fires at a wall-clock time (optionally on specific weekdays) and either
activates a scene or applies per-light state changes. Because the bridge does
not poll device state, rules are time-triggered only — there is no reliable
way to react to external events.

Rules are defined statically in ``config.json``::

    "rules": [
      {"name": "Goodnight", "time": "23:00", "days": [0, 1, 2, 3, 4], "scene": "night"},
      {"name": "Coffee", "time": "07:00", "actions": {"3": {"on": true, "bri": 200}}}
    ]

Functions and classes:
    Rule: Dataclass describing one time-based rule.
    parse_rules: Validate raw config entries into Rule objects.
    should_fire: True when a rule matches now and hasn't fired today.
    apply_rule: Apply a rule's changes and fire the HTTP backends.
    RulesScheduler: Daemon thread checking rules on a fixed interval.
"""

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

from .backend import apply_changes, fire, fire_url

log = logging.getLogger("habridge.rules")


@dataclass
class Rule:
    """One scheduled rule: fire ``scene`` or ``actions`` at a wall-clock time."""

    name: str
    time: str  # "HH:MM" 24h
    days: Optional[List[int]] = None  # 0=Mon .. 6=Sun; None = every day
    scene: str = ""  # scene id to activate
    actions: Dict[str, dict] = field(default_factory=dict)  # light_id -> changes


def parse_rules(raw: Optional[list]) -> List[Rule]:
    """Validate and build Rule objects; invalid entries are skipped with a warning."""
    rules: List[Rule] = []
    for entry in raw or []:
        if not isinstance(entry, dict):
            log.warning("Skipping non-object rule entry: %r", entry)
            continue
        try:
            hour_str, minute_str = str(entry.get("time", "")).split(":")
            hour, minute = int(hour_str), int(minute_str)
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError("time out of range")
        except (ValueError, AttributeError):
            log.warning("Skipping rule with invalid time %r", entry.get("time"))
            continue

        days = entry.get("days")
        if days is not None:
            try:
                days = [int(d) for d in days]
                if any(d < 0 or d > 6 for d in days):
                    raise ValueError("day out of range")
            except (TypeError, ValueError):
                log.warning("Skipping rule %r with invalid days %r", entry.get("name"), days)
                continue

        if not entry.get("scene") and not entry.get("actions"):
            log.warning("Skipping rule %r: needs either 'scene' or 'actions'", entry.get("name"))
            continue

        rules.append(
            Rule(
                name=str(entry.get("name") or entry.get("time")),
                time=f"{hour:02d}:{minute:02d}",
                days=days,
                scene=str(entry.get("scene", "") or ""),
                actions=entry.get("actions", {}) or {},
            )
        )
    return rules


def should_fire(rule: Rule, now: datetime, fired: set) -> bool:
    """True when ``now`` matches the rule's time and it has not fired today.

    Marks the rule as fired for the day when it returns True.
    """
    # Dedup key = (rule name, date) so a rule fires at most once per day,
    # even if the scheduler checks several times within the same minute.
    key = (rule.name, now.date())
    if key in fired:
        return False
    try:
        hour, minute = (int(part) for part in rule.time.split(":"))
    except ValueError:
        return False
    if now.hour != hour or now.minute != minute:
        return False
    if rule.days is not None and now.weekday() not in rule.days:
        return False
    fired.add(key)
    return True


def apply_rule(rule: Rule, bridge_store) -> None:
    """Apply a rule (scene activation or per-light actions) and fire backends."""
    urls = []
    command_url = ""
    command_headers = {}
    with bridge_store.lock:
        if rule.scene:
            scene = bridge_store.scenes.get(rule.scene)
            if scene is None:
                log.warning("Rule %r references unknown scene %r", rule.name, rule.scene)
                return
            scene.last_activated = datetime.now().isoformat(timespec="seconds")
            command_url = scene.command_url
            command_headers = scene.command_headers
            # Domoticz-managed scenes carry their own plan inside Domoticz.
            targets = [] if command_url else [
                (lid, changes) for lid, changes in scene.states.items()
            ]
        else:
            targets = list(rule.actions.items())

        for lid, changes in targets:
            light = bridge_store.lights.get(str(lid))
            if light is None:
                log.warning("Rule %r references unknown light %r", rule.name, lid)
                continue
            _, url = apply_changes(light, changes)
            if url:
                urls.append((light, url))

    # Fire HTTP calls outside the lock so a slow device can't block the bridge.
    if command_url:
        # Domoticz-managed scene: Domoticz applies its own plan.
        fire_url(command_url, command_headers)
    for light, url in urls:
        fire(light, url)
    log.info("Rule %r applied", rule.name)


class RulesScheduler(threading.Thread):
    """Daemon thread checking rules every ``check_interval`` seconds."""

    def __init__(self, bridge_store, rules: List[Rule], check_interval: int = 20):
        """Store bridge/rules and start as a daemon thread."""
        super().__init__(daemon=True)
        self.bridge_store = bridge_store
        self.rules = rules
        self.check_interval = max(5, check_interval)
        self._fired: set = set()
        self._stop = threading.Event()

    def run(self) -> None:
        """Poll all rules until stopped; a failing rule is logged, not fatal."""
        while not self._stop.is_set():
            now = datetime.now()
            for rule in self.rules:
                if should_fire(rule, now, self._fired):
                    try:
                        apply_rule(rule, self.bridge_store)
                    except Exception:  # noqa: BLE001 - a bad rule must not kill the scheduler
                        log.exception("Rule %r failed", rule.name)
            self._stop.wait(self.check_interval)

    def stop(self) -> None:
        """Signal the polling loop to exit (thread-safe via the event)."""
        self._stop.set()