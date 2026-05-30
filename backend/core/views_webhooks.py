"""
POST /webhooks/payments — signed webhook from payment processor.
Idempotent: delivery_id checked before processing.
"""
import hashlib
import hmac
import json

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.decorators import api_view, authentication_classes
from rest_framework.response import Response

from .models import Invoice, WebhookDelivery, AuditLog


def _verify_signature(request) -> bool:
    """Verify HMAC-SHA256 signature from header X-Signature."""
    sig_header = request.META.get("HTTP_X_SIGNATURE", "")
    if not sig_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        settings.WEBHOOK_SECRET.encode(),
        request.body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, sig_header)


@api_view(["POST"])
@authentication_classes([])
def payment_webhook(request):
    # 1. Verify signature
    if not _verify_signature(request):
        return Response({"error": "Invalid signature"}, status=401)

    payload = request.data
    delivery_id = request.META.get("HTTP_X_DELIVERY_ID") or payload.get("delivery_id")
    event_type = payload.get("type")
    invoice_id = payload.get("invoice_id")
    payment_ref = payload.get("payment_ref", "")

    if not delivery_id:
        return Response({"error": "Missing delivery_id"}, status=400)

    # 2. Idempotency: if we've seen this delivery, return cached result
    existing = WebhookDelivery.objects.filter(delivery_id=delivery_id).first()
    if existing:
        return Response({"status": "already_processed", "result": existing.result}, status=200)

    payload_hash = hashlib.sha256(request.body).hexdigest()
    result = "noop"

    if event_type == "payment.succeeded":
        try:
            invoice = Invoice.objects.get(id=invoice_id)
        except Invoice.DoesNotExist:
            # Record as processed to avoid re-delivery loops
            WebhookDelivery.objects.create(
                delivery_id=delivery_id,
                payload_hash=payload_hash,
                result="invoice_not_found",
            )
            return Response({"status": "invoice_not_found"}, status=200)

        with transaction.atomic():
            if invoice.status == Invoice.STATUS_ISSUED:
                invoice.status = Invoice.STATUS_PAID
                invoice.paid_at = timezone.now()
                invoice.payment_ref = payment_ref
                invoice.save()

                AuditLog.objects.create(
                    action=AuditLog.ACTION_INVOICE_PAID,
                    actor="payment_processor",
                    customer=invoice.customer,
                    object_type="Invoice",
                    object_id=str(invoice.id),
                    before_value={"status": "issued"},
                    after_value={"status": "paid", "payment_ref": payment_ref},
                    reason="Payment succeeded webhook",
                )
                result = "paid"
            else:
                result = f"skipped_status_{invoice.status}"

            try:
                WebhookDelivery.objects.create(
                    delivery_id=delivery_id,
                    payload_hash=payload_hash,
                    result=result,
                )
            except IntegrityError:
                # Race condition — another request processed it concurrently
                pass

    return Response({"status": result})
