"""Seed command: creates realistic demo data."""
import random
import uuid
from datetime import date, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from core.models import (
    Customer, ApiKey, PricePlan, PriceTier, CustomerPlan,
    UsageEvent, UsageWindow, Invoice
)


ENDPOINTS = [
    "/api/v1/analyze", "/api/v1/embed", "/api/v1/classify",
    "/api/v1/summarize", "/api/v1/translate",
]

CUSTOMERS_DATA = [
    ("Acme Corp", "billing@acme.com"),
    ("TechFlow Inc", "ops@techflow.io"),
    ("DataPipe Ltd", "finance@datapipe.com"),
    ("Startup XYZ", "admin@startupxyz.co"),
    ("Enterprise Co", "accounts@enterprise.co"),
]


class Command(BaseCommand):
    help = "Seed the database with demo data"

    def handle(self, *args, **options):
        self.stdout.write("Seeding database...")
        secret = settings.API_KEY_SECRET

        # Price plan
        plan, _ = PricePlan.objects.get_or_create(name="Standard Tiered")
        if not plan.tiers.exists():
            PriceTier.objects.bulk_create([
                PriceTier(plan=plan, units_from=0, units_to=10_000, rate_millicents_per_unit=0),
                PriceTier(plan=plan, units_from=10_000, units_to=100_000, rate_millicents_per_unit=100),
                PriceTier(plan=plan, units_from=100_000, units_to=None, rate_millicents_per_unit=50),
            ])

        api_keys_output = []
        customers = []

        for name, email in CUSTOMERS_DATA:
            customer, _ = Customer.objects.get_or_create(email=email, defaults={"name": name})
            customers.append(customer)
            CustomerPlan.objects.get_or_create(
                customer=customer, plan=plan,
                defaults={"effective_from": date(2024, 1, 1)},
            )
            if not customer.api_keys.filter(revoked_at__isnull=True).exists():
                raw_key = ApiKey.generate()
                ApiKey.objects.create(
                    customer=customer, name="default",
                    key_prefix=raw_key[:8],
                    key_hash=ApiKey.hash_key(raw_key, secret),
                )
                api_keys_output.append(f"  {email}: {raw_key}")

        # Usage events
        now = timezone.now()
        two_months_ago = now - timedelta(days=60)
        batch = []

        for customer in customers:
            api_key = customer.api_keys.filter(revoked_at__isnull=True).first()
            n_events = random.randint(800, 4000)
            for _ in range(n_events):
                ts = two_months_ago + timedelta(
                    seconds=random.randint(0, int((now - two_months_ago).total_seconds()))
                )
                units = random.choices([
                    random.randint(1, 10),
                    random.randint(10, 100),
                    random.randint(100, 2000)
                ], weights=[0.7, 0.25, 0.05])[0]
                batch.append(UsageEvent(
                    request_id=f"req_{uuid.uuid4().hex}",
                    customer=customer,
                    api_key=api_key,
                    endpoint=random.choice(ENDPOINTS),
                    units=units,
                    event_timestamp=ts,
                    window_hour=ts.replace(minute=0, second=0, microsecond=0),
                ))
                if len(batch) >= 500:
                    UsageEvent.objects.bulk_create(batch, ignore_conflicts=True)
                    batch = []
        if batch:
            UsageEvent.objects.bulk_create(batch, ignore_conflicts=True)

        # Aggregate
        from django.db.models import Sum, Count
        rows = (
            UsageEvent.objects
            .values("customer_id", "window_hour")
            .annotate(total_units=Sum("units"), event_count=Count("id"))
        )
        for row in rows:
            UsageWindow.objects.update_or_create(
                customer_id=row["customer_id"],
                window_hour=row["window_hour"],
                defaults={"total_units": row["total_units"], "event_count": row["event_count"]},
            )

        # Invoices for past 2 months
        from core.jobs import generate_invoices
        today = date.today()
        first_of_this_month = today.replace(day=1)
        last_month_start = (first_of_this_month - timedelta(days=1)).replace(day=1)
        prev_month_start = (last_month_start - timedelta(days=1)).replace(day=1)
        generate_invoices(for_month=last_month_start)
        generate_invoices(for_month=prev_month_start)

        # Write ALL active raw keys to .generated_keys for the traffic generator
        # We can only write keys we just created (raw keys not stored in DB)
        # If this is a fresh seed, all keys are new. On re-run, no new keys written.
        from pathlib import Path
        keys_file = Path(settings.BASE_DIR) / ".generated_keys"
        if api_keys_output:
            mode = "a" if keys_file.exists() and keys_file.stat().st_size > 0 else "w"
            with open(keys_file, mode) as f:
                if mode == "w":
                    f.write("# Auto-generated by seed. Used by scripts/generate_traffic.py\n")
                for line in api_keys_output:
                    f.write(line.strip() + "\n")
            self.stdout.write(f"  Keys written to {keys_file}")
        else:
            if keys_file.exists():
                self.stdout.write(f"  Keys file exists: {keys_file}")
            else:
                self.stdout.write("  WARNING: No new keys generated and no keys file found.")
                self.stdout.write("  Delete the DB and re-run seed to regenerate keys.")

        self.stdout.write(self.style.SUCCESS("\nSeed complete!"))
        if api_keys_output:
            self.stdout.write("\nNew API Keys:")
            for line in api_keys_output:
                self.stdout.write(line)
        self.stdout.write(f"\nOps token: {settings.OPS_TOKEN}")
        self.stdout.write(f"Customers: {Customer.objects.count()}")
        self.stdout.write(f"Events:    {UsageEvent.objects.count()}")
        self.stdout.write(f"Windows:   {UsageWindow.objects.count()}")
        self.stdout.write(f"Invoices:  {Invoice.objects.count()}")
