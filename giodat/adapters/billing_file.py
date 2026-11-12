"""A billing provider that writes reports to a file (DESIGN_LOG 53): the lab has no billing account, and a real
provider is one adapter more behind the same port. One JSON line per report; a repeated idempotency key is skipped,
as a provider ignores it."""
from __future__ import annotations

import json
import os
import threading
import time

from ..ports import BillingProvider


class FileBillingProvider(BillingProvider):
    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _keys(self) -> set[str]:
        if not os.path.exists(self.path):
            return set()
        with open(self.path, encoding="utf-8") as f:
            return {json.loads(line)["idempotency_key"] for line in f if line.strip()}

    def report(self, customer_id: str, period: str, meter: str, quantity: str, idempotency_key: str) -> None:
        with self._lock:
            if idempotency_key in self._keys():
                return
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"customer_id": customer_id, "period": period, "meter": meter,
                                    "quantity": quantity, "idempotency_key": idempotency_key,
                                    "reported_at": time.time()}) + "\n")
