import unicodedata
import logging, re
logger = logging.getLogger(__name__)
MAX_CODE_BYTES = 64 * 1024
DANGEROUS_PATTERNS = {'python': [('\\bos\\s*\\.\\s*system\\b', 'os.system'), ('\\bsubprocess\\b', 'subprocess'), ('\\beval\\s*\\(', 'eval()'), ('\\bexec\\s*\\(', 'exec()')], 'cpp': [('\\bsystem\\s*\\(', 'system()'), ('\\bfork\\s*\\(', 'fork()'), ('\\bexec(?:l|le|lp|v|ve|vp|vpe)\\s*\\(', 'exec*()')], 'java': [('Runtime\\b[^;\\n]{0,120}\\.exec', 'Runtime.exec'), ('\\bProcessBuilder\\b', 'ProcessBuilder')]}
class DangerousCodeError(ValueError):
    def __init__(self, feature):
        super().__init__(f'Code uses a feature that is not allowed here: {feature}')
        self.feature = feature
def _utf8_byte_length(code):
    try:
        return len(code.encode('utf-8'))
    except UnicodeEncodeError as exc:
        raise ValueError('Code contains invalid Unicode characters') from exc
def sanitize_code(code, language=None):
    if _utf8_byte_length(code) > MAX_CODE_BYTES:
        raise ValueError('Code exceeds 64KB limit')
    languages = [language] if language else list(DANGEROUS_PATTERNS.keys())
    for lang in languages:
        for pattern, feature in DANGEROUS_PATTERNS.get(lang, []):
            if re.search(pattern, code):
                logger.warning('Dangerous pattern blocked (%s): %s', lang, feature)
                raise DangerousCodeError(feature)
    return code
def check_submission_code(language, code, supported_languages):
    if language not in supported_languages:
        return ('unsupported_language', None)
    if not isinstance(code, str) or not code.strip() or not any((not ch.isspace()) and unicodedata.category(ch) not in ('Cf', 'Cc') for ch in code):
        return ('code_empty', None)
    try:
        if _utf8_byte_length(code) > MAX_CODE_BYTES:
            return ('code_limit', None)
        sanitize_code(code, language)
    except DangerousCodeError as exc:
        return ('code_feature_blocked', exc.feature)
    except ValueError:
        return ('code_limit', None)
    return (None, None)
