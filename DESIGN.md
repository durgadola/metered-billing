# Metered API Billing — Design Document

## 1. Data Model

### Core Schema

```
Customer(id UUID PK, name, email UNIQUE, is_active, created_at)
ApiKey(id UUID PK, customer FK, name, key_prefix[8], key_hash[64], revoked_at)
PricePlan(id UUID PK, name, description)
PriceTier(id PK, plan FK, units_from, units_to nullable, rate_millicents_per_unit)
CustomerPlan(customer FK, plan FK, effective_from, effective_to nullable)

UsageEvent(request_id UNIQUE, customer FK, api_key FK, endpoint,
           units, event_timestamp, received_at, window_hour)
UsageWindow(customer FK + window_hour UNIQUE, total_units, event_count, status, aggregated_at)

Invoice(id UUID PK, customer FK, period_start, period_end, status,
        total_millicents, credits_millicents, issued_at, paid_at,
        payment_ref, idempotency_key UNIQUE)
InvoiceLineItem(id UUID PK, invoice FK, description, units,
                rate_millicents_per_unit, amount_millicents,
                override_amount_millicents nullable, is_overridden)
Credit(id UUID PK, customer FK, invoice FK nullable, amount_millicents,
       reason, issued_by, idempotency_key UNIQUE)
AuditLog(id UUID PK, action, actor, customer FK, object_type, object_id,
         before_value JSON, after_value JSON, reason, created_at)
WebhookDelivery(delivery_id UNIQUE, payload_hash, processed_at, result)
JobLock(job_name UNIQUE, locked_by, locked_at, expires_at)
```

**Money**: All amounts in integer millicents (1 USD = 100,000 mc). This gives 5 decimal places of precision on dollar amounts, enough for $0.00001/unit rates. No floats anywhere in the billing path.

**Indexes**:
- `UsageEvent(customer, event_timestamp)` — customer usage range queries
- `UsageEvent(window_hour)` — aggregation job scans by hour
- `UsageEvent(request_id)` — unique, idempotency lookup
- `UsageWindow(customer, window_hour)` — UNIQUE for upsert
- `UsageWindow(status, window_hour)` — finalization queries
- `Invoice(customer, period_start)` — listing invoices per customer
- `ApiKey(key_prefix)` — fast lookup by prefix before hash verify

**At 10× load (50k customers, 5B events/month)**:
- Partition `UsageEvent` by month or by `(customer_id % N)` range. SQLite would need to migrate to PostgreSQL with declarative partitioning.
- Add composite index `UsageEvent(customer, window_hour)` to replace the aggregation full-scan.
- Consider archiving events older than 13 months to cold storage; windows are the source of truth post-finalization.

**At 100×**:
- Separate write DB from read replica for customer-facing usage queries.
- Shard `UsageEvent` by `customer_id` hash across multiple Postgres instances.
- Write events to a time-series store (TimescaleDB or ClickHouse) and aggregate there; the relational DB becomes the billing record only.

---

## 2. Idempotency & Concurrency

### Event Ingestion

Each event carries a globally unique `request_id`. The DB has `UNIQUE(request_id)` on `UsageEvent`. On duplicate, we catch `IntegrityError` and return status `duplicate` — the caller knows the event was accepted without double-counting. Concurrent ingestion of the same `request_id` races to the unique constraint; exactly one wins, the others get a constraint violation caught as a duplicate.

### Aggregation Job

The aggregator uses `update_or_create(customer_id, window_hour, defaults=...)`. SQLite serializes this under its WAL mode. Running the aggregator twice produces the same result: the second run overwrites with identical totals (since `UsageEvent` is append-only). We skip finalized windows — those are frozen.

The `JobLock` table prevents two aggregation processes from running simultaneously. A lock row has an `expires_at`; we clean up expired locks before acquiring. If the job crashes, the lock auto-expires.

### Invoice Generation

The invoice has a `idempotency_key = "invoice-{customer_id}-{period_start}"`. If the job runs twice (e.g., crash mid-run), the second attempt hits the unique constraint on `idempotency_key` and skips. The windows for that period are marked `finalized` in the same transaction, so no re-aggregation can touch them.

### Credit Issuance

The `/ops/.../credits` endpoint requires an `idempotency_key` in the request body. We check for an existing credit with that key before inserting. Double-clicks from the UI send the same key → idempotent 200 response with the existing credit. The UI generates a key as `credit-{timestamp}-{random}` and sends it once per form submission.

### Webhook

`WebhookDelivery` stores `delivery_id → result`. On receipt, we check for an existing delivery and return the cached result immediately if found. The payment transition only runs if the invoice is in `issued` state (state machine guard). A race between two concurrent deliveries is resolved by the `UNIQUE(delivery_id)` constraint — the slower one gets an `IntegrityError` we catch and swallow.

---

## 3. Aggregation Pipeline

```
UsageEvent (immutable, append-only)
    ↓  [aggregator job, every 15 min]
UsageWindow (customer × hour, mutable until finalized)
    ↓  [invoice job, monthly]
Invoice + InvoiceLineItems (immutable once issued)
```

**State**: Raw events are the source of truth while windows are open. Windows are the source of truth after finalization. Invoices are immutable once issued.

**Recomputable vs immutable**: Windows are recomputable from events at any time (before finalization). Line items are derived at invoice generation and intentionally frozen — we record the snapshot of usage and pricing at billing time, not a live view.

**Late-arriving events**: This is explicitly not a full reconciliation system, but the design handles it cleanly:

- **Before window finalization**: The aggregator runs every 15 minutes and covers a rolling window (2+ hours back). A late event arriving within 2 hours is automatically picked up on the next aggregation run. `window_hour` is computed from `event_timestamp`, so late events go into the correct hour bucket.

- **After window finalization / before invoice issue**: We finalize windows when running the invoice job. If events arrive after finalization but before invoice generation, they would be missed. Mitigation: run finalization as part of the invoice job, and set a policy (e.g., events more than 24h late are logged as `late_event` and queued for manual review or a credit adjustment.

- **After invoice issue**: Invoice line items are snapshots. Late events cannot retroactively change an issued invoice. Instead, we credit the customer for the difference in the next billing cycle, or ops issues a manual credit. The `AuditLog` records the reconciliation action. This is the standard approach for contractual SaaS billing.

**Drift detection**: To verify windows match events, run periodically:
```sql
SELECT customer_id, window_hour,
       w.total_units as window_total,
       SUM(e.units) as event_total
FROM usagewindow w
JOIN usageevent e USING (customer_id, window_hour)
GROUP BY 1, 2
HAVING w.total_units != SUM(e.units)
```
Any drift triggers a re-aggregation alert.

---

## 4. Failure Modes

### 1. SQLite write serialization at peak ingestion *(breaks first — scales with a known fix)*
**What breaks**: SQLite allows only one writer at a time. At 200 events/sec sustained, batching (1000 events/POST) keeps this manageable. At the 2,000/sec peak, write latency exceeds 500ms and requests time out. At 500M events/month (~190/sec average), the `UsageEvent` table hits ~50GB in 12 months with indexes — still within SQLite range but query times degrade.

**Fix**: Enable WAL mode (already configured). Short-term: enforce batching (up to 1000 events/POST). Medium-term: migrate to PostgreSQL with connection pooling (PgBouncer) — same Django ORM, change one settings line, `pg_dump` the data. Long-term: write events to a queue table and drain with a dedicated writer process, keeping the HTTP layer non-blocking.

### 2. Invoice job crashes mid-run *(breaks with a known fix)*
**What breaks**: Some customers get invoices, others don't. The job holds a `JobLock` that expires after 600s.

**Fix**: Each invoice is independently idempotent (unique `idempotency_key`). Rerunning the job only generates invoices for customers that weren't invoiced yet. Observe: add a post-run check that verifies all active customers have an invoice for the period; alert if any are missing.

### 3. Aggregator skipping late events *(won't scale without explicit late-event policy)*
**What breaks**: If an event arrives after its window is finalized, it's silently excluded from the invoice. At 500M events/month with distributed senders, late arrivals are not rare — network partitions and client retries mean ~0.1-1% of events could be late.

**Fix**: Add a `late_event` flag on `UsageEvent` when `received_at - event_timestamp > threshold`. Surface these in the ops console. Run a monthly reconciliation report comparing window totals vs event totals per customer, and automatically issue credits for the difference.

---

## 5. Threat Model

### Hostile Customer

**Worst case**: A customer guesses another customer's invoice UUID and calls `GET /v1/invoices/{id}`. All UUIDs are v4 (122 bits of entropy) — brute force is infeasible. But the real defense is structural: every customer-facing model (`UsageEvent`, `UsageWindow`, `Invoice`) carries a `ScopedMixin` that exposes a `.scoped(request)` classmethod. This returns a queryset pre-filtered to `customer=request.user`. Views call `Invoice.scoped(request).get(id=invoice_id)` — not `Invoice.objects.get(id=invoice_id)`. A view author cannot accidentally bypass this without explicitly calling `.objects`, which a code review would catch. If a filter were somehow missed, the result would be a 404 (wrong customer), not a data leak, because the queryset starts from the customer's own rows.

**API key leakage**: Keys are HMAC-SHA256'd before storage. Even with full DB read access, an attacker cannot recover the raw key. The prefix is stored for display only; the hash is the secret. Keys can be revoked immediately by setting `revoked_at`.

**Replay attack on events**: Each event has a unique `request_id`. Replaying the same event is a no-op (returns `duplicate`). An attacker cannot inflate their usage by replaying events — they can only send events for their own customer, and duplicates are ignored.

### Hostile Internal User (Ops)

**Worst case**: An ops user issues a large fraudulent credit to themselves (if they're also a customer), or suppresses an invoice by overriding all line items to $0.

**Stops them**: Every credit issuance and line item override writes an immutable `AuditLog` row with actor, before/after values, and reason. The AuditLog `save()` raises `ValueError` if called with an existing PK, and `delete()` always raises `ValueError` — these code paths are impossible through normal Django ORM usage. An ops user cannot delete or update an audit row through the application. Periodic export of audit logs to an append-only external store (S3 with object lock) provides additional tamper resistance.

**Credit double-click**: The idempotency key on credits prevents accidental double-issuance. Intentional double-issuance with two different idempotency keys would appear in the audit log.

### Compromised Webhook Source

**Worst case**: Attacker crafts a fake `payment.succeeded` event to mark an invoice paid without actual payment.

**Stops them**: The webhook endpoint verifies HMAC-SHA256 of the request body against `WEBHOOK_SECRET` (loaded from environment, not stored in code). The secret is never logged or exposed. Constant-time comparison (`hmac.compare_digest`) prevents timing attacks. A replay of a genuine webhook is idempotent: `WebhookDelivery` records each `delivery_id`, and re-delivery returns the cached result without re-processing.

An attacker without the secret cannot forge a valid signature. An attacker who intercepts a genuine webhook can replay it — but `delivery_id` replay protection means no double effect.

---

## 6. Trade-offs

### Trade-off 1: SQLite instead of PostgreSQL

**Chosen**: SQLite with WAL mode for simplicity and zero-dependency local setup.

**Alternative rejected**: PostgreSQL. Postgres gives true concurrent writes, advisory locks, and `SELECT FOR UPDATE` semantics that make the aggregation and invoice jobs safer under concurrent execution. It also has declarative table partitioning for the event table.

**Why SQLite here**: The brief asks to "design for 5k customers, 200 events/sec" but explicitly says "you do not need to implement distributed infrastructure." SQLite with WAL handles ~500 writes/sec on modern hardware. The migration path to Postgres is well-defined: same Django ORM, same schema, change `ENGINE` in settings. I document where it breaks first (concurrent writes) so the reader can evaluate the trade-off honestly.

### Trade-off 2: Cursor pagination vs. offset pagination

**Chosen**: Cursor-based pagination (`CursorPagination` from DRF) on all list endpoints — usage windows, raw events, invoices.

**Alternative rejected**: Offset pagination (`?page=2&page_size=50`). Offset is simpler to implement and easier to link to ("go to page 5"), but it has two problems specific to this system: (1) it drifts — if new events arrive between page 1 and page 2 requests, offset pagination returns duplicates or skips rows; (2) it requires a `COUNT(*)` to know total pages, which is expensive on a large `UsageEvent` table. Cursor pagination is stable (uses an ordered opaque cursor) and O(1) to advance.

**The cost**: No "jump to page N" or total count. For billing usage history, sequential scrolling is the expected access pattern, so this is an acceptable trade-off.

### Trade-off 3: Aggregator as cron job vs. streaming aggregation

**Chosen**: Periodic cron aggregator (every 15 minutes via `manage.py run_jobs aggregate`) that re-aggregates the rolling 2-hour window.

**Alternative rejected**: Event-driven streaming aggregation (e.g., Celery task per event, or a Kafka consumer). Streaming gives lower latency and handles late events more naturally. But it adds significant operational complexity (Celery + broker, or Kafka), makes idempotency harder (each message needs exactly-once semantics at the consumer level), and the brief says monthly invoicing — 15-minute aggregation windows are more than adequate.

**The cost**: Events older than the aggregation window at the time of finalization may be missed. This is explicitly called out in the late-event handling section.

---

## 7. What I Didn't Build and Would Build Next

**Not built**: customer self-registration, email on invoice issue, API key rotation UI, MFA for ops, webhook retry queue, Celery Beat scheduler, usage threshold alerts.

**Would build next**:
1. **Celery Beat scheduler** — job logic is already idempotent; this is just wiring.
2. **Reconciliation report** — monthly diff of raw event totals vs. finalized window totals, automatic credit for late events.
3. **Observability** — structured JSON logging, Prometheus metrics for ingestion rate/aggregation lag. Alert on: lag > 30min, anomaly flags, invoice variance > 5% MoM.
4. **PostgreSQL migration** — one settings line change when SQLite becomes the bottleneck.


---

## 8. Operational Runbook

### How ops debugs a wrong invoice

1. **Identify the invoice**: `GET /ops/customers/{id}` returns all invoices with line items.
2. **Check the audit log**: `GET /ops/customers/{id}/audit` shows every credit, override, and payment event with before/after values.
3. **Reconcile against raw events**: Query `UsageWindow` for the billing period and sum `total_units`. Compare to `Invoice.total_units` on the line items. If they differ, a late event arrived after finalization — credit the customer for the delta.
4. **Check for duplicate billing**: `UsageEvent.request_id` is unique — no event can appear twice. Confirm no window was double-counted by summing events directly: `SELECT SUM(units) FROM core_usageevent WHERE customer_id=? AND window_hour BETWEEN ? AND ?`.
5. **Issue correction**: Use `POST /ops/customers/{id}/credits` (with reason and audit trail) or `PATCH /ops/invoices/{id}/line-items/{li_id}` for a line-item override. Both are immutably logged.

### Migration story (SQLite → PostgreSQL)

When write throughput saturates SQLite (symptom: p99 ingestion latency > 500ms):

1. Switch `DATABASES` engine to `django.db.backends.postgresql`, point at a Postgres instance.
2. Run `python manage.py migrate` — the schema is identical; Django ORM handles the DDL.
3. Migrate existing data: `pg_dump`-equivalent via `python manage.py dumpdata | python manage.py loaddata` for small datasets, or `pgloader` for large ones.
4. Enable `SELECT FOR UPDATE SKIP LOCKED` in the job lock logic (replace the SQLite advisory lock pattern with Postgres row-level locking).
5. Add read replica and point usage-query views at it via Django's `using("replica")`.

### What to alert on

| Signal | Threshold | Action |
|--------|-----------|--------|
| Ingestion error rate | > 1% of batches | Check for malformed events from a specific customer/key |
| Aggregation lag | Last run > 30 min ago | Restart aggregator; check job lock table for stuck lock |
| Invoice missing | Any active customer has no invoice after month close | Re-run `run_jobs invoice`; check logs |
| Anomaly flag | Any customer flagged | Ops review — possible abuse or legitimate traffic spike |
| Window/event drift | Any window where sum(events) ≠ window.total_units | Re-aggregate that window; investigate |
| Payment webhook errors | > 0 in last hour | Check signature secret rotation; contact payment processor |
