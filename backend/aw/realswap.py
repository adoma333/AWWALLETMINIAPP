"""Real on-chain conversion between any two coins, through NEAR Intents (the 1Click API).

The instant engine (swap.py) only moves numbers in the ledger, so it is used only while the coins are really held. In
every other case the coins are exchanged here: the hot wallet sends the user's coin to a one-time deposit address and the
other coin arrives in our own wallet, where it can be withdrawn at once.

  queued   the user's coins are locked; waiting until the hot wallet holds them (personal wallets are swept)
  sending  firm quote taken and saved, transfer being broadcast (never sent twice, whatever happens next)
  sent     waiting for the other coin
  done     the payment was found on the blockchain → that amount, minus our margin, is credited
  refunded nothing was exchanged → the coins are unlocked
  stuck    the exchange gives no usable answer: the coins stay locked, it is checked again every few minutes and
           settles by itself as soon as the exchange or the blockchain answers

The user is credited from what arrived on-chain, never from an estimate. Our margin (fee engine, kind `swap`) stays in the
hot wallet as real coins.
"""
import logging
import re
import time
from decimal import Decimal

import httpx

from . import addresses, catalog, config, db, events, fees, guard, keys, ledger, netcost, prices, settings, treasury
from .chains import adapter, ton
from .chains.base import ChainError, NotSent, state_get
from .money import ZERO, AppError, D, from_units, q_down, ref_id, s, to_units
from .notify import admin_alert, notify

log = logging.getLogger("aw.realswap")
API = "https://1click.chaindefuser.com"
CHAINS = {"eth": "eth", "bsc": "bsc", "polygon": "pol", "arbitrum": "arb", "base": "base", "avax": "avax", "optimism": "op", "gnosis": "gnosis",
          "scroll": "scroll", "tron": "tron", "ton": "ton", "sol": "sol", "btc": "btc", "ltc": "ltc"}
SLIPPAGE_BPS = 50
MIN_OF_QUOTE = Decimal("0.985")   # the user never gets less than this share of the amount shown, or the swap is undone
MAX_COST = Decimal("0.08")        # refuse when the exchange and the networks together would take more than this
QUEUE_TIMEOUT = 1800
DEADLINE = 2 * 3600


def _http(method: str, path: str, body: dict | None = None, params: dict | None = None):
    headers = {"Authorization": f"Bearer {config.ONECLICK_JWT}"} if config.ONECLICK_JWT else {}
    r = httpx.request(method, API + path, json=body, params=params, headers=headers, timeout=20)
    if r.status_code >= 400:
        log.warning("1click %s %s: %s %s", method, path, r.status_code, r.text[:300])
        raise ChainError(f"{r.status_code} {r.text[:200]}")
    return r.json()


HTTP = {"call": _http}
_TOKENS: dict = {"at": 0.0, "map": None}


def tokens() -> dict:
    """(our network, contract or '') → {id, decimals} for everything the exchange can move. The exact contract decides,
    never the symbol, so a look-alike token can not slip in."""
    if not _TOKENS["map"] or time.time() - _TOKENS["at"] > 6 * 3600:
        back = {v: k for k, v in CHAINS.items()}
        found: dict = {}
        for r in HTTP["call"]("GET", "/v0/tokens"):
            nid = back.get(r.get("blockchain"))
            if nid and "DEPRECATED" not in str(r.get("symbol")).upper():
                found.setdefault((nid, (r.get("contractAddress") or "").lower()), []).append({"id": r["assetId"], "decimals": int(r["decimals"])})
        _TOKENS.update(at=time.time(), map={k: v[0] for k, v in found.items() if len(v) == 1})
    return _TOKENS["map"]


def places(asset: str) -> list[dict]:
    """The networks where the exchange and we both handle this coin."""
    known = tokens()
    out = []
    for an in db.q("SELECT an.* FROM asset_networks an JOIN networks n ON n.id=an.network WHERE an.asset=? AND an.enabled=1 AND n.enabled=1 ORDER BY an.sort", (asset,)):
        t = known.get((an["network"], (an["contract"] or "").lower()))
        if t and t["decimals"] == an["decimals"]:
            out.append(dict(an, token=t["id"]))
    return out


def supported(frm: str, to: str) -> bool:
    try:
        return bool(places(frm) and places(to))
    except (ChainError, httpx.HTTPError):
        return False


def _origins(asset: str, amount: Decimal) -> list[dict]:
    """Where the coins really are, the fullest wallet first. Without them there is nothing to exchange, however big the
    number in the app is."""
    held = [(treasury.held_on(p["network"], asset), p) for p in places(asset)]
    found = [p for have, p in sorted(held, key=lambda x: -x[0]) if have >= amount * Decimal("0.999")]
    if not found:
        raise AppError("liquidity_limited", asset=asset)
    return found


def _least(e) -> str | None:
    """The exchange sometimes sets a temporary minimum for one network (seen live: $100 for coins leaving Tron)."""
    m = re.search(r"minimum swap amount is \$?([0-9.]+)", str(e))
    return m[1].rstrip(".") if m else None


def _target(asset: str) -> dict:
    """Where the new coins should land: the coin's own chain first, then where we can pay for withdrawals, then the cheapest."""
    def rank(p):
        net = catalog.network(p["network"])
        gas = D(state_get(f"holdings:{p['network']}:{net['native_asset']}", "0"))
        return (p["contract"] is not None, net["kind"] not in ("btc", "ltc") and gas < netcost.native_needed(net, p), netcost.usd(p["network"], asset))

    found = sorted(places(asset), key=rank)
    if not found:
        raise AppError("liquidity_limited", asset=asset)
    return found[0]


def _wallet(network: str) -> str:
    return keys.treasury(catalog.family(network))


def _gas(o: dict) -> Decimal:
    """Our network cost for handing the coins over, in the coin itself (a one-time address is always a new recipient)."""
    return q_down(netcost.units(o["network"], o["asset"], to="new") * Decimal("1.1"), min(o["decimals"], 9))


def _quote(o: dict, d: dict, send: Decimal, dry: bool) -> dict:
    body = {
        "dry": dry, "swapType": "EXACT_INPUT", "slippageTolerance": SLIPPAGE_BPS,
        "originAsset": o["token"], "depositType": "ORIGIN_CHAIN", "destinationAsset": d["token"],
        "amount": str(to_units(send, o["decimals"])),
        "refundTo": _wallet(o["network"]), "refundType": "ORIGIN_CHAIN",
        "recipient": _wallet(d["network"]), "recipientType": "DESTINATION_CHAIN",
        "deadline": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + DEADLINE)),
        "quoteWaitingTimeMs": 3000,
    }
    q = HTTP["call"]("POST", "/v0/quote", body)["quote"]
    return {"out": from_units(int(q["amountOut"]), d["decimals"]), "min": from_units(int(q["minAmountOut"]), d["decimals"]),
            "address": q.get("depositAddress"), "memo": q.get("depositMemo"), "eta": int(q.get("timeEstimate") or 0)}


def price(frm: str, to: str, amount: Decimal, spread: Decimal = ZERO, check_held: bool = True) -> dict:
    """Live price for `amount`, nothing is sent. `cost_usd` = what the exchange and the networks take."""
    try:
        d, q, least = _target(to), None, None
        for o in _origins(frm, amount) if check_held else places(frm):
            send = amount - _gas(o)
            if send <= 0:
                continue
            try:
                q = _quote(o, d, send, dry=True)
                break
            except ChainError as e:
                least = _least(e)
                if not least:
                    raise
        if not q:
            raise AppError("swap_minimum", min=least, asset=frm) if least else AppError("amount_too_small")
    except (ChainError, httpx.HTTPError, KeyError, ValueError, TypeError, IndexError) as e:
        if "too low" in str(e).lower() or "too small" in str(e).lower():
            raise AppError("amount_too_small")
        log.warning("real swap quote %s→%s: %s", frm, to, e)
        raise AppError("price_unavailable")
    prec = min((catalog.asset(to) or {}).get("precision", 8), d["decimals"])
    worth_in, worth_gross = amount * prices.usd(frm), q["out"] * prices.usd(to)
    out = q_down(q["out"] * (1 - spread / 100), prec)
    if out <= 0:
        raise AppError("amount_too_small")
    if worth_in <= 0 or worth_gross <= 0:
        raise AppError("price_unavailable")
    if worth_gross < worth_in * (1 - MAX_COST):  # small amounts: the fixed network costs eat too much
        raise AppError("amount_too_small" if worth_in < 50 else "liquidity_limited", asset=to)
    conf = {"btc": 25, "ltc": 6}
    return {"out": out, "gross": q["out"], "cost_usd": max(ZERO, worth_in - worth_gross), "from_network": o["network"], "to_network": d["network"],
            "minutes": max(2, round(q["eta"] / 60) + conf.get(d["network"], 1) + (conf.get(o["network"], 0)))}


def start(user: dict, q: dict, usd_in: Decimal, idem: str | None, voucher: int | None = None) -> dict:
    """Lock the coins and queue the conversion. The worker does the rest."""
    guard.feature("withdraw")  # coins leave the platform: the payout kill switch covers this too
    frm, to, amt_in, est = q["from_asset"], q["to_asset"], D(q["amount_in"]), D(q["amount_out"])
    route = db.jl(q["route"])
    o, d = catalog.asset_network(frm, route["from"]), catalog.asset_network(to, route["to"])
    send = q_down(amt_in - _gas(o), min(o["decimals"], 9))
    with db.tx():
        seen = guard.idem_seen(user["id"], idem)
        if seen:
            return seen
        if db.x("UPDATE quotes SET used=1 WHERE id=? AND used=0", (q["id"],)).rowcount != 1:
            raise AppError("quote_used")
        waiting = sum((D(r["send"]) for r in db.q("SELECT send FROM conversions WHERE status IN ('queued','sending') AND from_asset=? AND from_network=?",
                                                (frm, o["network"]))), ZERO)
        if send <= 0 or treasury.held_on(o["network"], frm) - waiting < amt_in * Decimal("0.999"):
            raise AppError("liquidity_limited", asset=frm)
        cid = ref_id("RS", 10)
        ledger.lock(user["id"], frm, amt_in, "swap_lock", cid)
        ledger.add_tx(user["id"], "swap", frm, amt_in, id=cid, status="processing", asset2=to, amount2=est, usd_value=usd_in, ref=cid,
                      meta={"rate": q["rate"], "real": True})
        db.insert("conversions", {"id": cid, "user_id": user["id"], "amount_in": s(amt_in), "send": s(send), "quoted_out": s(est),
                                  "from_asset": frm, "to_asset": to, "from_network": o["network"], "to_network": d["network"], "spread_pct": q["spread_pct"],
                                  "volume_usd": s(usd_in), "status": "queued", "created_at": db.now(), "updated_at": db.now()})
        fees.consume_voucher(voucher)
        result = {"id": cid, "from": frm, "to": to, "amount_in": s(amt_in), "amount_out": s(est), "rate": q["rate"], "status": "processing"}
        guard.idem_store(user["id"], idem, result)
    return result


def _move(c: dict, frm: str, to: str, **kw) -> bool:
    kw.update(status=to, updated_at=db.now())
    sets = ", ".join(f"{k}=?" for k in kw)
    return db.x(f"UPDATE conversions SET {sets} WHERE id=? AND status=?", (*kw.values(), c["id"], frm)).rowcount == 1


def _refund(c: dict, frm: str, why: str) -> bool:
    with db.tx():
        if not _move(c, frm, "refunded", error=why[:250]):
            return False
        ledger.unlock(c["user_id"], c["from_asset"], D(c["amount_in"]), "swap_refund", c["id"])
        ledger.set_tx(c["id"], status="failed")
    notify(c["user_id"], "real_swap_failed", path=f"/tx/{c['id']}", amount=c["amount_in"], from_asset=c["from_asset"], asset=c["to_asset"])
    return True


def _stuck(c: dict, why: str):
    if c["status"] != "stuck" and _move(c, c["status"], "stuck", error=why[:250]):
        admin_alert(f"Conversion {c['id']} ({c['amount_in']} {c['from_asset']} → {c['to_asset']}, user {c['user_id']}) has no result yet: {why}. "
                    f"The coins stay locked and it keeps checking by itself. Deposit address {c.get('deposit_address') or '—'}.", "error", "treasury")


def _places(c: dict) -> tuple[dict, dict]:
    o = next((p for p in places(c["from_asset"]) if p["network"] == c["from_network"]), None)
    d = next((p for p in places(c["to_asset"]) if p["network"] == c["to_network"]), None)
    if not o or not d:
        raise ChainError("the exchange no longer offers this pair")
    return o, d


def _send(c: dict):
    if db.now() - c["created_at"] > QUEUE_TIMEOUT:
        if _refund(c, "queued", "timeout"):
            admin_alert(f"Conversion {c['id']} was undone by itself: no usable price or not enough {c['from_asset']} (or network fee coins) "
                        f"in the {c['from_network']} hot wallet for 30 minutes.", "warn", "treasury")
        return
    o, d = _places(c)
    net, send = catalog.network(o["network"]), D(c["send"])
    if not treasury.ready_to_pay(net, o, send):
        treasury.pull(o["network"])  # the coins still sit in personal deposit wallets
        return
    q = _quote(o, d, send, dry=False)
    if q["min"] * (1 - D(c["spread_pct"]) / 100) < D(c["quoted_out"]) * MIN_OF_QUOTE:
        _refund(c, "queued", "rate moved")
        return
    if not q["address"]:
        raise ChainError("no deposit address in the quote")
    dest = ton.friendly(q["address"], False) if net["kind"] == "ton" else addresses.normalize(net["kind"], q["address"])
    # saved before anything is sent: from here on only the exchange's own status decides, a transfer is never repeated
    if not _move(c, "queued", "sending", deposit_address=q["address"], deposit_memo=q["memo"], min_out=s(q["min"]), sent_at=db.now()):
        return
    try:
        txid = adapter(o["network"]).send(net, o, dest, to_units(send, o["decimals"]), q["memo"], ref=c["id"])
    except NotSent as e:  # certain: nothing left the wallet. Back in the queue for a new price
        log.warning("real swap %s not sent: %s", c["id"], e)
        _move(c, "sending", "queued", error=f"not sent: {str(e)[:200]}")
        return
    except Exception as e:  # it may or may not have gone out: tracking the deposit address tells
        log.exception("real swap send %s", c["id"])
        txid = None
        db.x("UPDATE conversions SET error=? WHERE id=?", (f"send: {str(e)[:200]}", c["id"]))
    treasury.adjust(o["network"], c["from_asset"], -send)
    _move(c, "sending", "sent", send_txid=txid)


def _arrived(c: dict, det: dict) -> tuple[str, Decimal] | None:
    """The payment into our wallet that belongs to this conversion: (unique id, amount). Every payment counts once."""
    net, an = catalog.network(c["to_network"]), catalog.asset_network(c["to_asset"], c["to_network"])
    want = D(c["min_out"])
    if det.get("amountOut"):
        want = max(want, from_units(int(D(det["amountOut"])), an["decimals"]))
    hashes = [x["hash"] for x in det.get("destinationChainTxHashes") or [] if x.get("hash")]
    ad, found = adapter(c["to_network"]), []
    for h in ([None] if net["kind"] == "ton" else hashes):
        for ref, units in ad.received(net, an, h, _wallet(c["to_network"]), since=c["sent_at"] - 60):
            amt = from_units(units, an["decimals"])
            if amt >= D(c["min_out"]) * Decimal("0.99") and not db.one("SELECT 1 FROM conversions WHERE out_ref=?", (ref,)):
                found.append((ref, amt))
    # one transaction may pay several conversions: take the payment closest to what this one was promised
    return min(found, key=lambda f: abs(f[1] - want), default=None)


def _track(c: dict):
    params = {"depositAddress": c["deposit_address"], **({"depositMemo": c["deposit_memo"]} if c["deposit_memo"] else {})}
    r = HTTP["call"]("GET", "/v0/status", params=params)
    st, det = r.get("status"), r.get("swapDetails") or {}
    late = db.now() - c["sent_at"] > DEADLINE + 1800
    if st == "SUCCESS":
        if not c["success_at"]:
            db.x("UPDATE conversions SET success_at=? WHERE id=?", (db.now(), c["id"]))
            c["success_at"] = db.now()
        hit = _arrived(c, det)
        if hit:
            _credit(c, *hit)
        elif db.now() - c["success_at"] > 3600:
            _stuck(c, f"the exchange reports success but the {c['to_asset']} is not visible on-chain")
    elif st == "REFUNDED":
        if _refund(c, c["status"], "refunded by the exchange"):
            admin_alert(f"Conversion {c['id']} was refunded by the exchange: {c['send']} {c['from_asset']} (minus its network fee) return to the "
                        f"{c['from_network']} hot wallet.", "warn", "treasury")
    elif st == "PENDING_DEPOSIT" and late and _never_left(c):
        _refund(c, c["status"], "our transfer never reached the chain")
    elif st == "FAILED" or late:
        _stuck(c, f"exchange status {st}")


def _never_left(c: dict) -> bool:
    """True only when the blockchain itself says that our transfer failed or never existed."""
    if not c["send_txid"]:
        return False
    st = adapter(c["from_network"]).status(catalog.network(c["from_network"]), c["send_txid"])[0]
    return st == "failed" or (st == "dropped" and catalog.family(c["from_network"]) in ("tron", "sol"))  # these expire within minutes


def _credit(c: dict, ref: str, got: Decimal):
    frm, to, nid = c["from_asset"], c["to_asset"], c["to_network"]
    amt_in, vol, spread = D(c["amount_in"]), D(c["volume_usd"]), D(c["spread_pct"])
    net_out = q_down(got * (1 - spread / 100), (catalog.asset(to) or {}).get("precision", 8))
    margin = got - net_out
    profit = max(ZERO, margin * prices.usd(to)) if spread > 0 else ZERO
    txid = ref.split(":")[0]
    with db.tx():
        if not _move(c, c["status"], "done", out_ref=ref, amount_out=s(net_out), gross_out=s(got)):
            return
        if catalog.family(nid) in ("btc", "ltc"):
            db.x("INSERT OR IGNORE INTO btc_utxos(network, txid, vout, address, value, status, height, created_at) VALUES(?,?,?,?,?,?,?,?)",
                 (catalog.family(nid), txid, int(ref.split(":")[1]), _wallet(nid), to_units(got, 8), "unspent", None, db.now()))
        ledger.spend_locked(c["user_id"], frm, amt_in, "swap_out", c["id"])
        ledger.credit(c["user_id"], to, net_out, "swap_in", c["id"])
        rate = s(q_down(net_out / amt_in, 12))
        ledger.set_tx(c["id"], status="completed", amount2=s(net_out), network=nid, txid=txid, meta=db._enc({"rate": rate, "real": True}))
        db.insert("swaps", {"id": c["id"], "user_id": c["user_id"], "from_asset": frm, "to_asset": to, "amount_in": s(amt_in),
                            "amount_out": s(net_out), "rate": rate, "market_rate": s(q_down(got / amt_in, 12)), "spread_pct": s(spread), "fee": "0",
                            "fee_asset": to, "profit_usd": s(profit), "volume_usd": s(vol), "created_at": db.now()})
        if profit > 0:
            ledger.add_revenue("swap_spread", c["id"], c["user_id"], to, margin, profit)
    treasury.adjust(nid, to, got)
    notify(c["user_id"], "real_swap_done", path=f"/tx/{c['id']}", amount=s(net_out), asset=to, spent=s(amt_in), from_asset=frm)
    events.emit("swap", c["user_id"], ref=c["id"], usd=vol)
    if profit > 0:
        events.emit("fee", c["user_id"], source="swap_spread", ref=c["id"], usd=profit)


def tick():
    # a worker that died while sending: the deposit address is saved, so just follow it
    db.x("UPDATE conversions SET status='sent' WHERE status='sending' AND updated_at<?", (db.now() - 600,))
    for c in db.q("SELECT * FROM conversions WHERE status IN ('queued','sent') OR (status='stuck' AND updated_at<?) ORDER BY created_at", (db.now() - 300,)):
        if c["status"] == "stuck":
            db.x("UPDATE conversions SET updated_at=? WHERE id=?", (db.now(), c["id"]))
        try:
            (_send if c["status"] == "queued" else _track)(c)
        except Exception as e:  # network trouble: try again next time
            log.warning("real swap %s (%s): %s", c["id"], c["status"], e)
            if c["status"] == "sent" and db.now() - c["sent_at"] > DEADLINE + 3600:
                _stuck(c, f"no answer about this transfer: {str(e)[:120]}")


def admin_refund(cid: str) -> bool:
    """aw-wallet swap-refund: the operator checked that the coins are back in the hot wallet."""
    c = db.one("SELECT * FROM conversions WHERE id=?", (cid,))
    return bool(c) and c["status"] == "stuck" and _refund(c, "stuck", "refunded by admin")
