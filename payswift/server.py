"""Local PaySwift sandbox with restart-safe idempotency."""

import json
import os
import random
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

DB_PATH = os.getenv("PAYSWIFT_SANDBOX_DB", "payswift.sqlite")
ENABLE_RESET = os.getenv("QUICKDROP_ENABLE_TEST_RESET", "").lower() in ("1", "true")
CHAOS = os.getenv("PROVIDER_CHAOS", "off").lower() == "on"


@contextmanager
def connect():
    db = sqlite3.connect(DB_PATH, timeout=10)
    try:
        with db:
            yield db
    finally:
        db.close()


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body):
        content = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/health":
            return self.reply(200, {"status": "ok"})
        if url.path != "/v1/payouts":
            return self.reply(404, {"error": "not_found"})
        rider_id = parse_qs(url.query).get("rider_id", [None])[0]
        with connect() as db:
            if rider_id:
                rows = db.execute("SELECT response FROM payouts WHERE rider_id = ? ORDER BY rowid", (rider_id,))
            else:
                rows = db.execute("SELECT response FROM payouts ORDER BY rowid")
            payouts = [json.loads(row[0]) for row in rows]
        self.reply(200, {"data": payouts, "count": len(payouts)})

    def do_POST(self):
        url = urlsplit(self.path)
        if url.path == "/test/reset" and ENABLE_RESET:
            rider_id = parse_qs(url.query).get("rider_id", [None])[0]
            with connect() as db:
                if rider_id:
                    db.execute("DELETE FROM payouts WHERE rider_id = ?", (rider_id,))
                else:
                    db.execute("DELETE FROM payouts")
            return self.reply(200, {"status": "ok"})
        if url.path != "/v1/payouts":
            return self.reply(404, {"error": "not_found"})

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                return self.reply(400, {"error": "invalid_payload_size"})
            data = json.loads(self.rfile.read(length))
            rider_id, amount, reference = (data[field] for field in ("rider_id", "amount", "reference"))
        except (KeyError, TypeError, ValueError):
            return self.reply(400, {"error": "invalid_json"})

        key = self.headers.get("Idempotency-Key", "")
        if (
            not isinstance(rider_id, str) or not re.fullmatch(r"R[0-9]{1,29}", rider_id)
            or type(amount) is not int or not 1 <= amount <= 10000
            or not isinstance(reference, str) or not 0 < len(reference) <= 255
            or not 0 < len(key) <= 128
        ):
            return self.reply(400, {"error": "invalid_payout"})
        if CHAOS and random.random() < float(os.getenv("PROVIDER_ERROR_RATE", "0.15")):
            return self.reply(503, {"error": "service_unavailable"})
        if CHAOS and random.random() < float(os.getenv("PROVIDER_SLOW_RATE", "0.10")):
            time.sleep(float(os.getenv("PROVIDER_SLOW_SECONDS", "8")))

        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            stored = db.execute("SELECT response FROM payouts WHERE payment_key = ?", (key,)).fetchone()
            if stored is not None:
                payout = json.loads(stored[0])
                if (payout["rider_id"], payout["amount"], payout["reference"]) != (rider_id, amount, reference):
                    return self.reply(409, {"error": "idempotency_key_reused"})
            else:
                payout = {
                    "payout_id": f"pout_{uuid4().hex}",
                    "rider_id": rider_id,
                    "amount": amount,
                    "reference": reference,
                    "status": "processed",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                db.execute(
                    "INSERT INTO payouts (payment_key, rider_id, response) VALUES (?, ?, ?)",
                    (key, rider_id, json.dumps(payout)),
                )
        if CHAOS and stored is None and random.random() < float(os.getenv("PROVIDER_LOST_RESPONSE_RATE", "0.05")):
            return self.reply(504, {"error": "gateway_timeout"})
        self.reply(200 if stored is not None else 201, payout)


if __name__ == "__main__":
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS payouts "
            "(payment_key TEXT PRIMARY KEY, rider_id TEXT NOT NULL, response TEXT NOT NULL)"
        )
    host = os.getenv("BIND_HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8081"))
    print(f"PaySwift sandbox listening on {host}:{port}", flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
