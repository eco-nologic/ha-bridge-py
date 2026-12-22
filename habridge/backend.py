"""Fire the real-world HTTP backend for virtual lights.

``apply_changes`` mutates a light's state and decides which backend URL (if
any) should be called; ``fire`` performs the HTTP call. Splitting them lets
callers (state PUTs, group actions, scene activation, rules) batch state
changes under the store lock and fire the network calls afterwards.

Functions:
    _request: Perform one backend HTTP call; report failures via alerts.
    substitute: Replace ``{placeholders}`` in a URL with state values.
    apply_changes: Apply state changes and pick the backend URL to fire.
    fire: Perform the HTTP call chosen by :func:`apply_changes`.
    fire_url: Fire a bare URL with no light context (e.g. scene commands).
"""

import logging
import urllib.request

from . import alerts

log = logging.getLogger("habridge.backend")


def _request(url: str, method: str, headers: dict, body: str, timeout: float = 5.0):
    """Issue one backend HTTP request; return the status code, or None on failure."""
    if not url:
        return None
    data = body.encode("utf-8") if body else None
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except Exception as exc:  # noqa: BLE001 - backend errors must not crash the bridge
        log.warning("backend call failed for %s: %s", url, exc)
        # Report to Domoticz (log + notifications) unless Domoticz itself is
        # unreachable — throttled per URL, so a flapping device stays quiet.
        alerts.report(f"device command failed: {url} -> {exc}", key=url)
        return None


def substitute(url: str, state) -> str:
    """Replace placeholders in a backend URL.

    Supported: ``{bri}`` (1-254), ``{bri_pct}`` (0-100), ``{hue}`` (0-65535),
    ``{sat}`` (0-254), ``{ct}`` (mireds).
    """
    return (
        url.replace("{bri}", str(state.bri))
        .replace("{bri_pct}", str(state.bri * 100 // 254))
        .replace("{hue}", str(state.hue))
        .replace("{sat}", str(state.sat))
        .replace("{ct}", str(state.ct))
    )


def apply_changes(light, changes: dict):
    """Apply on/bri/hue/sat/ct changes to ``light.state``.

    The caller must hold the store lock. Returns ``(success_map, url_or_None)``
    where ``url_or_None`` is the backend URL to fire via :func:`fire` once the
    lock is released.

    Priority: a color command (when the light has a ``color_url``) wins; then
    brightness on an on-light with a ``dim_url``; then plain on/off.
    """
    success = {}
    color_changed = False

    if "on" in changes:
        light.state.on = bool(changes["on"])
        success["on"] = {"value": light.state.on}

    if "bri" in changes:
        try:
            light.state.bri = max(1, min(254, int(changes["bri"])))
            success["bri"] = {"value": light.state.bri}
        except (TypeError, ValueError):
            pass

    # Color fields share one clamp-and-apply path; ct is capped at 500 mireds.
    for key, high in (("hue", 65535), ("sat", 254), ("ct", 500)):
        if key not in changes:
            continue
        try:
            value = max(0, min(high, int(changes[key])))
        except (TypeError, ValueError):
            continue
        setattr(light.state, key, value)
        success[key] = {"value": value}
        color_changed = True

    if color_changed and light.color_url:
        # Pure color-temperature changes use "ct" mode; anything with hue is "hs".
        light.state.colormode = "ct" if ("ct" in changes and "hue" not in changes) else "hs"
        return success, substitute(light.color_url, light.state)

    if light.state.on and "bri" in changes and light.dim_url:
        return success, substitute(light.dim_url, light.state)

    if "on" in changes:
        return success, (light.on_url if light.state.on else light.off_url)

    return success, None


def fire(light, url) -> None:
    """Perform the backend HTTP call decided by :func:`apply_changes`."""
    if url:
        _request(url, light.method, light.headers, light.body)


def fire_url(url: str, headers: dict = None, method: str = "GET") -> None:
    """Fire a bare URL with no light context (e.g. a Domoticz scene command)."""
    if url:
        _request(url, method, headers or {}, "")