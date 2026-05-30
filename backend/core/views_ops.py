"""
Ops-facing API views (/ops/...).
"""
import uuid
from django.db import transaction
from django.db.models import Avg, Sum
from django.utils import timezone
from datetime import timedelta
from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes
from rest_framework.response import Response

from .auth import OpsTokenAuthentication
from .models import (
    Customer, Invoice, InvoiceLineItem, Credit, AuditLog, UsageEvent, UsageWindow
)
from .serializers import (
    CustomerSerializer, InvoiceSerializer, CreditSerializer, AuditLogSerializer
)


# ---------------------------------------------------------------------------
# GET /ops/customers
# ---------------------------------------------------------------------------

@api_view(["GET"])
@authentication_classes([OpsTokenAuthentication])
def list_customers(request):
    qs = Customer.objects.prefetch_related("api_keys").order_by("-created_at")
    search = request.query_params.get("q")
    if search:
        qs = qs.filter(name__icontains=search) | qs.filter(email__icontains=search)
    serializer = CustomerSerializer(qs[:100], many=True)
    return Response({"results": serializer.data, "count": qs.count()})


# ---------------------------------------------------------------------------
# GET /ops/customers/{id}
# ---------------------------------------------------------------------------

@api_view(["GET"])
@authentication_classes([OpsTokenAuthentication])
def get_customer(request, customer_id):
    try:
        customer = Customer.objects.prefetch_related("api_keys").get(id=customer_id)
    except Customer.DoesNotExist:
        return Response({"error": "Not found"}, status=404)

    # Anomaly: compare last 24h vs 30-day daily average
    now = timezone.now()
    last_24h = UsageEvent.objects.filter(
        customer=customer,
        event_timestamp__gte=now - timedelta(hours=24)
    ).aggregate(total=Sum("units"))["total"] or 0

    thirty_days_ago = now - timedelta(days=30)
    daily_avg_data = UsageEvent.objects.filter(
        customer=customer,
        event_timestamp__gte=thirty_days_ago
    ).aggregate(total=Sum("units"))
    daily_avg = (daily_avg_data["total"] or 0) / 30

    anomaly = last_24h > (daily_avg * 10) if daily_avg > 0 else False

    recent_invoices = Invoice.objects.filter(customer=customer).prefetch_related("line_items").order_by("-period_start")[:6]
    windows = UsageWindow.objects.filter(customer=customer).order_by("-window_hour")[:168]  # 7 days

    return Response({
        "customer": CustomerSerializer(customer).data,
        "invoices": InvoiceSerializer(recent_invoices, many=True).data,
        "recent_usage": [
            {"window_hour": w.window_hour, "total_units": w.total_units}
            for w in windows
        ],
        "anomaly": {
            "flagged": anomaly,
            "last_24h_units": last_24h,
            "daily_avg_units": round(daily_avg, 2),
            "ratio": round(last_24h / daily_avg, 2) if daily_avg > 0 else None,
        },
    })


# ---------------------------------------------------------------------------
# POST /ops/customers/{id}/credits
# ---------------------------------------------------------------------------

@api_view(["POST"])
@authentication_classes([OpsTokenAuthentication])
def issue_credit(request, customer_id):
    """
    Idempotent: supply idempotency_key in body.
    Double-click safe via unique constraint on idempotency_key.
    """
    try:
        customer = Customer.objects.get(id=customer_id)
    except Customer.DoesNotExist:
        return Response({"error": "Not found"}, status=404)

    idempotency_key = request.data.get("idempotency_key") or str(uuid.uuid4())
    amount_millicents = request.data.get("amount_millicents")
    reason = request.data.get("reason", "")
    invoice_id = request.data.get("invoice_id")
    actor = request.data.get("actor", "ops")

    if not amount_millicents or int(amount_millicents) <= 0:
        return Response({"error": "amount_millicents must be positive"}, status=400)

    # Check for existing credit with same idempotency key
    existing = Credit.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        return Response(CreditSerializer(existing).data, status=200)

    invoice = None
    if invoice_id:
        try:
            invoice = Invoice.objects.get(id=invoice_id, customer=customer)
        except Invoice.DoesNotExist:
            return Response({"error": "Invoice not found"}, status=404)

    with transaction.atomic():
        credit = Credit.objects.create(
            customer=customer,
            invoice=invoice,
            amount_millicents=int(amount_millicents),
            reason=reason,
            issued_by=actor,
            idempotency_key=idempotency_key,
        )
        # Apply to invoice if specified
        if invoice:
            invoice.credits_millicents += credit.amount_millicents
            invoice.save(update_fields=["credits_millicents"])

        AuditLog.objects.create(
            action=AuditLog.ACTION_CREDIT_ISSUED,
            actor=actor,
            customer=customer,
            object_type="Credit",
            object_id=str(credit.id),
            before_value=None,
            after_value={"amount_millicents": credit.amount_millicents, "reason": reason},
            reason=reason,
        )

    return Response(CreditSerializer(credit).data, status=201)


# ---------------------------------------------------------------------------
# PATCH /ops/invoices/{invoice_id}/line-items/{item_id}
# ---------------------------------------------------------------------------

@api_view(["PATCH"])
@authentication_classes([OpsTokenAuthentication])
def override_line_item(request, invoice_id, item_id):
    try:
        invoice = Invoice.objects.get(id=invoice_id)
        item = InvoiceLineItem.objects.get(id=item_id, invoice=invoice)
    except (Invoice.DoesNotExist, InvoiceLineItem.DoesNotExist):
        return Response({"error": "Not found"}, status=404)

    new_amount = request.data.get("override_amount_millicents")
    reason = request.data.get("reason", "")
    actor = request.data.get("actor", "ops")

    if new_amount is None:
        return Response({"error": "override_amount_millicents required"}, status=400)

    before = {
        "amount_millicents": item.amount_millicents,
        "override_amount_millicents": item.override_amount_millicents,
        "is_overridden": item.is_overridden,
    }

    with transaction.atomic():
        old_effective = item.effective_amount_millicents()
        item.override_amount_millicents = int(new_amount)
        item.is_overridden = True
        item.save()

        # Recalculate invoice total
        new_effective = item.effective_amount_millicents()
        delta = new_effective - old_effective
        invoice.total_millicents += delta
        invoice.save(update_fields=["total_millicents"])

        AuditLog.objects.create(
            action=AuditLog.ACTION_LINE_ITEM_OVERRIDE,
            actor=actor,
            customer=invoice.customer,
            object_type="InvoiceLineItem",
            object_id=str(item.id),
            before_value=before,
            after_value={
                "override_amount_millicents": item.override_amount_millicents,
                "is_overridden": True,
            },
            reason=reason,
        )

    return Response({
        "id": str(item.id),
        "description": item.description,
        "amount_millicents": item.amount_millicents,
        "override_amount_millicents": item.override_amount_millicents,
        "is_overridden": item.is_overridden,
        "effective_amount_millicents": item.effective_amount_millicents(),
    })


# ---------------------------------------------------------------------------
# GET /ops/customers/{id}/audit
# ---------------------------------------------------------------------------

@api_view(["GET"])
@authentication_classes([OpsTokenAuthentication])
def get_audit_log(request, customer_id):
    logs = AuditLog.objects.filter(customer_id=customer_id).order_by("-created_at")[:200]
    return Response({"results": AuditLogSerializer(logs, many=True).data})
