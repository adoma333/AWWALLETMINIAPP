"""Real balance check (aw-wallet balances): asks every blockchain what our addresses hold right now. Read-only.

Nothing comes from the ledger or from cached holdings; those are only shown beside the result for comparison. A balance
that could not be read is reported as unknown, never as zero.
"""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from . import db, keys, ledger, prices
from .chains import adapter, sol, ton
from .chains.base import ChainError
from .money import ZERO, from_units

MAX_ADDRESSES = 40  # per network: above this only addresses that ever received a deposit are read (unless --all)


def _units(net: dict, addr: str, an: dict) -> int:
    if net["kind"] == "sol" and an["contract"]:  # the adapter answers 0 on any error; here an outage must be visible
        try:
            return int(sol.rpc("getTokenAccountBalance", [sol.ata(addr, an["contract"]), {"commitment": "finalized"}])["value"]["amount"])
        except ChainError as e:
            if "could not find account" in str(e).lower():
                return 0
            raise
    if net["kind"] == "ton":
        ton._pace()
    return adapter(net["id"]).balance(net, addr, an)


def _network(net: dict, everything: bool) -> dict:
    fam = net["kind"]
    tre = keys.treasury(fam)
    rows = [r["address"] for r in db.q("SELECT DISTINCT address FROM deposit_addresses WHERE family=?", (fam,))]
    skipped = 0
    if len(rows) > MAX_ADDRESSES and not everything:
        used = {r["address"] for r in db.q("SELECT DISTINCT address FROM chain_deposits WHERE network=?", (net["id"],))}
        skipped = len(rows) - len([a for a in rows if a in used])
        rows = [a for a in rows if a in used]
    out = {"network": net["id"], "coins": [], "errors": [], "skipped": skipped, "addresses": 0}
    addrs = [tre] + [a for a in rows if a != tre]
    out["addresses"] = len(addrs)
    for an in db.q("SELECT * FROM asset_networks WHERE network=? ORDER BY contract IS NOT NULL, sort", (net["id"],)):
        hot = users = ZERO
        failed = 0
        for a in addrs:
            try:
                amt = from_units(_units(net, a, an), an["decimals"])
            except Exception as e:
                failed += 1
                if failed == 1:
                    out["errors"].append(f"{an['asset']}: {str(e)[:120]}")
                if a == tre and failed == 1:
                    failed = len(addrs)  # the endpoint is down: do not repeat the failure for every address
                    break
                continue
            if a == tre:
                hot += amt
            else:
                users += amt
        out["coins"].append({"asset": an["asset"], "hot": hot, "users": users, "failed": failed})
    return out


def report(everything: bool = False) -> dict:
    nets = db.q("SELECT * FROM networks WHERE enabled=1 ORDER BY sort")
    for n in nets:
        n["config"] = db.jl(n.get("config"))
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda n: _network(n, everything), nets))
    real: dict[str, Decimal] = {}
    unknown = set()
    for r in res:
        for c in r["coins"]:
            real[c["asset"]] = real.get(c["asset"], ZERO) + c["hot"] + c["users"]
            if c["failed"]:
                unknown.add(c["asset"])
    owed = {a: v for a, v in ledger.liabilities().items() if v > 0}
    return {"networks": res, "real": real, "owed": owed, "unknown": unknown,
            "real_usd": sum((v * prices.usd(a) for a, v in real.items()), ZERO),
            "owed_usd": sum((v * prices.usd(a) for a, v in owed.items()), ZERO)}


def text(r: dict) -> str:
    def n(v):
        return f"{v:.8f}".rstrip("0").rstrip(".") or "0"

    L = ["REAL BALANCE ON THE BLOCKCHAINS (read now, nothing is sent)", ""]
    for x in r["networks"]:
        have = [c for c in x["coins"] if c["hot"] + c["users"] > 0]
        state = "" if have else ("could not be read" if x["errors"] else "empty")
        L.append(f"{x['network']:10} {x['addresses']} address(es)  {state}".rstrip())
        for c in have:
            tot = c["hot"] + c["users"]
            L.append(f"    {c['asset']:6} {n(tot):>18}  ≈ ${tot * prices.usd(c['asset']):.2f}   (hot wallet {n(c['hot'])} + deposit addresses {n(c['users'])})")
        L += [f"    ! not read — {e}" for e in x["errors"]]
        if x["skipped"]:
            L.append(f"    ({x['skipped']} addresses without deposits were not read; add --all)")
    L += ["", f"{'coin':6} {'really held':>18} {'shown in app':>18} {'difference':>18}"]
    for a in sorted(set(r["owed"]) | {k for k, v in r["real"].items() if v > 0}):
        real, owed = r["real"].get(a, ZERO), r["owed"].get(a, ZERO)
        L.append(f"{a:6} {n(real):>18} {n(owed):>18} {n(real - owed):>18}" + ("   (incomplete)" if a in r["unknown"] else ""))
    L += ["", f"TOTAL really on-chain: ${r['real_usd']:.2f}" + ("  — INCOMPLETE, some balances could not be read" if r["unknown"] else ""),
          f"TOTAL shown to users in the app: ${r['owed_usd']:.2f}"]
    return "\n".join(L)
