from datetime import datetime, timezone
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None


def _resolve_timezone(local_timezone):
    if local_timezone is None:
        return None
    if isinstance(local_timezone, str):
        tz_name = local_timezone.strip()
        if not tz_name:
            return None
        if ZoneInfo is not None:
            try:
                return ZoneInfo(tz_name)
            except Exception:
                return None
        return None
    return local_timezone


def utc_now():
    """Return naive UTC datetime without triggering Python 3.12+ utcnow() deprecation."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_from_timestamp(ts):
    """Return naive UTC datetime from a POSIX timestamp without utcfromtimestamp() deprecation."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)


def parse_local_datetime_to_utc(value, local_timezone=None):
    if not isinstance(value, str):
        raise TypeError('datetime value must be a string')
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        tz = _resolve_timezone(local_timezone)
        if tz is None:
            parsed = parsed.astimezone()
        else:
            parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def utc_to_local_datetime(value, local_timezone=None):
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise TypeError('datetime value is required')
    if value.tzinfo is None:
        utc_value = value.replace(tzinfo=timezone.utc)
    else:
        utc_value = value.astimezone(timezone.utc)
    tz = _resolve_timezone(local_timezone)
    if tz is None:
        local_value = utc_value.astimezone()
    else:
        local_value = utc_value.astimezone(tz)
    return local_value.replace(tzinfo=None)


def format_local_datetime(value, fmt='%Y-%m-%d %H:%M', local_timezone=None):
    local_value = utc_to_local_datetime(value, local_timezone=local_timezone)
    return local_value.strftime(fmt) if local_value else ''


def format_local_datetime_input(value, local_timezone=None):
    return format_local_datetime(value, '%Y-%m-%dT%H:%M', local_timezone=local_timezone)
