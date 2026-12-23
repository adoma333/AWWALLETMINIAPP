"""Protections found missing in the December 2026 audit. Each one was first shown to fail."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import httpx
import pytest

from aw import admin_auth, db, deposits, earn, guard, keys, ledger, treasury, users, withdrawals
from aw.chains import evm, ton, tron
from aw.chains.base import ChainError, Maybe, NotSent, cursors, state_get
from aw.money import AppError
from conftest import feature, fund, hold

DEST = "0x000000000000000000000000000000000000dEaD"


def _pin(a):
    a.ok("post", "/api/security/pin", {"new_pin": "482917"})


def test_wrong_pins_sent_together_are_all_counted(api):
    a = api(800)
    _pin(a)
    u = users.get(800)

    def guess(_):
        try:
            guard.verify_pin(dict(u), "111111")
        except AppError as e:
            return e.code

    with ThreadPoolExecutor(10) as ex:
        codes = list(ex.map(guess, range(20)))
    assert codes.count("pin_wrong") == 4 and codes.count("pin_locked") == 16
    with pytest.raises(AppError, match="pin_locked"):  # not even the right one gets in now
        guard.verify_pin(users.get(800), "482917")


def test_double_redeem_does_not_free_other_locks(api):
    feature(earn=True)
    a = api(801)
    _pin(a)
    fund(801, "USDT", "1000")
    p = earn.subscribe(users.get(801), "usdt-flex", "100", pin="482917")
    ledger.lock(801, "USDT", "500", "withdraw_lock", "WDX")

    def go(_):
        try:
            earn.redeem(users.get(801), p["id"], "100")
        except AppError as e:
            return e.code

    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(go, range(6)))
    assert res.count(None) == 1 and ledger.balances(801)["USDT"] == {"available": 500, "locked": 500}


def test_earn_is_closed_until_it_has_a_source(api):
    a = api(802)
    assert a.post("/api/earn/subscribe", {"product": "usdt-flex", "amount": "100"}).json()["error"] == "feature_disabled"


class Fake:
    def __init__(self):
        self.sent, self.error, self.hot, self.st = [], None, 10**30, "confirmed"

    def balance(self, *a):
        return self.hot

    def send(self, net, an, to, units, memo=None, ref=None):
        if self.error:
            raise self.error
        self.sent.append(units)
        return "0x" + "22" * 32

    def status(self, net, txid):
        return self.st, 20, 0

    def ops_tick(self, net):
        pass

    def sweep(self, net, usd):
        return 0


@pytest.fixture
def chain(monkeypatch):
    f = Fake()
    monkeypatch.setattr(withdrawals, "adapter", lambda nid: f)
    monkeypatch.setattr(treasury, "adapter", lambda nid: f)
    return f


def _withdraw(a, amount, asset="USDT", network="bsc"):
    return a.ok("post", "/api/withdraw", {"asset": asset, "network": network, "address": DEST, "amount": amount, "pin": "482917"})


def _st(w):
    return db.one("SELECT * FROM withdrawals WHERE id=?", (w["id"],))


def test_risky_withdrawal_waits_alone_can_be_cancelled_and_then_leaves(api, chain):
    a = api(803)
    _pin(a)
    fund(803, "USDT", "2000")
    small = _withdraw(a, "20")
    assert not small["release_at"]
    big = _withdraw(a, "900")  # a first withdrawal of this size: ten minutes
    assert big["status"] == "approved" and 500 < big["release_at"] - db.now() <= 600
    withdrawals.process_approved()
    assert _st(small)["status"] == "broadcast" and _st(big)["status"] == "approved"
    other = _withdraw(a, "500")
    a.ok("post", f"/api/withdraw/{other['id']}/cancel")
    db.x("UPDATE withdrawals SET release_at=? WHERE id=?", (db.now() - 1, big["id"]))
    withdrawals.process_approved()
    withdrawals.track_broadcast()
    assert _st(big)["status"] == "completed" and _st(other)["status"] == "cancelled" and len(chain.sent) == 2
    assert ledger.audit() == []


def test_missing_reserve_stops_payouts_until_the_coins_are_there(api, chain):
    a = api(804)
    _pin(a)
    fund(804, "USDT", "233")
    hold(bsc_USDT="100")
    w = _withdraw(a, "50")
    withdrawals.process_approved()
    assert _st(w)["error"] == "waiting_reserve" and not chain.sent and treasury.spare("USDT") == -133
    hold(bsc_USDT="233")  # the owner adds the missing coins: it continues by itself
    withdrawals.process_approved()
    assert _st(w)["status"] == "broadcast" and len(chain.sent) == 1
    assert treasury.held_on("bsc", "USDT") == Decimal("233") - Decimal(w["amount"])


def test_certain_failures_are_repeated_and_unclear_ones_never(api, chain):
    a = api(805)
    _pin(a)
    fund(805, "USDT", "100")
    w = _withdraw(a, "20")
    chain.error = NotSent("429")
    withdrawals.process_approved()
    assert _st(w)["status"] == "approved" and _st(w)["attempts"] == 1
    withdrawals.process_approved()
    assert _st(w)["attempts"] == 1  # a pause between tries
    chain.error = Maybe("timeout")
    db.x("UPDATE withdrawals SET updated_at=updated_at-1000")
    withdrawals.process_approved()
    assert _st(w)["status"] == "stuck"
    chain.error = None
    db.x("UPDATE withdrawals SET updated_at=updated_at-100000")
    withdrawals.process_approved()
    assert not chain.sent and ledger.balances(805)["USDT"]["locked"] == 20


def test_expired_tron_transaction_is_sent_again(api, chain):
    a = api(806)
    _pin(a)
    fund(806, "USDT", "100")
    w = a.ok("post", "/api/withdraw", {"asset": "USDT", "network": "tron", "address": keys.derive("tron", 90001)[0], "amount": "30", "pin": "482917"})
    withdrawals.process_approved()
    chain.st = "dropped"
    withdrawals.track_broadcast()
    assert _st(w)["status"] == "broadcast"  # a fresh one may simply not be visible yet
    db.x("UPDATE withdrawals SET sent_at=sent_at-700")
    withdrawals.track_broadcast()
    assert _st(w)["status"] == "approved"


def test_small_deposits_add_up_instead_of_getting_lost(api):
    a = api(807)
    addr = a.ok("post", "/api/deposit/address", {"network": "tron"})["address"]

    def pay(i, units):
        return deposits.process([{"network": "tron", "txid": f"{i:064x}", "idx": "trx", "address": addr, "raw_amount": units, "contract": None,
                                  "confirmations": 999, "final": True, "decimals": 6}])

    assert pay(1, 400_000) == 0 and ledger.available(807, "TRX") == 0  # the minimum is 1 TRX
    pay(2, 400_000)
    assert pay(3, 400_000) == 1 and ledger.available(807, "TRX") == Decimal("1.2")
    pay(3, 400_000)
    assert ledger.available(807, "TRX") == Decimal("1.2") and ledger.audit() == []


def test_deposit_that_fails_once_is_kept_and_retried(api, monkeypatch):
    a = api(808)
    addr = a.ok("post", "/api/deposit/address", {"network": "tron"})["address"]
    ev = {"network": "tron", "txid": "ab" * 32, "idx": "trx", "address": addr, "raw_amount": 5_000_000, "contract": None, "confirmations": 999, "final": True, "decimals": 6}
    real = deposits.credit
    monkeypatch.setattr(deposits, "credit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is locked")))
    assert deposits.process([ev]) == 0 and db.val("SELECT COUNT(*) FROM pending_events") == 1
    monkeypatch.setattr(deposits, "credit", real)
    assert deposits.retry_kept() == 1 and deposits.retry_kept() == 0
    assert ledger.available(808, "TRX") == 5


def test_burst_of_ton_deposits_is_read_completely(api, monkeypatch):
    addr = api(809).ok("post", "/api/deposit/address", {"network": "ton"})["address"]
    other = api(810).ok("post", "/api/deposit/address", {"network": "ton"})["address"]
    src = keys.derive("ton", 4000)[0]
    calls = []
    txs = [{"hash": f"h{i}", "account": ton.raw(addr if i % 2 else other).upper(), "now": i, "in_msg": {"source": src, "value": "1000000000"}, "description": {}} for i in range(520)]

    def v3(path, params):
        calls.append(params)
        rows = txs if path == "/transactions" else []
        return {"transactions": rows[params["offset"]:params["offset"] + params["limit"]]}

    monkeypatch.setattr(ton, "v3", v3)
    assert deposits.scan_network("ton") == 520
    assert ledger.available(809, "TON") == 260 and ledger.available(810, "TON") == 260
    assert len(calls) == 4 and len(calls[0]["account"]) == 3  # everybody in the same questions
    assert deposits.scan_network("ton") == 0


def test_scan_mark_moves_only_after_the_deposits_are_stored(api, monkeypatch):
    api(811).ok("post", "/api/deposit/address", {"network": "ton"})
    monkeypatch.setattr(ton, "v3", lambda p, q: {})
    monkeypatch.setattr(deposits, "process", lambda evs: (_ for _ in ()).throw(RuntimeError("disk full")))
    with pytest.raises(RuntimeError):
        deposits.scan_network("ton")
    assert state_get("ton:seen:transactions") is None
    with cursors() as marks:
        from aw.chains.base import state_set
        state_set("k", 1)
        assert state_get("k") == "1"
    assert state_get("k") is None and marks == {"k": "1"}


def test_ton_transfer_that_was_skipped_is_not_called_complete(monkeypatch):
    dest = ton.raw(keys.derive("ton", 4001)[0])
    monkeypatch.setattr(ton, "seqno", lambda a: 6)
    txid = f"seqno:5:to:{dest}:700:1000"
    rows = []
    monkeypatch.setattr(ton, "v3", lambda p, q: {"transactions": rows})
    assert ton.status({}, txid)[0] == "pending"
    rows.append({"hash": "a", "now": 1010, "in_msg": {}, "out_msgs": [], "description": {"action": {"skipped_actions": 1}}})
    assert ton.status({}, txid)[0] == "failed"
    rows[:] = [{"hash": "b", "now": 1010, "in_msg": {}, "out_msgs": [{"destination": dest, "value": "700"}]}]
    assert ton.status({}, txid)[0] == "confirmed" and ton.resolve_hash(txid) == "b"


def test_ton_send_keeps_the_same_seqno_until_it_lands(monkeypatch):
    me = keys.derive("ton", 0)[0]
    used, answers = [], iter([False, False, True])
    wallet = type("W", (), {"address": type("A", (), {"to_string": lambda self, *a: me})(), "create_transfer_message": lambda self, **k: used.append(k["seqno"]) or {"message": None}})()
    monkeypatch.setattr(keys, "ton_wallet", lambda p: wallet)
    monkeypatch.setattr(ton, "seqno", lambda a: 7)
    monkeypatch.setattr(ton, "_send_boc", lambda m: (_ for _ in ()).throw(ChainError("500")))
    monkeypatch.setattr(ton, "_wait_seqno", lambda *a: next(answers))
    assert ton._transfer(b"", me, me, 1) == 7 and used == [7, 7, 7]
    for last, kind in ((False, NotSent), (None, Maybe)):  # "nothing left" only when the chain itself was seen unchanged
        monkeypatch.setattr(ton, "_wait_seqno", lambda *a: last)
        with pytest.raises(kind):
            ton._transfer(b"", me, me, 1)


def _http_error(code):
    e = ChainError(str(code))
    e.__cause__ = httpx.HTTPStatusError("x", request=httpx.Request("POST", "http://x"), response=httpx.Response(code))
    return e


def test_broadcast_answers(monkeypatch):
    def rpc(err):
        def f(nid, m, p, **k):
            if m == "eth_sendRawTransaction":
                raise err
            return {"eth_getTransactionCount": "0x1", "eth_gasPrice": "0x5f5e100", "eth_estimateGas": "0x5208"}.get(m)
        return f

    net, an = {"id": "bsc", "kind": "evm"}, {"contract": None}
    monkeypatch.setattr(evm, "rpc", rpc(_http_error(502)))
    h = evm.send(net, an, DEST, 1)
    assert h.startswith("0x") and len(h) == 66  # unclear: follow the hash, do not send again
    monkeypatch.setattr(evm, "rpc", rpc(ChainError("already known")))
    assert evm.send(net, an, DEST, 1) == h
    monkeypatch.setattr(evm, "rpc", rpc(ChainError("insufficient funds for gas")))
    with pytest.raises(NotSent):
        evm.send(net, an, DEST, 1)


def test_second_provider_answers_when_the_first_is_down(monkeypatch):
    asked = []

    def post(url, body=None, headers=None, **k):
        asked.append(url)
        if "publicnode" in url:
            raise ChainError("403")
        return {"result": "0x10"}

    monkeypatch.setattr(evm, "http_post", post)
    assert evm.head("eth") == 16 and len(asked) == 2
    monkeypatch.setattr(tron, "http_post", lambda url, *a: post(url) if "trongrid" not in url else (_ for _ in ()).throw(ChainError("429")))
    with pytest.raises(ChainError):
        monkeypatch.setattr(tron.config, "TRON_FALLBACK", [])
        tron.api("/wallet/getaccount", {})


def test_fee_gets_smaller_with_size_and_minimums_follow_the_cost(api):
    from aw import fees

    a = api(812)
    db.x("UPDATE vouchers SET uses_left=0")
    u = users.get(a.uid)
    share = lambda amt: (lambda q: q["fee"] - q["network_fee"])(fees.quote("withdraw", u, "USDT", Decimal(amt), network="bsc"))  # noqa: E731
    assert [share(x) for x in ("10", "100", "2000", "20000", "100000")] == [Decimal("0.3"), Decimal("0.5"), 8, 25, 25]
    treasury.refresh_gas()
    r = db.one("SELECT * FROM asset_networks WHERE asset='USDT' AND network='bsc'")
    assert Decimal(r["min_withdraw"]) == 1 and Decimal(r["min_deposit"]) <= Decimal("0.1")
    assert Decimal(db.val("SELECT min_deposit FROM asset_networks WHERE asset='USDT' AND network='eth'")) == 1  # was 5


def test_only_the_owner_can_write_an_unbacked_balance_and_it_can_not_leave(api, client):
    a = api(813)
    api(990)
    db.insert("admins", {"user_id": 990, "role": "finance", "created_at": db.now()})
    helper = {"Authorization": "Bearer " + admin_auth.session_for(990)["token"]}
    h = {"Authorization": "Bearer " + admin_auth.session_for(999)["token"]}
    r = client.post(f"/api/admin/users/{a.uid}/adjust", json={"asset": "USDT", "amount": "50", "reason": "gift"}, headers=h).json()
    assert r["unbacked"] is False
    hold(bsc_USDT="10")
    r = client.post(f"/api/admin/users/{a.uid}/adjust", json={"asset": "USDT", "amount": "50", "reason": "gift"}, headers=helper)
    assert r.status_code == 409 and r.json()["error"] == "reserve_missing"
    r = client.post(f"/api/admin/users/{a.uid}/adjust", json={"asset": "USDT", "amount": "50", "reason": "gift"}, headers=h)
    assert r.json()["unbacked"] is True and not treasury.covered("USDT")
