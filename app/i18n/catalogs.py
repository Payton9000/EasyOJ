import json
from pathlib import Path
_CATALOGS_PATH = Path(__file__).with_name('catalogs.json')
with _CATALOGS_PATH.open('r', encoding='utf-8') as _fh:
    CATALOGS = json.load(_fh)
