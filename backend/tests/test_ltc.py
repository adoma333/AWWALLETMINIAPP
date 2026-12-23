"""Litecoin: keys, addresses, deposits, payouts, and the real on-chain Gram → LTC conversion."""
from decimal import Decimal

import pytest

from aw import addresses, catalog, db, deposits, fees, keys, ledger, netcost, realswap, treasury, users
from aw.chains import btc, evm, ton
from aw.chains.base import ChainError, NotSent
from conftest import fund, hold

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


def test_ltc_fee_is_live_network_cost_plus_our_share(monkeypatch):
    Chain(monkeypatch).rate = 10
    monkeypatch.setattr(netcost, "_live", LIVE)
    u = {"id": 1, "role": "user", "flags": {}}
    q = fees.quote("withdraw", u, "LTC", Decimal(1), network="ltc", use_voucher=False)
    assert q["network_fee"] == Decimal("0.00002299")  # 209 vB × 10 litoshi × 1.1
    assert q["fee"] == Decimal("0.00502299")  # + 0.5 % of 1 LTC
    owner = fees.quote("withdraw", dict(u, id=999), "LTC", Decimal(1), network="ltc")
    assert owner["fee"] == owner["network_fee"]  # the owner's own account pays the network only


LIVE = netcost._live


def test_nothing_is_sold_or_bought_with_coins_that_do_not_exist(api, monkeypatch):
    monkeypatch.setitem(realswap.HTTP, "call", lambda *a, **k: [])
    realswap._TOKENS.update(at=0.0, map=None)
    a = api(701)
    fund(701, "USDT", "500")
    hold(ltc_LTC="0.1", bsc_USDT="500")
    assert a.post("/api/swap/quote", {"from": "USDT", "to": "LTC", "amount": "100"}).json()["error"] == "liquidity_limited"  # we hold 0.1, it needs 1
    a.ok("post", "/api/swap/quote", {"from": "USDT", "to": "LTC", "amount": "9"})
    hold(ltc_LTC="50", bsc_USDT="1")  # 500 USDT in the app, 1 in reality: they must not buy real Litecoin
    assert a.post("/api/swap/quote", {"from": "USDT", "to": "LTC", "amount": "9"}).json()["error"] == "liquidity_limited"


ADDR = {"ton": lambda: keys.derive("ton", 5)[0], "bsc": lambda: keys.derive("evm", 5)[0], "tron": lambda: keys.derive("tron", 5)[0]}
USDT_BSC = "0x55d398326f99059fF775485246999027B3197955"


class Exchange:
    def __init__(self, monkeypatch, origin="ton"):
        self.out, self.status, self.quotes, self.hot, self.sends, self.origin = 98_000_000, {"status": "PENDING_DEPOSIT"}, [], 0, [], origin
        self.fail = None
        realswap._TOKENS.update(at=0.0, map=None)
        monkeypatch.setitem(realswap.HTTP, "call", self.call)
        for mod in (ton, evm):
            monkeypatch.setattr(mod, "balance", lambda *a: self.hot)
            monkeypatch.setattr(mod, "send", self.send)
            monkeypatch.setattr(mod, "sweep", lambda *a: 0)
            monkeypatch.setattr(mod, "ops_tick", lambda *a: None)

    def send(self, net, an, to, units, memo=None, ref=None):
        if self.fail:
            raise self.fail
        self.sends.append((to, units))
        return "seqno:1"

    def call(self, method, path, body=None, params=None):
        if path == "/v0/tokens":
            return [{"blockchain": "ton", "symbol": "GRAM", "assetId": "ton-id", "decimals": 9}, {"blockchain": "ltc", "symbol": "LTC", "assetId": "ltc-id", "decimals": 8},
                    {"blockchain": "bsc", "symbol": "USDT", "assetId": "usdt-bsc", "decimals": 18, "contractAddress": USDT_BSC},
                    {"blockchain": "bsc", "symbol": "USDC", "assetId": "fake", "decimals": 18, "contractAddress": "0x" + "12" * 20}]
        if path == "/v0/quote":
            self.quotes.append(body)
            q = {"amountOut": str(self.out), "minAmountOut": str(self.out * 995 // 1000), "timeEstimate": 120}
            return {"quote": q if body["dry"] else dict(q, depositAddress=ADDR[self.origin]())}
        assert path == "/v0/status" and params["depositAddress"] == ADDR[self.origin]()
        return self.status


def _start(api, uid):
    a = api(uid)
    fund(uid, "TON", "20")  # $100
    hold(ton_TON="20")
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
    ex.hot = 20_000_000_000
    ex.fail = NotSent("429")
    realswap.tick()
    assert db.val("SELECT status FROM conversions") == "queued"  # certainly not sent: it goes back in line …
    ex.fail = None
    realswap.tick()
    realswap.tick()
    assert [u for _, u in ex.sends] == [19_967_000_000]  # … and is sent exactly once
    live = ex.quotes[-1]
    assert not live["dry"] and live["recipient"] == keys.treasury("ltc") and live["refundTo"] == keys.treasury("ton") and live["amount"] == "19967000000"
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
    assert treasury.covered("LTC")
    # … and out again to an outside address
    p = a.ok("post", "/api/withdraw/preview", {"asset": "LTC", "network": "ltc", "address": DEST, "amount": "0.979"})
    assert not p["internal"] and 0 < Decimal(p["network_fee"])
    net = catalog.network("ltc")
    assert net["withdraw_mode"] == "auto"
    btc.send(net, catalog.asset_network("LTC", "ltc"), DEST, int(Decimal("0.978") * 10**8))
    assert len(chain.sent) == 1 and addresses.utxo_script("ltc", DEST).hex() in chain.sent[0]
    assert ledger.audit() == []


def test_token_to_gram_uses_the_right_contract_and_keeps_our_margin(api, monkeypatch):
    ex = Exchange(monkeypatch, origin="bsc")
    a = api(705)
    fund(705, "USDT", "100")
    hold(bsc_USDT="100")
    ex.out = 19_800_000_000  # 19.8 Gram = $99
    q = a.ok("post", "/api/swap/quote", {"from": "USDT", "to": "TON", "amount": "100"})
    assert q["real"] and Decimal(q["amount_out"]) == Decimal("19.8") * Decimal("0.992") and q["voucher"] is None
    assert a.post("/api/swap/quote", {"from": "USDT", "to": "USDC", "amount": "50"}).json()["error"] == "liquidity_limited"  # same name, other contract
    a.ok("post", "/api/swap/execute", {"quote_id": q["id"]})
    ex.hot = 10**21
    realswap.tick()
    assert ex.quotes[-1]["originAsset"] == "usdt-bsc" and ex.quotes[-1]["destinationAsset"] == "ton-id" and len(ex.sends) == 1
    ex.status = {"status": "SUCCESS", "swapDetails": {"amountOut": "19800000000", "destinationChainTxHashes": [{"hash": "other"}]}}
    monkeypatch.setattr(ton, "received", lambda net, an, h, addr, since=0: [("x:ton", 5), ("y:ton", 19_799_600_000)])
    realswap.tick()
    got = ledger.available(705, "TON")
    assert got == Decimal("19.7996") * Decimal("0.992") and ledger.balances(705)["USDT"]["locked"] == 0
    assert Decimal(db.val("SELECT usd FROM revenue WHERE source='swap_spread'")) == Decimal("19.7996") * Decimal("0.008") * 5
    assert treasury.spare("TON") == Decimal("19.7996") - got  # our margin is real Gram in the hot wallet
    assert ledger.audit() == []


def test_two_swaps_can_not_use_the_same_coins(api, monkeypatch):
    Exchange(monkeypatch)
    a, b = api(706), api(707)
    fund(706, "TON", "20")
    fund(707, "TON", "20")
    hold(ton_TON="20")
    qs = [x.ok("post", "/api/swap/quote", {"from": "TON", "to": "LTC", "amount": "20"}) for x in (a, b)]
    a.ok("post", "/api/swap/execute", {"quote_id": qs[0]["id"]})
    assert b.post("/api/swap/execute", {"quote_id": qs[1]["id"]}).json()["error"] == "liquidity_limited"
    assert ledger.available(707, "TON") == 20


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
        if case == "short":
            assert ledger.available(703, "LTC") == 0
            db.x("UPDATE conversions SET success_at=success_at-4000")
            realswap.tick()
        if case in ("failed", "short"):
            assert st() == "stuck" and ledger.balances(703)["TON"]["locked"] == 20
            # it keeps asking by itself: when the exchange gives the coins back later, nobody has to do anything
            ex.status = {"status": "REFUNDED"}
            db.x("UPDATE conversions SET updated_at=updated_at-400")
            realswap.tick()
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

    realswap._TOKENS.update(at=0.0, map=None)
    monkeypatch.setitem(realswap.HTTP, "call", down)
    a = api(704)
    fund(704, "TON", "20")
    hold(ton_TON="20")
    assert a.post("/api/swap/quote", {"from": "TON", "to": "LTC", "amount": "20"}).json()["error"] == "liquidity_limited"


def test_minimum_of_one_network_uses_another_wallet_or_says_the_amount(api, monkeypatch):
    ex = Exchange(monkeypatch, origin="bsc")
    real = ex.call

    def call(method, path, body=None, params=None):
        if path == "/v0/tokens":
            return real(method, path) + [
                {"blockchain": "tron", "symbol": "USDT", "assetId": "usdt-tron", "decimals": 6, "contractAddress": "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"},
                {"blockchain": "bsc", "symbol": "BNB(DEPRECATED)", "assetId": "old", "decimals": 18}, {"blockchain": "bsc", "symbol": "BNB", "assetId": "bnb", "decimals": 18}]
        if path == "/v0/quote" and body["originAsset"] == "usdt-tron":
            raise ChainError('400 {"message":"Temporary swap limits: minimum swap amount is $100"}')
        return real(method, path, body, params)

    monkeypatch.setitem(realswap.HTTP, "call", call)
    a = api(720)
    fund(720, "USDT", "20")
    ex.out = 3_960_000_000
    hold(tron_USDT="30", bsc_USDT="25")
    q = a.ok("post", "/api/swap/quote", {"from": "USDT", "to": "TON", "amount": "20"})
    assert q["real"] and db.jl(db.val("SELECT route FROM quotes WHERE id=?", (q["id"],)))["from"] == "bsc"
    hold(tron_USDT="30")
    r = a.post("/api/swap/quote", {"from": "USDT", "to": "TON", "amount": "20"}).json()
    assert r["error"] == "swap_minimum" and r["params"]["min"] == "100"
    assert [p["token"] for p in realswap.places("BNB")] == ["bnb"]
