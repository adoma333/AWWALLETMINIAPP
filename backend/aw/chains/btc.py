"""Bitcoin and Litecoin adapter — native SegWit (bc1q… / ltc1q…) deposit addresses, UTXO accounting, BIP-143 signing,
mempool.space API (litecoinspace.org runs the same software). `net["kind"]` (btc | ltc) picks the coin.

There is no sweeping: withdrawals spend user-deposit UTXOs directly (we hold every key), change returns to the hot
wallet. Every UTXO we own is tracked in `btc_utxos`, so coin selection never depends on a third-party balance.
"""
import hashlib
from decimal import Decimal

from .. import addresses, catalog, config, db, keys
from .base import ChainError, NotSent, ambiguous, due, event, http_get, http_post, log, state_get, state_set

# smallest change output worth creating (Litecoin nodes refuse outputs far bigger than Bitcoin's 546)
DUST = {"btc": 546, "ltc": 5460}
API = {"btc": config.BTC_API, "ltc": config.LTC_API}
FALLBACK_RATE = {"btc": 8, "ltc": 10}


def dsha(b: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()


def hash160(b: bytes) -> bytes:
    return hashlib.new("ripemd160", hashlib.sha256(b).digest()).digest()


def varint(n: int) -> bytes:
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + n.to_bytes(2, "little")
    if n <= 0xFFFFFFFF:
        return b"\xfe" + n.to_bytes(4, "little")
    return b"\xff" + n.to_bytes(8, "little")


def pubkey(priv: bytes) -> bytes:
    from coincurve import PrivateKey

    return PrivateKey(priv).public_key.format(compressed=True)


def p2wpkh_script(pub: bytes) -> bytes:
    return b"\x00\x14" + hash160(pub)


def sighash_bip143(ins: list[dict], outs: list[tuple[int, bytes]], i: int, version: int = 2, locktime: int = 0) -> bytes:
    """ins: [{txid, vout, value, pub, sequence}], outs: [(value, scriptPubKey)] — SIGHASH_ALL for P2WPKH input i."""
    prevouts = b"".join(bytes.fromhex(x["txid"])[::-1] + x["vout"].to_bytes(4, "little") for x in ins)
    seqs = b"".join(x.get("sequence", 0xFFFFFFFD).to_bytes(4, "little") for x in ins)
    outs_ser = b"".join(v.to_bytes(8, "little") + varint(len(s)) + s for v, s in outs)
    me = ins[i]
    script_code = b"\x19\x76\xa9\x14" + hash160(me["pub"]) + b"\x88\xac"
    pre = (version.to_bytes(4, "little") + dsha(prevouts) + dsha(seqs)
           + bytes.fromhex(me["txid"])[::-1] + me["vout"].to_bytes(4, "little")
           + script_code + int(me["value"]).to_bytes(8, "little") + me.get("sequence", 0xFFFFFFFD).to_bytes(4, "little")
           + dsha(outs_ser) + locktime.to_bytes(4, "little") + (1).to_bytes(4, "little"))
    return dsha(pre)


def build_signed(ins: list[dict], outs: list[tuple[int, bytes]], version: int = 2, locktime: int = 0) -> tuple[str, str]:
    """Returns (raw hex, txid). Each input dict also needs `priv`."""
    from coincurve import PrivateKey

    witnesses = []
    for i, x in enumerate(ins):
        digest = sighash_bip143(ins, outs, i, version, locktime)
        sig = PrivateKey(x["priv"]).sign(digest, hasher=None) + b"\x01"  # DER, low-S
        witnesses.append([sig, x["pub"]])
    body_in = varint(len(ins)) + b"".join(bytes.fromhex(x["txid"])[::-1] + x["vout"].to_bytes(4, "little") + b"\x00"
                                          + x.get("sequence", 0xFFFFFFFD).to_bytes(4, "little") for x in ins)
    body_out = varint(len(outs)) + b"".join(v.to_bytes(8, "little") + varint(len(s)) + s for v, s in outs)
    legacy = version.to_bytes(4, "little") + body_in + body_out + locktime.to_bytes(4, "little")
    wit = b"".join(varint(len(w)) + b"".join(varint(len(item)) + item for item in w) for w in witnesses)
    full = version.to_bytes(4, "little") + b"\x00\x01" + body_in + body_out + wit + locktime.to_bytes(4, "little")
    return full.hex(), dsha(legacy)[::-1].hex()


def out_vsize(script: bytes) -> int:
    return 8 + 1 + len(script)


def estimate_vsize(n_in: int, out_scripts: list[bytes]) -> int:
    return 11 + 68 * n_in + sum(out_vsize(s) for s in out_scripts)


# ───────────────────────── API ─────────────────────────
def api(kind: str, path: str, params: dict | None = None):
    return http_get(API[kind] + path, params)


def tip(kind: str) -> int:
    return int(api(kind, "/blocks/tip/height"))


def fee_rate(kind: str) -> int:
    try:
        r = api(kind, "/v1/fees/recommended")
        return max(2, int(r.get("halfHourFee") or r.get("hourFee") or 5))
    except ChainError:
        return FALLBACK_RATE[kind]


def typical_fee(kind: str) -> int:
    """Network cost (base units) of an ordinary payout: two inputs, recipient + change."""
    return estimate_vsize(2, [bytes(22)] * 2) * fee_rate(kind)


# ───────────────────────── deposits ─────────────────────────
def scan(net: dict) -> list[dict]:
    nid, kind = net["id"], net["kind"]
    rows = due(kind, 4)
    if not rows:
        return []
    h = tip(kind)
    out = []
    for r in rows:
        try:
            txs = api(kind, f"/address/{r['address']}/txs")
        except ChainError as e:
            log.warning("%s scan %s: %s", kind, r["address"], e)
            continue
        out += parse_txs(nid, r["address"], txs, h)
    return out


def parse_txs(nid: str, addr: str, txs: list, h: int) -> list[dict]:
    out = []
    treasury = keys.treasury(catalog.family(nid))
    for tx in txs or []:
        if any((vin.get("prevout") or {}).get("scriptpubkey_address") == treasury for vin in tx.get("vin", [])):
            continue  # our own withdrawal spending from the hot wallet
        st = tx.get("status") or {}
        conf = (h - st["block_height"] + 1) if st.get("confirmed") else 0
        for i, vout in enumerate(tx.get("vout", [])):
            if vout.get("scriptpubkey_address") == addr and int(vout.get("value", 0)) > 0:
                out.append(event(nid, tx["txid"], i, addr, int(vout["value"]), None, block=st.get("block_height"),
                                 confirmations=conf))
    return out


def verify(net: dict, txid: str) -> list[dict]:
    kind = net["kind"]
    tx = api(kind, f"/tx/{txid}")
    ours = {r["address"] for r in db.q("SELECT address FROM deposit_addresses WHERE family=?", (kind,))}
    h = tip(kind)
    out = []
    for a in {v.get("scriptpubkey_address") for v in tx.get("vout", [])} & ours:
        out += parse_txs(net["id"], a, [tx], h)
    return out


def on_credit(ev: dict):
    """Called by the deposit processor when an output is credited: it becomes spendable inventory."""
    db.x("INSERT OR IGNORE INTO btc_utxos(network, txid, vout, address, value, status, height, created_at) VALUES(?,?,?,?,?,?,?,?)",
         (ev["network"], ev["txid"], int(ev["idx"]), ev["address"], int(ev["raw_amount"]), "unspent", ev.get("block"), db.now()))


# ───────────────────────── sending ─────────────────────────
def send(net: dict, an: dict, to: str, amount_units: int, memo: str | None = None, ref: str | None = None) -> str:
    kind, dust = net["kind"], DUST[net["kind"]]
    to_script = addresses.utxo_script(kind, to)
    treasury = keys.treasury(kind)
    change_script = p2wpkh_script(pubkey(keys.derive(kind, keys.TREASURY_INDEX)[1]))
    rate = fee_rate(kind)
    with db.tx():
        utxos = db.q("SELECT * FROM btc_utxos WHERE network=? AND status='unspent' ORDER BY value DESC", (kind,))
        chosen, total = [], 0
        for u in utxos:
            chosen.append(u)
            total += u["value"]
            fee = estimate_vsize(len(chosen), [to_script, change_script]) * rate
            if total >= amount_units + fee:
                break
        fee = estimate_vsize(len(chosen), [to_script, change_script]) * rate
        if amount_units + estimate_vsize(len(chosen), [to_script]) <= total < amount_units + fee:
            # nearly everything is paid out: whatever is left (at least 1 unit/vB, the relay minimum) is the network fee
            fee = total - amount_units
        if total < amount_units + fee:
            raise NotSent(f"{kind} hot wallet: insufficient UTXOs")
        change = total - amount_units - fee
        outs = [(amount_units, to_script)]
        if change >= dust:
            outs.append((change, change_script))
        for u in chosen:
            db.x("UPDATE btc_utxos SET status='reserved' WHERE txid=? AND vout=?", (u["txid"], u["vout"]))
    ins = []
    for u in chosen:
        priv = keys.key_for_address(kind, u["address"])
        ins.append({"txid": u["txid"], "vout": u["vout"], "value": u["value"], "priv": priv, "pub": pubkey(priv)})
    raw, txid = build_signed(ins, outs)
    try:
        res = http_post(API[kind] + "/tx", raw=raw, headers={"Content-Type": "text/plain"})
        if isinstance(res, str) and len(res.strip()) == 64:
            txid = res.strip()
    except Exception as e:
        if not ambiguous(e):  # the node refused it: the coins are free again
            with db.tx():
                for u in chosen:
                    db.x("UPDATE btc_utxos SET status='unspent' WHERE txid=? AND vout=?", (u["txid"], u["vout"]))
            raise NotSent(str(e)) from e
        log.warning("%s broadcast answer unclear, following %s: %s", kind, txid, e)
    with db.tx():
        for u in chosen:
            db.x("UPDATE btc_utxos SET status='spent', spent_by=? WHERE txid=? AND vout=?", (txid, u["txid"], u["vout"]))
        if change >= dust:
            db.x("INSERT OR IGNORE INTO btc_utxos(network, txid, vout, address, value, status, created_at) VALUES(?,?,?,?,?,?,?)",
                 (kind, txid, 1, treasury, change, "unspent", db.now()))
    return txid


def status(net: dict, txid: str) -> tuple[str, int, int]:
    try:
        st = api(net["kind"], f"/tx/{txid}/status")
    except ChainError:
        return "pending", 0, 0
    if not st.get("confirmed"):
        return "pending", 0, 0
    conf = tip(net["kind"]) - int(st["block_height"]) + 1
    return ("confirmed" if conf >= int(net.get("confirmations") or 2) else "pending"), conf, 0


def received(net: dict, an: dict, txid: str, address: str, **_) -> list[tuple[str, int]]:
    """What one confirmed transaction paid to `address`: [(unique id, units)]."""
    tx = api(net["kind"], f"/tx/{txid}")
    if not (tx.get("status") or {}).get("confirmed"):
        return []
    return [(f"{txid}:{i}", int(o["value"])) for i, o in enumerate(tx.get("vout", [])) if o.get("scriptpubkey_address") == address]


def balance(net: dict, address: str, an: dict | None) -> int:
    if address == "*":
        return int(db.val("SELECT COALESCE(SUM(value),0) FROM btc_utxos WHERE network=? AND status IN ('unspent','reserved')", (net["kind"],), 0))
    st = api(net["kind"], f"/address/{address}")
    cs = st.get("chain_stats", {})
    return int(cs.get("funded_txo_sum", 0)) - int(cs.get("spent_txo_sum", 0))


def sync_treasury_utxos(kind: str) -> int:
    """Pick up coins the owner sends to the hot wallet (funding), confirmed only."""
    treasury = keys.treasury(kind)
    n = 0
    for u in api(kind, f"/address/{treasury}/utxo") or []:
        if (u.get("status") or {}).get("confirmed"):
            n += db.x("INSERT OR IGNORE INTO btc_utxos(network, txid, vout, address, value, status, height, created_at) VALUES(?,?,?,?,?,?,?,?)",
                      (kind, u["txid"], int(u["vout"]), treasury, int(u["value"]), "unspent", u["status"].get("block_height"), db.now())).rowcount
    return n


def sweep(net: dict, min_usd: Decimal) -> int:
    return 0  # not needed: UTXOs are spent directly


def ops_tick(net: dict):
    if db.now() - int(state_get(f"{net['kind']}:utxo_sync", 0)) > 600:
        try:
            sync_treasury_utxos(net["kind"])
        except ChainError as e:
            log.warning("%s utxo sync: %s", net["kind"], e)
        state_set(f"{net['kind']}:utxo_sync", db.now())
