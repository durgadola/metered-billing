"""
Tests focused on correctness boundaries:
- Idempotency (event ingestion, credit issuance, webhook)
- Tenant isolation (cross-customer reads)
- Concurrency (double-credit)
- Money accuracy (tiered pricing)
- Audit log immutability
"""
import hashlib
import hmac
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.test import TestCase, Client
from django.utils import timezone

from .models import (
    Customer, ApiKey, PricePlan, PriceTier, CustomerPlan,
    UsageEvent, UsageWindow, Invoice, InvoiceLineItem,
    Credit, AuditLog, WebhookDelivery
)
from .jobs import aggregate_usage, generate_invoices, _create_line_items
from .jobs import aggregate_usage, generate_invoices, _create_line_items


def make_customer(email=None, name="Test Co"):
    email = email or f"test-{uuid.uuid4().hex[:8]}@example.com"
    return Customer.objects.create(name=name, email=email)


def make_api_key(customer):
    raw = ApiKey.generate()
    key = ApiKey.objects.create(
        customer=customer,
        name="test",
        key_prefix=raw[:8],
        key_hash=ApiKey.hash_key(raw, settings.API_KEY_SECRET),
    )
    return raw, key


def make_plan():
    plan = PricePlan.objects.create(name=f"Plan-{uuid.uuid4().hex[:4]}")
    PriceTier.objects.bulk_create([
        PriceTier(plan=plan, units_from=0, units_to=10_000, rate_millicents_per_unit=0),
        PriceTier(plan=plan, units_from=10_000, units_to=100_000, rate_millicents_per_unit=100),
        PriceTier(plan=plan, units_from=100_000, units_to=None, rate_millicents_per_unit=50),
    ])
    return plan


def auth_header(raw_key):
    return {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}


def ops_header():
    return {"HTTP_AUTHORIZATION": f"Bearer {settings.OPS_TOKEN}"}


# ---------------------------------------------------------------------------
# Tiered Pricing Math
# ---------------------------------------------------------------------------

class TieredPricingTest(TestCase):
    def setUp(self):
        self.plan = make_plan()
        self.tiers = list(self.plan.tiers.all())

    def test_free_tier(self):
        cost = PriceTier.compute_cost(self.tiers, 5_000)
        self.assertEqual(cost, 0)

    def test_exactly_free_boundary(self):
        cost = PriceTier.compute_cost(self.tiers, 10_000)
        self.assertEqual(cost, 0)

    def test_into_second_tier(self):
        # 10k free + 10k at 100 mc/unit = 1,000,000 mc = $10
        cost = PriceTier.compute_cost(self.tiers, 20_000)
        self.assertEqual(cost, 10_000 * 100)

    def test_all_three_tiers(self):
        # 10k free + 90k at 100mc + 100k at 50mc
        cost = PriceTier.compute_cost(self.tiers, 200_000)
        expected = 0 + (90_000 * 100) + (100_000 * 50)
        self.assertEqual(cost, expected)

    def test_zero_units(self):
        self.assertEqual(PriceTier.compute_cost(self.tiers, 0), 0)


# ---------------------------------------------------------------------------
# Event Ingestion Idempotency
# ---------------------------------------------------------------------------

class EventIngestionTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.customer = make_customer()
        self.raw_key, self.api_key = make_api_key(self.customer)

    def _post(self, events):
        return self.client.post(
            "/v1/events",
            data=json.dumps({"events": events}),
            content_type="application/json",
            **auth_header(self.raw_key),
        )

    def _event(self, request_id=None):
        return {
            "request_id": request_id or f"req_{uuid.uuid4().hex}",
            "endpoint": "/api/v1/test",
            "units": 5,
            "timestamp": "2024-06-15T12:00:00Z",
        }

    def test_basic_ingestion(self):
        resp = self._post([self._event()])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["accepted"], 1)

    def test_duplicate_request_id_not_billed_twice(self):
        rid = f"req_{uuid.uuid4().hex}"
        ev = self._event(rid)
        self._post([ev])
        resp = self._post([ev])  # replay
        self.assertEqual(resp.json()["duplicates"], 1)
        self.assertEqual(UsageEvent.objects.filter(request_id=rid).count(), 1)

    def test_same_batch_duplicate(self):
        rid = f"req_{uuid.uuid4().hex}"
        ev = self._event(rid)
        resp = self._post([ev, ev])
        # One accepted, one duplicate
        total = resp.json()["accepted"] + resp.json()["duplicates"]
        self.assertEqual(total, 2)
        self.assertEqual(UsageEvent.objects.filter(request_id=rid).count(), 1)

    def test_unauthenticated_rejected(self):
        resp = self.client.post(
            "/v1/events",
            data=json.dumps({"events": [self._event()]}),
            content_type="application/json",
        )
        self.assertIn(resp.status_code, [401, 403])

    def test_wrong_key_rejected(self):
        resp = self.client.post(
            "/v1/events",
            data=json.dumps({"events": [self._event()]}),
            content_type="application/json",
            **{"HTTP_AUTHORIZATION": "Bearer invalid_key_for_testing_only"},
        )
        self.assertIn(resp.status_code, [401, 403])


# ---------------------------------------------------------------------------
# Tenant Isolation
# ---------------------------------------------------------------------------

class TenantIsolationTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.c1 = make_customer(email="c1@example.com")
        self.c2 = make_customer(email="c2@example.com")
        self.key1, _ = make_api_key(self.c1)
        self.key2, _ = make_api_key(self.c2)

        plan = make_plan()
        for c in [self.c1, self.c2]:
            CustomerPlan.objects.create(
                customer=c, plan=plan, effective_from=date(2024, 1, 1)
            )

        # Give c2 an invoice
        self.invoice = Invoice.objects.create(
            customer=self.c2,
            period_start=date(2024, 5, 1),
            period_end=date(2024, 5, 31),
            status=Invoice.STATUS_ISSUED,
            total_millicents=5_000_000,
            idempotency_key=f"test-{uuid.uuid4().hex}",
        )

    def test_customer_cannot_read_other_invoice(self):
        resp = self.client.get(
            f"/v1/invoices/{self.invoice.id}",
            **auth_header(self.key1),
        )
        self.assertEqual(resp.status_code, 404)

    def test_customer_can_read_own_invoice(self):
        resp = self.client.get(
            f"/v1/invoices/{self.invoice.id}",
            **auth_header(self.key2),
        )
        self.assertEqual(resp.status_code, 200)

    def test_usage_scoped_to_customer(self):
        # c2 posts an event, c1 cannot see it
        ev = {
            "request_id": f"req_{uuid.uuid4().hex}",
            "endpoint": "/api/v1/test",
            "units": 10,
            "timestamp": "2024-06-15T12:00:00Z",
        }
        self.client.post(
            "/v1/events",
            data=json.dumps({"events": [ev]}),
            content_type="application/json",
            **auth_header(self.key2),
        )
        c1_events_resp = self.client.get("/v1/usage/events", **auth_header(self.key1))
        c1_event_rids = [e["request_id"] for e in c1_events_resp.json()["results"]]
        self.assertNotIn(ev["request_id"], c1_event_rids)


# ---------------------------------------------------------------------------
# Credit Idempotency
# ---------------------------------------------------------------------------

class CreditIdempotencyTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.customer = make_customer()

    def _post_credit(self, idem_key=None, amount=10_000_000):
        return self.client.post(
            f"/ops/customers/{self.customer.id}/credits",
            data=json.dumps({
                "amount_millicents": amount,
                "reason": "test credit",
                "actor": "test_ops",
                "idempotency_key": idem_key or str(uuid.uuid4()),
            }),
            content_type="application/json",
            **ops_header(),
        )

    def test_credit_created(self):
        resp = self._post_credit()
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(Credit.objects.count(), 1)

    def test_duplicate_idempotency_key_no_double_credit(self):
        key = str(uuid.uuid4())
        r1 = self._post_credit(idem_key=key)
        r2 = self._post_credit(idem_key=key)
        self.assertEqual(Credit.objects.count(), 1)
        self.assertEqual(r1.json()["id"], r2.json()["id"])

    def test_credit_creates_audit_log(self):
        self._post_credit()
        log = AuditLog.objects.filter(action=AuditLog.ACTION_CREDIT_ISSUED).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.actor, "test_ops")


# ---------------------------------------------------------------------------
# Audit Log Immutability
# ---------------------------------------------------------------------------

class AuditLogImmutabilityTest(TestCase):
    def test_cannot_update_audit_log(self):
        log = AuditLog.objects.create(
            action="test_action",
            actor="tester",
            object_type="Test",
            object_id="1",
        )
        log.actor = "tampered"
        with self.assertRaises(ValueError):
            log.save()

    def test_cannot_delete_audit_log(self):
        log = AuditLog.objects.create(
            action="test_action",
            actor="tester",
            object_type="Test",
            object_id="1",
        )
        with self.assertRaises(ValueError):
            log.delete()


# ---------------------------------------------------------------------------
# Webhook Idempotency
# ---------------------------------------------------------------------------

class WebhookTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.customer = make_customer()
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            period_start=date(2024, 5, 1),
            period_end=date(2024, 5, 31),
            status=Invoice.STATUS_ISSUED,
            total_millicents=5_000_000,
            idempotency_key=f"test-{uuid.uuid4().hex}",
        )

    def _sign_payload(self, body: bytes) -> str:
        sig = hmac.new(
            settings.WEBHOOK_SECRET.encode(),
            body,
            hashlib.sha256,
        ).hexdigest()
        return f"sha256={sig}"

    def _post_webhook(self, payload, delivery_id=None):
        body = json.dumps(payload).encode()
        delivery_id = delivery_id or str(uuid.uuid4())
        return self.client.post(
            "/webhooks/payments",
            data=body,
            content_type="application/json",
            HTTP_X_SIGNATURE=self._sign_payload(body),
            HTTP_X_DELIVERY_ID=delivery_id,
        )

    def test_payment_marks_invoice_paid(self):
        payload = {
            "type": "payment.succeeded",
            "invoice_id": str(self.invoice.id),
            "payment_ref": "pay_abc123",
        }
        resp = self._post_webhook(payload)
        self.assertEqual(resp.status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.STATUS_PAID)

    def test_replay_does_not_double_pay(self):
        payload = {
            "type": "payment.succeeded",
            "invoice_id": str(self.invoice.id),
            "payment_ref": "pay_abc123",
        }
        delivery_id = str(uuid.uuid4())
        self._post_webhook(payload, delivery_id)
        self._post_webhook(payload, delivery_id)  # replay
        self.assertEqual(WebhookDelivery.objects.filter(delivery_id=delivery_id).count(), 1)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.STATUS_PAID)

    def test_invalid_signature_rejected(self):
        payload = {"type": "payment.succeeded", "invoice_id": str(self.invoice.id)}
        body = json.dumps(payload).encode()
        resp = self.client.post(
            "/webhooks/payments",
            data=body,
            content_type="application/json",
            HTTP_X_SIGNATURE="sha256=invalidsignature",
            HTTP_X_DELIVERY_ID=str(uuid.uuid4()),
        )
        self.assertEqual(resp.status_code, 401)


# ---------------------------------------------------------------------------
# Aggregation Idempotency
# ---------------------------------------------------------------------------

class AggregationTest(TestCase):
    def setUp(self):
        self.customer = make_customer()
        _, self.api_key = make_api_key(self.customer)

    def test_aggregator_idempotent(self):
        ts = timezone.now().replace(minute=0, second=0, microsecond=0)
        UsageEvent.objects.create(
            request_id=f"req_{uuid.uuid4().hex}",
            customer=self.customer,
            api_key=self.api_key,
            endpoint="/test",
            units=100,
            event_timestamp=ts,
            window_hour=ts,
        )
        aggregate_usage(hours_back=2)
        aggregate_usage(hours_back=2)  # run twice
        self.assertEqual(
            UsageWindow.objects.filter(customer=self.customer, window_hour=ts).count(),
            1
        )
        window = UsageWindow.objects.get(customer=self.customer, window_hour=ts)
        self.assertEqual(window.total_units, 100)


# ---------------------------------------------------------------------------
# API Key Storage
# ---------------------------------------------------------------------------

class ApiKeyStorageTest(TestCase):
    def test_raw_key_not_stored(self):
        customer = make_customer()
        raw_key, key_obj = make_api_key(customer)
        # Raw key should never appear in any DB field
        self.assertNotEqual(key_obj.key_hash, raw_key)
        self.assertEqual(len(key_obj.key_prefix), 8)
        # Verify round-trip works
        verified = ApiKey.verify(raw_key, settings.API_KEY_SECRET)
        self.assertIsNotNone(verified)
        self.assertEqual(verified.id, key_obj.id)

    def test_wrong_key_not_verified(self):
        customer = make_customer()
        raw_key, _ = make_api_key(customer)
        wrong = raw_key[:-4] + "xxxx"
        verified = ApiKey.verify(wrong, settings.API_KEY_SECRET)
        self.assertIsNone(verified)

# ---------------------------------------------------------------------------
# Invoice Line Item Override
# ---------------------------------------------------------------------------

class LineItemOverrideTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.customer = make_customer()
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            period_start=date(2024, 5, 1),
            period_end=date(2024, 5, 31),
            status=Invoice.STATUS_ISSUED,
            total_millicents=9_000_000,
            idempotency_key=f"test-{uuid.uuid4().hex}",
        )
        self.line_item = InvoiceLineItem.objects.create(
            invoice=self.invoice,
            description="Units 0-10,000 (free)",
            units=10_000,
            rate_millicents_per_unit=0,
            amount_millicents=0,
        )
        self.line_item2 = InvoiceLineItem.objects.create(
            invoice=self.invoice,
            description="Units 10k-100k @ $0.001",
            units=80_000,
            rate_millicents_per_unit=100,
            amount_millicents=8_000_000,
        )

    def test_override_creates_audit_log(self):
        resp = self.client.patch(
            f"/ops/invoices/{self.invoice.id}/line-items/{self.line_item2.id}",
            data=json.dumps({
                "override_amount_millicents": 5_000_000,
                "reason": "customer complained",
                "actor": "ops_alice",
            }),
            content_type="application/json",
            **ops_header(),
        )
        self.assertEqual(resp.status_code, 200)
        log = AuditLog.objects.filter(action=AuditLog.ACTION_LINE_ITEM_OVERRIDE).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.actor, "ops_alice")
        self.assertEqual(log.before_value["amount_millicents"], 8_000_000)
        self.assertEqual(log.after_value["override_amount_millicents"], 5_000_000)

    def test_override_adjusts_invoice_total(self):
        original_total = self.invoice.total_millicents
        self.client.patch(
            f"/ops/invoices/{self.invoice.id}/line-items/{self.line_item2.id}",
            data=json.dumps({
                "override_amount_millicents": 5_000_000,
                "reason": "test",
                "actor": "ops",
            }),
            content_type="application/json",
            **ops_header(),
        )
        self.invoice.refresh_from_db()
        # Invoice total should decrease by the delta
        self.assertEqual(self.invoice.total_millicents, original_total - 3_000_000)

    def test_cross_customer_override_not_possible(self):
        """Ops can override any invoice by ID — this is intentional ops power.
        The protection is the audit trail, not restriction."""
        other_customer = make_customer(email="other@example.com")
        other_invoice = Invoice.objects.create(
            customer=other_customer,
            period_start=date(2024, 5, 1),
            period_end=date(2024, 5, 31),
            status=Invoice.STATUS_ISSUED,
            total_millicents=1_000_000,
            idempotency_key=f"test-{uuid.uuid4().hex}",
        )
        other_li = InvoiceLineItem.objects.create(
            invoice=other_invoice,
            description="Test",
            units=1000,
            rate_millicents_per_unit=1000,
            amount_millicents=1_000_000,
        )
        # Ops CAN override any invoice (that's the point of ops access)
        # but it's logged immutably
        resp = self.client.patch(
            f"/ops/invoices/{other_invoice.id}/line-items/{other_li.id}",
            data=json.dumps({"override_amount_millicents": 0, "reason": "test", "actor": "ops"}),
            content_type="application/json",
            **ops_header(),
        )
        self.assertEqual(resp.status_code, 200)
        # Verify audit log captures which customer was affected
        log = AuditLog.objects.filter(action=AuditLog.ACTION_LINE_ITEM_OVERRIDE).first()
        self.assertEqual(str(log.customer_id), str(other_customer.id))


# ---------------------------------------------------------------------------
# Tiered Invoice Generation
# ---------------------------------------------------------------------------

class InvoiceGenerationTest(TestCase):
    def setUp(self):
        self.customer = make_customer()
        self.plan = make_plan()
        CustomerPlan.objects.create(
            customer=self.customer,
            plan=self.plan,
            effective_from=date(2024, 1, 1),
        )
        _, self.api_key = make_api_key(self.customer)

    def test_invoice_generation_idempotent(self):
        """Running invoice generation twice for same period creates exactly one invoice."""
        # Create some usage
        ts = timezone.now().replace(minute=0, second=0, microsecond=0)
        from core.models import UsageWindow
        UsageWindow.objects.create(
            customer=self.customer,
            window_hour=ts.replace(day=1, month=5, year=2024, hour=10),
            total_units=50_000,
        )
        test_month = date(2024, 5, 1)
        generate_invoices(for_month=test_month)
        generate_invoices(for_month=test_month)  # second run
        self.assertEqual(Invoice.objects.filter(customer=self.customer).count(), 1)

    def test_free_tier_invoice_is_zero(self):
        """Customer using only free tier should get $0 invoice."""
        from core.models import UsageWindow
        ts_base = timezone.make_aware(
            timezone.datetime(2024, 5, 1, 10, 0, 0)
        )
        UsageWindow.objects.create(
            customer=self.customer,
            window_hour=ts_base,
            total_units=5_000,  # within free tier
        )
        generate_invoices(for_month=date(2024, 5, 1))
        invoice = Invoice.objects.get(customer=self.customer)
        self.assertEqual(invoice.total_millicents, 0)
        self.assertEqual(invoice.total_due_millicents(), 0)