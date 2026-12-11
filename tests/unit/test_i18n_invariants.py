"""AST and static invariants making i18n leakage structurally impossible across Python, HTML templates, and JS."""
import ast
import pathlib
import re
import string

from app.i18n.catalogs import CATALOGS


CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
WEB_ROOT = PROJECT_ROOT / "app" / "web"
TEMPLATE_ROOT = PROJECT_ROOT / "app" / "templates"
STATIC_ROOT = PROJECT_ROOT / "app" / "static"


def _iter_web_asts():
    for path in sorted(WEB_ROOT.rglob("*.py")):
        yield path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _placeholders(template: str) -> set[str]:
    return {fname for _, fname, _, _ in string.Formatter().parse(template) if fname}


def test_no_legacy_flash_keys_bridge_anywhere_in_web():
    violations = []
    for path, tree in _iter_web_asts():
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "_FLASH_KEYS":
                violations.append(f"{path.name}:{node.lineno}: legacy _FLASH_KEYS bridge forbidden")
    assert not violations, "\n".join(violations)


def test_zero_cjk_string_literals_in_web_layer():
    violations = []
    for path, tree in _iter_web_asts():
        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                    docstrings.add(node.body[0].value)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docstrings:
                if CJK_RE.search(node.value):
                    violations.append(f"{path.name}:{node.lineno}: CJK literal {node.value!r}")
    assert not violations, "\n".join(violations)


def test_templates_and_static_js_zero_hardcoded_cjk():
    violations = []
    for path in sorted(TEMPLATE_ROOT.rglob("*.html")):
        rel = path.relative_to(TEMPLATE_ROOT).as_posix()
        txt = path.read_text(encoding="utf-8")
        clean = re.sub(r"\{#.*?#\}", "", txt, flags=re.S)
        clean = re.sub(r"<!--.*?-->", "", clean, flags=re.S)
        for ln, line in enumerate(clean.splitlines(), 1):
            hits = [h for h in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", line) if h not in ("中文", "简体中文")]
            if hits:
                violations.append(f"templates/{rel}:{ln}: CJK {hits!r}")
    for path in sorted(STATIC_ROOT.rglob("*.js")):
        rel = path.relative_to(STATIC_ROOT).as_posix()
        for ln, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("//", 1)[0]
            if CJK_RE.search(code):
                violations.append(f"static/{rel}:{ln}: CJK in JS")
    assert not violations, "\n".join(violations)


def test_catalog_key_parity_and_placeholder_symmetry():
    locales = sorted(CATALOGS.keys())
    assert "en" in locales and "zh-CN" in locales
    en_keys = set(CATALOGS["en"])
    zh_keys = set(CATALOGS["zh-CN"])
    assert en_keys == zh_keys, f"Key drift: en-only={en_keys - zh_keys}, zh-only={zh_keys - en_keys}"

    for key in sorted(en_keys):
        en_ph = _placeholders(CATALOGS["en"][key])
        zh_ph = _placeholders(CATALOGS["zh-CN"][key])
        assert en_ph == zh_ph, f"Placeholder mismatch for {key!r}: en={en_ph}, zh-CN={zh_ph}"


def test_all_static_t_calls_in_web_and_templates_exist_in_all_locales():
    referenced = set()
    for _, tree in _iter_web_asts():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "t":
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    referenced.add(node.args[0].value)
    t_re = re.compile(r"""\bt\(\s*['"]([^'"]+)['"]\s*(?:,|\))""")
    for path in sorted(TEMPLATE_ROOT.rglob("*.html")):
        txt = path.read_text(encoding="utf-8")
        for key in t_re.findall(txt):
            if not key.endswith("."):
                referenced.add(key)
    assert referenced
    for key in sorted(referenced):
        for loc, catalog in CATALOGS.items():
            assert key in catalog, f"Missing key {key!r} in locale {loc!r}"
