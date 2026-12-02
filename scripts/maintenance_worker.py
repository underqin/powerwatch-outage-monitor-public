#!/usr/bin/env python3
"""Explicit maintenance worker; demo mode makes no network calls."""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from monitor.maintenance import GoogleREST, MaintenanceStore, pull_once, validate_subscription


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--data-dir', required=True)
    parser.add_argument('--demo', action='store_true')
    parser.add_argument('--subscription')
    parser.add_argument('--account', help='Explicit gcloud account for local live integration')
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if not args.demo and not (args.subscription and args.account):
        parser.error('Live mode requires --subscription and --account')
    if args.demo and (args.subscription or args.account):
        parser.error('Demo cannot use live credentials or subscriptions')
    if not args.demo:
        validate_subscription(args.subscription)
    store = MaintenanceStore(Path(args.data_dir) / 'maintenance.sqlite3')
    if args.demo:
        fixtures = Path(__file__).resolve().parents[1] / 'tests/fixtures/maintenance'
        fixture = json.loads((fixtures / 'scheduled.json').read_text())
        store.ingest(fixture, source='demo')
        class DemoAPI(GoogleREST):
            def call(self, url, payload=None):
                filename = 'subblocks.json' if '/reservationSubBlocks' in url else 'blocks.json'
                return json.loads((fixtures / filename).read_text())
        store.process(DemoAPI(lambda: 'unused'), source='demo')
        print(json.dumps(store.records(), ensure_ascii=False, indent=2))
        return
    def token():
        result = subprocess.run(['gcloud', 'auth', 'print-access-token', '--account', args.account],
                                capture_output=True, text=True, timeout=30)
        if result.returncode or not result.stdout.strip():
            raise RuntimeError('gcloud credential unavailable')
        return result.stdout.strip()
    api = GoogleREST(token)
    while True:
        failed = False
        try:
            pull_once(api, args.subscription, store)
        except Exception:
            failed = True
            print('Pub/Sub pull/ACK failed; retrying (credentials and payload omitted)', file=sys.stderr)
        store.process(api, source='pubsub')
        if args.once:
            if failed or any(r['status'] == 'retry' and r['source'] == 'pubsub' for r in store.records()):
                raise SystemExit(1)
            break
        time.sleep(10)


if __name__ == '__main__':
    main()
