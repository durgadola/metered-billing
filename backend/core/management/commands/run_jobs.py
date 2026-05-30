"""Run background jobs manually."""
from django.core.management.base import BaseCommand
from core.jobs import aggregate_usage, generate_invoices


class Command(BaseCommand):
    help = "Run billing background jobs"

    def add_arguments(self, parser):
        parser.add_argument("job", choices=["aggregate", "invoice", "all"])

    def handle(self, *args, **options):
        job = options["job"]
        if job in ("aggregate", "all"):
            self.stdout.write("Running aggregation...")
            aggregate_usage(hours_back=2160)  # 90 days back for demo
        if job in ("invoice", "all"):
            self.stdout.write("Running invoice generation...")
            generate_invoices()
