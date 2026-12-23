"""TON adapter — every user has a personal wallet (v4r2, derived from the master seed). No memo needed.

Deposits: all user addresses are read together on toncenter v3 (TON + any jetton), every cycle. Funds are consolidated into the hot wallet by `sweep` (TON directly;
jettons after a small TON top-up for gas). The old shared-address + memo deposits are still recognised for users who
received a memo earlier. Withdrawals go out from the hot wallet; sends from one wallet are serialised (seqno).
"""
import base64
import hashlib
import threading
import time
from decimal import Decimal

from .. import config, db, keys
from .base import ChainError, Maybe, NotSent, event, http_get, http_post, log, state_get, state_set

JETTON_FWD_NANO = 50_000_000      # 0.05 TON attached to a jetton transfer (excess comes back)
FORWARD_TON = 1                   # 1 nanoton so the receiver gets a notification with the comment
SWEEP_GAS_NANO = 80_000_000       # TON sent to a user wallet so it can move its jettons to the hot wallet
SWEEP_MIN_TON_NANO = 120_000_000  # sweep native TON once a user wallet holds at least 0.12 TON
TONAPI = "https://tonapi.io/v2"    # second door for sending when toncenter is busy
VALID_SECONDS = 60                # a signed message is worthless after this
GAS_RESERVE_NANO = 15_000_000     # must stay beside a TON payout for its own network fee
_SEND_LOCKS: dict[str, threading.Lock] = {}
_OURS = {"at": 0.0, "map": {}}


def _h():
    return {"X-API-Key": config.TONCENTER_KEY} if config.TONCENTER_KEY else {}


_GATE = threading.Lock()
_LAST = {"at": 0.0}


def _turn():
    """toncenter answers one question per second without a key (ten with one): wait for our turn instead of being refused."""
    if config.TESTING:
        return
    gap = 0.11 if config.TONCENTER_KEY else 1.1
    with _GATE:
        time.sleep(max(0.0, _LAST["at"] + gap - time.time()))
        _LAST["at"] = time.time()


def v3(path: str, params: dict | None = None):
    _turn()
    return http_get(config.TONCENTER_API + path, params, _h())


def v2_get(path: str, params: dict | None = None):
    _turn()
    res = http_get(config.TONCENTER_V2 + path, params, _h())
    if isinstance(res, dict) and res.get("ok") is False:
        raise ChainError(f"toncenter {path}: {res.get('error')}")
    return res.get("result") if isinstance(res, dict) else res


def raw(addr: str) -> str:
    from tonsdk.utils import Address

    return Address(addr).to_string(False).lower()


def friendly(addr: str, bounceable: bool = False) -> str:
    from tonsdk.utils import Address

    return Address(addr).to_string(True, True, bounceable)


def treasury() -> str:
    return keys.treasury("ton")


# ───────────────────────── comments ─────────────────────────
def _cell_bits_bytes(cell, skip_bits: int = 0) -> bytes:
    n = cell.bits.cursor
    bits = [cell.bits.get(i) for i in range(skip_bits, n)]
    out = bytearray()
    for i in range(0, len(bits) - len(bits) % 8, 8):
        v = 0
        for b in bits[i:i + 8]:
            v = (v << 1) | int(b)
        out.append(v)
    return bytes(out)


def _text_from(cell, skip_bits: int = 0) -> str | None:
    data = _cell_bits_bytes(cell, skip_bits)
    if len(data) < 4 or data[:4] != b"\x00\x00\x00\x00":
        return None
    chunks = [data[4:]]
    c = cell
    while c.refs:
        c = c.refs[0]
        chunks.append(_cell_bits_bytes(c))
    try:
        return b"".join(chunks).decode("utf-8", "ignore").strip("\x00").strip()
    except Exception:
        return None


def comment_from_boc(b64: str | None) -> str | None:
    """Text comment from a message body / jetton forward_payload (handles inline and Either-ref forms)."""
    if not b64:
        return None
    from tonsdk.boc import Cell

    try:
        cell = Cell.one_from_boc(base64.b64decode(b64))
    except Exception:
        return None
    bits = cell.bits.cursor
    if bits % 8 == 1:                                     # Either flag + inline payload (0) or flag only (1 → ref)
        if cell.bits.get(0) == 0:
            return _text_from(cell, 1)
        return _text_from(cell.refs[0]) if cell.refs else None
    t = _text_from(cell)
    if t is not None:
        return t
    if bits == 0 and cell.refs:
        return _text_from(cell.refs[0])
    return None


def _has_opcode(b64: str) -> bool:
    from tonsdk.boc import Cell

    try:
        cell = Cell.one_from_boc(base64.b64decode(b64))
    except Exception:
        return False
    return cell.bits.cursor >= 32 and _cell_bits_bytes(cell)[:4] != b"\x00\x00\x00\x00"


def new_memo() -> str:
    import secrets

    for _ in range(50):
        m = str(secrets.randbelow(900_000_000) + 100_000_000)
        if not db.one("SELECT 1 FROM deposit_addresses WHERE family='ton' AND memo=?", (m,)):
            return m
    raise ChainError("could not allocate memo")


def _jetton_by_master(master_raw: str) -> dict | None:
    for an in db.q("SELECT * FROM asset_networks WHERE network='ton' AND contract IS NOT NULL"):
        try:
            if raw(an["contract"]) == master_raw.lower():
                return an
        except Exception:
            continue
    return None


# ───────────────────────── our addresses ─────────────────────────
def ours(refresh: bool = False) -> dict[str, int]:
    """raw address → user_id for every personal TON wallet (cached for a minute, refreshed on a miss)."""
    if refresh or time.time() - _OURS["at"] > 60:
        m = {}
        for r in db.q("SELECT user_id, address FROM deposit_addresses WHERE family='ton' AND hd_index IS NOT NULL"):
            try:
                m[raw(r["address"])] = r["user_id"]
            except Exception:
                continue
        _OURS.update(at=time.time(), map=m)
    return _OURS["map"]


def owner_of(addr: str) -> int | None:
    try:
        r = raw(addr)
    except Exception:
        return None
    uid = ours().get(r)
    if uid is None and time.time() - _OURS["at"] > 1:  # an address created since the last refresh
        uid = ours(refresh=True).get(r)
    return uid


def _is_internal(src: str | None) -> bool:
    """Transfers between our own wallets (sweeps, gas top-ups) are never deposits."""
    if not src:
        return False
    try:
        r = raw(src)
    except Exception:
        return False
    return r == raw(treasury()) or r in ours()


# ───────────────────────── deposits ─────────────────────────
OVERLAP = 900        # seconds read again every time (the indexer may be late); deposits are idempotent
FIRST_LOOK = 14 * 86400
CHUNK = 60           # accounts per request


def scan(net: dict) -> list[dict]:
    """Every wallet in one question instead of one question per wallet: new deposits of all users are found in seconds,
    even without a toncenter key. Oldest first, page by page, so a burst of deposits is never skipped."""
    nid, tre = net["id"], treasury()
    rows = db.q("SELECT address FROM deposit_addresses WHERE family='ton' AND hd_index IS NOT NULL")
    mine = {raw(a): a for a in [tre, *(r["address"] for r in rows)]}
    started = int(time.time())
    out = []
    for path, field, who, extra in (("/transactions", "transactions", "account", {}),
                                    ("/jetton/transfers", "jetton_transfers", "owner_address", {"direction": "in"})):
        key = f"ton:seen:{field}"
        since = int(state_get(key, started - FIRST_LOOK)) - OVERLAP
        accounts = list(mine)
        for i in range(0, len(accounts), CHUNK):
            for row in _pages(path, field, {who: accounts[i:i + CHUNK], "start_utime": since, **extra}):
                addr = mine.get((row.get("account") or row.get("destination") or "").lower())
                if not addr:
                    continue
                evs = parse_native(nid, row, addr) if field == "transactions" else [parse_jetton(nid, row, addr)]
                # the hot wallet itself also receives our own funding and exchange payouts: only an old memo makes it a deposit
                out += [e for e in evs if e and (addr != tre or any(c.isdigit() for c in e.get("memo") or ""))]
        state_set(key, started)
    return out


def _pages(path: str, field: str, params: dict, size: int = 200) -> list[dict]:
    out = []
    for page in range(50):
        rows = (v3(path, dict(params, limit=size, offset=page * size, sort="asc")) or {}).get(field, [])
        out += rows
        if len(rows) < size:
            break
    return out


def _kept_on_uninit(tx: dict, m: dict, desc: dict) -> bool:
    """A deposit into a wallet that is not deployed yet (every user's first TON deposit) is 'aborted' because there is
    no code to run, yet a non-bounceable message's coins stay on the address. Only a bounce sends them back."""
    cp = desc.get("compute_ph") or {}
    return bool(cp.get("skipped")) and cp.get("reason") in ("no_state", "bad_state") and not m.get("bounce") \
        and not tx.get("out_msgs")


def parse_native(nid: str, tx: dict, addr: str) -> list[dict]:
    m = tx.get("in_msg") or {}
    if not m.get("source") or m.get("bounced") or _is_internal(m.get("source")):
        return []
    desc = tx.get("description") or {}
    if desc.get("aborted") and not _kept_on_uninit(tx, m, desc):
        return []
    value = int(m.get("value") or 0)
    if value <= 0:
        return []
    content = m.get("message_content") or {}
    dec = content.get("decoded") or {}
    comment = dec.get("comment") if dec.get("type") == "text_comment" else comment_from_boc(content.get("body"))
    if comment is None and content.get("body") and _has_opcode(content["body"]):
        return []  # jetton notification / excess etc. carry an opcode — not a plain TON deposit
    memo = (comment or "").strip() or None
    return [event(nid, tx["hash"], "ton", addr, value, None, memo=memo, confirmations=1, final=True, from_address=m.get("source"))]


def parse_jetton(nid: str, jt: dict, addr: str) -> dict | None:
    if jt.get("transaction_aborted") or _is_internal(jt.get("source")):
        return None
    amount = int(jt.get("amount") or 0)
    if amount <= 0:
        return None
    master = (jt.get("jetton_master") or "").lower()
    an = _jetton_by_master(master)
    contract = an["contract"] if an else master
    memo = comment_from_boc(jt.get("forward_payload"))
    return event(nid, jt["transaction_hash"], f"jetton:{master}", addr, amount, contract, memo=(memo or "").strip() or None,
                 confirmations=1, final=True, from_address=jt.get("source"))


def verify(net: dict, txid: str) -> list[dict]:
    """Look a pasted hash up: a transaction on one of our wallets, or a jetton transfer into one of them."""
    tre = treasury()
    res = v3("/transactions", {"hash": txid, "limit": 1}) or {}
    out = []
    for tx in res.get("transactions", []):
        acc = tx.get("account", "")
        if raw(acc) == raw(tre):
            out += parse_native(net["id"], tx, tre)
        elif owner_of(acc):
            out += parse_native(net["id"], tx, next(r["address"] for r in db.q(
                "SELECT address FROM deposit_addresses WHERE family='ton' AND hd_index IS NOT NULL") if raw(r["address"]) == raw(acc)))
    if not out:
        jres = v3("/jetton/transfers", {"transaction_hash": txid, "limit": 10}) or {}
        for jt in jres.get("jetton_transfers", []):
            dest = jt.get("destination") or ""
            target = tre if dest and raw(dest) == raw(tre) else None
            if not target and owner_of(dest):
                target = next(r["address"] for r in db.q("SELECT address FROM deposit_addresses WHERE family='ton' AND hd_index IS NOT NULL")
                              if raw(r["address"]) == raw(dest))
            if target:
                ev = parse_jetton(net["id"], jt, target)
                if ev:
                    out.append(ev)
    return out


# ───────────────────────── sending ─────────────────────────
def seqno(addr: str) -> int:
    try:
        info = v2_get("/getWalletInformation", {"address": addr}) or {}
    except ChainError:
        return int((http_get(f"{TONAPI}/wallet/{addr}/seqno") or {})["seqno"])
    if info.get("account_state") in ("uninitialized", "uninit", None) and not info.get("seqno"):
        return 0
    return int(info.get("seqno") or 0)


def _send_boc(msg) -> None:
    """Hand the signed message to toncenter, and to a second provider when it is busy. The same message twice is
    harmless: a wallet accepts one message per seqno."""
    from tonsdk.utils import bytes_to_b64str

    boc = bytes_to_b64str(msg.to_boc(False))
    try:
        _turn()
        res = http_post(config.TONCENTER_V2 + "/sendBoc", {"boc": boc}, _h())
        if isinstance(res, dict) and res.get("ok") is False:
            raise ChainError(f"ton sendBoc: {res.get('error')}")
    except ChainError as e:
        log.warning("toncenter did not take the message (%s), trying tonapi", str(e)[:160])
        http_post(TONAPI + "/blockchain/message", {"boc": boc})


def query_id_for(ref: str) -> int:
    return int.from_bytes(hashlib.sha256(ref.encode()).digest()[:8], "big") >> 1


def jetton_wallet(owner: str, master: str) -> str:
    res = v3("/jetton/wallets", {"owner_address": owner, "jetton_address": master, "limit": 1}) or {}
    ws = res.get("jetton_wallets") or []
    if not ws:
        raise ChainError("hot wallet has no jetton wallet for this token (fund it first)")
    return ws[0]["address"]


def _lock(addr: str) -> threading.Lock:
    return _SEND_LOCKS.setdefault(raw(addr), threading.Lock())


def _wait_seqno(addr: str, old: int, timeout: float = 45) -> bool | None:
    """True: the message landed. False: it had not when the time was up. None: could not be read."""
    if config.TESTING:
        return True
    end, seen = time.time() + timeout, None
    while True:
        time.sleep(3)
        try:
            seen = seqno(addr) > old
            if seen:
                return True
        except Exception:
            seen = None
        if time.time() > end:
            return seen


def _transfer(priv: bytes, frm: str, to: str, amount: int, payload=None, send_mode: int = 3) -> int:
    """Sign and send one message from one of our wallets (serialised per wallet). Returns the seqno used.

    Every try is signed again (a signature is only good for a minute) but with the SAME seqno, and a wallet executes one
    message per seqno, so however often this repeats the money can leave only once."""
    wallet = keys.ton_wallet(priv)
    with _lock(frm):
        try:
            sq = seqno(frm)
        except Exception as e:
            raise NotSent(f"wallet state not readable: {e}") from e
        why, landed = "", None
        for _ in range(4):
            msg = wallet.create_transfer_message(to_addr=to, amount=amount, seqno=sq, payload=payload, send_mode=send_mode)["message"]
            try:
                _send_boc(msg)
                wait = VALID_SECONDS + 15
            except Exception as e:
                why, wait = str(e)[:200], 8
            landed = _wait_seqno(frm, sq, wait)
            if landed:
                return sq
        if why:  # the last tries were refused: let their signatures run out before saying "nothing was sent"
            landed = _wait_seqno(frm, sq, VALID_SECONDS + 10)
        if landed:
            return sq
    raise (NotSent if landed is False else Maybe)(f"ton: the network did not take the message {why}")


def send(net: dict, an: dict, to: str, amount_units: int, memo: str | None = None, ref: str | None = None) -> str:
    from tonsdk.contract.token.ft import JettonWallet
    from tonsdk.utils import Address

    priv = keys.derive("ton", keys.TREASURY_INDEX)[1]
    tre = treasury()
    started = int(time.time())
    if an.get("contract"):
        qid = query_id_for(ref or f"{to}:{amount_units}:{time.time()}")
        payload = (b"\x00\x00\x00\x00" + memo.encode()) if memo else None
        body = JettonWallet().create_transfer_body(to_address=Address(to), jetton_amount=amount_units, forward_amount=FORWARD_TON,
                                                   forward_payload=payload, response_address=Address(tre), query_id=qid)
        try:
            jw = jetton_wallet(tre, an["contract"])
        except ChainError as e:
            raise NotSent(str(e)) from e
        sq = _transfer(priv, tre, friendly(jw, True), JETTON_FWD_NANO, body)
        return f"seqno:{sq}:q:{qid}"
    sq = _transfer(priv, tre, to, amount_units, memo or None)
    return f"seqno:{sq}:to:{raw(to)}:{amount_units}:{started}"


def received(net: dict, an: dict, txid: str | None, address: str, since: int = 0, **_) -> list[tuple[str, int]]:
    """Everything that reached `address` since then: [(unique id, units)]. The exchange reports its own transaction, not
    the one on our wallet, so the caller picks the payment that matches."""
    if an.get("contract"):
        rows = _pages("/jetton/transfers", "jetton_transfers", {"owner_address": address, "direction": "in", "start_utime": since})
        evs = [parse_jetton(net["id"], r, address) for r in rows]
        return [(f"{e['txid']}:jetton", e["raw_amount"]) for e in evs if e and e["contract"] == an["contract"]]
    evs = [e for r in _pages("/transactions", "transactions", {"account": address, "start_utime": since}) for e in parse_native(net["id"], r, address)]
    return [(f"{e['txid']}:ton", e["raw_amount"]) for e in evs]


def status(net: dict, txid: str) -> tuple[str, int, int]:
    """Our txid is a tracking handle until the chain hash is known: seqno:<n>:q:<query_id> | seqno:<n>:to:<raw>:<amount>."""
    if not txid.startswith("seqno:"):
        return "confirmed", 1, 0
    parts = txid.split(":")
    sq = int(parts[1])
    if seqno(treasury()) <= sq:
        return "pending", 0, 0
    tre = treasury()
    if parts[2] == "q":
        res = v3("/jetton/transfers", {"owner_address": tre, "direction": "out", "limit": 100, "sort": "desc"}) or {}
        for jt in res.get("jetton_transfers", []):
            if str(jt.get("query_id")) == parts[3]:
                return ("failed" if jt.get("transaction_aborted") else "confirmed"), 1, 0
        return "pending", 0, 0
    # the counter moved, but a wallet also moves it when it skips a transfer it cannot pay: look for the transfer itself
    st, _h = _native_out(parts)
    return st, int(st == "confirmed"), 0


def _native_out(parts: list[str]) -> tuple[str, str | None]:
    dest, amount = parts[3] + ":" + parts[4], parts[5]
    sent = int(parts[6]) if len(parts) > 6 else 0
    params = {"account": treasury(), "limit": 100, "sort": "desc"}
    if sent:
        params["start_utime"] = sent - 30
    skipped = False
    for tx in (v3("/transactions", params) or {}).get("transactions", []):
        outs = tx.get("out_msgs") or []
        if any(om.get("destination") and raw(om["destination"]) == dest and str(om.get("value")) == amount for om in outs):
            return "confirmed", tx.get("hash")
        act = (tx.get("description") or {}).get("action") or {}
        own = not (tx.get("in_msg") or {}).get("source")  # an order signed by us
        if sent and own and not outs and int(act.get("skipped_actions") or 0) > 0 and int(tx.get("now") or 0) <= sent + 300:
            skipped = True
    return ("failed" if skipped else "pending"), None


def resolve_hash(txid: str) -> str | None:
    """Best effort: find the real transaction hash for an explorer link."""
    if not txid.startswith("seqno:"):
        return txid
    parts = txid.split(":")
    tre = treasury()
    if parts[2] == "q":
        res = v3("/jetton/transfers", {"owner_address": tre, "direction": "out", "limit": 50, "sort": "desc"}) or {}
        for jt in res.get("jetton_transfers", []):
            if str(jt.get("query_id")) == parts[3]:
                return jt.get("transaction_hash")
        return None
    return _native_out(parts)[1]


def balance(net: dict, address: str, an: dict | None) -> int:
    if an and an.get("contract"):
        res = v3("/jetton/wallets", {"owner_address": address, "jetton_address": an["contract"], "limit": 1}) or {}
        ws = res.get("jetton_wallets") or []
        return int(ws[0]["balance"]) if ws else 0
    info = v2_get("/getAddressBalance", {"address": address})
    return int(info or 0)


def sweep(net: dict, min_usd: Decimal) -> int:
    """Move funds from personal wallets into the hot wallet: jettons first (after a TON top-up for gas), then TON.
    One action per address per run; an address with a recent action is skipped until its messages settle."""
    from tonsdk.contract.token.ft import JettonWallet
    from tonsdk.utils import Address

    from .. import prices
    from ..money import from_units

    tre = treasury()
    tre_priv = keys.derive("ton", keys.TREASURY_INDEX)[1]
    jettons = db.q("SELECT * FROM asset_networks WHERE network='ton' AND contract IS NOT NULL AND enabled=1")
    done = 0
    # only wallets that received deposits not yet consolidated (keeps API calls proportional to activity)
    rows = db.q("SELECT DISTINCT address FROM chain_deposits WHERE network='ton' AND status='credited' AND (note IS NULL OR note<>'swept')")
    for r in rows:
        addr = r["address"]
        if raw(addr) == raw(tre):
            continue
        busy = int(state_get(f"ton:sweep:{raw(addr)}", 0))
        if busy and time.time() - busy < 180:
            continue
        try:
            native = balance(net, addr, None)
            acted = False
            for an in jettons:
                units = balance(net, addr, an)
                if units <= 0:
                    continue
                usd = from_units(units, an["decimals"]) * prices.usd(an["asset"])
                if usd < min_usd:
                    continue
                if native < SWEEP_GAS_NANO // 2:  # not enough TON to pay for the jetton transfer → top it up first
                    _transfer(tre_priv, tre, friendly(addr, False), SWEEP_GAS_NANO)
                    db.insert("treasury_ops", {"network": "ton", "kind": "topup", "from_address": tre, "to_address": addr, "asset": "TON",
                                               "amount": str(from_units(SWEEP_GAS_NANO, 9)), "status": "sent", "created_at": db.now()})
                else:
                    priv = keys.key_for_address("ton", addr)
                    body = JettonWallet().create_transfer_body(to_address=Address(tre), jetton_amount=units, forward_amount=FORWARD_TON,
                                                               response_address=Address(tre), query_id=query_id_for(f"sweep:{addr}:{time.time()}"))
                    jw = jetton_wallet(addr, an["contract"])
                    _transfer(priv, addr, friendly(jw, True), JETTON_FWD_NANO, body)
                    db.insert("treasury_ops", {"network": "ton", "kind": "sweep_token", "from_address": addr, "to_address": tre,
                                               "asset": an["asset"], "amount": str(from_units(units, an["decimals"])), "status": "sent",
                                               "created_at": db.now()})
                    done += 1
                state_set(f"ton:sweep:{raw(addr)}", int(time.time()))
                acted = True
                break
            if acted:
                continue
            still_tokens = False
            for an in jettons:
                if balance(net, addr, an) > 0:
                    still_tokens = True
                    break
            if native >= SWEEP_MIN_TON_NANO and not still_tokens:
                priv = keys.key_for_address("ton", addr)
                _transfer(priv, addr, tre, 0, None, send_mode=128)  # 128 = carry the whole remaining balance
                db.insert("treasury_ops", {"network": "ton", "kind": "sweep_native", "from_address": addr, "to_address": tre, "asset": "TON",
                                           "amount": str(from_units(native, 9)), "status": "sent", "created_at": db.now()})
                state_set(f"ton:sweep:{raw(addr)}", int(time.time()))
                done += 1
            if not still_tokens and native < SWEEP_MIN_TON_NANO * 4:
                # wallet is empty (or dust only): its deposits are consolidated
                db.x("UPDATE chain_deposits SET note='swept' WHERE network='ton' AND address=? AND status='credited'", (addr,))
        except ChainError as e:
            log.warning("ton sweep %s: %s", addr, e)
    return done


def ops_tick(net: dict):
    return None
