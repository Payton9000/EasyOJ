import gzip
import os


def _token(app, relative):
    path = os.path.join(app.static_folder, relative)
    info = os.stat(path)
    return f'{info.st_mtime_ns}_{info.st_size}'


def test_versioned_asset_is_gzipped_and_cached_forever(app, client):
    relative = 'vendor/codemirror/easyoj-editor.js'
    token = _token(app, relative)

    response = client.get(
        f'/static/{relative}',
        query_string={'v': token},
        headers={'Accept-Encoding': 'gzip'},
    )

    assert response.status_code == 200
    assert response.headers['Content-Encoding'] == 'gzip'
    assert 'Accept-Encoding' in response.headers['Vary']
    assert 'immutable' in response.headers['Cache-Control']
    with open(os.path.join(app.static_folder, relative), 'rb') as handle:
        assert gzip.decompress(response.data) == handle.read()


def test_unversioned_entry_asset_is_revalidated(app, client):
    response = client.get(
        '/static/vendor/codemirror/easyoj-editor.js',
        headers={'Accept-Encoding': 'gzip'},
    )

    assert response.status_code == 200
    assert response.headers['Content-Encoding'] == 'gzip'
    assert response.headers['Cache-Control'] == 'no-cache'


def test_content_hashed_chunk_is_immutable(app, client):
    relative = 'vendor/codemirror/chunks/chunk-35OACTK7.js'

    response = client.get(f'/static/{relative}')

    assert response.status_code == 200
    assert 'immutable' in response.headers['Cache-Control']


def test_gzip_response_honours_if_none_match(app, client):
    relative = 'vendor/codemirror/easyoj-editor.js'
    first = client.get(
        f'/static/{relative}',
        query_string={'v': _token(app, relative)},
        headers={'Accept-Encoding': 'gzip'},
    )
    etag = first.headers['ETag']

    second = client.get(
        f'/static/{relative}',
        query_string={'v': _token(app, relative)},
        headers={'Accept-Encoding': 'gzip', 'If-None-Match': etag},
    )

    assert second.status_code == 304
    assert second.data == b''


def test_static_route_rejects_path_traversal(client):
    response = client.get('/static/../app.py')

    assert response.status_code == 404


def test_templates_version_the_entry_assets(client):
    response = client.get('/', follow_redirects=True)

    assert response.status_code == 200
    assert b'/static/css/site.css?v=' in response.data


def test_path_that_escapes_chunks_prefix_is_not_immutable(client):
    response = client.get('/static/vendor/codemirror/chunks/../../../css/site.css')

    assert response.status_code == 200
    assert 'no-cache' in response.headers['Cache-Control']
    assert 'immutable' not in response.headers['Cache-Control']


def test_explicit_gzip_refusal_is_honoured(client):
    response = client.get(
        '/static/vendor/codemirror/easyoj-editor.js',
        headers={'Accept-Encoding': 'gzip;q=0'},
    )

    assert response.status_code == 200
    assert 'Content-Encoding' not in response.headers


def test_version_token_uses_nanoseconds():
    from types import SimpleNamespace

    from app.utils.static_assets import _version_token

    first = SimpleNamespace(st_mtime=100, st_mtime_ns=100_000_000_001, st_size=770)
    second = SimpleNamespace(st_mtime=100, st_mtime_ns=100_000_000_002, st_size=770)

    assert _version_token(first) != _version_token(second)
