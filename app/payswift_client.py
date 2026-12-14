"""Bounded PaySwift requests with a stable caller-supplied payout key."""

import asyncio
import logging

import httpx

from app.config import settings

logger = logging.getLogger(__name__)
RETRYABLE_CODES = {429, 500, 502, 503, 504}


class PaySwiftClient:
    def __init__(self, base_url=None):
        self.base_url = (base_url or settings.PAYSWIFT_BASE_URL).rstrip("/")
        self.headers = (
            {"Authorization": f"Bearer {settings.PAYSWIFT_API_TOKEN}"}
            if settings.PAYSWIFT_API_TOKEN else {}
        )

    async def check_health(self):
        if not self.base_url:
            return False
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.get(f"{self.base_url}/health", headers=self.headers)
                return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def create_payout(self, rider_id, amount, reference, idempotency_key):
        if not self.base_url:
            return {"error": "PaySwift is not configured"}
        headers = {**self.headers, "Idempotency-Key": idempotency_key}
        payload = {"rider_id": rider_id, "amount": amount, "reference": reference}
        try:
            async with asyncio.timeout(8.0), httpx.AsyncClient(timeout=3.0) as client:
                for attempt in range(3):
                    try:
                        response = await client.post(
                            f"{self.base_url}/v1/payouts", json=payload, headers=headers,
                        )
                    except httpx.TransportError:
                        response = None
                    if response is not None:
                        if response.status_code in (200, 201):
                            data = response.json()
                            if (
                                isinstance(data, dict)
                                and isinstance(data.get("payout_id"), str) and data["payout_id"]
                                and data.get("rider_id") == rider_id
                                and type(data.get("amount")) is int and data["amount"] == amount
                                and data.get("status") in ("processed", "paid")
                            ):
                                return data
                            return {"error": "PaySwift returned an unconfirmed payout response"}
                        if response.status_code not in RETRYABLE_CODES:
                            if response.status_code != 409 or response.json().get("error") != "request_in_progress":
                                return {"error": f"PaySwift returned HTTP {response.status_code}"}
                    if attempt < 2:
                        await asyncio.sleep(0.25 * (2 ** attempt))
        except (TimeoutError, httpx.HTTPError, ValueError, AttributeError):
            logger.info("PaySwift confirmation could not be obtained")
        return {"error": "PaySwift is unavailable or the payout was not confirmed"}


payswift_client = PaySwiftClient()
