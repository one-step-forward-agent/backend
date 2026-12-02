"""Calendar fields and trusted replies for a single planning question."""
from datetime import date, timedelta

from dateutil.relativedelta import relativedelta


def month_input(today: date) -> dict:
    month = today.replace(day=1)
    return {
        "planning_input": {"kind": "month", "min": month.isoformat()[:7]},
        "replies": [(month + relativedelta(months=offset)).isoformat()[:7] for offset in range(12)],
        "trusted_quick_replies": True,
    }


def date_input(first: date, last: date | None = None, value: date | None = None) -> dict:
    field = {"kind": "date", "min": first.isoformat()}
    if last:
        field["max"] = last.isoformat()
    replies = []
    if last and 0 <= (last - first).days < 40:
        replies = [(first + timedelta(days=offset)).isoformat() for offset in range((last - first).days + 1)]
    if value and first <= value and (last is None or value <= last):
        field["value"] = value.isoformat()
        if not replies:
            replies = [field["value"]]
    return {"planning_input": field, "replies": replies, "trusted_quick_replies": bool(replies)}
