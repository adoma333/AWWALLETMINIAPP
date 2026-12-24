"""Found by the tester station (12/2026): every one of these failed before its fix."""
import pytest

from aw import db, ledger, withdrawals

from conftest import fund
from test_hardening import chain  # noqa: F401

GOOD = "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"
PIN = {"pin": "482915"}


def _two(api):
    a, b = api(1, username="alice1"), api(2, username="bobby2")
    a.ok("post", "/api/security/pin", {"new_pin": "482915"})
    return a, b


def test_same_request_after_a_lost_answer_is_not_called_a_limit(api):
    a, _ = _two(api)
    fund(1, "USDT", "10000")
    for path, body in (("/api/transfer", {"to_id": 2, "asset": "USDT", "amount": "3000", "idem": "t"}),
                       ("/api/withdraw", {"asset": "USDT", "network": "bsc", "address": GOOD, "amount": "1000", "idem": "w1"}),
                       ("/api/withdraw", {"asset": "USDT", "network": "bsc", "address": GOOD, "amount": "1000", "idem": "w2"}),
                       ("/api/gifts", {"asset": "USDT", "amount": "1500", "lock": "open", "idem": "g"})):
        first, left = a.ok("post", path, {**body, **PIN}), ledger.available(1, "USDT")
        assert a.ok("post", path, {**body, **PIN}) == first
        assert ledger.available(1, "USDT") == left
    assert a.post("/api/transfer", {"to_id": 2, "asset": "USDT", "amount": "3000", "idem": "new", **PIN}).json()["error"] == "limit_daily"
    assert ledger.audit() == []


def test_without_a_price_nothing_leaves(api, chain):  # noqa: F811
    a, _ = _two(api)
    fund(1, "ETH", "1000")
    a.ok("post", "/api/withdraw", {"asset": "ETH", "network": "eth", "address": GOOD, "amount": "0.3", **PIN})
    db.x("DELETE FROM prices WHERE asset='ETH'")
    left = ledger.available(1, "ETH")
    for path, body in (("/api/transfer", {"to_id": 2}), ("/api/withdraw", {"network": "eth", "address": GOOD}), ("/api/gifts", {"lock": "open"})):
        assert a.post(path, {"asset": "ETH", "amount": "400", **body, **PIN}).json()["error"] == "price_unavailable"
    assert ledger.available(1, "ETH") == left
    db.x("UPDATE withdrawals SET release_at=0")
    assert withdrawals.process_approved() == 0
    assert db.val("SELECT error FROM withdrawals") == "waiting_price"


@pytest.mark.parametrize("asset,network,address", [
    ("USDT", "bsc", "0x" + "0" * 40), ("USDT", "bsc", "0x" + "0" * 39 + "1"), ("USDT", "bsc", "0x000000000000000000000000000000000000dEaD"),
    ("TRX", "tron", "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"), ("SOL", "sol", "1" * 32)])
def test_addresses_that_belong_to_nobody_are_refused(api, asset, network, address):
    a, _ = _two(api)
    fund(1, asset, "5000")
    r = a.post("/api/withdraw", {"asset": asset, "network": network, "address": address, "amount": "50", **PIN})
    assert r.json()["error"] == "address_is_contract"
    assert ledger.available(1, asset) == 5000
