from django.urls import path
from core import views_customer, views_ops, views_webhooks

urlpatterns = [
    # Customer-facing
    path("v1/events", views_customer.ingest_events),
    path("v1/usage", views_customer.get_usage),
    path("v1/usage/events", views_customer.get_usage_events),
    path("v1/invoices", views_customer.list_invoices),
    path("v1/invoices/<str:invoice_id>", views_customer.get_invoice),

    # Ops-facing
    path("ops/customers", views_ops.list_customers),
    path("ops/customers/<str:customer_id>", views_ops.get_customer),
    path("ops/customers/<str:customer_id>/credits", views_ops.issue_credit),
    path("ops/customers/<str:customer_id>/audit", views_ops.get_audit_log),
    path("ops/invoices/<str:invoice_id>/line-items/<str:item_id>", views_ops.override_line_item),

    # Webhooks
    path("webhooks/payments", views_webhooks.payment_webhook),
]
