import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PREPARE_ENGINE = ROOT / "plugins" / "dsh-invoice-downloader" / "scripts" / "prepare-engine.mjs"


def _local_imports(path: Path, local_modules: set[str]) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module.split(".")[0]]
        else:
            continue
        found.update(name for name in names if name in local_modules)
    return found


def test_dsh_engine_bundle_lists_every_imported_root_module():
    listed = set(re.findall(r"'(\w+\.py)'", PREPARE_ENGINE.read_text(encoding="utf-8")))
    local_modules = {path.stem for path in ROOT.glob("*.py")}
    pending = [name for name in listed if (ROOT / name).exists()]
    reachable: set[str] = set()
    while pending:
        name = pending.pop()
        if name in reachable:
            continue
        reachable.add(name)
        pending.extend(f"{module}.py" for module in _local_imports(ROOT / name, local_modules))
    assert sorted(reachable - listed) == []
