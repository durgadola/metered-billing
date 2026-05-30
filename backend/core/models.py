"""
Core data models for metered API billing.
Money is stored as integer millicents (1 USD = 100,000 millicents).
"""
import hashlib
import hmac
import secrets
import uuid
from decimal import Decimal

from django.db import models
from django.utils import timezone


class ScopedMixin:
    """
    Adds .scoped(request) classmethod: returns queryset pre-filtered to
    request.user (the authenticated customer). Views use this instead of
    .objects.filter(customer=...) so the scope cannot be forgotten.
    """
    @classmethod
    def scoped(cls, request):
        customer = request.user
        if not hasattr(customer, 'email'):
            from rest_framework.exceptions import AuthenticationFailed
            raise AuthenticationFailed("Customer scope required.")
        return cls.objects.filter(customer=customer)


class Customer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    email = models.EmailField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        indexes = [models.Index(fields=["email"])]

    def __str__(self):
        return f"{self.name} ({self.email})"


class ApiKey(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(max_length=100)
    key_prefix = models.CharField(max_length=8, db_index=True)
    key_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["key_prefix"])]

    @property
    def is_active(self):
        return self.revoked_at is None

    @staticmethod
    def generate():
        return "sk_live_" + secrets.token_hex(24)

    @staticmethod
    def hash_key(raw_key: str, secret: str) -> str:
        return hmac.new(secret.encode(), raw_key.encode(), hashlib.sha256).hexdigest()

    @classmethod
    def verify(cls, raw_key: str, secret: str):
        if len(raw_key) < 8:
            return None
        prefix = raw_key[:8]
        key_hash = cls.hash_key(raw_key, secret)
        try:
            key = cls.objects.select_related("customer").get(
                key_prefix=prefix,
                key_hash=key_hash,
                revoked_at__isnull=True,
            )
            if key.customer.is_active:
                return key
        except cls.DoesNotExist:
            pass
        return None


class PricePlan(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class PriceTier(models.Model):
    plan = models.ForeignKey(PricePlan, on_delete=models.CASCADE, related_name="tiers")
    units_from = models.BigIntegerField()
    units_to = models.BigIntegerField(null=True, blank=True)
    rate_millicents_per_unit = models.BigIntegerField(default=0)

    class Meta:
        ordering = ["units_from"]

    @staticmethod
    def compute_cost(tiers, units: int) -> int:
        cost = 0
        remaining = units
        for tier in tiers:
            if remaining <= 0:
                break
            tier_end = tier.units_to
            if tier_end is not None:
                tier_capacity = tier_end - tier.units_from
            else:
                tier_capacity = remaining
            in_this_tier = min(remaining, tier_capacity)
            cost += in_this_tier * tier.rate_millicents_per_unit
            remaining -= in_this_tier
        return cost


class CustomerPlan(models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="plans")
    plan = models.ForeignKey(PricePlan, on_delete=models.PROTECT)
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["-effective_from"]


class UsageEvent(ScopedMixin, models.Model):
    request_id = models.CharField(max_length=128, unique=True, db_index=True)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="events")
    api_key = models.ForeignKey(ApiKey, on_delete=models.SET_NULL, null=True, related_name="events")
    endpoint = models.CharField(max_length=200)
    units = models.BigIntegerField()
    event_timestamp = models.DateTimeField(db_index=True)
    received_at = models.DateTimeField(auto_now_add=True)
    window_hour = models.DateTimeField(db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["customer", "event_timestamp"]),
            models.Index(fields=["customer", "window_hour"]),
            models.Index(fields=["window_hour"]),
        ]

    def save(self, *args, **kwargs):
        ts = self.event_timestamp
        self.window_hour = ts.replace(minute=0, second=0, microsecond=0)
        super().save(*args, **kwargs)


class UsageWindow(ScopedMixin, models.Model):
    STATUS_OPEN = "open"
    STATUS_FINALIZED = "finalized"
    STATUS_CHOICES = [(STATUS_OPEN, "Open"), (STATUS_FINALIZED, "Finalized")]

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="windows")
    window_hour = models.DateTimeField()
    total_units = models.BigIntegerField(default=0)
    event_count = models.IntegerField(default=0)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_OPEN)
    aggregated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("customer", "window_hour")]
        indexes = [
            models.Index(fields=["customer", "window_hour"]),
            models.Index(fields=["status", "window_hour"]),
        ]


class Invoice(ScopedMixin, models.Model):
    STATUS_DRAFT = "draft"
    STATUS_ISSUED = "issued"
    STATUS_PAID = "paid"
    STATUS_VOID = "void"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Draft"),
        (STATUS_ISSUED, "Issued"),
        (STATUS_PAID, "Paid"),
        (STATUS_VOID, "Void"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="invoices")
    period_start = models.DateField()
    period_end = models.DateField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    total_millicents = models.BigIntegerField(default=0)
    credits_millicents = models.BigIntegerField(default=0)
    issued_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    payment_ref = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    idempotency_key = models.CharField(max_length=128, unique=True)

    class Meta:
        indexes = [
            models.Index(fields=["customer", "period_start"]),
            models.Index(fields=["status"]),
        ]

    def total_due_millicents(self):
        return max(0, self.total_millicents - self.credits_millicents)

    def total_due_dollars(self) -> Decimal:
        return Decimal(self.total_due_millicents()) / Decimal(100_000)


class InvoiceLineItem(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="line_items")
    description = models.CharField(max_length=255)
    units = models.BigIntegerField()
    rate_millicents_per_unit = models.BigIntegerField()
    amount_millicents = models.BigIntegerField()
    override_amount_millicents = models.BigIntegerField(null=True, blank=True)
    is_overridden = models.BooleanField(default=False)

    def effective_amount_millicents(self):
        if self.is_overridden and self.override_amount_millicents is not None:
            return self.override_amount_millicents
        return self.amount_millicents


class Credit(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="credits")
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True, related_name="credit_adjustments")
    amount_millicents = models.BigIntegerField()
    reason = models.TextField()
    issued_by = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    idempotency_key = models.CharField(max_length=128, unique=True)

    class Meta:
        indexes = [models.Index(fields=["customer"])]


class AuditLog(models.Model):
    ACTION_CREDIT_ISSUED = "credit_issued"
    ACTION_LINE_ITEM_OVERRIDE = "line_item_override"
    ACTION_INVOICE_ISSUED = "invoice_issued"
    ACTION_INVOICE_PAID = "invoice_paid"
    ACTION_KEY_REVOKED = "api_key_revoked"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    action = models.CharField(max_length=50, db_index=True)
    actor = models.CharField(max_length=255)
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, related_name="audit_logs")
    object_type = models.CharField(max_length=50)
    object_id = models.CharField(max_length=128)
    before_value = models.JSONField(null=True, blank=True)
    after_value = models.JSONField(null=True, blank=True)
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["customer", "created_at"]),
            models.Index(fields=["action"]),
        ]

    def save(self, *args, **kwargs):
        # Block updates: if a PK is already persisted in DB, reject the save
        if self.pk and AuditLog.objects.filter(pk=self.pk).exists():
            raise ValueError("AuditLog entries are immutable.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("AuditLog entries cannot be deleted.")


class WebhookDelivery(models.Model):
    delivery_id = models.CharField(max_length=255, unique=True, db_index=True)
    payload_hash = models.CharField(max_length=64)
    processed_at = models.DateTimeField(auto_now_add=True)
    result = models.CharField(max_length=50)


class JobLock(models.Model):
    job_name = models.CharField(max_length=100, unique=True)
    locked_at = models.DateTimeField(auto_now_add=True)
    locked_by = models.CharField(max_length=255)
    expires_at = models.DateTimeField()
