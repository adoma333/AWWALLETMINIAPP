from decimal import Decimal

from aw import db, deposits, keys, onchain, users
from aw.chains import base, btc, evm, sol, ton, tron
from conftest import fund


def test_real_balances_are_read_from_the_chain_and_failures_are_not_zero(api, monkeypatch):
    api(800)
    fund(800, "TON", "50")  # a number in the app only
    mine = deposits.get_address(users.get(800), "ton")["address"]
    hot = keys.treasury("ton")

    def down(*a):
        raise base.ChainError("503 busy")

    monkeypatch.setattr(ton, "balance", lambda net, addr, an: 0 if an["contract"] else {hot: 1_500_000_000, mine: 2_000_000_000}[addr])
    monkeypatch.setattr(btc, "balance", lambda net, addr, an: 25_000_000 if net["kind"] == "ltc" and addr == keys.treasury("ltc") else 0)
    monkeypatch.setattr(evm, "balance", lambda *a: 0)
    monkeypatch.setattr(tron, "balance", down)
    monkeypatch.setattr(sol, "rpc", down)
    before = db.val("SELECT COUNT(*) FROM ledger")
    r = onchain.report()
    assert r["real"]["TON"] == Decimal("3.5") and r["owed"]["TON"] == 50 and r["real"]["LTC"] == Decimal("0.25")
    assert {"TRX", "SOL", "USDT"} <= r["unknown"] and "LTC" not in r["unknown"]
    out = onchain.text(r)
    assert "-46.5" in out and "INCOMPLETE" in out and "$42.50" in out  # 3.5 × $5 + 0.25 × $100
    assert db.val("SELECT COUNT(*) FROM ledger") == before
