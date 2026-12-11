import re
import unicodedata

USERNAME_PATTERN = re.compile('^[a-z0-9][a-z0-9_.-]{2,31}$')
EMAIL_PATTERN = re.compile('^[^\\s@]+@[^\\s@]+\\.[^\\s@]+$')
MAX_EMAIL_LENGTH, MIN_PASSWORD_LENGTH, MAX_PASSWORD_LENGTH = (120, 8, 128)


def normalize_username(value):
    if not isinstance(value, str):
        return ''
    return unicodedata.normalize('NFKC', unicodedata.normalize('NFKC', value).strip().casefold())


def normalize_email(value):
    if not isinstance(value, str):
        return ''
    return unicodedata.normalize('NFKC', unicodedata.normalize('NFKC', value).strip().casefold())


def validate_username(value):
    normalized = normalize_username(value)
    if not USERNAME_PATTERN.fullmatch(normalized):
        raise ValueError('Username must be 3-32 characters using lowercase letters, numbers, _, ., or -.')
    return normalized


def validate_email(value):
    normalized = normalize_email(value)
    if len(normalized) > MAX_EMAIL_LENGTH or not EMAIL_PATTERN.fullmatch(normalized):
        raise ValueError('Enter a valid email address.')
    return normalized


def validate_password(value):
    if not isinstance(value, str) or len(value) < MIN_PASSWORD_LENGTH:
        raise ValueError(f'Password must be at least {MIN_PASSWORD_LENGTH} characters.')
    if len(value) > MAX_PASSWORD_LENGTH:
        raise ValueError(f'Password must be at most {MAX_PASSWORD_LENGTH} characters.')
    return value


def escape_like(value, max_len=200):
    if not isinstance(value, str):
        return ''
    trimmed = value[:max_len]
    return trimmed.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
