"""Withdrawals: validation → risk engine (time lock) → broadcast → confirmation → done / refund. No step needs a person.

Safety rules
  • Funds are locked when the request is made and only leave the ledger once the chain confirms.
  • A withdrawal that looks risky waits (time lock). The owner of the account is told at once and can cancel; then it leaves.
  • A coin of which we hold less than users own is not paid out until the missing coins are there; it then continues.
  • A send that certainly did not happen is tried again. When that is not certain it is never repeated: the blockchain is
    asked again and again until it gives the answer (prevents double payouts).
  • Sending to another AW user's deposit address becomes an instant, free internal transfer (no chain fee).
"""
import logging
from decimal import Decimal

from . import addresses, catalog, db, events, fees, guard, keys, ledger, prices, settings, treasury, users
from .chains import adapter
from .money import ZERO, AppError, D, amount_in, q_up, ref_id, s, to_units
from .chains import ton as ton_chain
from .chains.base import NotSent
from .notify import admin_alert, notify

log = logging.getLogger("aw.withdrawals")


def _internal_owner(fam: str, addr: str, memo: str | None) -> int | None:
    if fam == "ton":
        uid = ton_chain.owner_of(addr)
        if uid:
            return uid
        if not addresses.same("ton", addr, keys.treasury("ton")):
            return None
        m = "".join(ch for ch in (memo or "") if ch.isdigit())
        r = db.one("SELECT user_id FROM deposit_addresses WHERE family='ton' AND memo=?", (m,)) if m else None
        if not r:
            raise AppError("internal_memo_required")
        return r["user_id"]
    if addr.lower() == keys.treasury(fam).lower():
        raise AppError("bad_address_platform")
    r = db.one("SELECT user_id FROM deposit_addresses WHERE family=? AND lower(address)=lower(?)", (fam, addr))
    return r["user_id"] if r else None


# Nobody holds a key for these: whatever arrives there is lost. (EVM: also zero and the small system addresses.)
BURN = {"0x000000000000000000000000000000000000dead", "0xdead000000000000000042069420694206942069", "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
        "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb", "11111111111111111111111111111111", "1nc1nerator11111111111111111111111111111111"}


def screen(fam: str, addr: str):
    """Refuse addresses on the blocklist and token contract addresses (coins sent to a contract are usually lost)."""
    low = addr.lower() if fam == "evm" else addr
    if (fam == "evm" and int(low, 16) <= 0xFFFF) or low in BURN:
        raise AppError("address_is_contract")
    blocked = {str(x).strip().lower() if fam == "evm" else str(x).strip() for x in settings.get("security").get("blocked_addresses") or []}
    if low in blocked:
        raise AppError("address_blocked")
    contracts = {(r["contract"] or "").lower() if fam == "evm" else r["contract"] for r in
                 db.q("SELECT an.contract FROM asset_networks an JOIN networks n ON n.id=an.network WHERE n.kind=? AND an.contract IS NOT NULL", (fam,))}
    if low in contracts:
        raise AppError("address_is_contract")


def preview(user: dict, asset: str, network: str, address: str, amount, memo: str | None = None) -> dict:
    net = catalog.network(network)
    an = catalog.asset_network(asset, network)
    a = catalog.asset(asset)
    if not (net and an and a) or not (net["enabled"] and net["withdraw_enabled"] and an["enabled"] and an["withdraw_enabled"] and a["enabled"]):
        raise AppError("withdraw_unavailable")
    fam = net["kind"]
    addr = addresses.normalize(fam, address)
    prec = min(a["precision"], an["decimals"])
    amt = amount_in(amount, prec)
    prices.value_usd(asset, amt)  # no price, no limits: refused
    screen(fam, addr)
    internal_uid = _internal_owner(fam, addr, memo)
    if internal_uid == user["id"]:
        raise AppError("self_transfer")
    if internal_uid:
        return {"internal": True, "recipient": users.public(users.must(internal_uid)), "asset": asset, "network": network,
                "address": addr, "memo": memo, "amount": s(amt), "fee": "0", "receive": s(amt), "usd": s(prices.to_usd(asset, amt)),
                "_amt": amt, "_fee": ZERO, "_uid": internal_uid, "_fq": None, "_addr": addr}
    if amt < D(an["min_withdraw"]):
        raise AppError("amount_below_min", min=an["min_withdraw"])
    if D(an["max_withdraw"]) > 0 and amt > D(an["max_withdraw"]):
        raise AppError("amount_too_large", max=an["max_withdraw"])
    fq = fees.quote("withdraw", user, asset, amt, network=network, to=addr)
    fee = q_up(fq["fee"] or ZERO, prec)
    receive = amt - fee
    if receive <= 0:
        raise AppError("amount_below_fee", fee=s(fee))
    return {"internal": False, "asset": asset, "network": network, "address": addr, "memo": memo or None, "amount": s(amt),
            "fee": s(fee), "receive": s(receive), "usd": s(prices.to_usd(asset, amt).quantize(Decimal("0.01"))),
            "eta": net.get("eta"), "network_fee": s(min(fee, q_up(fq["network_fee"], prec))), "service_fee": s(max(ZERO, fee - q_up(fq["network_fee"], prec))),
            "service_pct": s(fq["pct"]), "free": fq["free"], "voucher": fq["voucher"], "vip": fq["vip"], "list_fee": an.get("withdraw_fee") or "0",
            "first_time": not db.one("SELECT 1 FROM withdrawals WHERE user_id=? AND address=? AND status='completed' LIMIT 1", (user["id"], addr)),
            "network_name": net["name"], "screened": True,
            "_amt": amt, "_fee": fee, "_fq": fq, "_addr": addr}


def _risk(user: dict, p: dict) -> tuple[list[str], int]:
    """Why this withdrawal has to wait, and for how many minutes. Nobody has to approve anything afterwards."""
    h = settings.get("limits").get("holds") or {}
    usd = prices.to_usd(p["asset"], p["_amt"])
    found: list[tuple[str, int]] = []

    def hold(name, minutes):
        if int(minutes or 0) > 0:
            found.append((name, int(minutes)))

    for start, minutes in h.get("large_usd") or []:
        if usd >= D(start):
            hold("large_amount", minutes)
    if usd > D(h.get("first_withdrawal_usd", 100)) and not db.one("SELECT 1 FROM withdrawals WHERE user_id=? AND status='completed' LIMIT 1", (user["id"],)):
        hold("first_withdrawal", h.get("first_withdrawal_min", 10))
    known = db.one("SELECT 1 FROM withdrawals WHERE user_id=? AND address=? AND status='completed' LIMIT 1", (user["id"], p["_addr"]))
    if not known and usd > D(h.get("new_address_usd", 1000)):
        hold("new_address", h.get("new_address_min", 60))
    if (user.get("risk_score") or 0) >= 50:
        hold("user_risk", h.get("risk_min", 720))
    # funds that arrived very recently from another user and leave immediately are a classic fraud pattern
    recent = db.one("SELECT 1 FROM txs WHERE user_id=? AND type IN ('p2p_buy','gift_in','receive') AND created_at>? LIMIT 1", (user["id"], db.now() - 3600))
    if recent and usd > D(h.get("fast_in_out_usd", 200)):
        hold("fast_in_out", h.get("fast_in_out_min", 60))
    return list(dict.fromkeys(n for n, _ in found)), max((m for _, m in found), default=0)


def request(user: dict, asset: str, network: str, address: str, amount, memo: str | None = None, pin: str | None = None,
            bio: str | None = None, idem: str | None = None) -> dict:
    guard.feature("withdraw")
    users.ensure_active(user)
    seen = guard.idem_seen(user["id"], idem)
    if seen:
        return seen  # the same request again after a lost answer: it already happened, limits must not say otherwise
    now = db.now()
    if (user.get("security_hold_until") or 0) > now:
        raise AppError("security_hold", until=user["security_hold_until"])
    cfg = settings.get("limits")
    if cfg.get("require_phone_for_withdraw") and (user.get("kyc_level") or 0) < 1:
        raise AppError("phone_required")
    if users.account_age_hours(user) < float(cfg.get("min_account_age_hours_withdraw", 0)):
        raise AppError("account_too_new")
    p = preview(user, asset, network, address, amount, memo)
    usd = prices.to_usd(asset, p["_amt"])
    if (user.get("settings") or {}).get("whitelist_only") and not p["internal"]:
        ok = db.one("SELECT 1 FROM address_book WHERE user_id=? AND network=? AND address=? AND whitelisted=1 AND (usable_at IS NULL OR usable_at<=?)",
                    (user["id"], network, p["_addr"], now))
        if not ok:
            raise AppError("address_not_whitelisted")
    guard.confirm(user, "withdraw", pin, bio, usd=usd)
    if p["internal"]:
        guard.check_limit(user, "transfer", usd)
        return _internal(user, p, idem)
    guard.check_limit(user, "withdraw", usd)
    net = catalog.network(network)
    reasons, minutes = _risk(user, p)
    release = now + minutes * 60 if minutes else 0
    net_fee = min(p["_fee"], D(p["network_fee"]))
    with db.tx():
        seen = guard.idem_seen(user["id"], idem)
        if seen:
            return seen
        wid = ref_id("WD", 10)
        ledger.lock(user["id"], asset, p["_amt"], "withdraw_lock", wid)
        db.insert("withdrawals", {"id": wid, "user_id": user["id"], "asset": asset, "network": network, "address": p["_addr"],
                                  "memo": p["memo"], "amount": s(p["_amt"] - p["_fee"]), "fee": s(p["_fee"]), "total": s(p["_amt"]),
                                  "network_fee": s(net_fee), "release_at": release,
                                  "status": "approved", "risk": reasons, "created_at": now, "updated_at": now})
        ledger.add_tx(user["id"], "withdraw", asset, p["_amt"] - p["_fee"], id=wid, status="pending", fee=p["_fee"], fee_asset=asset,
                      network=network, address=p["_addr"], memo=p["memo"], usd_value=usd, ref=wid, meta={"release_at": release} if release else None)
        if p["_fq"] and p["_fq"].get("voucher"):
            fees.consume_voucher(p["_fq"]["voucher"]["id"])
        result = {"id": wid, "status": "approved", "release_at": release, "amount": s(p["_amt"] - p["_fee"]), "fee": s(p["_fee"]), "asset": asset, "network": network}
        guard.idem_store(user["id"], idem, result)
    if release:
        notify(user["id"], "withdraw_held", path=f"/tx/{wid}", amount=s(p["_amt"] - p["_fee"]), asset=asset, minutes=minutes)
        admin_alert(f"Withdrawal {wid}: {s(p['_amt'])} {asset} ({network}) user {user['id']} waits {minutes} min by itself — {', '.join(reasons)}", "info", "withdraw")
    return result


def _internal(user: dict, p: dict, idem: str | None) -> dict:
    """Withdrawal to another AW user's deposit address → instant ledger transfer (no chain fee)."""
    with db.tx():
        seen = guard.idem_seen(user["id"], idem)
        if seen:
            return seen
        ref = ledger.add_tx(user["id"], "send", p["asset"], p["_amt"], counterparty=p["_uid"], network=p["network"], address=p["_addr"],
                            usd_value=prices.to_usd(p["asset"], p["_amt"]), meta={"internal_withdraw": True})
        ledger.debit(user["id"], p["asset"], p["_amt"], "transfer_out", ref)
        ledger.credit(p["_uid"], p["asset"], p["_amt"], "transfer_in", ref)
        ledger.add_tx(p["_uid"], "receive", p["asset"], p["_amt"], counterparty=user["id"], ref=ref, network=p["network"],
                      usd_value=prices.to_usd(p["asset"], p["_amt"]), meta={"from": users.display_name(user)})
        db.update("txs", {"id": ref}, {"ref": ref})
        result = {"id": ref, "status": "completed", "internal": True, "amount": s(p["_amt"]), "fee": "0", "asset": p["asset"]}
        guard.idem_store(user["id"], idem, result)
    notify(p["_uid"], "received", path=f"/tx/{ref}", amount=s(p["_amt"]), asset=p["asset"], name=users.display_name(user))
    events.emit("transfer", user["id"], ref=ref, usd=prices.to_usd(p["asset"], p["_amt"]))
    return result


def cancel(user: dict, wid: str) -> dict:
    with db.tx():
        w = db.one("SELECT * FROM withdrawals WHERE id=? AND user_id=?", (wid, user["id"]))
        if not w:
            raise AppError("not_found", 404)
        if w["status"] not in ("review", "approved"):
            raise AppError("cannot_cancel")
        _refund(w, "cancelled", None)
    return {"ok": True}


def _refund(w: dict, status: str, reason: str | None):
    n = db.x("UPDATE withdrawals SET status=?, error=COALESCE(?, error), updated_at=?, done_at=? WHERE id=? AND status NOT IN ('completed','rejected','cancelled','failed')",
             (status, reason, db.now(), db.now(), w["id"])).rowcount
    if n != 1:
        return False
    ledger.unlock(w["user_id"], w["asset"], D(w["total"]), "withdraw_refund", w["id"])
    ledger.set_tx(w["id"], status="rejected" if status == "rejected" else ("cancelled" if status == "cancelled" else "failed"))
    return True


# ───────────── admin ─────────────
def approve(wid: str, admin_id: int) -> dict:
    n = db.x("UPDATE withdrawals SET status='approved', reviewer=?, updated_at=? WHERE id=? AND status='review'", (admin_id, db.now(), wid)).rowcount
    if n != 1:
        raise AppError("bad_state")
    return {"ok": True}


def reject(wid: str, admin_id: int, reason: str = "") -> dict:
    with db.tx():
        w = db.one("SELECT * FROM withdrawals WHERE id=?", (wid,))
        if not w or w["status"] not in ("review", "approved", "stuck"):
            raise AppError("bad_state")
        db.x("UPDATE withdrawals SET reviewer=?, review_note=? WHERE id=?", (admin_id, reason[:300], wid))
        _refund(w, "rejected", reason[:300] or None)
    notify(w["user_id"], "withdraw_rejected", path=f"/tx/{wid}", amount=w["amount"], asset=w["asset"], reason=reason)
    return {"ok": True}


def mark_paid(wid: str, admin_id: int, txid: str) -> dict:
    """Manual payout recorded by the admin (manual networks, or after resolving a stuck send)."""
    with db.tx():
        w = db.one("SELECT * FROM withdrawals WHERE id=?", (wid,))
        if not w or w["status"] not in ("review", "approved", "stuck", "broadcast"):
            raise AppError("bad_state")
        db.x("UPDATE withdrawals SET txid=?, reviewer=?, updated_at=? WHERE id=?", (txid.strip()[:140], admin_id, db.now(), wid))
        _complete(dict(w, txid=txid.strip()[:140]))
    return {"ok": True}


def _complete(w: dict):
    n = db.x("UPDATE withdrawals SET status='completed', done_at=?, updated_at=? WHERE id=? AND status<>'completed'", (db.now(), db.now(), w["id"])).rowcount
    if n != 1:
        return
    ledger.spend_locked(w["user_id"], w["asset"], D(w["total"]), "withdraw", w["id"])
    ledger.set_tx(w["id"], status="completed", txid=w.get("txid"))
    fee = max(ZERO, D(w["fee"]) - D(w.get("network_fee") or "0"))  # what the network took is not our income
    if fee > 0:
        ledger.add_revenue("withdraw_fee", w["id"], w["user_id"], w["asset"], fee, prices.to_usd(w["asset"], fee))
    net = catalog.network(w["network"])
    notify(w["user_id"], "withdraw_done", path=f"/tx/{w['id']}", amount=w["amount"], asset=w["asset"], network=net["name"] if net else w["network"])
    events.emit("withdraw", w["user_id"], ref=w["id"], usd=prices.to_usd(w["asset"], D(w["amount"])))
    if fee > 0:
        events.emit("fee", w["user_id"], source="withdraw_fee", ref=w["id"], usd=prices.to_usd(w["asset"], fee))


# ───────────── worker ─────────────
def _wait(w: dict, why: str, alert: str | None = None):
    """Stays approved and is looked at again by itself."""
    if w.get("error") != why:
        db.update("withdrawals", {"id": w["id"]}, {"error": why, "updated_at": db.now()})
        if alert:
            admin_alert(alert, "error", "treasury")


def _over_daily_cap(usd: Decimal) -> bool:
    """Circuit breaker for the whole platform: above it, payouts continue as the 24 hours move on."""
    out = sum((D(r["usd_value"]) for r in db.q("SELECT t.usd_value FROM withdrawals w JOIN txs t ON t.id=w.id WHERE w.sent_at>=?", (db.now() - 86400,))), ZERO)
    return out + usd > D(settings.get("limits").get("daily_auto_cap_usd", 20000))


def process_approved(limit: int = 20) -> int:
    done, now = 0, db.now()
    if not settings.get("general").get("features", {}).get("withdraw", True):
        return 0  # the kill switch also stops what was already asked for
    for w in db.q("SELECT * FROM withdrawals WHERE status='approved' AND release_at<=? ORDER BY created_at LIMIT ?", (now, limit * 5)):
        if done >= limit:
            break
        net, an = catalog.network(w["network"]), catalog.asset_network(w["asset"], w["network"])
        if not net or not an or net["withdraw_mode"] != "auto":
            continue  # an admin paused payouts on this network
        if w["attempts"] and now - (w["updated_at"] or 0) < min(30 * 2 ** w["attempts"], 900):
            continue
        amount = D(w["amount"])
        if prices.usd(w["asset"]) <= 0:
            _wait(w, "waiting_price", f"Withdrawal {w['id']} waits: {w['asset']} has no price, so the daily safety cap cannot be checked.")
            continue
        if not treasury.covered(w["asset"]):
            missing = max(ZERO, -treasury.spare(w["asset"]))
            _wait(w, "waiting_reserve", f"Withdrawal {w['id']} waits: users own {s(missing)} {w['asset']} more than the wallets hold. "
                                        "It continues by itself when the coins are there.")
            continue
        if _over_daily_cap(prices.to_usd(w["asset"], amount)):
            _wait(w, "waiting_daily_cap", f"Payouts reached the daily safety cap; {w['id']} continues by itself.")
            continue
        try:
            if not treasury.ready_to_pay(net, an, amount):
                _wait(w, "waiting_hot_wallet")
                treasury.pull(w["network"])
                continue
        except Exception as e:
            log.warning("hot balance check failed %s: %s", w["network"], e)
            continue
        n = db.x("UPDATE withdrawals SET status='processing', attempts=attempts+1, updated_at=? WHERE id=? AND status='approved'",
                 (db.now(), w["id"])).rowcount
        if n != 1:
            continue
        try:
            txid = adapter(w["network"]).send(net, an, w["address"], to_units(amount, an["decimals"]), w.get("memo"), ref=w["id"])
        except NotSent as e:  # certain that nothing left: back in line, a little later each time
            log.warning("withdrawal %s not sent (try %s): %s", w["id"], w["attempts"] + 1, e)
            db.update("withdrawals", {"id": w["id"]}, {"status": "approved", "error": f"retry: {str(e)[:250]}", "updated_at": db.now()})
            if w["attempts"] + 1 == 8:
                admin_alert(f"Withdrawal {w['id']} could not be sent 8 times (nothing left the wallet, it keeps trying): {str(e)[:200]}", "error", "withdraw")
            continue
        except Exception as e:
            log.exception("withdraw send failed %s", w["id"])
            db.update("withdrawals", {"id": w["id"]}, {"status": "stuck", "error": f"send_error: {str(e)[:250]}", "sent_at": db.now(), "updated_at": db.now()})
            admin_alert(f"Withdrawal {w['id']}: unclear whether it was sent, so it is not repeated. Look at the explorer: {e}", "error", "withdraw")
            continue
        treasury.adjust(w["network"], w["asset"], -amount)
        db.update("withdrawals", {"id": w["id"]}, {"status": "broadcast", "txid": txid, "sent_at": db.now(), "updated_at": db.now(), "error": None})
        ledger.set_tx(w["id"], status="processing", txid=txid)
        notify(w["user_id"], "withdraw_sent", path=f"/tx/{w['id']}", amount=w["amount"], asset=w["asset"], network=net["name"], address=w["address"])
        done += 1
    return done


def track_broadcast() -> int:
    done = 0
    for w in db.q("SELECT * FROM withdrawals WHERE status='broadcast' OR (status='stuck' AND txid IS NOT NULL)"):
        net = catalog.network(w["network"])
        try:
            st, conf, _fee = adapter(w["network"]).status(net, w["txid"])
        except Exception as e:
            log.warning("status %s: %s", w["id"], e)
            continue
        if st == "confirmed":
            if net["kind"] == "ton":
                try:
                    from .chains import ton

                    h = ton.resolve_hash(w["txid"])
                    if h:
                        w["txid"] = h
                        db.update("withdrawals", {"id": w["id"]}, {"txid": h})
                except Exception:
                    pass
            with db.tx():
                _complete(w)
            done += 1
        elif st == "failed":
            with db.tx():
                _refund(w, "failed", "chain_failed")
            notify(w["user_id"], "withdraw_rejected", path=f"/tx/{w['id']}", amount=w["amount"], asset=w["asset"], reason="")
            admin_alert(f"Withdrawal {w['id']} failed on-chain and was refunded.", "warn", "withdraw")
        elif st == "dropped" and db.now() - (w["sent_at"] or 0) > 600 and net["kind"] in ("tron", "sol"):
            # these transactions expire after about a minute: not on the chain by now means never → send again
            db.x("UPDATE withdrawals SET status='approved', txid=NULL, error='retry: expired', updated_at=? WHERE id=? AND status IN ('broadcast','stuck')", (db.now(), w["id"]))
            treasury.adjust(w["network"], w["asset"], D(w["amount"]))
        elif w["status"] == "broadcast" and db.now() - (w["sent_at"] or db.now()) > 3 * 3600:
            db.update("withdrawals", {"id": w["id"]}, {"status": "stuck", "error": f"not confirmed ({st})", "updated_at": db.now()})
            admin_alert(f"Withdrawal {w['id']} is not confirming yet ({st}); it is checked until it does. {w['txid']}", "error", "withdraw")
    return done


def user_list(user_id: int, limit: int = 30) -> list[dict]:
    return db.q("SELECT id, asset, network, address, memo, amount, fee, status, txid, created_at FROM withdrawals WHERE user_id=? "
                "ORDER BY created_at DESC LIMIT ?", (user_id, limit))
