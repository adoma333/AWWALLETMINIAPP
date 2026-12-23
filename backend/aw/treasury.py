"""Treasury: hot-wallet holdings, solvency (proof of reserves vs. user liabilities), sweeps and gas estimates."""
import logging
import threading
from decimal import Decimal

from . import catalog, db, keys, ledger, netcost, prices, settings
from .chains import adapter
from .chains.base import state_get, state_set
from .money import ZERO, D, from_units, q_up, s

log = logging.getLogger("aw.treasury")


def hot_addresses() -> dict:
    out = {}
    if not keys.has_master():
        return out
    for fam in ("evm", "tron", "sol", "btc", "ltc", "ton"):
        try:
            out[fam] = keys.treasury(fam)
        except Exception as e:  # pragma: no cover
            out[fam] = f"error: {e}"
    return out


def refresh_holdings() -> dict:
    started = db.now()
    for net in db.q("SELECT * FROM networks WHERE enabled=1"):
        fam = net["kind"]
        try:
            addr = keys.treasury(fam) if fam not in ("btc", "ltc") else "*"
        except Exception:
            continue
        for an in db.q("SELECT * FROM asset_networks WHERE network=? AND enabled=1", (net["id"],)):
            try:
                units = adapter(net["id"]).balance(dict(net, config=db.jl(net.get("config"))), addr, an)
            except Exception as e:
                log.info("holdings %s/%s: %s", net["id"], an["asset"], e)
                continue
            key = f"holdings:{net['id']}:{an['asset']}"
            with db.tx():
                if int(state_get(f"moved:{net['id']}:{an['asset']}", 0)) < started:  # else a payout happened while we were reading
                    state_set(key, s(from_units(units, an["decimals"])))
    per_asset = _sum_up()
    state_set("holdings:updated", db.now())
    return {k: s(v) for k, v in per_asset.items()}


def _sum_up() -> dict[str, Decimal]:
    """Totals per coin from the last reading of each network (one network being down does not erase its coins)."""
    per: dict[str, Decimal] = {}
    for an in db.q("SELECT an.asset, an.network FROM asset_networks an JOIN networks n ON n.id=an.network WHERE an.enabled=1 AND n.enabled=1"):
        per[an["asset"]] = per.get(an["asset"], ZERO) + D(state_get(f"holdings:{an['network']}:{an['asset']}", "0"))
    for a, v in per.items():
        state_set(f"holdings:{a}", s(v))
    return per


def adjust(network: str, asset: str, delta: Decimal):
    """Coins just left or reached the hot wallet: count them now instead of at the next full reading."""
    with db.tx():
        for key in (f"holdings:{network}:{asset}", f"holdings:{asset}"):
            state_set(key, s(max(ZERO, D(state_get(key, "0")) + delta)))
        state_set(f"moved:{network}:{asset}", db.now())


def _unswept(asset: str, network: str | None = None) -> Decimal:
    """Credited deposits still sitting in personal wallets (BTC, LTC and old TON memo deposits are already ours to spend)."""
    ton_hot = keys.treasury("ton") if keys.has_master() else ""
    rows = db.q("SELECT amount FROM chain_deposits WHERE asset=? AND status='credited' AND (note IS NULL OR note<>'swept') AND network NOT IN ('btc','ltc') "
                "AND NOT (network='ton' AND address=?)" + (" AND network=?" if network else ""), (asset, ton_hot, *([network] if network else [])))
    return sum((D(r["amount"]) for r in rows), ZERO)


def held_on(network: str, asset: str) -> Decimal:
    return D(state_get(f"holdings:{network}:{asset}", "0")) + _unswept(asset, network)


def owed(asset: str) -> Decimal:
    gifts = sum((D(g["remaining"]) for g in db.q("SELECT remaining FROM gifts WHERE status='active' AND asset=?", (asset,))), ZERO)
    return ledger.liabilities().get(asset, ZERO) + gifts


def spare(asset: str) -> Decimal:
    """Coins we hold beyond what users own (negative = missing)."""
    return D(state_get(f"holdings:{asset}", "0")) + _unswept(asset) - owed(asset)


def covered(asset: str, extra: Decimal = ZERO) -> bool:
    """Do we really hold every coin of this kind that users see? An old reading counts as no."""
    if db.now() - int(state_get("holdings:updated", 0)) > 3600:
        return False
    return spare(asset) - extra >= -owed(asset) * Decimal("0.005")  # half a percent: rounding and sweep fees


def ready_to_pay(net: dict, an: dict, amount: Decimal) -> bool:
    """The hot wallet holds the amount and the native coins for the network fee, read live."""
    ad, fam = adapter(net["id"]), net["kind"]
    if fam in ("btc", "ltc"):
        return from_units(ad.balance(net, "*", an), 8) >= amount
    hot, gas = keys.treasury(fam), netcost.native_needed(net, an)
    native = catalog.by_contract(net["id"], None)
    have = from_units(ad.balance(net, hot, an), an["decimals"])
    if not an.get("contract"):
        return have >= amount + gas
    if have < amount:
        return False
    ok = not native or from_units(ad.balance(net, hot, native), native["decimals"]) >= gas
    warn = f"gaslow:{net['id']}"
    if not ok and db.now() - int(state_get(warn, 0)) > 6 * 3600:
        from .notify import admin_alert

        state_set(warn, db.now())
        admin_alert(f"The {net['name']} hot wallet has no {net['native_asset']} for network fees: send about {s(gas.quantize(Decimal('0.0001')) * 20)} "
                    f"{net['native_asset']} to {hot}. Payouts there wait and continue by themselves.", "error", "treasury")
    return ok


_SWEEPING = threading.Lock()


def pull(network_id: str):
    """Coins are needed in the hot wallet now: bring them from the personal deposit wallets (one step per call)."""
    if db.now() - int(state_get(f"pull:{network_id}", 0)) < 25:
        return
    state_set(f"pull:{network_id}", db.now())
    if _SWEEPING.acquire(blocking=False):
        try:
            net = catalog.network(network_id)
            ad = adapter(network_id)
            ad.ops_tick(net)
            ad.sweep(net, Decimal("0.2"))
        finally:
            _SWEEPING.release()


def missing() -> list[dict]:
    """What the owner still has to add so that every balance shown in the app is really there, and where to send it."""
    out = []
    for a in db.q("SELECT id FROM assets ORDER BY sort"):
        gap = -spare(a["id"])
        if gap <= 0:
            continue
        nets = [n["network"] for n in db.q("SELECT an.network FROM asset_networks an JOIN networks n ON n.id=an.network WHERE an.asset=? AND an.enabled=1 AND n.enabled=1 "
                                           "ORDER BY n.sort", (a["id"],))]
        out.append({"asset": a["id"], "missing": s(gap), "usd": s((gap * prices.usd(a["id"])).quantize(Decimal("0.01"))),
                    "send_to": [{"network": n, "address": keys.treasury(catalog.network(n)["kind"])} for n in nets] if keys.has_master() else []})
    return out


def solvency() -> dict:
    liab = ledger.liabilities()
    for g in db.q("SELECT asset, remaining FROM gifts WHERE status='active'"):
        liab[g["asset"]] = liab.get(g["asset"], ZERO) + D(g["remaining"])
    unswept: dict[str, Decimal] = {}
    ton_hot = keys.treasury("ton") if keys.has_master() else ""
    # BTC, LTC and old-style TON memo deposits already land in the hot wallet; everything else waits in personal addresses
    for r in db.q("SELECT asset, amount FROM chain_deposits WHERE status='credited' AND (note IS NULL OR note<>'swept') AND network NOT IN ('btc','ltc') "
                  "AND NOT (network='ton' AND address=?)", (ton_hot,)):
        if r["asset"]:
            unswept[r["asset"]] = unswept.get(r["asset"], ZERO) + D(r["amount"])
    rows = []
    assets = sorted(set(liab) | {r["asset"] for r in db.q("SELECT asset FROM asset_networks")})
    tot_l = tot_h = ZERO
    for a in assets:
        hot = D(state_get(f"holdings:{a}", "0"))
        l = liab.get(a, ZERO)
        u = unswept.get(a, ZERO)
        p = prices.usd(a)
        tot_l += l * p
        tot_h += (hot + u) * p
        if l == 0 and hot == 0 and u == 0:
            continue
        cov = ((hot + u) / l * 100) if l > 0 else Decimal(100)
        rows.append({"asset": a, "liabilities": s(l), "hot": s(hot), "unswept": s(u), "coverage_pct": s(cov.quantize(Decimal("0.1"))),
                     "usd_gap": s(((hot + u - l) * p).quantize(Decimal("0.01")))})
    return {"rows": rows, "liabilities_usd": s(tot_l.quantize(Decimal("0.01"))), "reserves_usd": s(tot_h.quantize(Decimal("0.01"))),
            "updated_at": int(state_get("holdings:updated", 0)), "hot_addresses": hot_addresses()}


def run_sweeps():
    if not _SWEEPING.acquire(blocking=False):
        return
    try:
        _run_sweeps()
    finally:
        _SWEEPING.release()


def _run_sweeps():
    for net in db.q("SELECT * FROM networks WHERE enabled=1"):
        cfg = db.jl(net.get("config"))
        n = dict(net, config=cfg)
        ad = adapter(net["id"])
        try:
            ad.ops_tick(n)
            if cfg.get("auto_sweep"):
                ad.sweep(n, D(cfg.get("sweep_min_usd", "10")))
        except Exception as e:
            log.warning("sweep %s: %s", net["id"], e)


def sweep_now(network_id: str) -> int:
    net = catalog.network(network_id)
    return adapter(network_id).sweep(net, D(net["config"].get("sweep_min_usd", "1")))


def _nice(d: Decimal, places: int) -> Decimal:
    """Two significant digits, rounded up: 0.00012345 → 0.00013."""
    if d <= 0:
        return ZERO
    exp = max(d.adjusted() - 1, -places)
    return q_up(d.scaleb(-exp), 0).scaleb(exp)


def refresh_gas():
    """Network costs, and the smallest deposit and withdrawal that still make sense at today's cost and price."""
    netcost.refresh()
    cfg = settings.get("withdraw_fee")
    if not cfg.get("auto_minimums", True):
        return
    margin = 1 + D(cfg.get("cost_margin_pct", "10")) / 100
    for an in db.q("SELECT an.*, a.precision FROM asset_networks an JOIN assets a ON a.id=an.asset WHERE an.fee_mode='dynamic'"):
        p = prices.usd(an["asset"])
        if p <= 0:
            continue
        cost = netcost.usd(an["network"], an["asset"]) * margin
        prec = min(an["precision"], an["decimals"])
        dep = min(Decimal(1), max(Decimal("0.05"), cost * Decimal("1.5")))
        wd = max(D(cfg.get("min_withdraw_usd", "1")), 2 * (cost + D(cfg.get("min_usd", "0.3"))))
        db.x("UPDATE asset_networks SET min_deposit=?, min_withdraw=?, withdraw_fee=? WHERE asset=? AND network=?",
             (s(_nice(dep / p, prec)), s(_nice(wd / p, prec)), s(_nice(cost / p, prec)), an["asset"], an["network"]))
