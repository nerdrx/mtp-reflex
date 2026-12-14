"""mtp-reflex: turn Radiance's MTP draft-acceptance into an epistemic reflex.

When the MTP drafter's acceptance rate drops, the model is guessing more than
it knows — the same "I don't know" signal a small model lacks. This plugin
polls Radiance's /stats endpoint (the WebUI's own data source), keeps a small
rolling window, and — when confidence sags below a threshold — injects a
system-level nudge telling the agent to reach for the web instead of memory.

Two guards keep the signal honest:
- **In-flight gate.** ``draft_accept`` is engine-global. With several requests
  running at once it reflects *other* traffic as much as this turn, so the
  plugin stays silent while ``in_flight`` exceeds ``max_in_flight`` (default 1)
  and only accumulates clean single-request samples.
- **Cold-start.** ``min_samples`` warm-up samples must accumulate before the
  first nudge, so turn one never false-positives.

Design goal: survive Radiance updates. The endpoint URL, the acceptance field,
and the in-flight field are all config, not code. If Radiance renames or moves
any of them, edit the config — no plugin change.

Hook contract mirrors ``nowstamp``:
- ``register(ctx)`` loads config and registers ``pre_llm_call``.
- ``nudge_uncertainty(...)`` returns ``{"context": ...}`` to inject, or None.
"""
import json
import threading
import time
import urllib.request
from collections import deque

_DEFAULTS = {
    "endpoint": "http://127.0.0.1:8080/stats",
    "field": "draft_accept",
    "in_flight_field": "in_flight",
    "max_in_flight": 1,
    "threshold": 0.5,
    "window": 5,
    "min_samples": 2,
    "poll_timeout_s": 2.0,
    "cache_ttl_s": 5.0,
    "nudge_template": (
        "[Radiance confidence: MTP draft acceptance is {acceptance:.0%}, "
        "below the {threshold:.0%} comfort line — the model is guessing more "
        "than it knows this turn. Lean on web search for factual claims "
        "instead of trusting memory.]"
    ),
}
_cfg = dict(_DEFAULTS)
_window = deque(maxlen=_DEFAULTS["window"])
_lock = threading.Lock()
_cache = {"acc": None, "in_flight": None, "ts": 0.0}


def _load_config(ctx):
    _cfg.update(_DEFAULTS)
    getter = getattr(ctx, "get_config", None)
    if getter is None:
        return
    for key, default in _DEFAULTS.items():
        try:
            val = getter(key)
        except Exception:
            continue
        if val is None:
            continue
        try:
            _cfg[key] = str(val) if isinstance(default, str) else type(default)(val)
        except Exception:
            pass
    try:
        _window.maxlen = max(1, int(_cfg["window"]))
    except Exception:
        pass


def _get_path(data, dotted):
    """Resolve a dotted JSON path, e.g. 'speculation.draft_accept'."""
    cur = data
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _poll():
    """Fetch ``(acceptance, in_flight)`` from Radiance, with a short TTL cache.

    Returns ``(None, None)`` on failure. Neither value is cached as a nudge
    trigger by itself — the caller applies the gates.
    """
    now = time.time()
    with _lock:
        cached_acc = _cache["acc"]
        age = now - _cache["ts"]
    if cached_acc is not None and age < float(_cfg["cache_ttl_s"]):
        return cached_acc, _cache["in_flight"]
    try:
        req = urllib.request.Request(
            _cfg["endpoint"], headers={"Accept": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=float(_cfg["poll_timeout_s"])) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        acc = _get_path(data, _cfg["field"])
        acc = float(acc) if acc is not None else None
        inf = _get_path(data, _cfg["in_flight_field"])
        inf = int(inf) if inf is not None else None
    except Exception:
        acc, inf = None, None
    with _lock:
        _cache["acc"] = acc
        _cache["in_flight"] = inf
        _cache["ts"] = now
    return acc, inf


def nudge_uncertainty(session_id=None, task_id=None, **kwargs):
    """pre_llm_call hook: inject the uncertainty nudge when confidence sags.

    Stays silent when multiple requests are in flight — the acceptance rate is
    engine-global then, so it reflects other traffic as much as this turn.
    Contaminated samples are not accumulated, so the rolling window only ever
    holds clean single-request signal.
    """
    acc, in_flight = _poll()
    if acc is None:
        return None
    # In-flight gate: only act on a clean (single-request) signal. When the
    # field is missing we can't tell, so we fall back to the threshold logic.
    max_inf = int(_cfg["max_in_flight"])
    if in_flight is not None and in_flight > max_inf:
        return None
    with _lock:
        _window.append(acc)
        samples = len(_window)
        if samples < int(_cfg["min_samples"]):
            return None
        mean = sum(_window) / samples
    threshold = float(_cfg["threshold"])
    if mean >= threshold:
        return None
    try:
        text = _cfg["nudge_template"].format(acceptance=mean, threshold=threshold)
    except Exception:
        text = (
            "[Radiance confidence low: MTP acceptance %.0f%% — "
            "verify facts with the web.]" % (mean * 100)
        )
    return {"context": text}


def register(ctx):
    _load_config(ctx)
    ctx.register_hook("pre_llm_call", nudge_uncertainty)
