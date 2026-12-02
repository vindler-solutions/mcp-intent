import json
import re
from pathlib import Path

import mcp_intent

ROOT = Path(__file__).parent.parent


def test_version() -> None:
    assert mcp_intent.__version__ == "0.1.0"


def test_one_version_across_packages() -> None:
    version = mcp_intent.__version__
    pyproject = re.search(r'^version = "(.+)"', (ROOT / "pyproject.toml").read_text(), re.MULTILINE)
    assert pyproject and pyproject.group(1) == version
    assert json.loads((ROOT / "typescript" / "package.json").read_text())["version"] == version
    ts = re.search(r'VERSION = "(.+)"', (ROOT / "typescript" / "src" / "index.ts").read_text())
    assert ts and ts.group(1) == version
    go = re.search(r'const Version = "(.+)"', (ROOT / "go" / "entry.go").read_text())
    assert go and go.group(1) == version
