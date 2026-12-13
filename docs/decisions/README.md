# Decisions

Architecture Decision Records (half a page each) and the open decisions that need the project owner's input. Create a new ADR with the `/new-adr` skill; copy [ADR-000-template.md](ADR-000-template.md). Never rewrite an accepted ADR; supersede it with a new one.

## ADR index

| ADR | Title | Status |
| --- | --- | --- |
| [ADR-001](ADR-001-single-uvicorn-worker.md) | One uvicorn worker | Accepted |
| [ADR-002](ADR-002-ollama-on-host.md) | Ollama on the Windows host, everything else in Compose | Superseded by ADR-016 |
| [ADR-003](ADR-003-no-celery.md) | No Celery: in-process batch writer + scheduler container | Accepted |
| [ADR-004](ADR-004-single-turn-caching-only.md) | Cache single-turn requests only | Accepted |
| [ADR-005](ADR-005-never-cache-pii.md) | Never cache PII requests | Accepted |
| [ADR-006](ADR-006-redis-degraded-mode.md) | Redis failure means degraded mode | Accepted |
| [ADR-007](ADR-007-similarity-threshold.md) | Similarity threshold choice: keep 0.90, guard on, verifier off | Accepted |
| [ADR-008](ADR-008-qdrant-over-pgvector.md) | Qdrant over pgvector | Accepted |
| [ADR-009](ADR-009-immediate-tenant-state.md) | Tenant status and policy take effect on the next request | Accepted |
| [ADR-010](ADR-010-pii-queue-shedding.md) | Bound the PII scan queue and shed overflow as overload | Accepted |
| [ADR-011](ADR-011-structured-pii-only.md) | Treat only structured PII as PII | Accepted |
| [ADR-012](ADR-012-tokenizer-only-pii-scan.md) | Scan for PII without spaCy's neural components; NER moves to the mismatch guard | Accepted |
| [ADR-013](ADR-013-per-tenant-pii-queue-share.md) | Give each tenant at most half the PII scan queue | Accepted |
| [ADR-014](ADR-014-cache-key-nfc-all-messages.md) | Cache keys use NFC and hash every message with its role | Accepted |
| [ADR-015](ADR-015-l2-budget-startup-and-ner.md) | The L2 verifier gets its own deadline; L2 starts off on failure; NER from a second SPACY_MODEL copy | Accepted |
| [ADR-016](ADR-016-ollama-and-docker-in-wsl2.md) | Ollama and Docker Engine inside WSL2, CPU only | Accepted |
| [ADR-017](ADR-017-auth-cache-serve-stale.md) | Auth cache serves stale entries while Postgres is down | Accepted |
| [ADR-018](ADR-018-refuse-before-auth-when-queue-full.md) | Refuse chat requests before authentication while the admission queue is full | Accepted |
| [ADR-019](ADR-019-per-tenant-admission-share.md) | Give each tenant at most half the model queue | Proposed |
| [ADR-020](ADR-020-shorter-model-queue.md) | Shorter model queue (MAX_QUEUE 2, QUEUE_TIMEOUT_S 6); refuse before auth only under sustained overload | Accepted |

Other choices fixed by the plan and documented in place rather than as ADRs: model assignments ([tech-stack.md](../tech-stack.md)), cache key includes sampling parameters ([design.md §4](../design.md#4-cache-keys)), Cloudflare Tunnel for edge/TLS ([deployment.md](../deployment.md)), Grafana before a custom UI ([roadmap.md](../roadmap.md)). Promote any of them to an ADR if it is ever challenged.

## Open decisions

Each has a working assumption so work is not blocked. Answering one may change the docs listed.

| ID | Decision needed | Working assumption | Docs affected |
| --- | --- | --- | --- |
| OD-1 | The plan's decision table says "Grafana in MVP, Next.js UI in V1", but its roadmap puts Grafana in Phase 7 (V1) and Next.js in Phase 11 (V1.1). Which is right? | Follow the roadmap (DA-1) | roadmap, PRD, requirements, tasks |
| OD-2 | Policy TTLs: one `cache_ttl_seconds` (86400) or separate L1 (1 h) and L2 (24 h) TTLs as the plan's defaults imply? | Two columns: `exact_ttl_seconds` 3600, `semantic_ttl_seconds` 86400 (DA-2) | database, design |
| OD-3 | Default output mode for new tenants: `streaming` (post-hoc checks) or `buffered` (strict, slower first token)? | `streaming` (DA-3) | database, design, api |
| OD-4 | Public or private GitHub repo? | Public (DA-4); private changes CI minutes and GHCR cost | deployment, security |
| OD-5 | Claim support for local PII formats (e.g. Pakistani phone numbers, CNIC) with custom recognizers and tests? | No; English defaults only | security, design, tasks (T3) |
| OD-6 | Buy a domain (~$10–12/yr) or use quick tunnels with changing URLs? | Quick tunnel until v1.0.0 | deployment |
| OD-7 | Always-on public endpoint, or recorded demo with on-demand runs? | On-demand runs + recorded demo | PRD DoD, deployment |
| OD-9 | Where do nightly backups go (same disk is not a real backup)? | Separate Windows drive or cloud folder, path TBD | runbook |
| OD-10 | Repository license (public repo)? | MIT | README |
| OD-13 | `L2_TIMEOUT_MS` (250 ms): in T8.4, 28% of L2 lookups exceeded it (embedding alone p95 232 ms), cutting L2 hits to 21/62 paraphrases against ~39 predicted. Raise it? | Keep 250 ms until a comparison run (e.g. `L2_TIMEOUT_MS=600`, `latency_bench.py --out`) on a machine that is not swapping; the T8.4 attempt was spoiled by memory pressure (owner, 2026-12-13) | ADR-015 (would amend), design, failure-modes FM-9 |
| OD-12 | A stuck-PII-worker threshold independent of the queue wait (raised in T3.8)? | No: the queue-wait bound and shedding of ADR-010 stand alone | ADR-010 (would amend), failure-modes |

## Decided

Open decisions the owner has answered, with where the answer now lives.

| # | Question | Decision | Recorded in |
| --- | --- | --- | --- |
| (T8.5) | Default similarity threshold: the sweep rule's 0.88 or keep 0.90 for margin? | Keep 0.90 (owner, 2026-12-13): near-miss wrong hits 1.1% against 1.7% at 0.88, 0.87 already over 2%; no migration | ADR-007 |
| OD-11 | Auth cache during a Postgres outage (raised in T7.8): entries expired 300 s after fill even while in use, so every key got 503 within 5 minutes of an outage | Serve stale while Postgres is down (owner, 2026-12-12): fresh 300 s, kept 1 h, compare-and-set write-back | [ADR-017](ADR-017-auth-cache-serve-stale.md), failure-modes FM-3, database.md, runbook section 4 |
| OD-8 | Alert channel: email or Discord webhook? | Discord webhook (owner, 2026-12-12), as provisioned in T7.5; `ALERT_DISCORD_WEBHOOK_URL` in `.env` | deployment.md section 5, runbook section 3, design.md section 9 |
| (T4.2) | Unset `temperature`: cache-ineligible, or should the gateway pin one for cacheable requests? | Confirmed ineligible, never cached (owner, 2026-12-12): Ollama samples at its own default (~0.8), so the answer is not reproducible; the gateway does not invent a temperature | design.md section 4 (eligibility, `temperature` rule) |
| (T3.8) | The documented 256 KB request body cap (413) was not enforced: add a task or mark it planned? | Enforce it (owner, 2026-12-12): `api/body_limit.py`, every route that reads a body | api.md section 1, design.md step 1, security.md |
