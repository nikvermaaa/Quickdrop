"""Calendar dates used in rider messages."""

import calendar
import re
from datetime import date

MONTHS = {
    name.lower(): number
    for number in range(1, 13)
    for name in (calendar.month_name[number], calendar.month_abbr[number])
}
MONTHS["sept"] = 9
MONTH_WORD = "|".join(sorted(MONTHS, key=len, reverse=True))
DATE_PATTERN = re.compile(
    rf"\b(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})\b"
    rf"|\b(?P<day>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<month>{MONTH_WORD})(?:\s+(?P<year>\d{{4}}))?\b"
    rf"|\b(?P<first_month>{MONTH_WORD})\s+(?P<last_day>\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(?P<last_year>\d{{4}}))?\b"
    rf"|\b(?P<bare>\d{{1,2}})\s*(?:tarikh|ko|wala|wali|th|st|nd|rd)\b",
    re.IGNORECASE,
)


def explicit_dates(text: str, reference: date):
    for match in DATE_PATTERN.finditer(text):
        try:
            if match["iso"]:
                yield date.fromisoformat(match["iso"])
                continue
            day = int(match["day"] or match["last_day"] or match["bare"])
            month_name = match["month"] or match["first_month"]
            month = MONTHS[month_name.lower()] if month_name else reference.month
            year = match["year"] or match["last_year"]
            if not year and reference.month == 1 and month == 12:
                year = reference.year - 1
            yield date(int(year or reference.year), month, day)
        except ValueError:
            yield None
