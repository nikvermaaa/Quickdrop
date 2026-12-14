"""Run historical scenarios on a disposable, reset-enabled demo stack."""

import argparse
import json
from pathlib import Path

import httpx

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "conversations.json"


def request_json(client, method, url, **options):
    response = client.request(method, url, **options)
    response.raise_for_status()
    return response.json()


def verify_scenario(client, app_url, pay_url, scenario):
    rider_id = scenario["rider_id"]
    for service in (app_url, pay_url):
        reset = request_json(client, "POST", f"{service}/test/reset")
        if reset.get("status") != "ok":
            raise ValueError(f"Reset failed for {service}")

    replies = []
    for turn in scenario["turns"]:
        if turn["from"] == "rider":
            response = request_json(client, "POST", f"{app_url}/messages", json={
                "message_id": turn["message_id"],
                "rider_id": rider_id,
                "text": turn["text"],
                "received_at": turn["received_at"],
            })
            replies.append(response["reply"])

    payouts = request_json(client, "GET", f"{pay_url}/v1/payouts")["data"]
    pending = request_json(client, "GET", f"{app_url}/ops/pending")
    expected = scenario["expected"]
    reasons = []
    if any(row["rider_id"] != rider_id for row in payouts + pending):
        reasons.append("Side effect on a different rider")
    payout_amount = sum(row["amount"] for row in payouts if row["rider_id"] == rider_id)
    approval_amount = sum(
        row["amount"] or 0 for row in pending if row["rider_id"] == rider_id and row["type"] == "approval"
    )
    alternatives = expected.get("one_of", [expected])
    values = [(option.get("payout", 0), option.get("approval") or 0) for option in alternatives]
    if (payout_amount, approval_amount) not in values:
        reasons.append(f"Payout/approval expected {values}, got {(payout_amount, approval_amount)}")

    has_escalation = any(row["rider_id"] == rider_id and row["type"] == "escalation" for row in pending)
    escalation = expected.get("escalation", "no")
    if (escalation == "required" and not has_escalation) or (escalation == "no" and has_escalation):
        reasons.append(f"Escalation expectation: {escalation}, observed: {has_escalation}")
    combined = " ".join(replies).casefold()
    for mention in expected.get("reply_mentions", []):
        if str(mention).casefold() not in combined:
            reasons.append(f"Missing reply mention {mention!r}")
    return reasons


def run_evals(app_url, pay_url):
    scenarios = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    if not scenarios:
        raise ValueError("No evaluation scenarios found")
    passed = 0
    with httpx.Client(timeout=35) as client:
        for endpoint in (f"{app_url}/ready", f"{pay_url}/health"):
            if request_json(client, "GET", endpoint).get("status") != "ok":
                raise ValueError(f"Service is not ready: {endpoint}")
        for number, scenario in enumerate(scenarios, 1):
            try:
                reasons = verify_scenario(client, app_url, pay_url, scenario)
            except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
                reasons = [str(error)]
            passed += not reasons
            print(f"[{'FAIL' if reasons else 'PASS'}] {number:02d} {scenario['rider_id']} {scenario['scenario']}")
            for reason in reasons:
                print(f"  {reason}")
    print(f"{passed}/{len(scenarios)} scenarios passed.")
    return 0 if passed == len(scenarios) else 1


if __name__ == "__main__":
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app_url")
    parser.add_argument("--payswift-url", default=os.getenv("PAYSWIFT_BASE_URL", "http://localhost:8081"))
    args = parser.parse_args()
    try:
        raise SystemExit(run_evals(args.app_url.rstrip("/"), args.payswift_url.rstrip("/")))
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f"Evaluation could not start: {error}\n")
