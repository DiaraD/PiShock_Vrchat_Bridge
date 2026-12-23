import sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).parent.parent))


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))    # never the real settings or key
