"""Detect writes to production runtime state during tests."""
from pathlib import Path
import hashlib

import pytest


@pytest.fixture(autouse=True)
def production_state_is_unchanged():
    root = Path(__file__).resolve().parents[1]
    protected = root / "data"

    def snapshot():
        return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in protected.rglob("*") if path.is_file()}

    before = snapshot()
    yield
    after = snapshot()
    changed = [name for name in before.keys() | after.keys() if before.get(name) != after.get(name)]
    assert not changed, f"test wrote runtime/release data into production paths: {sorted(changed)}"
