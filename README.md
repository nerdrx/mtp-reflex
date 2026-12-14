# mtp-reflex

Turn Radiance's MTP draft-acceptance into an **epistemic reflex**: when the
drafter stops matching the target, the model is guessing more than it knows —
and the agent gets nudged to reach for the web instead of trusting memory.

> "The lower the acceptance, the more the model should be nudged to search the
> web." Radiance already computes the draft-acceptance *counters*; this plugin
> diffs them into a **live, per-turn** confidence signal and acts on it.

## The problem it solves

Small models don't know when they don't know. They confabulate smoothly instead
of flagging the gap. The meta-cognition isn't missing from the *architecture* —
it's missing from the *surfacing*. MTP acceptance gives a concrete proxy for
"how sure is the model right now":

- **High acceptance** → the continuation is predictable → the model knows this.
- **Low acceptance** → the drafter keeps missing → the model is uncertain.

Wire that to an action and even a small model gets epistemic humility for free —
not by being self-aware, but by having the system watch the number and intervene.

## The signal: a live delta, not the frozen average

Radiance exposes **two** acceptance numbers in `/stats`, and only one is useful:

| field | what it is | usable? |
|-------|-----------|---------|
| `draft_accept` | cumulative mean over the whole session (~10⁵ decode steps) | ❌ a single turn barely moves it — reads as frozen |
| `draft_positions[i].{reached,accepted}` | cumulative counters per draft position | ✅ **diff them between polls** |

The plugin stores the previous `draft_positions` snapshot and computes:

```
turn_acceptance = (accepted_now − accepted_prev) / (reached_now − reached_prev)
```

That is the acceptance of the tokens generated *since the last poll* — a real,
responsive, per-turn confidence number.

### What it actually measures (measured live, 2026-12-14)

`qwen4` on Radiance runs a **~0.6 normal**, and per-turn deltas are noisy
(±~0.06 at ~60 reached tokens):

| prompt type | delta acceptance |
|-------------|------------------|
| routine fact ("the capital of France is") | 0.64 |
| weird-creative ("smell of the colour Tuesday") | 0.63 |
| factual-unknown (Faroe Islands population) | 0.72 |
| neologism (invent a word) | 0.58 |
| hard reasoning (bat-and-ball) | 0.67 |

Two honest lessons:

1. **Semantic weirdness ≠ token unpredictability.** Fluent-but-absurd prose is
   still *predictable* to the MTP head, so it stays high-acceptance. The reflex
   catches token-level surprise, not "weird meaning."
2. **0.5 is a "genuine fumble" line.** Most turns sit at 0.58–0.72, so a 0.5
   threshold fires rarely. To make the reflex eager on *moderately* uncertain
   turns, raise `threshold` toward ~0.62–0.65. At 0.5 it only catches real
   stumbles (observed low draws: 0.44–0.49).

## Architecture

```
┌─────────────┐  GET /stats     ┌──────────────────┐   pre_llm_call   ┌─────────┐
│  Radiance   │ ───────────────▶│   mtp-reflex     │ ────────────────▶│ Hermes  │
│  :8080      │ draft_positions │   (Hermes plugin) │  {"context":...} │  agent  │
│  (WebUI src)│  (counters)     │  diff → window    │                  │  acts:  │
└─────────────┘                 │  → threshold gate │                  │ websearch│
                                └──────────────────┘                  └─────────┘
```

- **Radiance** stays dumb: it already exposes `draft_positions` in `/stats`
  (the same endpoint its WebUI/applet polls). No Radiance changes needed.
- **The plugin** polls that endpoint, diffs the counters between turns, smooths
  over a rolling window, and injects a system-level note when the mean sags.
- **Hermes (the agent)** receives the note and decides — typically: search the
  web for factual claims this turn instead of answering from memory.

The plugin is a *reflex*, not a decision-maker. It surfaces the signal; the
agent acts on it.

> **Timing note:** `pre_llm_call` fires *before* a turn generates, so the delta
> sampled on turn N reflects turn N−1. With a rolling window that reads as
> "recent turns were uncertain → stay in verify mode," which is the useful
> signal anyway.

## Why it survives Radiance updates

Nothing is hardcoded into Radiance's internals. The plugin points at a stable
surface — the `/stats` endpoint — and **the URL and the JSON field paths are
config**:

| If Radiance changes...              | You change...                              | Code? |
|-------------------------------------|--------------------------------------------|-------|
| endpoint path / port                | `endpoint` config                          | no    |
| `draft_positions` renamed           | `positions_field` config (dotted path ok)  | no    |
| counters moved under a subtree      | `positions_field: spec.draft_positions`    | no    |
| sensitivity / wording               | `threshold` / `nudge_template` config      | no    |

So a Radiance upgrade that renames or relocates the metric is a one-line
config edit, never a plugin rewrite.

## Config schema

| Key              | Default                        | Meaning |
|------------------|--------------------------------|---------|
| `endpoint`       | `http://127.0.0.1:8080/stats`  | Radiance stats endpoint. Host reach = published port; `radiance:8080` only resolves inside Docker. |
| `positions_field`| `draft_positions`              | Dotted JSON path to the per-position reached/accepted counters (the plugin diffs these) |
| `in_flight_field`| `in_flight`                    | Dotted JSON path to the in-flight request count |
| `max_in_flight`  | `1`                            | Stay silent above this many concurrent requests |
| `threshold`      | `0.5`                          | Mean recent-turn acceptance below this → nudge (raise to ~0.62–0.65 for an eager reflex) |
| `window`         | `5`                            | Rolling samples to smooth the noisy per-turn delta |
| `min_samples`    | `2`                            | Samples required before first nudge (no cold-start false positives) |
| `cooldown`       | `3`                            | Min samples (≈ turns) between nudges — stops a sustained-low stretch from spamming every turn |
| `poll_timeout_s` | `2.0`                          | HTTP timeout |
| `nudge_template` | see `plugin.yaml`              | Injected text; `{acceptance}` and `{threshold}` are formatted in |

## The hook contract

Mirrors `nowstamp` exactly (the canonical per-turn injector):

- `plugin.yaml` declares `provides_hooks: [pre_llm_call]` + `config_schema`.
- `register(ctx)` loads config via `ctx.get_config` and calls
  `ctx.register_hook("pre_llm_call", nudge_uncertainty)`.
- `nudge_uncertainty(session_id=None, task_id=None, **kwargs)` returns
  `{"context": "..."}` when it wants to inject, or `None` otherwise.

## Install

```sh
# symlink the working folder so the git repo IS the install (edits propagate)
ln -s /run/media/nerdrx/Lex/Hermes/mtp-reflex ~/.hermes/plugins/mtp-reflex
hermes plugins validate ~/.hermes/plugins/mtp-reflex
# enable — hooks go live in the running gateway (no restart needed)
hermes plugins enable mtp-reflex
```

Tune via `hermes config set plugins.mtp-reflex.threshold 0.62`, or edit
`plugin.yaml` defaults.

## Caveats & future extensions

- **Noisy at low token counts.** A ~60-token turn gives ±~0.06 of noise. The
  rolling window smooths it, but a single turn is not a reliable trigger —
  sustained uncertainty is. *Future:* weight by `reached`, or use a longer
  baseline window.
- **One-turn lag.** See the timing note. *Future:* a `post_llm_call` hook could
  capture the current turn's delta immediately.
- **Acceptance ≠ correctness.** A confident-but-wrong model still accepts its
  own drafts. This catches "I'm unsure," not "I'm unsure *and* wrong."
- **Concurrent requests contaminate the delta.** The in-flight gate handles it:
  above `max_in_flight` requests the plugin stays silent and skips those
  samples, so only clean single-request signal accumulates.
- **Adaptive depth tie-in.** Low acceptance could feed back into Radiance to
  drop draft depth (the "cap 4 beats cap 7" lesson) — closing the loop between
  confidence and speculation budget. The `draft_positions` per-position data
  (pos 0 ≈ 0.85, collapsing deeper) is exactly what that loop needs.
