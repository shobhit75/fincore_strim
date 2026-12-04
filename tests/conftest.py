import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fincore.ledger import Ledger  # noqa: E402


@pytest.fixture()
def led(tmp_path):
    ledger = Ledger(tmp_path / "t.db")
    ledger.seed_demo("pw-test-123")
    return ledger


@pytest.fixture()
def ids(led):
    return {u["username"]: u["id"] for u in led.list_users()}
