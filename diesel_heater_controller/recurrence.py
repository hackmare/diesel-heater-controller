"""Calendar and elapsed-time recurrences for explicit start/stop commands."""

from datetime import datetime, timedelta

from .core import instant

SECONDS = {"minutes": 60, "hours": 3600}
CALENDAR = {"days": 1, "weeks": 7}


def validate_repeat(row):
    if type(row["every"]) is not int or not 1 <= row["every"] <= 999999:
        raise ValueError("Expected positive repeat interval")
    if row["unit"] not in (*SECONDS, *CALENDAR, "months"):
        raise ValueError("Invalid interval unit")
    if "through" in row and instant(row["through"]) < instant(row["at"]):
        raise ValueError("Repeat limit precedes first occurrence")


def repeat_times(row, start, end, zone):
    """Seek to the requested range even when the first date is years ago."""
    t = instant(row["at"])
    if "through" in row:
        end = min(end, instant(row["through"]))
    if end < max(start, t):
        return
    unit, step = row["unit"], row["every"]
    if unit in SECONDS:
        seconds = step * SECONDS[unit]
        i = max(0, int((start - t) // seconds))
        while (stamp := t + i * seconds) <= end:
            if stamp >= start:
                yield stamp
            i += 1
        return
    anchor = datetime.fromtimestamp(t, zone)
    first = datetime.fromtimestamp(start, zone)
    last = datetime.fromtimestamp(end, zone)

    def distance(dt):
        if unit == "months":
            return ((dt.year - anchor.year) * 12 + dt.month - anchor.month) // step
        return (dt.date() - anchor.date()).days // (step * CALENDAR[unit])

    for i in range(max(0, distance(first)), distance(last) + 1):
        if not i:
            stamp = t
        else:
            if unit == "months":
                year, month = divmod(anchor.month - 1 + i * step, 12)
                try:
                    local = anchor.replace(
                        year=anchor.year + year, month=month + 1, fold=0
                    )
                except ValueError:
                    continue
            else:
                local = anchor + timedelta(days=i * step * CALENDAR[unit])
            stamp = local.timestamp()
            if datetime.fromtimestamp(stamp, zone) != local:
                continue
        if start <= stamp <= end:
            yield stamp
