"""Liveness check; operational Gmail/model errors remain visible in /v1/status."""
import json
import urllib.request

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open("http://127.0.0.1:8765/api/state", timeout=5) as response:
    state = json.load(response)
if not state.get("customer_api", {}).get("ready"):
    raise SystemExit(1)
