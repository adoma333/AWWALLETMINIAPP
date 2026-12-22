"""Real on-chain conversion Gram (TON) → Litecoin, through NEAR Intents (the 1Click API).

The ordinary swap engine only moves numbers in the ledger: the platform then owes Litecoin it may not own. Here the coins
are really exchanged — the hot wallet sends Gram to a one-time deposit address and native LTC arrives in our Litecoin
hot wallet, where it can be withdrawn at once.

  queued   user's Gram locked; waiting until the hot wallet holds it (personal wallets are swept)
  sending  firm quote taken and saved, transfer being broadcast (never sent twice, whatever happens next)
  sent     waiting for the LTC
  done     the LTC output was found on the Litecoin chain → exactly that amount is credited
  refunded nothing was exchanged → the Gram is unlocked
  stuck    needs a person: the Gram stays locked and the admins are alerted

The user is credited with what arrived on-chain, never with an estimate. The platform adds no margin; the difference to
the market price is the exchange's own cost.
"""
import logging
import time
from decimal import Decimal

import httpx

from . import catalog, config, db, events, guard, keys, ledger, prices, settings
from .chains import btc, ton
from .chains.base import ChainError, state_get, state_set
from .money import AppError, D, from_units, q_down, ref_id, s, to_units
from .notify import admin_alert, notify

log = logging.getLogger("aw.realswap")
API = "https://1click.chaindefuser.com"
PAIR = ("TON", "LTC")
GAS = Decimal("0.03")          # Gram kept back for our two TON transfers (sweep + send)
GAS_LEFT = Decimal("0.012")    # must still be in the hot wallet beside the amount sent
SLIPPAGE_BPS = 50
MIN_OF_QUOTE = Decimal("0.985")   # the user never gets less than this share of the amount shown, or the swap is undone
MAX_COST = Decimal("0.05")        # refuse a rate more than 5 % below the market
QUEUE_TIMEOUT = 2 * 3600
DEADLINE = 2 * 3600


def _http(method: str, path: str, body: dict | None = None, params: dict | None = None):
    headers = {"Authorization": f"Bearer {config.ONECLICK_JWT}"} if config.ONECLICK_JWT else {}
    r = httpx.request(method, API + path, json=body, params=params, headers=headers, timeout=20)
    if r.status_code >= 400:
        log.warning("1click %s %s: %s %s", method, path, r.status_code, r.text[:300])
        raise ChainError(f"{r.status_code} {r.text[:200]}")
    return r.json()


HTTP = {"call": _http}


def active(frm: str, to: str) -> bool:
    return (frm, to) == PAIR and bool(settings.get("swap").get("real_ton_ltc", True))


_TOKENS: dict = {"at": 0.0, "ids": None}


def _tokens() -> tuple[dict, dict]:
    if not _TOKENS["ids"] or time.time() - _TOKENS["at"] > 6 * 3600:
        rows = HTTP["call"]("GET", "/v0/tokens")

        def native(chain, symbols):
            hit = [r for r in rows if r.get("blockchain") == chain and str(r.get("symbol", "")).upper() in symbols and not r.get("contractAddress")]
            if len(hit) != 1:
                raise ChainError(f"native {chain} coin not offered")
            return {"id": hit[0]["assetId"], "decimals": int(hit[0]["decimals"])}

        _TOKENS.update(at=time.time(), ids=(native("ton", {"TON", "GRAM", "TONCOIN"}), native("ltc", {"LTC"})))
    return _TOKENS["ids"]


def _quote(send: Decimal, dry: bool) -> dict:
    origin, dest = _tokens()
    body = {
        "dry": dry, "swapType": "EXACT_INPUT", "slippageTolerance": SLIPPAGE_BPS,
        "originAsset": origin["id"], "depositType": "ORIGIN_CHAIN", "destinationAsset": dest["id"],
        "amount": str(to_units(send, origin["decimals"])),
        "refundTo": keys.treasury("ton"), "refundType": "ORIGIN_CHAIN",
        "recipient": keys.treasury("ltc"), "recipientType": "DESTINATION_CHAIN",
        "deadline": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + DEADLINE)),
        "quoteWaitingTimeMs": 3000,
    }
    q = HTTP["call"]("POST", "/v0/quote", body)["quote"]
    return {"out": from_units(int(q["amountOut"]), dest["decimals"]), "min": from_units(int(q["minAmountOut"]), dest["decimals"]),
            "address": q.get("depositAddress"), "memo": q.get("depositMemo"), "eta": int(q.get("timeEstimate") or 0)}


def price(amount: Decimal) -> dict:
    """Live price for `amount` Gram, nothing is sent. `cost_usd` = everything the exchange and the networks take."""
    send = amount - GAS
    if send <= 0:
        raise AppError("amount_too_small")
    try:
        q = _quote(send, dry=True)
    except (ChainError, httpx.HTTPError, KeyError, ValueError, TypeError) as e:
        if "too low" in str(e).lower() or "too small" in str(e).lower():
            raise AppError("amount_too_small")
        log.warning("real swap quote: %s", e)
        raise AppError("price_unavailable")
    out = q_down(q["out"], 8)
    worth_in, worth_out = amount * prices.usd("TON"), out * prices.usd("LTC")
    if out <= 0 or worth_in <= 0 or worth_out <= 0:
        raise AppError("price_unavailable")
    if worth_out < worth_in * (1 - MAX_COST):  # small amounts: the fixed network costs eat too much
        raise AppError("amount_too_small" if worth_in < 50 else "liquidity_limited", asset="LTC")
    return {"out": out, "cost_usd": max(Decimal(0), worth_in - worth_out), "minutes": max(3, round(q["eta"] / 60) + 5)}


def start(user: dict, q: dict, usd_in: Decimal, idem: str | None) -> dict:
    """Lock the Gram and queue the conversion. The worker does the rest."""
    guard.feature("withdraw")  # coins leave the platform: the payout kill switch covers this too
    amt_in, est = D(q["amount_in"]), D(q["amount_out"])
    with db.tx():
        seen = guard.idem_seen(user["id"], idem)
        if seen:
            return seen
        if db.x("UPDATE quotes SET used=1 WHERE id=? AND used=0", (q["id"],)).rowcount != 1:
            raise AppError("quote_used")
        cid = ref_id("RS", 10)
        ledger.lock(user["id"], "TON", amt_in, "swap_lock", cid)
        ledger.add_tx(user["id"], "swap", "TON", amt_in, id=cid, status="processing", asset2="LTC", amount2=est, usd_value=usd_in, ref=cid,
                      meta={"rate": q["rate"], "real": True})
        db.insert("conversions", {"id": cid, "user_id": user["id"], "amount_in": s(amt_in), "send": s(amt_in - GAS), "quoted_out": s(est),
                                  "volume_usd": s(usd_in), "status": "queued", "created_at": db.now(), "updated_at": db.now()})
        result = {"id": cid, "from": "TON", "to": "LTC", "amount_in": s(amt_in), "amount_out": s(est), "rate": q["rate"], "status": "processing"}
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
        ledger.unlock(c["user_id"], "TON", D(c["amount_in"]), "swap_refund", c["id"])
        ledger.set_tx(c["id"], status="failed")
    notify(c["user_id"], "real_swap_failed", path=f"/tx/{c['id']}", amount=c["amount_in"])
    return True


def _stuck(c: dict, frm: str, why: str):
    if _move(c, frm, "stuck", error=why[:250]):
        admin_alert(f"Conversion {c['id']} ({c['amount_in']} Gram → LTC, user {c['user_id']}) needs you: {why}. "
                    f"Deposit address {c.get('deposit_address') or '—'}. If the Gram is back in the hot wallet: aw-wallet swap-refund {c['id']}", "error", "treasury")


def _send(c: dict):
    net, an = catalog.network("ton"), catalog.asset_network("TON", "ton")
    send = D(c["send"])
    if db.now() - c["created_at"] > QUEUE_TIMEOUT:
        if _refund(c, "queued", "timeout"):
            admin_alert(f"Conversion {c['id']} was undone: no usable quote or not enough Gram in the TON hot wallet for 2 hours.", "warn", "treasury")
        return
    if ton.balance(net, keys.treasury("ton"), an) < to_units(send + GAS_LEFT, 9):
        if db.now() - int(state_get("realswap:sweep", 0)) > 240:  # the Gram still sits in personal deposit wallets
            state_set("realswap:sweep", db.now())
            ton.sweep(net, Decimal(1))
        return
    q = _quote(send, dry=False)
    if q["min"] < D(c["quoted_out"]) * MIN_OF_QUOTE:
        _refund(c, "queued", "rate moved")
        return
    if not q["address"]:
        raise ChainError("no deposit address in the quote")
    # saved before anything is sent: from here on only the exchange's own status decides, a transfer is never repeated
    if not _move(c, "queued", "sending", deposit_address=q["address"], deposit_memo=q["memo"], min_out=s(q["min"]), sent_at=db.now()):
        return
    try:
        ton.send(net, an, ton.friendly(q["address"], False), to_units(send, 9), q["memo"], ref=c["id"])
    except Exception as e:  # it may or may not have gone out: tracking the deposit address tells
        log.exception("real swap send %s", c["id"])
        db.x("UPDATE conversions SET error=? WHERE id=?", (f"send: {str(e)[:200]}", c["id"]))
    _move(c, "sending", "sent")


def _arrived(c: dict, hashes: list[str]) -> tuple[str, int, dict, dict] | None:
    """The output paying our Litecoin wallet that belongs to this conversion: (txid, vout, output, status)."""
    tre = keys.treasury("ltc")
    want = D(c["min_out"])
    found = []
    for h in hashes:
        tx = btc.api("ltc", f"/tx/{h}")
        for i, o in enumerate(tx.get("vout", [])):
            if o.get("scriptpubkey_address") == tre and not db.one("SELECT 1 FROM conversions WHERE out_ref=?", (f"{h}:{i}",)):
                found.append((h, i, o, tx.get("status") or {}))
    # one transaction may pay several conversions: take the output closest to what this one was promised
    return min(found, key=lambda f: abs(from_units(int(f[2]["value"]), 8) - want), default=None)


def _track(c: dict):
    params = {"depositAddress": c["deposit_address"], **({"depositMemo": c["deposit_memo"]} if c["deposit_memo"] else {})}
    r = HTTP["call"]("GET", "/v0/status", params=params)
    st, det = r.get("status"), r.get("swapDetails") or {}
    late = db.now() - c["sent_at"] > DEADLINE + 3600
    if st == "SUCCESS":
        hit = _arrived(c, [x["hash"] for x in det.get("destinationChainTxHashes") or [] if x.get("hash")])
        if not hit or not hit[3].get("confirmed"):
            if late:
                _stuck(c, "sent", "exchange reports success but the LTC is not visible on-chain")
            return
        _credit(c, *hit)
    elif st == "REFUNDED":
        if _refund(c, "sent", "refunded by the exchange"):
            admin_alert(f"Conversion {c['id']} was refunded by the exchange: {c['send']} Gram (minus its network fee) return to the TON hot wallet.", "warn", "treasury")
    elif st == "FAILED" or late:
        _stuck(c, "sent", f"exchange status {st}")


def _credit(c: dict, txid: str, vout: int, o: dict, st: dict):
    got = from_units(int(o["value"]), 8)
    if got < D(c["min_out"]) * Decimal("0.99"):
        _stuck(c, "sent", f"only {s(got)} LTC arrived in {txid}, expected at least {c['min_out']}")
        return
    amt_in, vol = D(c["amount_in"]), D(c["volume_usd"])
    with db.tx():
        if not _move(c, "sent", "done", out_ref=f"{txid}:{vout}", amount_out=s(got)):
            return
        db.x("INSERT OR IGNORE INTO btc_utxos(network, txid, vout, address, value, status, height, created_at) VALUES(?,?,?,?,?,?,?,?)",
             ("ltc", txid, vout, keys.treasury("ltc"), int(o["value"]), "unspent", st.get("block_height"), db.now()))
        ledger.spend_locked(c["user_id"], "TON", amt_in, "swap_out", c["id"])
        ledger.credit(c["user_id"], "LTC", got, "swap_in", c["id"])
        rate = s(q_down(got / amt_in, 12))
        ledger.set_tx(c["id"], status="completed", amount2=s(got), network="ltc", txid=txid, meta=db._enc({"rate": rate, "real": True}))
        db.insert("swaps", {"id": c["id"], "user_id": c["user_id"], "from_asset": "TON", "to_asset": "LTC", "amount_in": s(amt_in),
                            "amount_out": s(got), "rate": rate, "market_rate": rate, "spread_pct": "0", "fee": "0", "fee_asset": "LTC",
                            "profit_usd": "0", "volume_usd": s(vol), "created_at": db.now()})
    notify(c["user_id"], "real_swap_done", path=f"/tx/{c['id']}", amount=s(got), spent=s(amt_in))
    events.emit("swap", c["user_id"], ref=c["id"], usd=vol)


def tick():
    # a worker that died while sending: the deposit address is saved, so just follow it
    db.x("UPDATE conversions SET status='sent' WHERE status='sending' AND updated_at<?", (db.now() - 300,))
    for c in db.q("SELECT * FROM conversions WHERE status IN ('queued','sent') ORDER BY created_at"):
        try:
            (_send if c["status"] == "queued" else _track)(c)
        except Exception as e:  # network trouble: try again next time
            log.warning("real swap %s (%s): %s", c["id"], c["status"], e)
            if c["status"] == "sent" and db.now() - c["sent_at"] > DEADLINE + 3600:
                _stuck(c, "sent", f"no answer about this transfer: {str(e)[:120]}")


def admin_refund(cid: str) -> bool:
    """aw-wallet swap-refund: the operator checked that the Gram is back in the hot wallet."""
    c = db.one("SELECT * FROM conversions WHERE id=?", (cid,))
    return bool(c) and c["status"] == "stuck" and _refund(c, "stuck", "refunded by admin")
