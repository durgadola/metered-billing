# Metered API Billing

A SaaS metering and billing system: ingest usage events, aggregate into time windows, generate tiered invoices, with customer and ops dashboards.

## Quick Start (Docker)

```bash
docker compose up
```

- **Backend API**: http://localhost:8000
- **Frontend**: http://localhost:5173

The backend auto-runs migrations and seeds demo data on first start.

## Quick Start (Local Dev)

### Backend

```bash
cd backend
pip install -r requirements.txt

# Copy and edit env
cp .env.example .env

python manage.py migrate
python manage.py seed        # creates demo customers + data
python manage.py runserver
```

### Frontend

```bash
cd frontend
npm install
npm run dev
```

Open http://localhost:5173

## Using the App

After seeding, the console prints API keys like:
```
billing@acme.com: sk_live_abc123...
Ops token: ops-dev-token-change-me
```

**Customer Portal** — paste an API key, click Load  
**Ops Console** — paste the ops token (`ops-dev-token-change-me`), click Load

## Running Background Jobs Manually

```bash
# Aggregate usage events → windows
python manage.py run_jobs aggregate

# Generate invoices for last month
python manage.py run_jobs invoice

# Both
python manage.py run_jobs all
```

## Running Tests

```bash
cd backend
python manage.py test core --verbosity=2
```

Covers: idempotency, tenant isolation, tiered pricing math, webhook replay, audit log immutability, API key storage.

## Simulating a Payment Webhook

```bash
# Get an invoice ID from the ops console, then:
INVOICE_ID="your-invoice-uuid"
WEBHOOK_SECRET="change-me-webhook-secret"
PAYLOAD='{"type":"payment.succeeded","invoice_id":"'$INVOICE_ID'","payment_ref":"pay_test123"}'
DELIVERY_ID=$(python -c "import uuid; print(uuid.uuid4())")
SIG=$(echo -n "$PAYLOAD" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" | awk '{print "sha256="$2}')

curl -X POST http://localhost:8000/webhooks/payments \
  -H "Content-Type: application/json" \
  -H "X-Signature: $SIG" \
  -H "X-Delivery-ID: $DELIVERY_ID" \
  -d "$PAYLOAD"
```

## API Reference

### Customer Endpoints (Bearer: sk_live_...)

| Method | Path | Description |
|--------|------|-------------|
| POST | /v1/events | Ingest usage events (batched, idempotent) |
| GET | /v1/usage | Aggregated usage windows |
| GET | /v1/usage/events | Raw events |
| GET | /v1/invoices | List invoices |
| GET | /v1/invoices/{id} | Invoice detail with line items |

### Ops Endpoints (Bearer: ops-token)

| Method | Path | Description |
|--------|------|-------------|
| GET | /ops/customers | List customers |
| GET | /ops/customers/{id} | Customer detail + anomaly |
| POST | /ops/customers/{id}/credits | Issue credit (idempotent) |
| GET | /ops/customers/{id}/audit | Audit log |
| PATCH | /ops/invoices/{inv_id}/line-items/{li_id} | Override line item |

### Webhooks

| Method | Path | Description |
|--------|------|-------------|
| POST | /webhooks/payments | Payment processor webhook (HMAC signed) |

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| DJANGO_SECRET_KEY | dev-secret | Django secret key |
| API_KEY_SECRET | dev-api-key-secret | HMAC secret for API key hashing |
| WEBHOOK_SECRET | dev-webhook-secret | Webhook signature verification |
| OPS_TOKEN | dev-ops-token | Static ops bearer token |
| DB_PATH | ./db.sqlite3 | SQLite database path |
| DEBUG | true | Django debug mode |

**Never commit real secrets. All defaults are for local dev only.**

## Architecture

```
POST /v1/events → UsageEvent (append-only, unique request_id)
                      ↓ [cron every 15min]
              UsageWindow (customer × hour, recomputable)
                      ↓ [cron monthly]
            Invoice + LineItems (immutable once issued)
                      ↑
        /webhooks/payments marks Invoice.status = paid
```

See [DESIGN.md](DESIGN.md) for full design rationale.
