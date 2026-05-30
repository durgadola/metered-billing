"""
Authentication helpers.
- API key auth for /v1/ endpoints (scoped to customer)
- Ops token auth for /ops/ endpoints
"""
from django.conf import settings
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from .models import ApiKey


class ApiKeyAuthentication(BaseAuthentication):
    """Verify sk_live_... bearer token, return (customer, api_key)."""

    def authenticate(self, request):
        auth = request.META.get("HTTP_AUTHORIZATION", "")
        if not auth.startswith("Bearer "):
            return None
        raw_key = auth[7:].strip()
        api_key = ApiKey.verify(raw_key, settings.API_KEY_SECRET)
        if api_key is None:
            raise AuthenticationFailed("Invalid or revoked API key.")
        return (api_key.customer, api_key)

    def authenticate_header(self, request):
        return "Bearer"


class OpsTokenAuthentication(BaseAuthentication):
    """Simple static ops token — replace with real auth in production."""

    def authenticate(self, request):
        auth = request.META.get("HTTP_AUTHORIZATION", "")
        if not auth.startswith("Bearer "):
            return None
        token = auth[7:].strip()
        if token != settings.OPS_TOKEN:
            raise AuthenticationFailed("Invalid ops token.")
        return ("ops", None)

    def authenticate_header(self, request):
        return "Bearer"


# ---------------------------------------------------------------------------
# Tenant-scoped querysets
# ---------------------------------------------------------------------------
# These are used by views via: UsageEvent.scoped(request).filter(...)
# The customer scope is baked into the queryset so a view author cannot 
# accidentally return cross-tenant data by forgetting a filter.

class ScopedManager:
    """
    Mixin that adds a .scoped(request) classmethod to any model.
    Returns a queryset already filtered to request.user (the customer).
    Views call Model.scoped(request).filter(...) instead of Model.objects.filter(...).
    """
    @classmethod
    def scoped(cls, request):
        """Return a queryset restricted to the authenticated customer."""
        customer = request.user
        if not hasattr(customer, 'email'):
            from rest_framework.exceptions import AuthenticationFailed
            raise AuthenticationFailed("Customer scope required.")
        return cls.objects.filter(customer=customer)
