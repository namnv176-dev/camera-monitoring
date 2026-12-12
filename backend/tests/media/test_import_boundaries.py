"""Static checks for the threading rules (threading doc §4.2, §3.2 rules 3/9, §8).

These are the plan's "rules enforced by tests": they fail on a code change that breaks a rule, instead of
relying on review.
"""

import ast
from pathlib import Path

MEDIA = Path(__file__).resolve().parents[2] / "app" / "media"

# Modules that must stay importable without PyGObject and never touch Gst objects.
GST_FREE = [
    "service.py",
    "ops.py",
    "events.py",
    "policy.py",
    "budget.py",
    "config.py",
    "errors.py",
    "protocol.py",
    "rates.py",
]
# Modules that run on the GLib thread (or in streaming-thread callbacks).
GLIB_SIDE = ["engine.py", *(f"gst/{p.name}" for p in (MEDIA / "gst").glob("*.py"))]


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{a.name}" for a in node.names)
    return names


def test_only_the_engine_imports_gstreamer():
    for name in GST_FREE:
        imported = _imports(MEDIA / name)
        offending = {
            i for i in imported if i == "gi" or i.startswith(("gi.", "app.media.gst", "app.media.engine"))
        }
        assert not offending, f"{name} imports {sorted(offending)}"


def _calls(path: Path) -> list[tuple[str, int, str]]:
    tree = ast.parse(path.read_text())
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            out.append((name, node.lineno, ast.unparse(node)))
    return out


def test_no_blocking_calls_on_the_glib_side():
    forbidden = {"sleep", "get_state", "result", "join", "run_until_complete", "open"}
    for rel in GLIB_SIDE:
        for name, line, src in _calls(MEDIA / rel):
            assert name not in forbidden, f"{rel}:{line} blocks the GLib thread: {src}"


def test_every_public_engine_command_asserts_the_glib_thread():
    tree = ast.parse((MEDIA / "engine.py").read_text())
    engine = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MediaEngine")
    missing = []
    for fn in engine.body:
        if isinstance(fn, ast.FunctionDef) and not fn.name.startswith("_") and fn.name != "pipeline":
            body = [s for s in fn.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
            first = ast.unparse(body[0]) if body else ""
            if "assert_glib_thread" not in first:
                missing.append(fn.name)
    assert not missing, f"MediaEngine methods without assert_glib_thread(): {missing}"
