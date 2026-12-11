from urllib.parse import urlparse
from flask import request


def is_safe_relative_target(url):
    if not isinstance(url, str) or not url:
        return False
    if '\\' in url or any((ord(ch) < 0x20 or ord(ch) == 0x7f) for ch in url):
        return False
    parsed = urlparse(url)
    if parsed.scheme or parsed.netloc:
        return False
    return parsed.path.startswith('/') and not parsed.path.startswith('//')


def safe_referrer(fallback):
    referrer = request.referrer or ''
    if not referrer or '\\' in referrer or any((ord(ch) < 0x20 or ord(ch) == 0x7f) for ch in referrer):
        return fallback
    parsed = urlparse(referrer)
    if parsed.scheme not in ('', 'http', 'https'):
        return fallback
    same_host = not parsed.netloc or parsed.netloc.casefold() == request.host.casefold()
    if same_host:
        target = parsed.path
        if parsed.query:
            target += '?' + parsed.query
        if is_safe_relative_target(target):
            return target
    return fallback
