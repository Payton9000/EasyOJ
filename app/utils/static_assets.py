import gzip, mimetypes, os, posixpath, re, threading
from collections import OrderedDict
from datetime import datetime, timezone
from flask import Response, abort, current_app, request, send_from_directory, url_for
from werkzeug.security import safe_join
COMPRESSIBLE_EXTENSIONS = {'.js', '.css', '.svg', '.json', '.txt'}
MIN_COMPRESS_BYTES = 512
IMMUTABLE_MAX_AGE = 365 * 24 * 3600
COMPRESSED_CACHE_MAX_BYTES = 4 * 1024 * 1024
_compressed_cache = OrderedDict()
_compressed_bytes = 0
_cache_lock = threading.Lock()
def _stat_asset(filename):
    path = safe_join(current_app.static_folder, filename)
    if not path:
        return (None, None)
    try:
        info = os.stat(path)
    except OSError:
        return (None, None)
    if not os.path.isfile(path):
        return (None, None)
    return (path, info)
def _version_token(info):
    return f'{info.st_mtime_ns}_{info.st_size}'
def _accepts_gzip(header):
    for part in (header or '').split(','):
        token, _, params = part.strip().partition(';')
        if token.strip().lower() != 'gzip':
            continue
        quality = re.search(r'q=([0-9]+(?:\.[0-9]+)?)', params)
        if not quality:
            return True
        try:
            return float(quality.group(1)) != 0
        except ValueError:
            return False
    return False
def asset_url(filename):
    _path, info = _stat_asset(filename)
    if info is None:
        return url_for('static', filename=filename)
    return url_for('static', filename=filename, v=_version_token(info))
def _is_immutable(filename, info):
    if request.args.get('v') == _version_token(info):
        return True
    normalized = posixpath.normpath(filename.replace(chr(92), '/'))
    return normalized.startswith('vendor/codemirror/chunks/')
def _compressed(path, info):
    global _compressed_bytes
    key = (path, info.st_mtime_ns, info.st_size)
    with _cache_lock:
        cached = _compressed_cache.get(key)
        if cached is not None:
            _compressed_cache.move_to_end(key)
            return cached
    try:
        with open(path, 'rb') as handle:
            data = handle.read()
    except OSError:
        return None
    packed = gzip.compress(data, compresslevel=6, mtime=0)
    with _cache_lock:
        previous = _compressed_cache.pop(key, None)
        if previous is not None:
            _compressed_bytes -= len(previous)
        _compressed_cache[key] = packed
        _compressed_bytes += len(packed)
        while len(_compressed_cache) > 64 or _compressed_bytes > COMPRESSED_CACHE_MAX_BYTES:
            _, evicted = _compressed_cache.popitem(last=False)
            _compressed_bytes -= len(evicted)
    return packed
def _gzip_response(filename, path, info, immutable):
    packed = _compressed(path, info)
    if packed is None:
        return None
    content_type = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
    response = Response(packed, mimetype=content_type)
    response.set_etag(f'{int(info.st_mtime_ns)}-{info.st_size}-gz')
    response.last_modified = datetime.fromtimestamp(info.st_mtime, timezone.utc)
    response.headers['Content-Encoding'] = 'gzip'
    response.headers['Vary'] = 'Accept-Encoding'
    if immutable:
        response.headers['Cache-Control'] = f'public, max-age={IMMUTABLE_MAX_AGE}, immutable'
    else:
        response.headers['Cache-Control'] = 'no-cache'
    return response.make_conditional(request)
def send_static(filename):
    path, info = _stat_asset(filename)
    if info is None:
        abort(404)
    immutable = _is_immutable(filename, info)
    accepts_gzip = _accepts_gzip(request.headers.get('Accept-Encoding'))
    extension = os.path.splitext(filename)[1].lower()
    if accepts_gzip and extension in COMPRESSIBLE_EXTENSIONS and (info.st_size >= MIN_COMPRESS_BYTES):
        response = _gzip_response(filename, path, info, immutable)
        if response is not None:
            return response
    max_age = IMMUTABLE_MAX_AGE if immutable else 0
    response = send_from_directory(current_app.static_folder, filename, max_age=max_age)
    response.headers['Vary'] = 'Accept-Encoding'
    if immutable:
        response.headers['Cache-Control'] = f'public, max-age={max_age}, immutable'
    return response
def register_static_assets(app):
    app.jinja_env.globals['asset_url'] = asset_url
    app.view_functions['static'] = send_static
