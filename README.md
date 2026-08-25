# oatmeal.ai

A web UI for accumulating session notes and summarizing them with Claude.

## Run it

```bash
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

copy .env.example .env        # then put a real key in it
.venv\Scripts\python.exe -m uvicorn main:app --reload
```

Open <http://localhost:8000>. The SQLite file (`notes.db`) is created on first boot.

## Layout

| File | What's in it |
|---|---|
| `main.py` | FastAPI app — JSON API plus the HTML page, one process |
| `db.py` | SQLite schema and queries |
| `llm.py` | Claude call, prompt, output schema, error mapping |
| `templates/index.html`, `static/` | The UI |

## API

```
GET  /api/users
POST /api/users                     {name}          — idempotent on name
GET  /api/sessions?user_id=         — metadata + preview only
POST /api/sessions                  {user_id, title}
GET  /api/sessions/:id              — session + notes + latest summary + is_stale
POST /api/sessions/:id/notes        {text}
POST /api/sessions/:id/summarize
```

## How the data model works

Four tables: `users`, `sessions`, `notes`, `summaries`.

Notes are **append-only child rows** rather than one growing blob, and each
summary records **`covers_through_seq`** — the highest note it saw. Two things
fall out of that:

- **Staleness is computed, not stored.** `max(notes.seq) > covers_through_seq`
  means the displayed summary is out of date, and the UI says so
  ("Covers 12 of 15 notes — 3 new"). A stored flag would go wrong the moment a
  note landed.
- **Incremental summarization is already addressable.**
  `db.session_text(session_id, after_seq=N)` returns just the uncovered tail,
  and `llm.summarize(text, previous_summary=...)` folds it into a prior summary.
  Neither is wired to the UI yet.

`summaries.body_json` holds the full structured response alongside the prose in
`body_text`. The model is *already* asked for a schema — `summary`, `key_points`,
`decisions`, `action_items`, `open_questions` — and the UI simply renders the
prose field. Turning on structured display is a frontend change, not a model or
migration change.

`sessions.user_id` exists from day one, so scoping sessions to a user is a
`WHERE` clause (`db.list_sessions(user_id)` already does it).

## Edge cases and how they're handled

| Case | Behavior |
|---|---|
| Summarize an empty session | 400 before any API call — an empty session would otherwise be a paid request with no content |
| Oversized paste | Note over 100k chars → 413; session over 400k chars → 413, both with the actual number in the message |
| Double-clicked Summarize | In-flight set in the server process → 409. Per-process, which holds because we run one process; multi-instance would need a DB lock |
| LLM timeout / 429 / 5xx | Mapped to a distinct status with a retryable-or-not message. No summary row is written until a valid response exists, so notes and any prior summary are untouched |
| Summary goes stale | Computed and shown in both the list and the detail view |
| Ambiguous timestamps | All three are shown and labelled: started / last note / last summarized. The list sorts by last activity |
| XSS from pasted notes | All note text reaches the DOM via `textContent`. No `innerHTML` anywhere |
| Unbounded list payload | The list endpoint returns metadata and a 140-char preview, never full note text |

---

## Not burning tokens

The failure mode this defends against: a user adds a one-character note, clicks
Summarize, and the server re-sends the entire transcript for an answer that
barely changed. Four layers, cheapest first — the first two are where nearly
all the saving is.

**1. No-op guard.** If `max(notes.seq) == covers_through_seq`, the stored
summary already covers every note. Serve it from disk and make **zero API
calls**. This is what turns repeated Summarize clicking from linear-in-
transcript-size into free. It's about five lines, because `covers_through_seq`
was already there.

**2. Minimum-delta threshold.** There is new material, but under
`llm.MIN_NEW_CHARS` (80) of it — not worth re-reading the session for. Returns
409 with the actual count. A *first* summary is exempt, however short: the
threshold is about re-summarizing, not about refusing to start.

**3. Prompt caching.** For summarizes that genuinely should run, the
already-covered notes are sent as a separate content block carrying
`cache_control: ephemeral`. That prefix is byte-stable across calls, so
subsequent requests read it at ~0.1x input price instead of reprocessing it.
Two details this depends on:

- The stable prefix must come **first**. `previous_summary` is deliberately
  placed *after* the notes rather than in its natural spot at the top — it
  changes every call and would invalidate everything downstream.
- Below `MIN_CACHEABLE_CHARS` (~2,500, tracking the 512-token model minimum) a
  breakpoint silently does nothing, so none is emitted.

`response.usage` is returned to the client and rendered under the summary. If
`cache_read_input_tokens` stays at 0 across repeated summarizes on one session,
the prefix is being invalidated somewhere — that's the signal to look for.

**4. Model choice — the biggest single lever, and your call.** `claude-opus-5`
is $5/$25 per MTok; `claude-haiku-4-5` is $1/$5. Summarizing notes is not a
reasoning-heavy task, so Haiku is plausibly fine and 5x cheaper. One env var:
`ANTHROPIC_MODEL=claude-haiku-4-5`. Try it against real notes before committing
— it's a quality tradeoff, not a free win. The call already runs at
`effort: "low"` for the same reason.

Beyond these: folding (below) cuts the *input* per legitimate call, and
`max_tokens` bounds the worst case on output, which is billed at 5x input.

---

## Stretch goal 2 — why incremental?

The stretch goal is *"re-summarize automatically as more text arrives."* That
phrasing bundles two separable things, and the distinction is what decides how
much work this actually is:

**(a) Auto-triggering — the user-visible feature.** The summary is always
current. No stale banner, no button to remember. This is what a user would
notice.

**(b) Folding — an implementation strategy.** Summarize `previous summary +
only the new notes` instead of re-sending the whole transcript.

**You can ship (a) without (b).** Debounce on inactivity, then re-summarize the
whole session. That delivers the entire user-visible feature, is a few lines on
top of what already exists, and has no accuracy downside. **Do that first.**

### So what does folding actually buy?

**Cost, and it's the real argument.** Full re-summarization on every trigger
re-pays for the entire transcript each time. Over `N` triggers on a session of
length `L`, that's `O(N·L)` input tokens. Folding is `O(L + N·s)` where `s` is
the size of a summary — roughly linear instead of quadratic. Auto-triggering is
exactly what makes `N` large, so the two goals interact: turning on (a) is what
makes (b) worth doing.

**Latency.** A fold sends a small payload, so it returns faster. Only matters
because auto-triggering puts the call in front of a user who is still typing.

**A context ceiling that doesn't exist.** A fold can't outgrow the window by
construction, which is why it's the real fix for the oversized-paste case. But
be honest about the size of this: a day of typed notes is comfortably inside a
1M-token window. For this app the ceiling is theoretical, not binding.

### What folding costs you

- **Drift.** Each fold compresses an already-compressed artifact. Early detail
  decays over many iterations. Mitigation: full re-summarize every *k* folds —
  cheap, because a full pass is affordable at this size anyway.
- **Non-reproducibility.** The result depends on *when* folds happened, not just
  on the notes. Two sessions with identical notes produce different summaries
  depending on debounce timing. The versioned `summaries` rows at least give you
  an audit trail of how you got there.
- **Debounce tuning is fiddly.** Fire on N new notes? T seconds idle? Both? Too
  eager burns money; too lazy isn't "automatic."
- **The concurrency guard stops being theoretical.** An auto-trigger racing a
  manual Summarize click is now a routine event rather than a double-click edge
  case. The existing in-flight guard covers it — but it becomes load-bearing.

### Recommendation

Ship (a) alone, measure the token spend, and add (b) only if the numbers
justify it. If you do add folding, keep a periodic full re-summarize as the
correction. The data model already supports either path, so this stays a
reversible decision.

---

## Known limits

- **There is no authentication.** The user dropdown is scoping, not security —
  `GET /api/sessions/:id` will serve any session to anyone who has the ID. That
  is a consequence of the scope decision, not an oversight.
- **Prompt injection is bounded, not solved.** Notes go in the user turn inside
  `<notes>` delimiters with all instructions in the system prompt. A note that
  reads like a command can still skew a summary; the blast radius is a bad
  summary, not data loss.
- **The concurrency guard is per-process.** Correct for one uvicorn process only.
- **Incremental re-summarization and structured display are not wired up.** The
  data model and the `llm.summarize` signature support both; no UI uses them yet.

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Required. Server-side only; never sent to the browser |
| `ANTHROPIC_MODEL` | `claude-opus-5` | |
| `NOTES_DB` | `notes.db` | |
