"""
Customer-facing API views (/v1/...).
Tenant isolation enforced by the authentication layer + queryset scoping mixin.
"""
import hashlib
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes
from rest_framework.response import Response
from rest_framework.pagination import CursorPagination

from .auth import ApiKeyAuthentication
from .models import UsageEvent, UsageWindow, Invoice, Customer
from .serializers import (
    UsageEventSerializer, UsageWindowSerializer,
    InvoiceSerializer
)


def get_customer(request):
    """Return the authenticated customer. Raises if not authed."""
    return request.user  # set by ApiKeyAuthentication as (customer, api_key)


# ---------------------------------------------------------------------------
# POST /v1/events
# ---------------------------------------------------------------------------

@api_view(["POST"])
@authentication_classes([ApiKeyAuthentication])
def ingest_events(request):
    """
    Batched event ingestion. Idempotent on request_id.
    Body: {"events": [{request_id, endpoint, units, timestamp}, ...]}
    """
    if not hasattr(request.user, 'email'):
        from rest_framework.exceptions import AuthenticationFailed
        return Response({"error": "Authentication required"}, status=401)
    customer = request.user
    events_data = request.data.get("events", [])
    if not isinstance(events_data, list):
        return Response({"error": "events must be a list"}, status=400)
    if len(events_data) > 1000:
        return Response({"error": "max 1000 events per batch"}, status=400)

    api_key = request.auth  # the ApiKey object from auth

    accepted = []
    duplicates = []
    errors = []

    for i, ev in enumerate(events_data):
        request_id = ev.get("request_id")
        endpoint = ev.get("endpoint", "")
        units = ev.get("units")
        timestamp_str = ev.get("timestamp")

        if not request_id or units is None or not timestamp_str:
            errors.append({"index": i, "error": "missing required fields"})
            continue

        try:
            units = int(units)
            if units < 0:
                raise ValueError
        except (ValueError, TypeError):
            errors.append({"index": i, "error": "units must be non-negative integer"})
            continue

        try:
            from django.utils.dateparse import parse_datetime
            ts = parse_datetime(timestamp_str)
            if ts is None:
                raise ValueError("bad timestamp")
            if timezone.is_naive(ts):
                ts = timezone.make_aware(ts)
        except Exception:
            errors.append({"index": i, "error": "invalid timestamp"})
            continue

        try:
            with transaction.atomic():
                UsageEvent.objects.create(
                    request_id=request_id,
                    customer=customer,
                    api_key=api_key,
                    endpoint=endpoint,
                    units=units,
                    event_timestamp=ts,
                    window_hour=ts.replace(minute=0, second=0, microsecond=0),
                )
            accepted.append(request_id)
        except IntegrityError:
            # Duplicate request_id — idempotent, just acknowledge
            duplicates.append(request_id)

    return Response({
        "accepted": len(accepted),
        "duplicates": len(duplicates),
        "errors": errors,
    }, status=207 if errors else 200)


# ---------------------------------------------------------------------------
# GET /v1/usage
# ---------------------------------------------------------------------------

class UsagePagination(CursorPagination):
    ordering = "-window_hour"
    page_size = 100


@api_view(["GET"])
@authentication_classes([ApiKeyAuthentication])
def get_usage(request):
    """Paginated usage windows for the authenticated customer."""
    customer = request.user
    qs = UsageWindow.scoped(request)

    date_from = request.query_params.get("from")
    date_to = request.query_params.get("to")
    api_key_id = request.query_params.get("api_key_id")

    if date_from:
        qs = qs.filter(window_hour__gte=date_from)
    if date_to:
        qs = qs.filter(window_hour__lte=date_to)
    if api_key_id:
        # Filter windows where at least one event used this API key
        from django.db.models import Subquery, OuterRef
        from .models import UsageEvent as UE
        matching_hours = UE.objects.filter(
            customer=request.user,
            api_key_id=api_key_id,
        ).values("window_hour")
        qs = qs.filter(window_hour__in=matching_hours)

    paginator = UsagePagination()
    page = paginator.paginate_queryset(qs, request)
    serializer = UsageWindowSerializer(page, many=True)
    return paginator.get_paginated_response(serializer.data)


# ---------------------------------------------------------------------------
# GET /v1/usage/events — raw events for the customer
# ---------------------------------------------------------------------------

class EventPagination(CursorPagination):
    ordering = "-event_timestamp"
    page_size = 100


@api_view(["GET"])
@authentication_classes([ApiKeyAuthentication])
def get_usage_events(request):
    customer = request.user
    qs = UsageEvent.scoped(request)

    date_from = request.query_params.get("from")
    date_to = request.query_params.get("to")
    api_key_id = request.query_params.get("api_key_id")

    if date_from:
        qs = qs.filter(event_timestamp__gte=date_from)
    if date_to:
        qs = qs.filter(event_timestamp__lte=date_to)
    if api_key_id:
        qs = qs.filter(api_key_id=api_key_id)

    paginator = EventPagination()
    page = paginator.paginate_queryset(qs, request)
    serializer = UsageEventSerializer(page, many=True)
    return paginator.get_paginated_response(serializer.data)


# ---------------------------------------------------------------------------
# GET /v1/invoices, GET /v1/invoices/{id}
# ---------------------------------------------------------------------------

class InvoicePagination(CursorPagination):
    ordering = "-period_start"
    page_size = 24


@api_view(["GET"])
@authentication_classes([ApiKeyAuthentication])
def list_invoices(request):
    customer = request.user
    qs = Invoice.scoped(request).prefetch_related("line_items").order_by("-period_start")
    paginator = InvoicePagination()
    page = paginator.paginate_queryset(qs, request)
    serializer = InvoiceSerializer(page, many=True)
    return paginator.get_paginated_response(serializer.data)


@api_view(["GET"])
@authentication_classes([ApiKeyAuthentication])
def get_invoice(request, invoice_id):
    customer = request.user
    try:
        # Tenant-scoped: customer= ensures no cross-tenant read
        invoice = Invoice.scoped(request).prefetch_related("line_items").get(
            id=invoice_id
        )
    except Invoice.DoesNotExist:
        return Response({"error": "Not found"}, status=404)
    return Response(InvoiceSerializer(invoice).data)
