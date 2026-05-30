from decimal import Decimal
from rest_framework import serializers
from .models import (
    Customer, ApiKey, UsageEvent, UsageWindow,
    Invoice, InvoiceLineItem, Credit, AuditLog
)


def millicents_to_dollars(mc):
    if mc is None:
        return None
    return str(Decimal(mc) / Decimal(100_000))


class ApiKeySerializer(serializers.ModelSerializer):
    class Meta:
        model = ApiKey
        fields = ["id", "name", "key_prefix", "created_at", "revoked_at"]


class CustomerSerializer(serializers.ModelSerializer):
    api_keys = ApiKeySerializer(many=True, read_only=True)

    class Meta:
        model = Customer
        fields = ["id", "name", "email", "created_at", "is_active", "api_keys"]


class UsageEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = UsageEvent
        fields = ["request_id", "api_key_id", "endpoint", "units", "event_timestamp", "window_hour"]


class UsageWindowSerializer(serializers.ModelSerializer):
    class Meta:
        model = UsageWindow
        fields = ["window_hour", "total_units", "event_count", "status", "aggregated_at"]


class InvoiceLineItemSerializer(serializers.ModelSerializer):
    effective_amount_dollars = serializers.SerializerMethodField()
    amount_dollars = serializers.SerializerMethodField()

    def get_effective_amount_dollars(self, obj):
        return millicents_to_dollars(obj.effective_amount_millicents())

    def get_amount_dollars(self, obj):
        return millicents_to_dollars(obj.amount_millicents)

    class Meta:
        model = InvoiceLineItem
        fields = [
            "id", "description", "units", "rate_millicents_per_unit",
            "amount_millicents", "amount_dollars",
            "override_amount_millicents", "is_overridden", "effective_amount_dollars",
        ]


class InvoiceSerializer(serializers.ModelSerializer):
    line_items = InvoiceLineItemSerializer(many=True, read_only=True)
    total_dollars = serializers.SerializerMethodField()
    credits_dollars = serializers.SerializerMethodField()
    total_due_dollars = serializers.SerializerMethodField()

    def get_total_dollars(self, obj):
        return millicents_to_dollars(obj.total_millicents)

    def get_credits_dollars(self, obj):
        return millicents_to_dollars(obj.credits_millicents)

    def get_total_due_dollars(self, obj):
        return millicents_to_dollars(obj.total_due_millicents())

    class Meta:
        model = Invoice
        fields = [
            "id", "period_start", "period_end", "status",
            "total_millicents", "total_dollars",
            "credits_millicents", "credits_dollars",
            "total_due_dollars",
            "issued_at", "paid_at", "payment_ref",
            "created_at", "line_items",
        ]


class CreditSerializer(serializers.ModelSerializer):
    amount_dollars = serializers.SerializerMethodField()

    def get_amount_dollars(self, obj):
        return millicents_to_dollars(obj.amount_millicents)

    class Meta:
        model = Credit
        fields = ["id", "amount_millicents", "amount_dollars", "reason", "issued_by", "created_at", "invoice_id"]


class AuditLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = AuditLog
        fields = ["id", "action", "actor", "object_type", "object_id",
                  "before_value", "after_value", "reason", "created_at"]
