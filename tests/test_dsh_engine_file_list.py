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


def _unlisted_reachable_modules(listed: set[str], root: Path, adapter: Path) -> list[str]:
    extension = {path.stem: path for path in (adapter / "engine-src").glob("*.py")}
    root_modules = {path.stem: path for path in root.glob("*.py")}
    pending = [extension[Path(name).stem] for name in listed if Path(name).stem in extension]
    pending += [root / name for name in listed if (root / name).exists()]
    pending += list(adapter.glob("*.py"))
    seen: set[Path] = set()
    reachable: set[str] = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        for name in _imported_names(path):
            module = extension.get(name) or root_modules.get(name)
            if module is not None:
                reachable.add(f"{name}.py")
                pending.append(module)
    return sorted(reachable - listed)


def test_dsh_engine_bundle_lists_every_imported_module():
    listed = set(re.findall(r"'(\w+\.py)'", PREPARE_ENGINE.read_text(encoding="utf-8")))
    assert _unlisted_reachable_modules(listed, ROOT, ADAPTER) == []


def test_unlisted_extension_module_imported_by_the_adapter_is_reported(tmp_path):
    adapter = tmp_path / "adapter"
    (adapter / "engine-src").mkdir(parents=True)
    (adapter / "dsh_scan.py").write_text("import local_ocr\n", encoding="utf-8")
    (adapter / "engine-src" / "local_ocr.py").write_text("import json\n", encoding="utf-8")

    assert _unlisted_reachable_modules(set(), tmp_path, adapter) == ["local_ocr.py"]
