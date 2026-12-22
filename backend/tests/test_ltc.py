"""Litecoin: keys, addresses, deposits, payouts, and the real on-chain Gram → LTC conversion."""
from decimal import Decimal

import pytest

from aw import addresses, catalog, db, deposits, fees, keys, ledger, realswap, treasury, users
from aw.chains import btc, ton
from aw.chains.base import ChainError
from conftest import fund

DEST = "ltc1qw508d6qejxtdg4y5r3zarvary0c5xw7kgmn4n9"
TX = "ab" * 32


def test_ltc_addresses():
    # BIP-84 vector of the test mnemonic, m/84'/2'/0'/0/0
    assert keys.derive("ltc", 0)[0] == "ltc1qjmxnz78nmc8nq77wuxh25n2es7rzm5c2rkk4wh"
    pub = btc.pubkey(keys.derive("ltc", 1000)[1])
    assert addresses.utxo_script("ltc", keys.derive("ltc", 1000)[0]) == btc.p2wpkh_script(pub)
    assert addresses.normalize("ltc", DEST.upper()) == DEST
    from bip_utils import Base58Encoder

    h = bytes(range(20))
    assert addresses.utxo_script("ltc", Base58Encoder.CheckEncode(b"\x30" + h)) == b"\x76\xa9\x14" + h + b"\x88\xac"
    assert addresses.utxo_script("ltc", Base58Encoder.CheckEncode(b"\x32" + h)) == b"\xa9\x14" + h + b"\x87"
    for bad in ("bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu", "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy", DEST[:-1] + "q"):
        assert not addresses.is_valid("ltc", bad)
    assert not addresses.is_valid("btc", DEST)


class Chain:
    """litecoinspace.org stand-in."""

    def __init__(self, monkeypatch):
        self.txs, self.sent, self.rate = {}, [], 2
        monkeypatch.setattr(btc, "http_get", self.get)
        monkeypatch.setattr(btc, "http_post", self.post)

    def pay(self, txid, addr, value, confirmed=True):
        self.txs[txid] = {"txid": txid, "status": {"confirmed": confirmed, "block_height": 100}, "vin": [], "vout": [{"scriptpubkey_address": addr, "value": value}]}

    def get(self, url, params=None):
        assert url.startswith("https://litecoinspace.org/api/"), url  # a Litecoin call must never reach the Bitcoin API
        path = url.split("/api", 1)[1]
        if path == "/blocks/tip/height":
            return 110
        if path == "/v1/fees/recommended":
            return {"halfHourFee": self.rate}
        if path.endswith("/status"):
            return {"confirmed": True, "block_height": 100}
        if path.startswith("/tx/"):
            return self.txs[path[4:]]
        return [t for t in self.txs.values() if any(v["scriptpubkey_address"] == path.split("/")[2] for v in t["vout"])]

    def post(self, url, raw=None, headers=None):
        assert url == "https://litecoinspace.org/api/tx"
        self.sent.append(raw)
        return "cd" * 32


def test_ltc_deposit_and_btc_coins_stay_apart(api, monkeypatch):
    chain = Chain(monkeypatch)
    a = api(700)
    addr = deposits.get_address(users.get(a.uid), "ltc")["address"]
    assert addr.startswith("ltc1q")
    chain.pay(TX, addr, 50_000_000)
    assert deposits.scan_network("ltc") == 1 and deposits.scan_network("ltc") == 0
    assert ledger.available(700, "LTC") == Decimal("0.5")
    assert btc.balance(catalog.network("ltc"), "*", None) == 50_000_000 and btc.balance(catalog.network("btc"), "*", None) == 0
    with pytest.raises(ChainError):  # Bitcoin payouts must never pick Litecoin coins
        monkeypatch.setattr(btc, "fee_rate", lambda kind: 2)
        btc.send(catalog.network("btc"), {}, "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu", 10_000)
    assert "ltc" in treasury.hot_addresses()


def test_ltc_fee_is_only_the_network_cost(monkeypatch):
    Chain(monkeypatch).rate = 10
    db.x("UPDATE networks SET enabled=0 WHERE kind='evm'")
    treasury.refresh_gas()
    q = fees.quote("withdraw", {"id": 1, "role": "user", "flags": {}}, "LTC", Decimal(1), network="ltc")
    assert q["fee"] == Decimal("0.00002508")  # 209 vB × 10 litoshi × 1.2


def test_ltc_is_not_sold_without_backing(api):
    a = api(701)
    fund(701, "USDT", "500")
    q = a.ok("post", "/api/swap/quote", {"from": "USDT", "to": "LTC", "amount": "100"})
    assert a.post("/api/swap/execute", {"quote_id": q["id"]}).json()["error"] == "liquidity_limited"


class Exchange:
    def __init__(self, monkeypatch):
        self.out, self.status, self.quotes, self.hot, self.sends = 98_000_000, {"status": "PENDING_DEPOSIT"}, [], 0, []
        realswap._TOKENS.update(at=0.0, ids=None)
        monkeypatch.setitem(realswap.HTTP, "call", self.call)
        monkeypatch.setattr(ton, "balance", lambda *a: self.hot)
        monkeypatch.setattr(ton, "sweep", lambda *a: 0)
        monkeypatch.setattr(ton, "send", lambda net, an, to, units, memo=None, ref=None: self.sends.append((to, units)) or "seqno:1")

    def call(self, method, path, body=None, params=None):
        if path == "/v0/tokens":
            return [{"blockchain": "ton", "symbol": "TON", "assetId": "ton-id", "decimals": 9}, {"blockchain": "ltc", "symbol": "LTC", "assetId": "ltc-id", "decimals": 8},
                    {"blockchain": "ton", "symbol": "USDT", "assetId": "x", "decimals": 6, "contractAddress": "EQ"}]
        if path == "/v0/quote":
            self.quotes.append(body)
            q = {"amountOut": str(self.out), "minAmountOut": str(self.out * 995 // 1000), "timeEstimate": 120}
            return {"quote": q if body["dry"] else dict(q, depositAddress=keys.derive("ton", 5)[0])}
        assert path == "/v0/status" and params["depositAddress"] == keys.derive("ton", 5)[0]
        return self.status


def _start(api, uid):
    a = api(uid)
    fund(uid, "TON", "20")  # $100
    q = a.ok("post", "/api/swap/quote", {"from": "TON", "to": "LTC", "amount": "20"})
    assert q["real"] and q["amount_out"] == "0.98" and q["cost_usd"] == "2" and not q["free"]
    r = a.ok("post", "/api/swap/execute", {"quote_id": q["id"], "idem": "k1"})
    assert r["status"] == "processing" and a.ok("post", "/api/swap/execute", {"quote_id": q["id"], "idem": "k1"})["id"] == r["id"]
    assert ledger.available(uid, "TON") == 0 and ledger.available(uid, "LTC") == 0  # nothing is credited before the coins exist
    return a, r["id"]


def test_gram_to_litecoin_really_arrives_and_can_be_withdrawn(api, monkeypatch):
    chain, ex = Chain(monkeypatch), Exchange(monkeypatch)
    a, cid = _start(api, 702)
    realswap.tick()
    assert not ex.sends  # the hot wallet does not hold the Gram yet
    ex.hot = 19_990_000_000
    realswap.tick()
    realswap.tick()
    assert [u for _, u in ex.sends] == [19_970_000_000]  # sent exactly once
    live = ex.quotes[-1]
    assert not live["dry"] and live["recipient"] == keys.treasury("ltc") and live["refundTo"] == keys.treasury("ton") and live["amount"] == "19970000000"
    # the exchange says done, but only a confirmed output on the chain counts — and only what it really paid
    ex.status = {"status": "SUCCESS", "swapDetails": {"amountOut": "99900000", "destinationChainTxHashes": [{"hash": TX}]}}
    chain.pay(TX, keys.treasury("ltc"), 97_900_000, confirmed=False)
    realswap.tick()
    assert ledger.available(702, "LTC") == 0
    chain.pay(TX, keys.treasury("ltc"), 97_900_000)
    realswap.tick()
    realswap.tick()
    assert ledger.available(702, "LTC") == Decimal("0.979") and ledger.balances(702)["TON"] == {"available": 0, "locked": 0}
    tx = a.ok("get", f"/api/txs/{cid}")
    assert tx["status"] == "completed" and tx["amount2"] == "0.979" and TX in tx["explorer"] and tx["meta"]["real"]
    # … and out again to an outside address
    p = a.ok("post", "/api/withdraw/preview", {"asset": "LTC", "network": "ltc", "address": DEST, "amount": "0.979"})
    assert not p["internal"] and 0 < Decimal(p["fee"]) < Decimal("0.0001") and not p["voucher"]
    net = catalog.network("ltc")
    assert net["withdraw_mode"] == "auto"
    btc.send(net, catalog.asset_network("LTC", "ltc"), DEST, int(Decimal(p["receive"]) * 10**8))
    assert len(chain.sent) == 1 and addresses.utxo_script("ltc", DEST).hex() in chain.sent[0]
    assert ledger.audit() == []


@pytest.mark.parametrize("case", ["rate", "timeout", "refunded", "failed", "short"])
def test_real_conversion_that_does_not_happen_never_loses_gram(api, monkeypatch, case):
    chain, ex = Chain(monkeypatch), Exchange(monkeypatch)
    _, cid = _start(api, 703)
    st = lambda: db.val("SELECT status FROM conversions WHERE id=?", (cid,))  # noqa: E731
    if case == "timeout":
        db.x("UPDATE conversions SET created_at=created_at-8000")
    else:
        ex.hot = 10**12
    if case == "rate":
        ex.out = 96_000_000
    realswap.tick()
    if case in ("rate", "timeout"):
        assert not ex.sends
    else:
        assert len(ex.sends) == 1 and not realswap.admin_refund(cid)  # not refundable while the exchange has it
        ex.status = {"status": case.upper()}
        if case == "short":
            ex.status = {"status": "SUCCESS", "swapDetails": {"destinationChainTxHashes": [{"hash": TX}]}}
            chain.pay(TX, keys.treasury("ltc"), 50_000_000)
        realswap.tick()
        if case in ("failed", "short"):
            assert st() == "stuck" and ledger.balances(703)["TON"]["locked"] == 20
            assert realswap.admin_refund(cid) and not realswap.admin_refund(cid)
    assert st() == "refunded" and ledger.available(703, "TON") == 20 and ledger.available(703, "LTC") == 0
    assert ledger.audit() == []


def test_existing_wallet_gets_litecoin_once(client):
    """An installation from before Litecoin: seeding adds the coin and the margin-free pair, and respects later admin edits."""
    db.x("DELETE FROM assets WHERE id='LTC'")
    db.x("DELETE FROM fee_rules WHERE scope_id='TON/LTC'")
    catalog.seed()
    assert db.val("SELECT COUNT(*) FROM fee_rules WHERE scope_id='TON/LTC'") == 1 and "new" in catalog.asset("LTC")["badges"]
    db.x("DELETE FROM fee_rules WHERE scope_id='TON/LTC'")
    catalog.seed()
    assert db.val("SELECT COUNT(*) FROM fee_rules WHERE scope_id='TON/LTC'") == 0


def test_provider_down_means_no_price_not_a_fake_swap(api, monkeypatch):
    def down(*a, **k):
        raise ChainError("503")

    realswap._TOKENS.update(at=0.0, ids=None)
    monkeypatch.setitem(realswap.HTTP, "call", down)
    a = api(704)
    fund(704, "TON", "20")
    assert a.post("/api/swap/quote", {"from": "TON", "to": "LTC", "amount": "20"}).json()["error"] == "price_unavailable"
