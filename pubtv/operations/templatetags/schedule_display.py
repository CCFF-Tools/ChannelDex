"""Display device clock values without modifying any signed review data."""
from django import template

register = template.Library()
WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


def _clock(seconds):
    hour, remainder = divmod(seconds % 86400, 3600)
    minute, second = divmod(remainder, 60)
    suffix = "a.m." if hour < 12 else "p.m."
    precision = f":{second:02d}" if second else ""
    return f"{hour % 12 or 12}:{minute:02d}{precision} {suffix}"


@register.filter
def device_time(record):
    try:
        day, start, end = (int(record[key]) for key in ("day", "start", "end"))
        if not 0 <= day <= 6:
            return "Check device time"
    except (KeyError, TypeError, ValueError):
        return "Check device time"
    offset = (end // 86400 - start // 86400) % 7
    end_day = WEEKDAYS[(day + offset) % 7] + " " if offset else ""
    return f"{WEEKDAYS[day]} {_clock(start)} – {end_day}{_clock(end)}"
