import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "plugins" / "dsh-invoice-downloader" / "engine-adapter"
PREPARE_ENGINE = ROOT / "plugins" / "dsh-invoice-downloader" / "scripts" / "prepare-engine.mjs"


def _imported_names(path: Path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module.split(".")[0])
    return found


def test_dsh_engine_bundle_lists_every_imported_root_module():
    listed = set(re.findall(r"'(\w+\.py)'", PREPARE_ENGINE.read_text(encoding="utf-8")))
    extension = {path.stem: path for path in (ADAPTER / "engine-src").glob("*.py")}
    root_modules = {path.stem: path for path in ROOT.glob("*.py")}
    pending = [ROOT / name for name in listed if (ROOT / name).exists()]
    pending += list(extension.values()) + list(ADAPTER.glob("*.py"))
    seen: set[Path] = set()
    reachable_root: set[str] = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        for name in _imported_names(path):
            if name in extension:
                pending.append(extension[name])
            elif name in root_modules:
                reachable_root.add(f"{name}.py")
                pending.append(root_modules[name])
    assert sorted(reachable_root - listed) == []
