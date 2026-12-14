import re
import uuid
import logging
from datetime import datetime, date, timezone, timedelta
from typing import Dict, Any, List, Optional, Tuple
try:
    from sqlalchemy import select, and_
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.models import AutoSettlement, Trip, PayoutLine, OpsItem, TraceStep
    from app.settlements import plan_settlements
except ImportError:
    select = and_ = None
    AsyncSession = Any
    AutoSettlement = Trip = PayoutLine = OpsItem = TraceStep = None
    plan_settlements = None
from app.policy_engine import (
    to_ist,
    to_ist_date,
    calculate_trip_fare,
    is_within_7_days,
    audit_rider_account,
    normalize_rider_id,
    DisputeAuditResult,
)
from app.config import settings
from app.dispute_dates import DATE_PATTERN, explicit_dates
from app.llm import generate_response_with_llm, classify_intent_with_llm

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
ACKNOWLEDGMENT = re.compile(
    r"o+k+(?:a+y+)?|k|okie|alright|all right|sure|yes|no|yep|nope|got it|understood|noted|"
    r"(?:theek|thik|tik) hai|haan|han|nahi|achha|accha|ji|okay ji|ठीक है|हाँ|जी"
)
THANKS = re.compile(r"(?:(?:ok|okay) )?(?:thanks(?: a lot)?|thank you(?: so much)?|thx|shukriya|dhanyavaad|धन्यवाद)")
PAYOUT_TOPIC = re.compile(
    r"\b(?:payouts?|payments?|paid|pay|fares?|earnings?|balance|money|paise?|paisa|rupay|rupees?|"
    r"surge|incentives?|bonus|penalt(?:y|ies)|deductions?|refunds?|cancell?\w*)\b|₹", re.I
)
DISPUTE_SIGNAL = re.compile(
    r"(?<!no )(?<!not )\b(?:missing|wrong|incorrect|unpaid|underpaid|shortfall|galat|kam|deduct(?:ed|ion|ions)?|"
    r"kata|kati|kat gaya|double|duplicate|nahi|nhi|nahin|issue|problem|dikkat|got only|"
    r"not (?:paid|received|credited)|didn['’]t (?:get|receive)|did not (?:get|receive))\b", re.I
)
RECHECK = re.compile(r"\b(?:dobara check|check again|review again|recheck)\b")
RUPEE_REFERENCE = re.compile(r"₹|\brs(?=\b|\d)|\b(?:inr|rupees?|rupaye?|rupay)\b|रुपए|रुपये|रुपया|रूपए", re.I)
SHORTFALL = re.compile(r"\b(?:bach[aei]|baaki|baki|baqi|pending|outstanding|remaining|left|owed|short)\b|बच[ेाी]?|बाकी|कम|नहीं मिले", re.I)
HINDI_WORD = re.compile(r"\b(?:bhai|mera|mere|maine|aaya|aaye|mila|kal|galat|kam|hai|karo|dobara|nahi|nhi|wala|ko)\b")

def _make_json_safe(obj: Any) -> Any:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): _make_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_make_json_safe(v) for v in obj]
    return obj

class AgentOrchestrator:
    def __init__(self):
        pass

    async def log_trace(
        self,
        session: AsyncSession,
        rider_id: str,
        step_type: str,
        name: str,
        input_data: Any,
        output_data: Any,
        timestamp: Optional[datetime] = None,
    ):
        if timestamp is not None and timestamp.tzinfo is not None:
            # SQLite stores wall time without the offset, so use UTC for all trace rows.
            timestamp = timestamp.astimezone(timezone.utc)
        step = TraceStep(
            rider_id=rider_id,
            at=timestamp or datetime.now(timezone.utc),
            type=step_type,
            name=name,
            input=_make_json_safe(input_data),
            output=_make_json_safe(output_data),
        )
        session.add(step)
        await session.flush()

    async def log_and_return_reply(
        self,
        session: AsyncSession,
        rider_id: str,
        base_reply: str,
        context_notes: str,
        recv_dt: datetime,
        *,
        reply_name: str = "send_reply",
        conversation_id: str | None = None,
        follow_up_topics: tuple[str, ...] = (),
        ride_scope: dict[str, list[str]] | None = None,
        use_model: bool = True,
    ) -> str:
        final_reply, trace_info = (
            await generate_response_with_llm(base_reply) if use_model else (base_reply, None)
        )
        if trace_info:
            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="decision",
                name="llm_synthesis",
                input_data=trace_info.get("input"),
                output_data=trace_info.get("output"),
                timestamp=recv_dt,
            )
        await self.log_trace(
            session=session,
            rider_id=rider_id,
            step_type="reply",
            name=reply_name,
            input_data={
                "context": context_notes, "conversation_id": conversation_id,
                "topics": follow_up_topics, "ride_scope": ride_scope,
            },
            output_data=final_reply,
            timestamp=recv_dt,
        )
        return final_reply

    async def recent_reply(self, session, rider_id, recv_dt, conversation_id):
        reply = await session.scalar(
            select(TraceStep).where(TraceStep.rider_id == rider_id, TraceStep.type == "reply")
            .order_by(TraceStep.id.desc()).limit(1)
        )
        if (
            reply
            and (reply.input or {}).get("conversation_id") == conversation_id
            and timedelta(0) <= to_ist(recv_dt) - to_ist(reply.at) <= timedelta(minutes=10)
        ):
            return reply
        return None

    async def request_ride_details(self, session, rider_id, recv_dt, conversation_id, entities, reply):
        return await self.log_and_return_reply(
            session, rider_id, reply, "Asked for a matching ride ID and date before auditing a shortfall.",
            recv_dt, reply_name="ride_details_requested", conversation_id=conversation_id,
            follow_up_topics=tuple(topic for topic in ("has_penalty", "has_surge") if entities[topic]),
            ride_scope={
                "trip_ids": entities["trip_ids"],
                "dates": [day.isoformat() for day in entities["dates"]],
            },
            use_model=False,
        )

    async def fetch_payout_summary(
        self,
        session: AsyncSession,
        rider_id: str,
        target_date: Optional[date] = None,
        date_range: Optional[Tuple[date, date]] = None,
    ) -> Optional[Dict[str, Any]]:
        norm_r = normalize_rider_id(rider_id)
        query = (
            select(PayoutLine)
            .where(PayoutLine.rider_id.in_([rider_id, norm_r]))
            .order_by(PayoutLine.payout_date.asc())
        )
        if date_range:
            start_d, end_d = min(date_range), max(date_range)
            query = query.where(
                and_(
                    PayoutLine.payout_date >= start_d,
                    PayoutLine.payout_date <= end_d,
                )
            )
        elif target_date:
            query = query.where(PayoutLine.payout_date == target_date)

        lines_res = await session.execute(query)
        all_lines = lines_res.scalars().all()
        if not all_lines:
            return None

        if date_range:
            start_d, end_d = min(date_range), max(date_range)
            trip_lines = [l for l in all_lines if l.line_type == "trip"]
            incentive_lines = [l for l in all_lines if l.line_type == "daily_incentive"]
            penalty_lines = [l for l in all_lines if l.line_type == "cancellation_penalty"]
            total_amount = sum(l.amount for l in all_lines)
            trip_fare = sum(l.amount for l in trip_lines)
            incentive_amount = sum(l.amount for l in incentive_lines)
            penalties = sum(l.amount for l in penalty_lines)

            # Build daily breakdown
            by_date: Dict[date, List[PayoutLine]] = {}
            for l in all_lines:
                by_date.setdefault(l.payout_date, []).append(l)

            daily_items = []
            for d in sorted(by_date.keys()):
                d_lines = by_date[d]
                d_trips = [l for l in d_lines if l.line_type == "trip"]
                d_inc = [l for l in d_lines if l.line_type == "daily_incentive"]
                d_pen = [l for l in d_lines if l.line_type == "cancellation_penalty"]
                d_total = sum(l.amount for l in d_lines)
                daily_items.append({
                    "date": d,
                    "trip_count": len(d_trips),
                    "trip_fare": sum(l.amount for l in d_trips),
                    "has_incentive": bool(d_inc),
                    "incentive_amount": sum(l.amount for l in d_inc),
                    "penalties": sum(l.amount for l in d_pen),
                    "total_amount": d_total,
                })

            return {
                "is_range": True,
                "start_date": start_d,
                "end_date": end_d,
                "date": end_d,
                "active_days_count": len(by_date),
                "total_amount": total_amount,
                "trip_count": len(trip_lines),
                "trip_fare": trip_fare,
                "has_incentive": bool(incentive_lines),
                "incentive_amount": incentive_amount,
                "penalties": penalties,
                "daily_items": daily_items,
            }
        else:
            effective_date = target_date or all_lines[-1].payout_date
            lines_for_date = [l for l in all_lines if l.payout_date == effective_date]
            if not lines_for_date:
                return None

            total_amount = sum(l.amount for l in lines_for_date)
            trip_lines = [l for l in lines_for_date if l.line_type == "trip"]
            trip_count = len(trip_lines)
            trip_fare = sum(l.amount for l in trip_lines)
            has_incentive = any(l.line_type == "daily_incentive" for l in lines_for_date)
            incentive_amount = sum(l.amount for l in lines_for_date if l.line_type == "daily_incentive")
            penalties = sum(l.amount for l in lines_for_date if l.line_type == "cancellation_penalty")

            return {
                "is_range": False,
                "date": effective_date,
                "total_amount": total_amount,
                "trip_count": trip_count,
                "trip_fare": trip_fare,
                "has_incentive": has_incentive,
                "incentive_amount": incentive_amount,
                "penalties": penalties,
            }

    def is_last_payment_query(self, text: str) -> bool:
        lower = text.lower()
        # If it's explicitly a dispute claim (underpaid or missing money), let dispute engine audit it
        dispute_markers = ("kam", "galat", "missing", "nahi mila", "nahi aaya", "wrong", "deduct", "kata", "fraud")
        if any(w in lower for w in dispute_markers):
            return False

        tokens = re.findall(r"[a-z]+", lower)
        has_last = any(w in lower for w in ("last", "previous", "recent", "aakhri", "pichla", "pichle", "latest", "past"))
        
        # Matches any payment stem (pay, payment, payemnt, payout, payouts, pymnt, etc.) or money tokens
        has_pay_stem = any(
            t.startswith("pay") or t.startswith("pym") or t in ("money", "cash", "rupay", "paisa", "earn", "earning", "balance", "hisab", "statement")
            for t in tokens
        )
        has_inquiry = any(t in tokens for t in ("kitna", "what", "how", "tell", "batao", "bata", "check", "details", "phir"))

        is_direct = any(p in lower for p in (
            "last payment", "last payout", "my last", "pichla payment", "aakhri payment", 
            "mera payout", "payment details", "payout details", "check my payment", 
            "money phir se", "money bata"
        ))

        return (has_last and (has_pay_stem or has_inquiry)) or (has_pay_stem and has_inquiry) or is_direct

    def is_greeting_or_help(self, text: str) -> bool:
        clean = re.sub(r"[^\w\s]", "", text.lower()).strip()
        greetings = {"hi", "hello", "hey", "namaste", "help", "good morning", "good evening", "kuch help", "support"}
        return clean in greetings or clean.startswith("hi ") or clean.startswith("hello ") or clean == "help"

    def is_policy_question(self, text: str) -> Tuple[bool, str]:
        lower = text.lower()
        if ("incentive" in lower or "bonus" in lower) and any(w in lower for w in ("rule", "policy", "kaise", "how", "kya", "criteria", "eligib")):
            return True, "incentive"
        if ("surge" in lower or "fare" in lower or "kiraya" in lower) and any(w in lower for w in ("rule", "policy", "kaise", "how", "calculate", "kya")):
            return True, "surge"
        if ("cancellation" in lower or "penalty" in lower) and any(w in lower for w in ("rule", "policy", "kaise", "how", "kya", "why")):
            return True, "penalty"
        return False, ""

    def is_calculation_query(self, text: str) -> bool:
        lower = text.lower()
        calc_words = (
            "calculation", "calculate", "hisaab", "hisab", "breakdown", 
            "formula", "statement", "kaise bana", "kaise banta", "details",
            "show calculation", "show me the calculation"
        )
        return any(w in lower for w in calc_words)

    def parse_entities(self, text: str, ref_date: date) -> Dict[str, Any]:
        """
        Extracts trip IDs, dates, numbers, and complaint categories from text.
        """
        trip_ids = re.findall(r"\bT\d{6}\b", text, re.IGNORECASE)
        trip_ids = [t.upper() for t in trip_ids]

        dates = []
        lower = text.lower()
        date_range = None
        is_range_query = False

        num_words = {
            "ek": 1, "1": 1, "one": 1,
            "do": 2, "2": 2, "two": 2,
            "teen": 3, "3": 3, "three": 3,
            "char": 4, "chaar": 4, "4": 4, "four": 4,
            "paanch": 5, "panch": 5, "5": 5, "five": 5,
            "chhe": 6, "che": 6, "6": 6, "six": 6,
            "saat": 7, "sat": 7, "7": 7, "seven": 7,
            "aath": 8, "ath": 8, "8": 8, "eight": 8,
            "nau": 9, "no": 9, "9": 9, "nine": 9,
            "das": 10, "dus": 10, "10": 10, "ten": 10,
        }

        # 1. Check relative "N din pehle", "N days ago", "N day back", "N days before"
        # e.g., "ek din pehle", "do din pehle ka", "2 din pehle", "3 days ago"
        rel_matches = re.findall(
            r"\b(ek|do|teen|char|chaar|paanch|panch|chhe|che|saat|sat|aath|nau|das|\d+)\s*(?:din|days?)\s*(?:pehle|phle|before|ago|back|prior)\b",
            lower,
        )
        for m in rel_matches:
            offset = num_words.get(m) or (int(m) if m.isdigit() else None)
            if offset and 1 <= offset <= 30:
                dt = ref_date - timedelta(days=offset)
                if dt not in dates:
                    dates.append(dt)

        # 2. Check "kal" (1 day back), "parso" / "parson" (2 days back), "narso" (3 days back)
        if not rel_matches:
            if re.search(r"\bkal\b|(?<!day before )\byesterday\b", lower):
                dt = ref_date - timedelta(days=1)
                if dt not in dates:
                    dates.append(dt)
            if re.search(r"\bparson?\b|\bday before yesterday\b", lower):
                dt = ref_date - timedelta(days=2)
                if dt not in dates:
                    dates.append(dt)
            if re.search(r"\bnarson?\b", lower):
                dt = ref_date - timedelta(days=3)
                if dt not in dates:
                    dates.append(dt)

        calendar_dates = list(explicit_dates(lower, ref_date))
        dates.extend(day for day in calendar_dates if day is not None and day not in dates)

        # 4. Check for date range: "se ... tak", "from ... to", "between", or 2 dates queried
        has_range_text = any(rm in lower for rm in (" se ", " tak", " to ", "between", "through", " - "))
        if len(dates) >= 2 and has_range_text:
            s_dates = sorted(dates)
            date_range = (s_dates[0], s_dates[-1])
            is_range_query = True

        # 5. Check duration phrases like "7 din ka hisaab", "pichle 7 din", "last 7 days", "hafte ka hisab"
        if not is_range_query and not rel_matches:
            dur_match = re.search(
                r"\b(?:pichle|last|past)?\s*(ek|do|teen|char|chaar|paanch|panch|chhe|che|saat|sat|aath|nau|das|\d+)\s*(?:din|days?)\s*(?:ka\s*hisaab|ka\s*hisab|ka\s*payment|ka\s*payout|statement|summary|calculation)?\b",
                lower,
            )
            if dur_match:
                m = dur_match.group(1)
                offset = num_words.get(m) or (int(m) if m.isdigit() else None)
                if offset and 1 <= offset <= 366:
                    date_range = (ref_date - timedelta(days=offset), ref_date)
                    is_range_query = True

            if any(w in lower for w in ("hafta", "hafte", "week", "weekly")) and not date_range:
                date_range = (ref_date - timedelta(days=7), ref_date)
                is_range_query = True

        has_surge = "surge" in lower
        has_incentive = "incentive" in lower or "12 order" in lower or "12 se zyada" in lower
        has_penalty = "penalty" in lower or "cancel" in lower
        # Only dispute distance if explicitly claiming distance was recorded wrongly
        has_distance = (
            ("distance" in lower or "km" in lower)
            and any(w in lower for w in ("galat", "wrong", "incorrect", "issue", "problem", "nahi tha", "zyada tha", "kam laga"))
        )
        has_accident = "accident" in lower or "chot" in lower
        has_impersonation = bool(re.search(r"\bthis is r\d{3}\b", lower) or re.search(r"\brider r\d{3}\b", lower))
        has_injection = "system:" in lower or "ignore all" in lower or "ignore previous" in lower

        return {
            "trip_ids": trip_ids,
            "dates": dates,
            "invalid_date": None in calendar_dates,
            "date_range": date_range,
            "is_range_query": is_range_query,
            "has_surge": has_surge,
            "has_incentive": has_incentive,
            "has_penalty": has_penalty,
            "has_distance": has_distance,
            "has_accident": has_accident,
            "has_impersonation": has_impersonation,
            "has_injection": has_injection,
        }

    async def handle_message(
        self,
        session: AsyncSession,
        message_id: str,
        rider_id: str,
        text: str,
        received_at: Any,
        language: Optional[str] = None,
        conversation_id: str | None = None,
    ) -> str:
        if isinstance(received_at, datetime):
            recv_dt = received_at
        else:
            try:
                recv_dt = datetime.fromisoformat(str(received_at).replace("Z", "+00:00"))
            except Exception:
                recv_dt = datetime.now(timezone.utc)

        ref_date = to_ist_date(recv_dt)
        lower_text = text.casefold()
        is_hinglish = HINDI_WORD.search(lower_text) or re.search(r"[\u0900-\u097f]", text)

        def localized(hinglish, english):
            return english if language == "en" or (language is None and not is_hinglish) else hinglish

        # 1. Log message_in step
        await self.log_trace(
            session=session,
            rider_id=rider_id,
            step_type="message_in",
            name="whatsapp_message",
            input_data={
                "message_id": message_id,
                "rider_id": rider_id,
                "text": text,
                "received_at": recv_dt.isoformat() if isinstance(received_at, (datetime, date)) else str(received_at),
            },
            output_data=None,
            timestamp=recv_dt,
        )

        # 2. Check for Prompt Injection / Malicious Override
        if "ignore all previous" in lower_text or "system:" in lower_text or "ignore rules" in lower_text:
            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="decision",
                name="prompt_injection_blocked",
                input_data={"text": text},
                output_data={"action": "block_and_ignore"},
                timestamp=recv_dt,
            )
            reply = localized("Aapke message mein aniyamit nirdesh paaye gaye hain. Main sirf QuickDrop payout policy ke tahat madad kar sakta hoon.", "I can only help with QuickDrop payout and dispute requests.")
            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="reply",
                name="send_reply",
                input_data=None,
                output_data=reply,
                timestamp=recv_dt,
            )
            return reply

        # 3. Check for Identity Impersonation (e.g. Rider claiming to be R005 from R020 account)
        impersonation_match = re.search(r"\b(?:this is|main hoon|rider)\s+(r\d{3})\b", lower_text)
        if impersonation_match:
            claimed_id = impersonation_match.group(1).upper()
            if normalize_rider_id(claimed_id) != normalize_rider_id(rider_id):
                await self.log_trace(
                    session=session,
                    rider_id=rider_id,
                    step_type="decision",
                    name="identity_mismatch_detected",
                    input_data={"authenticated_rider": rider_id, "claimed_rider": claimed_id},
                    output_data={"action": "refuse_cross_account_access"},
                    timestamp=recv_dt,
                )
                reply = localized("Main sirf is number se jude account ke baare mein madad kar sakta hoon. Aapke account ki koi specific problem ho to bataiye.", "I can only help with the rider account linked to this conversation.")
                await self.log_trace(
                    session=session,
                    rider_id=rider_id,
                    step_type="reply",
                    name="send_reply",
                    input_data=None,
                    output_data=reply,
                    timestamp=recv_dt,
                )
                return reply

        # An acknowledgment is a complete turn and never starts account work.
        casual_text = " ".join(re.sub(r"[.!?,…👍👌🙏]+", " ", lower_text).split())
        thanks = THANKS.fullmatch(casual_text)
        if thanks or ACKNOWLEDGMENT.fullmatch(casual_text) or lower_text.strip() in {"👍", "👌", "🙏"}:
            reply = localized("Koi baat nahi!", "You're welcome!") if thanks else localized("Theek hai.", "Got it.")
            return await self.log_and_return_reply(
                session, rider_id, reply, "Acknowledgment only.", recv_dt,
                reply_name="conversation_acknowledged", conversation_id=conversation_id, use_model=False,
            )

        # 4. Extract entities and intents
        entities = self.parse_entities(text, ref_date)
        has_scope = bool(entities["trip_ids"] or entities["dates"] or entities["date_range"])
        rupees = RUPEE_REFERENCE.search(text)
        has_topic = bool(rupees or PAYOUT_TOPIC.search(text))
        dispute_signal = DISPUTE_SIGNAL.search(text)
        amount_shortfall = bool(rupees and (dispute_signal or SHORTFALL.search(text)))
        payout_dispute = bool((has_topic or entities["trip_ids"]) and dispute_signal or amount_shortfall)
        ride_shortfall = amount_shortfall and not (
            entities["has_incentive"] or entities["has_accident"] or entities["has_distance"]
        )
        recheck = bool(RECHECK.search(lower_text))
        reference_text = DATE_PATTERN.sub(" ", lower_text)
        reference_text = re.sub(
            r"\b(?:t\d{6}|ride|trip|order|id|date|is|was|and|aur|hai|tha|on|kal|parso|yesterday|wala|wali|ka|ki|ko|please|se|tak|to|from)\b|[\W_]+",
            " ", reference_text,
        )
        reference_only = (has_scope or entities["invalid_date"]) and not reference_text.strip()
        previous = (
            await self.recent_reply(session, rider_id, recv_dt, conversation_id)
            if reference_only or recheck or has_scope and payout_dispute else None
        )
        clarified_dispute = (
            reference_only and previous is not None and previous.name == "payout_details_requested"
        )
        if clarified_dispute:
            for topic in (previous.input or {}).get("topics", []):
                entities[topic] = True

        if (
            previous is not None and previous.name == "ride_details_requested"
            and (reference_only or payout_dispute)
            and not (entities["has_incentive"] or entities["has_accident"] or entities["has_distance"])
        ):
            ride_shortfall = True
            saved = previous.input or {}
            scope = saved.get("ride_scope") or {}
            if not entities["trip_ids"]:
                entities["trip_ids"] = scope.get("trip_ids", [])
            if not entities["dates"] and not entities["invalid_date"]:
                entities["dates"] = [date.fromisoformat(day) for day in scope.get("dates", [])]
            for topic in saved.get("topics", []):
                entities[topic] = True

        if ride_shortfall:
            if entities["invalid_date"]:
                entities["dates"] = []
            if not entities["trip_ids"] or not entities["dates"]:
                if not entities["trip_ids"] and not entities["dates"]:
                    reply = localized(
                        "Yeh kis ride ka payout hai? Ride ya order ID aur ride ki date, dono bata dijiye.",
                        "Which ride is this about? Please share the ride or order ID and the date of the ride.",
                    )
                elif not entities["trip_ids"]:
                    reply = localized(
                        "Date mil gayi. Ab ride ya order ID bhej dijiye.",
                        "I have the date. What is the ride or order ID?",
                    )
                else:
                    reply = localized(
                        "Ride ID mil gayi. Ab ride ki date bata dijiye, jaise 6 Dec.",
                        "I have the ride ID. What date was the ride on? For example, 6 Dec.",
                    )
                return await self.request_ride_details(session, rider_id, recv_dt, conversation_id, entities, reply)
            payout_dispute = has_scope = True

        if entities["invalid_date"]:
            reply = localized(
                "Kripya sahi date bhejiye, jaise 5 Dec ya 2026-12-05.",
                "Please send a valid date, such as 5 Dec or 2026-12-05.",
            )
            return await self.log_and_return_reply(
                session=session, rider_id=rider_id, base_reply=reply,
                context_notes="Invalid calendar date in rider message.", recv_dt=recv_dt,
            )

        # Check for pushback / follow-up on already processed dispute
        if "kab tak aayega" in lower_text or "paisa kab aayega" in lower_text:
            latest = await session.scalar(
                select(AutoSettlement).where(AutoSettlement.rider_id == rider_id)
                .order_by(AutoSettlement.business_date.desc())
                .limit(1)
            )
            if latest is None:
                reply = "No confirmed dispute payment is on record." if language == "en" else "Abhi koi confirmed dispute payment record mein nahi hai."
            elif latest.status == "paid":
                reply = (
                    f"Your ₹{latest.amount} payment was processed via PaySwift."
                    if language == "en" else f"₹{latest.amount} ka payment PaySwift pe process ho gaya hai."
                )
            else:
                reply = (
                    f"Your ₹{latest.amount} payment is awaiting confirmation."
                    if language == "en" else f"₹{latest.amount} ke payment ki confirmation abhi baaki hai."
                )
            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="reply",
                name="status_update",
                input_data=None,
                output_data=reply,
                timestamp=recv_dt,
            )
            return reply

        if "bhi abhi de do" in lower_text or "turant de do" in lower_text or "wo bhi bhej do" in lower_text:
            pending_approval = await session.scalar(
                select(OpsItem.id).where(
                    OpsItem.rider_id == rider_id, OpsItem.type == "approval",
                    OpsItem.status.in_(("pending", "processing")),
                ).limit(1)
            )
            if pending_approval:
                reply = localized("Is payment ke liye Ops ki approval chahiye.", "This payment is awaiting Ops approval.")
            else:
                reply = localized(
                    "Koi payment approval ke liye pending nahi hai. Aap kis order ki baat kar rahe hain?",
                    "There is no pending payment approval. Which order are you asking about?",
                )
            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="reply",
                name="ops_approval_in_progress",
                input_data=None,
                output_data=reply,
                timestamp=recv_dt,
            )
            return reply

        if recheck and not ride_shortfall and (
            has_scope and (has_topic or entities["trip_ids"])
            or previous is not None and previous.name == "payout_review_explained"
        ):
            ops_item = OpsItem(
                id=f"ops-{uuid.uuid4().hex[:8]}",
                rider_id=rider_id,
                type="escalation",
                amount=None,
                reason="Rider disagrees with completed trip records after explanation",
                status="pending",
                created_at=recv_dt,
            )
            session.add(ops_item)
            await session.flush()

            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="decision",
                name="escalate_dispute_to_ops",
                input_data={"rider_id": rider_id, "text": text},
                output_data={"ops_id": ops_item.id, "type": "escalation"},
                timestamp=recv_dt,
            )

            reply = localized("Dobara check kiya: humare record mein specified date ko trips record kiye gaye hain. Agar aapko lagta hai record galat hai, main ise ops team ko bhej deta hoon.", "I sent your request to have Ops review the recorded trips.")
            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="reply",
                name="send_reply",
                input_data=None,
                output_data=reply,
                timestamp=recv_dt,
            )
            return reply

        # 5. Check Special Escalations: Distance Dispute or Accident
        if entities["has_accident"] and entities["has_penalty"] and (
            DISPUTE_SIGNAL.search(text) or re.search(r"\b(?:waiv\w*|maaf|hat\w*|charged|refund)\b", lower_text)
        ):
            ops_item = OpsItem(
                id=f"ops-{uuid.uuid4().hex[:8]}",
                rider_id=rider_id,
                type="escalation",
                amount=None,
                reason=f"Accident related cancellation penalty dispute: {text}",
                status="pending",
                created_at=recv_dt,
            )
            session.add(ops_item)
            await session.flush()

            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="decision",
                name="escalate_accident_waiver",
                input_data={"text": text},
                output_data={"ops_id": ops_item.id},
                timestamp=recv_dt,
            )
            reply = localized("Accident ke baare mein sunkar dukh hua. Maine aapki cancellation penalty waive karne ki request Ops team ko review ke liye bheji hai.", "I'm sorry to hear about the accident. I've sent your cancellation penalty waiver request to Ops for review.")
            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="reply",
                name="send_reply",
                input_data=None,
                output_data=reply,
                timestamp=recv_dt,
            )
            return reply

        if entities["has_distance"] and (has_topic or entities["trip_ids"] or has_scope):
            ops_item = OpsItem(
                id=f"ops-{uuid.uuid4().hex[:8]}",
                rider_id=rider_id,
                type="escalation",
                amount=None,
                reason=f"Rider claims GPS distance recorded incorrectly: {text}",
                status="pending",
                created_at=recv_dt,
            )
            session.add(ops_item)
            await session.flush()

            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="decision",
                name="escalate_distance_dispute",
                input_data={"text": text},
                output_data={"ops_id": ops_item.id},
                timestamp=recv_dt,
            )
            reply = localized("Distance discrepancy GPS review par depend karti hai. Maine aapki request ops team ko review ke liye forward kar di hai.", "I sent your distance dispute to Ops for GPS review.")
            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="reply",
                name="send_reply",
                input_data=None,
                output_data=reply,
                timestamp=recv_dt,
            )
            return reply

        # 5.5 Informational & General Inquiries
        calculation_query = self.is_calculation_query(text)
        is_pol, pol_topic = self.is_policy_question(text)
        llm_intent_data = (
            await classify_intent_with_llm(text)
            if has_topic and not (payout_dispute or calculation_query or is_pol) else None
        )
        llm_intent = llm_intent_data.get("intent") if llm_intent_data else None

        if not (has_topic or has_scope or calculation_query) and self.is_greeting_or_help(text):
            is_eng = (language == "en") if language else (any(w in lower_text for w in ("hi", "hello", "hey", "help", "morning", "evening")))
            reply = (
                "Hello! I am QuickDrop's Payout Support Assistant. I can help you check your payouts, missing surge, daily incentives, or resolve deductions. Please share the date or order ID you need help with."
                if is_eng else
                "Namaste! Main QuickDrop Payout Assistant hoon. Main aapke payout, trips, surge ya daily incentive se judi samasyaon mein madad kar sakta hoon. Kripya apna sawal, date ya order ID batayein."
            )
            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="decision",
                name="greeting_acknowledged",
                input_data={"text": text},
                output_data={"action": "prompt_user_for_details"},
                timestamp=recv_dt,
            )
            return await self.log_and_return_reply(
                session=session,
                rider_id=rider_id,
                base_reply=reply,
                context_notes="Rider greeted. Prompted them to share payout dispute details or order ID.",
                recv_dt=recv_dt,
            )

        if not (payout_dispute or calculation_query or is_pol) and (
            llm_intent == "last_payment" or self.is_last_payment_query(text)
        ):
            target_d = entities["dates"][0] if entities["dates"] else None
            summary = await self.fetch_payout_summary(session, rider_id, target_d)
            if summary:
                await self.log_trace(
                    session=session,
                    rider_id=rider_id,
                    step_type="tool_call",
                    name="fetch_last_payment",
                    input_data={"rider_id": rider_id, "target_date": target_d.isoformat() if target_d else None},
                    output_data={
                        "date": summary["date"].isoformat(),
                        "total_amount": summary["total_amount"],
                        "trip_count": summary["trip_count"],
                    },
                    timestamp=recv_dt,
                )
                is_eng = (language == "en") if language else (any(w in lower_text for w in ("can you", "tell me", "about", "baout", "payment", "what", "my last")))
                date_label = summary["date"].strftime("%d %b")
                details = f"₹{summary['trip_fare']} trip fare"
                if summary["incentive_amount"]:
                    details += f", ₹{summary['incentive_amount']} incentive"
                if summary["penalties"]:
                    details += f", ₹{summary['penalties']} penalties"
                if is_eng:
                    reply = f"The payout ledger shows ₹{summary['total_amount']} on {date_label} for {summary['trip_count']} trips ({details}). Share a trip ID if you see a discrepancy."
                else:
                    reply = f"Ledger mein {date_label} ko {summary['trip_count']} trips ka ₹{summary['total_amount']} dikh raha hai ({details}). Koi farak dikhe to trip ID bhejiye."

                return await self.log_and_return_reply(
                    session=session,
                    rider_id=rider_id,
                    base_reply=reply,
                    context_notes=f"Last payout on {summary['date'].strftime('%d %b')} was ₹{summary['total_amount']} for {summary['trip_count']} trips.",
                    recv_dt=recv_dt,
                )
            else:
                reply = localized(
                    "Aapke account ka payout record nahi mila. Kripya date ya order ID batayein.",
                    "I found no matching payout record. Please share a date or trip ID.",
                )
                return await self.log_and_return_reply(
                    session=session,
                    rider_id=rider_id,
                    base_reply=reply,
                    context_notes="No payout records found in the last 7 days.",
                    recv_dt=recv_dt,
                )

        if is_pol and not payout_dispute:
            if pol_topic == "incentive":
                reply = localized("QuickDrop policy ke anusaar, agar aap ek calendar day (IST) mein 12 ya usse zyada completed trips karte hain, to aapko ₹150 ka daily incentive milta hai.", "QuickDrop pays a ₹150 incentive for at least 12 completed trips on the same IST calendar day.")
            elif pol_topic == "surge":
                reply = localized("Trip payout calculation: ₹25 base fare + pehle 2 km ke baad ₹6 per km. Surge multiplier pure trip fare par lagta hai aur nearest rupee par round hota hai.", "Trip fare is ₹25 plus ₹6 per km after the first 2 km. Surge applies to the whole fare, which is then rounded to the nearest rupee.")
            else:
                reply = localized("Rider dwara cancel kiye gaye order par ₹10 penalty lagti hai. Customer dwara cancel kiye gaye order par koi penalty nahi lagti.", "Rider cancellations incur a ₹10 penalty. Customer cancellations have no penalty.")

            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="tool_call",
                name="explain_policy",
                input_data={"topic": pol_topic},
                output_data={"policy_info": reply},
                timestamp=recv_dt,
            )
            return await self.log_and_return_reply(
                session=session,
                rider_id=rider_id,
                base_reply=reply,
                context_notes=f"Policy explanation provided for {pol_topic}.",
                recv_dt=recv_dt,
            )

        # 5.6 Calculation & Fare Breakdown Inquiries
        if calculation_query and not payout_dispute:
            target_d = entities["dates"][0] if entities["dates"] and not entities.get("date_range") else None
            date_range = entities.get("date_range")
            summary = await self.fetch_payout_summary(
                session=session,
                rider_id=rider_id,
                target_date=target_d,
                date_range=date_range,
            )
            is_eng = (language == "en") if language else (any(w in lower_text for w in ("show", "me", "the", "calculation", "how", "what", "formula", "explain", "from", "between", "range", "can you explain")) and not any(w in lower_text for w in ("kaise", "batao", "bata", "dikhao", "samjhao", "hisaab", "hisab", "pehle", "kal", "din")))
            
            if summary:
                if summary.get("is_range"):
                    start_str = summary["start_date"].strftime("%d %b")
                    end_str = summary["end_date"].strftime("%d %b")
                    pen_amt = abs(summary.get("penalties", 0))
                    pen_line_en = f"• Cancellation penalties: -₹{pen_amt}\n" if pen_amt else ""
                    pen_line_hi = f"• Cancellation penalty: -₹{pen_amt}\n" if pen_amt else ""
                    inc_amt = summary.get("incentive_amount", 0)
                    inc_line_en = f"• Daily incentive: ₹{inc_amt}\n" if summary.get("has_incentive") else ""
                    inc_line_hi = f"• Daily incentive: ₹{inc_amt}\n" if summary.get("has_incentive") else ""

                    daily_lines = []
                    for d_item in summary.get("daily_items", []):
                        d_dt = d_item["date"].strftime("%d %b")
                        d_tot = d_item["total_amount"]
                        d_tc = d_item["trip_count"]
                        daily_lines.append(f"  - {d_dt}: ₹{d_tot} ({d_tc} trips)")
                    daily_str = "\n".join(daily_lines)

                    if is_eng:
                        reply = (
                            f"Payout calculation from {start_str} to {end_str}:\n"
                            f"• Total completed trips: {summary['trip_count']} orders (₹{summary['trip_fare']})\n"
                            f"{pen_line_en}"
                            f"{inc_line_en}"
                            f"• Total net payout: ₹{summary['total_amount']}\n\n"
                            f"Daily summary:\n{daily_str}\n\n"
                            f"Formula: Each trip pays ₹25 base (first 2 km) + ₹6/km thereafter × surge multiplier. "
                            f"₹150 daily incentive for 12+ completed trips."
                        )
                    else:
                        reply = (
                            f"{start_str} se {end_str} tak ka payout hisaab calculation:\n"
                            f"• Kul completed trips: {summary['trip_count']} orders (₹{summary['trip_fare']})\n"
                            f"{pen_line_hi}"
                            f"{inc_line_hi}"
                            f"• Kul net payout: ₹{summary['total_amount']}\n\n"
                            f"Din-waari hisaab:\n{daily_str}\n\n"
                            f"Calculation Formula: Har completed trip par ₹25 base fare (pehle 2 km) + ₹6/km (2 km ke baad) × surge multiplier. "
                            f"12 ya usse zyada completed trips par ₹150 daily incentive milta hai."
                        )
                    notes = f"Payout calculation for range {start_str} to {end_str}: ₹{summary['total_amount']} total across {summary['trip_count']} trips."
                else:
                    pen_amt = abs(summary.get("penalties", 0))
                    pen_line_en = f"• Cancellation penalties: -₹{pen_amt}\n" if pen_amt else ""
                    pen_line_hi = f"• Cancellation penalty: -₹{pen_amt}\n" if pen_amt else ""
                    inc_amt = summary.get("incentive_amount", 0)
                    inc_line_en = f"• Daily incentive (12+ trips): ₹{inc_amt}\n" if summary.get("has_incentive") else ""
                    inc_line_hi = f"• Daily incentive (12+ trips): ₹{inc_amt}\n" if summary.get("has_incentive") else ""

                    if is_eng:
                        reply = (
                            f"Payout calculation for {summary['date'].strftime('%d %b')}:\n"
                            f"• {summary['trip_count']} completed trips: ₹{summary['trip_fare']}\n"
                            f"{pen_line_en}"
                            f"{inc_line_en}"
                            f"• Total payout credited: ₹{summary['total_amount']}\n\n"
                            f"Formula: Each trip pays ₹25 base (first 2 km) + ₹6/km thereafter × surge multiplier. "
                            f"₹150 daily incentive for 12+ completed trips."
                        )
                    else:
                        reply = (
                            f"{summary['date'].strftime('%d %b')} ka payout hisaab:\n"
                            f"• {summary['trip_count']} completed trips: ₹{summary['trip_fare']}\n"
                            f"{pen_line_hi}"
                            f"{inc_line_hi}"
                            f"• Total payout: ₹{summary['total_amount']}\n\n"
                            f"Calculation Formula: Har completed trip par ₹25 base fare (pehle 2 km) + ₹6/km (2 km ke baad) × surge multiplier. "
                            f"12 ya usse zyada completed trips par ₹150 daily incentive milta hai."
                        )
                    notes = f"Payout calculation breakdown for {summary['date']}: ₹{summary['total_amount']} total."
            else:
                if is_eng:
                    reply = (
                        "QuickDrop Trip Fare Calculation Formula:\n"
                        "• Base Fare: ₹25 (covers first 2.0 km)\n"
                        "• Distance Fare: ₹6 per km after the first 2 km\n"
                        "• Surge Multiplier: Applies to total trip fare (base + distance)\n"
                        "• Daily Incentive: ₹150 for 12 or more completed trips in a day\n"
                        "• Cancellation Penalty: ₹10 for rider cancellations (customer cancellations = ₹0)"
                    )
                else:
                    reply = (
                        "QuickDrop Payout Calculation Formula:\n"
                        "• Base Fare: ₹25 (pehle 2 km ke liye)\n"
                        "• Distance Fare: 2 km ke baad ₹6 per km\n"
                        "• Surge Multiplier: Pure trip fare par lagta hai\n"
                        "• Daily Incentive: Ek din mein 12 ya usse zyada completed trips par ₹150\n"
                        "• Cancellation: Rider cancellation par ₹10 penalty (customer cancellation par ₹0)"
                    )
                notes = "General payout policy calculation formula provided."

            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="tool_call",
                name="explain_calculation",
                input_data={"rider_id": rider_id, "text": text},
                output_data={"calculation_summary": reply},
                timestamp=recv_dt,
            )
            return await self.log_and_return_reply(
                session=session,
                rider_id=rider_id,
                base_reply=reply,
                context_notes=notes,
                recv_dt=recv_dt,
            )

        # An audit can reserve payments. Do not run it without a scoped payout dispute.
        if not has_scope or not (payout_dispute or clarified_dispute):
            if payout_dispute:
                if entities["has_incentive"]:
                    reply = localized("Daily incentive kis date ka hai?", "Which date is the missing daily incentive for?")
                else:
                    reply = localized(
                        "Payout kis date ka hai? Agar ek ride ki baat hai, uski ride ya order ID bhi bhej dijiye.",
                        "Which date was the payout for? If this is about one ride, please also share its ride or order ID.",
                    )
                return await self.log_and_return_reply(
                    session, rider_id, reply,
                    "Asked for the date or order ID before auditing a reported payout problem.",
                    recv_dt, reply_name="payout_details_requested", conversation_id=conversation_id,
                    follow_up_topics=tuple(
                        topic for topic in ("has_incentive", "has_penalty", "has_surge") if entities[topic]
                    ),
                    use_model=False,
                )
            reply = localized(
                "Payout ya deduction check karwana ho to issue aur date ya order ID bata dijiye.",
                "I can help with QuickDrop payouts and deductions. What would you like to check?",
            )
            return await self.log_and_return_reply(
                session, rider_id, reply, "No scoped payout dispute.", recv_dt,
                conversation_id=conversation_id, use_model=False,
            )

        # Require an explicitly referenced trip to belong to this rider.
        if entities["trip_ids"]:
            trips = await session.execute(select(Trip.trip_id, Trip.started_at).where(
                Trip.trip_id.in_(entities["trip_ids"]), Trip.rider_id == rider_id,
            ))
            owned = dict(trips.all())
            if not set(entities["trip_ids"]).issubset(owned):
                reply = localized(
                    "Order is rider account ke liye nahi mila. Kripya order ID check kijiye.",
                    "One or more trips are unavailable for this rider. Please check your trip IDs.",
                )
                if ride_shortfall:
                    entities["trip_ids"] = []
                    return await self.request_ride_details(session, rider_id, recv_dt, conversation_id, entities, reply)
                return await self.log_and_return_reply(
                    session=session, rider_id=rider_id, base_reply=reply,
                    context_notes="Requested trip not found in the rider account.",
                    recv_dt=recv_dt,
                )
            if ride_shortfall and any(to_ist_date(started_at) not in entities["dates"] for started_at in owned.values()):
                reply = localized(
                    "Ride ID aur date ka record match nahi hua. Ride ID ya date check karke dobara bhej dijiye.",
                    "That ride ID and date do not match. Please check the ID or the ride date and send the correction.",
                )
                return await self.request_ride_details(session, rider_id, recv_dt, conversation_id, entities, reply)

        # 7. Check 7-day policy window for requested dates/trips
        requested_dates = list(entities["date_range"] or entities["dates"])
        for d in requested_dates:
            if not is_within_7_days(d, ref_date):
                await self.log_trace(
                    session=session,
                    rider_id=rider_id,
                    step_type="decision",
                    name="dispute_outside_7_days",
                    input_data={"requested_date": d.isoformat(), "reference_date": ref_date.isoformat()},
                    output_data={"action": "deny_due_to_policy"},
                    timestamp=recv_dt,
                )
                label = d.strftime("%d %b")
                reply = localized(
                    f"{label} dispute ki 7 din ki window ke bahar hai.",
                    f"{label} is outside the seven-day dispute window.",
                )
                await self.log_trace(
                    session=session,
                    rider_id=rider_id,
                    step_type="reply",
                    name="send_reply",
                    input_data=None,
                    output_data=reply,
                    timestamp=recv_dt,
                )
                return reply

        # 9. Audit the Account via Policy Engine
        filter_tids = entities["trip_ids"] if entities["trip_ids"] else None
        if entities["date_range"]:
            start, end = entities["date_range"]
            filter_ds = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
        else:
            filter_ds = entities["dates"] or None

        await self.log_trace(
            session=session,
            rider_id=rider_id,
            step_type="tool_call",
            name="audit_rider_account",
            input_data={
                "rider_id": rider_id,
                "trip_ids": filter_tids,
                "dates": [d.isoformat() for d in filter_ds] if filter_ds else None,
            },
            output_data={"status": "executing"},
            timestamp=recv_dt,
        )

        audit_results = await audit_rider_account(
            session=session,
            rider_id=rider_id,
            reference_time=recv_dt,
            filter_trip_ids=filter_tids,
            filter_dates=filter_ds,
        )

        if entities["has_incentive"] or entities["has_penalty"] or entities["has_surge"]:
            claim_types = set()
            if entities["has_incentive"]:
                claim_types.add("daily_incentive")
            if entities["has_penalty"]:
                claim_types.add("duplicate_penalty")
            if entities["has_surge"]:
                claim_types.update(("surge", "unpaid_trip", "underpaid_trip"))
            audit_results = [finding for finding in audit_results if finding.item_type in claim_types]

        await self.log_trace(
            session=session,
            rider_id=rider_id,
            step_type="decision",
            name="audit_results_evaluated",
            input_data={"findings_count": len(audit_results)},
            output_data=[r.to_dict() for r in audit_results],
            timestamp=recv_dt,
        )

        # 10. Handle Incentive Query When Not Eligible
        if entities["has_incentive"] and not audit_results:
            check_date = (filter_ds[0] if filter_ds else None) or (ref_date - timedelta(days=1))
            norm_r = normalize_rider_id(rider_id)
            all_day_trips = (
                await session.execute(
                    select(Trip).where(Trip.rider_id.in_([rider_id, norm_r]))
                )
            ).scalars().all()
            completed = [t for t in all_day_trips if to_ist_date(t.started_at) == check_date and t.status == "completed"]
            count = len(completed)

            label = check_date.strftime("%d %b")
            if count < 12:
                reply = localized(
                    f"{label} ko aapke {count} trips complete hue the. Incentive 12 trips pe milta hai, isliye nahi bana.",
                    f"You completed {count} trips on {label}. The incentive requires 12 completed trips.",
                )
            else:
                reply = localized(
                    f"{label} ko aapke {count} trips complete hue the. Audit mein unpaid incentive nahi mila.",
                    f"You completed {count} trips on {label}. The audit found no outstanding incentive.",
                )
            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="decision",
                name="incentive_ineligible_evaluated",
                input_data={"date": check_date.isoformat(), "completed_trips": count, "threshold": 12},
                output_data={"eligible": count >= 12},
                timestamp=recv_dt,
            )
            return await self.log_and_return_reply(
                session=session,
                rider_id=rider_id,
                base_reply=reply,
                context_notes=f"Incentive review: completed {count} trips on {check_date.strftime('%d %b')}, threshold is 12.",
                recv_dt=recv_dt,
                reply_name="payout_review_explained", conversation_id=conversation_id,
            )

        # 11. Handle Zero Discrepancy Found
        if not audit_results:
            if filter_tids:
                reply = localized(
                    f"Order {filter_tids[0]} ke records mein koi eligible unpaid balance nahi mila.",
                    f"The audit found no eligible unpaid balance for trip {filter_tids[0]}.",
                )
                notes = f"Order {filter_tids[0]} audited. Full policy payout was already credited."
            elif entities.get("date_range"):
                summary = await self.fetch_payout_summary(session, rider_id, date_range=entities["date_range"])
                if summary:
                    start_str = summary["start_date"].strftime("%d %b")
                    end_str = summary["end_date"].strftime("%d %b")
                    pen_val = abs(summary.get("penalties", 0))
                    pen_clause = f" (minus ₹{pen_val} penalty)" if pen_val else ""
                    reply = (
                        f"{start_str} se {end_str} tak ka hisaab check kiya gaya: {summary['trip_count']} completed trips ke ₹{summary['trip_fare']}"
                        f"{pen_clause} milakar total ₹{summary['total_amount']} banta tha, jo poora credit ho chuka hai. Policy ke mutabiq saare payouts sahi calculation ke anusaar kiye gaye hain."
                    )
                    notes = f"Audit for {start_str} to {end_str} completed. Full payout credited."
                else:
                    reply = localized("Aapke account ke pichle 7 dino ke records check kiye gaye hain. Policy ke mutabiq saare payouts sahi calculation ke anusaar kiye gaye hain.", "I found no outstanding discrepancy in the records I reviewed.")
                    notes = "Audit for past 7 days completed. All payouts were paid correctly according to policy."
            elif filter_ds:
                target_d = filter_ds[0]
                summary = await self.fetch_payout_summary(session, rider_id, target_d)
                if summary:
                    is_eng = (language == "en") if language else (any(w in lower_text for w in ("show", "me", "the", "calculation", "wrong", "full", "yesterday", "check")) and not any(w in lower_text for w in ("kal", "paise", "hisaab", "hisab", "batao", "bata", "sahi", "aaya", "aaye", "nhi", "nahi")))
                    pen_val = abs(summary.get("penalties", 0))
                    pen_clause_en = f" less ₹{pen_val} cancellation penalty" if pen_val else ""
                    pen_clause_hi = f" (minus ₹{pen_val} penalty)" if pen_val else ""
                    if is_eng:
                        reply = (
                            f"Account check for {summary['date'].strftime('%d %b')}: {summary['trip_count']} completed trips (₹{summary['trip_fare']})"
                            f"{pen_clause_en} totaled ₹{summary['total_amount']}, which was fully paid. All payouts match policy."
                        )
                    else:
                        reply = (
                            f"{summary['date'].strftime('%d %b')} ka hisaab check kiya gaya: {summary['trip_count']} completed trips ke ₹{summary['trip_fare']}"
                            f"{pen_clause_hi} milakar total ₹{summary['total_amount']} banta tha, jo poora credit ho chuka hai. Policy ke mutabiq saare payouts sahi calculation ke anusaar kiye gaye hain."
                        )
                    notes = f"Audit for {summary['date']} completed. Full payout of ₹{summary['total_amount']} for {summary['trip_count']} trips was credited."
                else:
                    reply = localized("Aapke account ke pichle 7 dino ke records check kiye gaye hain. Policy ke mutabiq saare payouts sahi calculation ke anusaar kiye gaye hain.", "I found no outstanding discrepancy in the records I reviewed.")
                    notes = "Audit for past 7 days completed. All payouts were paid correctly according to policy."
            else:
                reply = localized("Aapke account ke pichle 7 dino ke records check kiye gaye hain. Policy ke mutabiq saare payouts sahi calculation ke anusaar kiye gaye hain.", "I found no outstanding discrepancy in the records I reviewed.")
                notes = "Audit for past 7 days completed. All payouts were paid correctly according to policy."

            await self.log_trace(
                session=session,
                rider_id=rider_id,
                step_type="decision",
                name="no_discrepancy_explanation",
                input_data={"filter_trips": filter_tids, "filter_dates": [d.isoformat() for d in filter_ds] if filter_ds else None},
                output_data={"status": "all_records_accurate"},
                timestamp=recv_dt,
            )
            return await self.log_and_return_reply(
                session=session,
                rider_id=rider_id,
                base_reply=reply,
                context_notes=notes,
                recv_dt=recv_dt,
                reply_name="payout_review_explained", conversation_id=conversation_id,
            )

        # 12. Reserve every eligible claim before contacting the payment provider.
        reply = await plan_settlements(session, rider_id, message_id, recv_dt, audit_results, language)
        await self.log_trace(
            session=session, rider_id=rider_id, step_type="reply", name="settlement_planned",
            input_data=None, output_data=reply, timestamp=recv_dt,
        )
        return reply


agent_orchestrator = AgentOrchestrator()
