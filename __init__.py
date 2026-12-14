"""mtp-reflex: turn Radiance's MTP draft-acceptance into an epistemic reflex.

When the MTP drafter's acceptance rate drops, the model is guessing more than
it knows — the same "I don't know" signal a small model lacks. This plugin
polls Radiance's /stats endpoint (the WebUI's own data source) and, when
confidence sags below a threshold, injects a system-level nudge telling the
agent to reach for the web instead of memory.

**The signal is a live per-turn delta, not the global average.** Radiance's
top-level ``draft_accept`` is a cumulative mean over the whole session (~10^5
decode steps), so a single uncertain turn barely moves it — it reads as frozen.
Instead we read ``draft_positions``, which carries cumulative ``reached`` /
``accepted`` counters per draft position, and compute the *change* between two
polls::

    turn_acceptance = (accepted_now - accepted_prev)
                      / (reached_now  - reached_prev)

That delta is the acceptance of the tokens generated since the last poll — a
real, responsive, per-turn confidence number. Measured live: a routine prompt
("the capital of France is") deltas ~0.59, a strange/high-entropy prompt
("the smell of the colour Tuesday") deltas ~0.49 and crosses a 0.5 threshold.

Three guards keep it honest:
- **In-flight gate.** With several requests running at once the delta mixes in
  other traffic, so the plugin stays silent while ``in_flight`` exceeds
  ``max_in_flight`` (default 1) and only accumulates clean single-request
  samples.
- **Cold-start.** A baseline snapshot plus ``min_samples`` warm-up samples must
  accumulate before the first nudge, so it never false-positives on turn one.
- **Cooldown.** After a nudge the plugin stays quiet for ``cooldown`` more
  samples (≈ turns), so a sustained uncertain stretch nudges once per cooldown
  window instead of spamming every single turn.

Design goal: survive Radiance updates. The endpoint and the JSON field paths
are config, not code. If Radiance renames or moves them, edit the config — no
plugin change.

Hook contract mirrors ``nowstamp``:
- ``register(ctx)`` loads config and registers ``pre_llm_call``.
- ``nudge_uncertainty(...)`` returns ``{"context": ...}`` to inject, or None.

Note on timing: ``pre_llm_call`` fires *before* a turn generates, so the delta
sampled on turn N reflects the generation of turn N-1. With a rolling window
that reads as "recent turns have been uncertain -> stay in verify mode," which
is the useful signal anyway.
"""
import json
import threading
import urllib.request

_DEFAULTS = {
    "endpoint": "http://127.0.0.1:8080/stats",
    "positions_field": "draft_positions",
    "in_flight_field": "in_flight",
    "max_in_flight": 1,
    "threshold": 0.5,
    "window": 5,
    "min_samples": 2,
    "cooldown": 3,
    "poll_timeout_s": 2.0,
    "nudge_template": (
        "[Radiance confidence: recent MTP draft acceptance is {acceptance:.0%}, "
        "below the {threshold:.0%} comfort line — the model has been guessing "
        "more than it knows. Lean on web search for factual claims instead of "
        "trusting memory.]"
    ),
}
_cfg = dict(_DEFAULTS)
_window = []                 # recent per-turn acceptance samples
_lock = threading.Lock()
_last_positions = None       # cumulative (reached, accepted) counters from the previous poll
_samples = 0                 # delta-samples appended so far
_last_nudge = None           # _samples value at the last nudge (cooldown anchor)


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
    while len(_window) > max(1, int(_cfg["window"])):
        del _window[0]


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
    """Fetch ``(delta_acceptance, in_flight)`` from Radiance.

    ``delta_acceptance`` is the acceptance of tokens generated since the last
    poll, computed from the change in the cumulative ``draft_positions``
    counters. ``None`` when there is no baseline yet or no new generation since
    the last poll (nothing to learn). ``in_flight`` is ``None`` if unreadable.
    """
    global _last_positions
    try:
        req = urllib.request.Request(
            _cfg["endpoint"], headers={"Accept": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=float(_cfg["poll_timeout_s"])) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None, None

    inf = _get_path(data, _cfg["in_flight_field"])
    inf = int(inf) if inf is not None else None

    positions = _get_path(data, _cfg["positions_field"])
    if not isinstance(positions, list):
        return None, inf
    cur = []
    for p in positions:
        try:
            cur.append((int(p["reached"]), int(p["accepted"])))
        except Exception:
            cur.append((0, 0))

    delta = None
    if _last_positions is not None and len(_last_positions) == len(cur):
        dr = sum(c[0] - l[0] for c, l in zip(cur, _last_positions))
        da = sum(c[1] - l[1] for c, l in zip(cur, _last_positions))
        if dr > 0:
            delta = da / dr
    _last_positions = cur
    return delta, inf


def nudge_uncertainty(session_id=None, task_id=None, **kwargs):
    """pre_llm_call hook: inject the uncertainty nudge when confidence sags."""
    global _samples, _last_nudge
    delta, in_flight = _poll()
    if delta is None:
        return None
    # In-flight gate: only act on a clean (single-request) signal. When the
    # field is unreadable we can't tell, so we fall back to the threshold logic.
    max_inf = int(_cfg["max_in_flight"])
    if in_flight is not None and in_flight > max_inf:
        return None
    with _lock:
        _window.append(delta)
        while len(_window) > int(_cfg["window"]):
            del _window[0]
        _samples += 1
        if len(_window) < int(_cfg["min_samples"]):
            return None
        mean = sum(_window) / len(_window)
    threshold = float(_cfg["threshold"])
    if mean >= threshold:
        return None
    # Cooldown: after a nudge, stay quiet for `cooldown` more samples so a
    # sustained uncertain stretch doesn't spam every single turn.
    cooldown = int(_cfg["cooldown"])
    if _last_nudge is not None and (_samples - _last_nudge) < cooldown:
        return None
    _last_nudge = _samples
    try:
        text = _cfg["nudge_template"].format(acceptance=mean, threshold=threshold)
    except Exception:
        text = (
            "[Radiance confidence low: recent MTP acceptance %.0f%% — "
            "verify facts with the web.]" % (mean * 100)
        )
    return {"context": text}


def register(ctx):
    _load_config(ctx)
    ctx.register_hook("pre_llm_call", nudge_uncertainty)
