"""
Background jobs:
1. aggregate_usage: UsageEvent → UsageWindow (per customer × hour)
2. generate_invoices: UsageWindow → Invoice (monthly)

Both are idempotent and acquire a DB-level job lock to prevent concurrent runs.
"""
import socket
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum, Count
from django.utils import timezone

from .models import (
    Customer, UsageEvent, UsageWindow, Invoice, InvoiceLineItem,
    PriceTier, CustomerPlan, JobLock, AuditLog
)


def acquire_lock(job_name: str, ttl_seconds: int = 300) -> bool:
    """Try to acquire a job lock. Returns True if acquired."""
    now = timezone.now()
    expires = now + timedelta(seconds=ttl_seconds)
    worker = f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"

    with transaction.atomic():
        # Delete expired locks
        JobLock.objects.filter(job_name=job_name, expires_at__lt=now).delete()
        try:
            JobLock.objects.create(
                job_name=job_name,
                locked_by=worker,
                expires_at=expires,
            )
            return True
        except Exception:
            return False


def release_lock(job_name: str):
    JobLock.objects.filter(job_name=job_name).delete()


def aggregate_usage(hours_back: int = 2):
    """
    Roll UsageEvent rows into UsageWindow rows.
    Covers the last `hours_back` hours (plus a buffer for late events).
    Idempotent: uses INSERT OR REPLACE semantics via update_or_create.
    Skips finalized windows.
    """
    if not acquire_lock("aggregate_usage"):
        print("aggregate_usage: lock held by another worker, skipping")
        return

    try:
        cutoff = timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=hours_back)

        # Get all customer×window combinations in range
        rows = (
            UsageEvent.objects
            .filter(window_hour__gte=cutoff)
            .values("customer_id", "window_hour")
            .annotate(total_units=Sum("units"), event_count=Count("id"))
        )

        updated = 0
        for row in rows:
            # Skip if window is already finalized (locked in for invoicing)
            if UsageWindow.objects.filter(
                customer_id=row["customer_id"],
                window_hour=row["window_hour"],
                status=UsageWindow.STATUS_FINALIZED,
            ).exists():
                continue

            UsageWindow.objects.update_or_create(
                customer_id=row["customer_id"],
                window_hour=row["window_hour"],
                defaults={
                    "total_units": row["total_units"],
                    "event_count": row["event_count"],
                    "status": UsageWindow.STATUS_OPEN,
                },
            )
            updated += 1

        print(f"aggregate_usage: updated {updated} windows")
    finally:
        release_lock("aggregate_usage")


def generate_invoices(for_month: date = None):
    """
    Generate invoices for a completed billing period.
    Defaults to the previous calendar month.
    Idempotent: invoice identified by (customer, period_start) via idempotency_key.
    """
    if not acquire_lock("generate_invoices", ttl_seconds=600):
        print("generate_invoices: lock held, skipping")
        return

    try:
        today = date.today()
        if for_month is None:
            # Previous month
            first_of_this_month = today.replace(day=1)
            last_month_end = first_of_this_month - timedelta(days=1)
            period_start = last_month_end.replace(day=1)
            period_end = last_month_end
        else:
            period_start = for_month.replace(day=1)
            # Last day of month
            if for_month.month == 12:
                period_end = date(for_month.year + 1, 1, 1) - timedelta(days=1)
            else:
                period_end = date(for_month.year, for_month.month + 1, 1) - timedelta(days=1)

        print(f"generate_invoices: period {period_start} – {period_end}")

        customers = Customer.objects.filter(is_active=True)

        for customer in customers:
            _generate_customer_invoice(customer, period_start, period_end)

    finally:
        release_lock("generate_invoices")


def _generate_customer_invoice(customer, period_start: date, period_end: date):
    idempotency_key = f"invoice-{customer.id}-{period_start.isoformat()}"

    # Idempotency: if invoice already exists for this period, skip
    if Invoice.objects.filter(idempotency_key=idempotency_key).exists():
        return

    # Get price plan active for this period
    from django.db.models import Q
    plan_assignment = CustomerPlan.objects.filter(
        customer=customer,
        effective_from__lte=period_end,
    ).filter(
        Q(effective_to__isnull=True) | Q(effective_to__gte=period_start)
    ).select_related("plan").first()

    if plan_assignment is None:
        print(f"  No plan for {customer.email}, skipping")
        return

    plan = plan_assignment.plan
    tiers = list(plan.tiers.all())

    # Sum usage windows for the period
    from django.utils import timezone as tz
    period_start_dt = tz.make_aware(datetime.combine(period_start, datetime.min.time()))
    period_end_dt = tz.make_aware(datetime.combine(period_end, datetime.max.time()))

    total_units = (
        UsageWindow.objects
        .filter(
            customer=customer,
            window_hour__gte=period_start_dt,
            window_hour__lte=period_end_dt,
        )
        .aggregate(total=Sum("total_units"))["total"] or 0
    )

    # Finalize windows for this period so late events don't corrupt
    UsageWindow.objects.filter(
        customer=customer,
        window_hour__gte=period_start_dt,
        window_hour__lte=period_end_dt,
    ).update(status=UsageWindow.STATUS_FINALIZED)

    # Compute tiered cost
    total_millicents = PriceTier.compute_cost(tiers, total_units)

    with transaction.atomic():
        invoice = Invoice.objects.create(
            customer=customer,
            period_start=period_start,
            period_end=period_end,
            status=Invoice.STATUS_ISSUED,
            total_millicents=total_millicents,
            issued_at=timezone.now(),
            idempotency_key=idempotency_key,
        )

        # Create line items per tier
        _create_line_items(invoice, tiers, total_units)

        AuditLog.objects.create(
            action=AuditLog.ACTION_INVOICE_ISSUED,
            actor="billing_job",
            customer=customer,
            object_type="Invoice",
            object_id=str(invoice.id),
            after_value={
                "total_units": total_units,
                "total_millicents": total_millicents,
                "period": f"{period_start} - {period_end}",
            },
        )

    print(f"  Invoice {invoice.id} for {customer.email}: {total_units} units, {total_millicents} mc")


def _create_line_items(invoice: Invoice, tiers, total_units: int):
    remaining = total_units
    for tier in tiers:
        if remaining <= 0:
            break
        tier_end = tier.units_to
        if tier_end is not None:
            tier_capacity = tier_end - tier.units_from
        else:
            tier_capacity = remaining
        in_this_tier = min(remaining, tier_capacity)
        cost = in_this_tier * tier.rate_millicents_per_unit

        tier_label = f"Units {tier.units_from:,}–{tier_end:,}" if tier_end else f"Units {tier.units_from:,}+"

        InvoiceLineItem.objects.create(
            invoice=invoice,
            description=f"{tier_label} @ {tier.rate_millicents_per_unit / 1000:.4f}¢/unit ({in_this_tier:,} units)",
            units=in_this_tier,
            rate_millicents_per_unit=tier.rate_millicents_per_unit,
            amount_millicents=cost,
        )
        remaining -= in_this_tier


def models_Q_effective_to_or_null(period_start):
    from django.db.models import Q
    return Q(effective_to__isnull=True) | Q(effective_to__gte=period_start)
