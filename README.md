# mtp-reflex

Turn Radiance's MTP draft-acceptance into an **epistemic reflex**: when the
drafter stops matching the target, the model is guessing more than it knows —
and the agent gets nudged to reach for the web instead of trusting memory.

> "The lower the acceptance, the more the model should be nudged to search
> the web." — and the acceptance number is *already computed* by Radiance.
> This plugin just reads it and acts.

## The problem it solves

Small models don't know when they don't know. They confabulate smoothly
instead of flagging the gap. The meta-cognition isn't missing from the
*architecture* — it's missing from the *surfacing*. MTP acceptance gives us a
concrete, already-computed proxy for "how sure is the model right now":

- **High acceptance** → the continuation is predictable → the model knows this.
- **Low acceptance** → the drafter keeps missing → the model is uncertain.

So speed/acceptance *is* the confidence report. Wire it to an action and even a
small model gets epistemic humility for free — not by being self-aware, but by
having the system watch the number and intervene.

## Architecture

```
┌─────────────┐   GET /stats    ┌──────────────────┐   pre_llm_call    ┌─────────┐
│  Radiance   │ ───────────────▶│   mtp-reflex     │ ────────────────▶ │ Hermes  │
│  :8080      │  draft_accept   │   (Hermes plugin) │  {"context": ...} │  agent  │
│  (WebUI src)│                 │  rolling window   │                   │  acts:  │
└─────────────┘                 │  threshold gate   │                   │ websearch│
                                └──────────────────┘                   └─────────┘
```

- **Radiance** stays dumb: it already exposes `draft_accept` in `/stats`
  (the same endpoint its WebUI/applet polls). No Radiance changes needed.
- **The plugin** polls that endpoint, smooths the signal over a small rolling
  window, and when the mean drops below a threshold, injects a system-level
  note into the turn.
- **Hermes (the agent)** receives the note and decides — typically: search the
  web for factual claims this turn instead of answering from memory.

The plugin is a *reflex*, not a decision-maker. It surfaces the signal; the
agent acts on it. That keeps the plugin trivial and the behaviour tunable.

## Why it survives Radiance updates

Nothing is hardcoded into Radiance's internals. The plugin points at a stable
surface — the `/stats` endpoint — and **both the URL and the JSON field are
config**:

| If Radiance changes...        | You change...                          | Code? |
|-------------------------------|----------------------------------------|-------|
| endpoint path / port          | `endpoint` config                       | no    |
| `draft_accept` renamed        | `field` config (dotted path supported)  | no    |
| field moved under a subtree   | `field: speculation.draft_accept`       | no    |
| sensitivity / wording         | `threshold` / `nudge_template` config   | no    |

So a Radiance upgrade that renames or relocates the metric is a one-line
config edit, never a plugin rewrite.

## Live evidence (confirmed 2026-12-14)

`GET http://radiance:8080/stats` returns, among others:

```json
{
  "model": "qwen4",
  "decode_tps": 146.8,
  "prefill_tps": 485.1,
  "draft_accept": 0.6036,        // ← the signal, 0..1
  "draft_positions": [ ... ]     // per-position acceptance (future: tiered)
}
```

`GET /server_info` → `engine.speculation = { enabled: true, drafter: "mtp",
kind: "serial", depth: 7 }`. MTP is active; the signal is meaningful today.

## Config schema

| Key              | Default                        | Meaning |
|------------------|--------------------------------|---------|
| `endpoint`       | `http://127.0.0.1:8080/stats`  | Radiance stats endpoint (WebUI's data source). Host reach = published port; `radiance:8080` only resolves inside Docker. |
| `field`          | `draft_accept`                 | Dotted JSON path to the acceptance rate (0..1) |
| `in_flight_field`| `in_flight`                    | Dotted JSON path to the in-flight request count |
| `max_in_flight`  | `1`                            | Stay silent above this many concurrent requests |
| `threshold`      | `0.5`                          | Mean acceptance below this → nudge |
| `window`         | `5`                            | Rolling samples to smooth the signal |
| `min_samples`    | `2`                            | Samples required before first nudge (no cold-start false positives) |
| `poll_timeout_s` | `2.0`                          | HTTP timeout |
| `cache_ttl_s`    | `5.0`                          | Re-poll at most once per N seconds (avoids spamming /stats in tool loops) |
| `nudge_template` | see `plugin.yaml`              | Injected text; `{acceptance}` and `{threshold}` are formatted in |

## The hook contract

Mirrors `nowstamp` exactly (the canonical per-turn injector):

- `plugin.yaml` declares `provides_hooks: [pre_llm_call]` + `config_schema`.
- `register(ctx)` loads config via `ctx.get_config` and calls
  `ctx.register_hook("pre_llm_call", nudge_uncertainty)`.
- `nudge_uncertainty(session_id=None, task_id=None, **kwargs)` returns
  `{"context": "..."}` when it wants to inject, or `None` otherwise.

The injected text lands in the turn as a bracketed system note — the
"system noticed uncertainty" framing, not a command from you.

## Install

```sh
# from the working folder
cp -r /run/media/nerdrx/Lex/Hermes/mtp-reflex ~/.hermes/plugins/mtp-reflex
hermes plugins validate ~/.hermes/plugins/mtp-reflex
# then enable + restart the session so the hook activates
hermes plugins enable mtp-reflex
```

Tune via `hermes config set plugins.mtp-reflex.threshold 0.55` (or whatever
the plugin's config gate is), or edit `plugin.yaml` defaults.

## Caveats & future extensions

- **The signal is engine-global, not per-response.** `draft_accept` reflects
  Radiance's recent decoding across *all* concurrent requests. The in-flight
  gate handles the common case: with more than `max_in_flight` requests running
  the plugin stays silent and skips those samples, so only clean single-request
  signal accumulates. *Future:* scope per-session or read the current request's
  draft stats for truly per-response confidence.
- **Acceptance ≠ correctness.** A confident-but-wrong model still accepts its
  own drafts. This catches "I'm unsure," not "I'm unsure *and* wrong." Good
  enough as a search trigger; not a truth oracle.
- **Tiered nudges.** `draft_positions` gives per-position acceptance — a
  future version could escalate (soft nudge → hard "verify before asserting")
  or react to *which* positions are failing.
- **Adaptive depth tie-in.** Low acceptance could also feed back into Radiance
  as a signal to drop draft depth (the "cap 4 beats cap 7" lesson) — closing
  the loop between confidence and speculation budget.
