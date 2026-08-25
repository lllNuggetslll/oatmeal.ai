# Wheat Research Sprint

**Question:** How should we design a session-notes app -- web UI for typing/pasting notes into an accumulating session, backend storage, and an LLM-powered Summarize action with a session list showing raw text, summary, and timestamps -- so the core requirements ship solidly while leaving a clean path to structured schema output, incremental re-summarization, and per-user session ownership?

**Audience:** engineers

**Constraints:**
- (none specified)

**Done looks like:** Decision-ready brief with evidence

## Claims System

All findings are tracked as typed claims in `claims.json`. Claim types: constraint, factual, estimate, risk, recommendation, feedback. Evidence tiers (low to high): stated, web, documented, tested, production.

## Key Commands

- `wheat init` — bootstrap a research sprint
- `wheat compile` — validate and compile claims
- `wheat status` — sprint health dashboard
- `wheat search <query>` — search claims
- `wheat add-claim` — add a new claim
- `wheat resolve <id>` — resolve a conflicting claim
