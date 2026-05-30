#!/usr/bin/env python3
"""
Traffic generator — simulates ongoing API usage from multiple customers.
Reads API keys printed by 'python manage.py seed' from backend/.generated_keys

Usage:
    # First, make sure seed has run:
    cd backend && python manage.py seed

    # Then run generator from project root:
    python scripts/generate_traffic.py
    python scripts/generate_traffic.py --rate 50 --duration 120
    python scripts/generate_traffic.py --rate 5 --duration 0   # run forever

Options:
    --rate      Events per second across all customers (default: 10)
    --duration  Seconds to run, 0 = forever (default: 60)
    --url       Backend URL (default: http://localhost:8000)
    --batch     Events per HTTP POST (default: 25)
"""
import argparse
import json
import os
import random
import sys
import time
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
import urllib.request
import urllib.error

ENDPOINTS = [
    "/api/v1/analyze", "/api/v1/embed", "/api/v1/classify",
    "/api/v1/summarize", "/api/v1/translate",
]

def pick_units():
    r = random.random()
    if r < 0.70:
        return random.randint(1, 10)
    elif r < 0.95:
        return random.randint(10, 100)
    else:
        return random.randint(100, 2000)


def post_events(url: str, raw_key: str, events: list) -> dict:
    payload = json.dumps({"events": events}).encode()
    req = urllib.request.Request(
        f"{url}/v1/events",
        data=payload,
        headers={
            "Authorization": f"Bearer {raw_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return {"error": e.code, "accepted": 0, "errors": [e.read().decode()]}
    except Exception as e:
        return {"error": str(e), "accepted": 0, "errors": []}


def load_keys(project_root: Path) -> list:
    """Load raw API keys from .generated_keys file written by seed command."""
    keys_file = project_root / "backend" / ".generated_keys"
    if not keys_file.exists():
        print(f"ERROR: {keys_file} not found.")
        print("Run this first: cd backend && python manage.py seed")
        sys.exit(1)

    keys = []
    with open(keys_file) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                parts = line.split(":", 1)
                if len(parts) == 2:
                    keys.append((parts[0].strip(), parts[1].strip()))
    if not keys:
        print("No API keys found in .generated_keys. Re-run: python manage.py seed")
        sys.exit(1)
    return keys


def check_backend(url: str):
    try:
        urllib.request.urlopen(f"{url}/v1/invoices", timeout=3)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return  # backend is up
    except Exception as e:
        print(f"ERROR: Cannot reach backend at {url}: {e}")
        print("Make sure the backend is running: python manage.py runserver")
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Simulate API usage traffic")
    parser.add_argument("--rate",     type=float, default=10,   help="Events/sec (default 10)")
    parser.add_argument("--duration", type=float, default=60,   help="Seconds to run, 0=forever (default 60)")
    parser.add_argument("--url",      default="http://localhost:8000", help="Backend URL")
    parser.add_argument("--batch",    type=int,   default=25,   help="Events per POST batch (default 25)")
    parser.add_argument("--late",     type=float, default=0.05, help="Fraction of late-arriving events (default 0.05)")
    args = parser.parse_args()

    project_root = Path(__file__).resolve().parent.parent
    keys = load_keys(project_root)

    print(f"Backend: {args.url}")
    check_backend(args.url)

    print(f"Loaded {len(keys)} API keys: {[e for e, _ in keys]}")
    print(f"Rate: {args.rate} events/sec | Batch: {args.batch} | Late fraction: {args.late*100:.0f}%")
    print(f"Duration: {'forever' if args.duration == 0 else f'{args.duration}s'}")
    print("\nGenerating traffic... Ctrl+C to stop\n")

    interval = 1.0 / args.rate
    batches = {email: [] for email, _ in keys}
    total_sent = total_dupes = total_errors = 0
    start = time.time()

    try:
        while True:
            elapsed = time.time() - start
            if args.duration > 0 and elapsed >= args.duration:
                break

            # Pick a random customer
            email, raw_key = random.choice(keys)

            # Occasionally generate a late-arriving event (up to 2 hours ago)
            if random.random() < args.late:
                ts = (datetime.now(timezone.utc) - timedelta(
                    seconds=random.randint(300, 7200)
                )).isoformat().replace("+00:00", "Z")
            else:
                ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

            batches[email].append({
                "request_id": f"gen_{uuid.uuid4().hex}",
                "endpoint":   random.choice(ENDPOINTS),
                "units":      pick_units(),
                "timestamp":  ts,
            })

            # Flush full batches
            if len(batches[email]) >= args.batch:
                result = post_events(args.url, raw_key, batches[email])
                total_sent  += result.get("accepted", 0)
                total_dupes += result.get("duplicates", 0)
                total_errors += len(result.get("errors", []))
                batches[email] = []

                rate_actual = total_sent / elapsed if elapsed > 0 else 0
                print(
                    f"  t={elapsed:6.1f}s | sent={total_sent:6d} | "
                    f"rate={rate_actual:5.1f}/s | dupes={total_dupes} | errors={total_errors}",
                    end="\r",
                )

            time.sleep(interval)

    except KeyboardInterrupt:
        print("\n\nStopped by user.")

    # Flush remaining
    for (email, raw_key), batch in zip(keys, batches.values()):
        if batch:
            result = post_events(args.url, raw_key, batch)
            total_sent += result.get("accepted", 0)

    elapsed = time.time() - start
    print(f"\nTotal: {total_sent} events in {elapsed:.1f}s ({total_sent/elapsed:.1f}/s avg)")
    print(f"Duplicates: {total_dupes} | Errors: {total_errors}")
    print("\nRun aggregation to roll into usage windows:")
    print("  cd backend && python manage.py run_jobs aggregate")
