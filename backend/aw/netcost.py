"""What one payout really costs us on each network right now, in USD.

Everything that has to be paid to a blockchain is priced here: withdrawal fees, the smallest amounts worth moving and the
coins held back for gas before a conversion. A cost that cannot be read falls back to the last known one, then to a
cautious figure, never to zero.
"""
import logging
import time
from decimal import Decimal

from . import catalog, db, prices
from .chains import btc, evm, sol, tron
from .chains.base import state_get, state_set
from .money import D, from_units, s

log = logging.getLogger("aw.netcost")

# cautious USD figures used until the first live reading
FALLBACK = {"eth": "1.5", "tron": "4", "btc": "2", "ton": "0.15", "sol": "0.05"}
TON_NATIVE, TON_JETTON = Decimal("0.01"), Decimal("0.05")
SOL_FEE, SOL_ACCOUNT = Decimal("0.00001"), Decimal("0.00204")
TRX_NATIVE = Decimal("1.4")  # bandwidth, plus one TRX when the recipient's account does not exist yet
FRESH = 900


def _live(net: dict, an: dict, to: str | None) -> Decimal | None:
    nid, kind, token = net["id"], net["kind"], bool(an.get("contract"))
    coin = prices.usd(net["native_asset"])
    if coin <= 0:
        return None
    if kind == "evm":
        return from_units(evm.gas_cost_wei(net, token), 18) * coin
    if kind in ("btc", "ltc"):
        return from_units(btc.typical_fee(kind), 8) * coin
    if kind == "ton":
        return (TON_JETTON if token else TON_NATIVE) * coin
    if kind == "sol":
        rent = token and not (to and to != "new" and sol.balance(net, to, an) > 0)
        return (SOL_FEE + (SOL_ACCOUNT if rent else 0)) * coin
    if kind == "tron":
        if not token:
            return TRX_NATIVE * coin
        return from_units(tron.token_cost_sun(to or tron_known(), an["contract"]), 6) * coin
    return None


def tron_known() -> str:
    """An address that certainly holds USDT (its own contract): the ordinary, cheaper transfer."""
    return "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"


def usd(network: str, asset: str, to: str | None = None, live: bool = False) -> Decimal:
    key = f"gasusd:{network}:{asset}"
    net, an = catalog.network(network), catalog.asset_network(asset, network)
    known = D(state_get(key, "0"))
    if not net or not an:
        return known
    if to == "new":  # a brand-new recipient: remembered under its own name
        key += ":new"
        known = D(state_get(key, "0")) or known
        if net["kind"] not in ("tron", "sol") or not an.get("contract"):
            to, key = None, key[:-4]
            known = D(state_get(key, "0"))
    personal = bool(to) and to != "new" and net["kind"] in ("tron", "sol") and bool(an.get("contract"))  # the recipient changes the cost
    at = db.val("SELECT updated_at FROM scan_state WHERE key=?", (key,), 0) or 0
    if personal or live or (known <= 0 and network not in _TRIED) or (to == "new" and time.time() - at > FRESH):
        try:
            v = _live(net, an, to)
            if v and v > 0:
                if not personal:
                    state_set(key, s(v))
                return v
        except Exception as e:
            log.info("cost %s/%s: %s", network, asset, e)
        _TRIED[network] = time.time()
    if known > 0:
        if time.time() - at > 6 * 3600:
            log.info("cost %s/%s is old", network, asset)
        return known
    return D(FALLBACK.get(network, "0.05"))


_TRIED: dict[str, float] = {}


def refresh():
    """Worker job: one reading per network and coin."""
    for net in db.q("SELECT id FROM networks WHERE enabled=1"):
        for an in db.q("SELECT asset FROM asset_networks WHERE network=? AND enabled=1", (net["id"],)):
            usd(net["id"], an["asset"], live=True)


def units(network: str, asset: str, to: str | None = None) -> Decimal:
    """The same cost expressed in the coin being sent."""
    p = prices.usd(asset)
    return usd(network, asset, to) / p if p > 0 else Decimal(0)


def native_needed(net: dict, an: dict) -> Decimal:
    """Native coins the hot wallet must hold to pay for one payout."""
    p = prices.usd(net["native_asset"])
    if net["kind"] in ("btc", "ltc") or p <= 0:
        return Decimal(0)  # their fee is part of the coin selection itself
    return usd(net["id"], an["asset"]) / p
