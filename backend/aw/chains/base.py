"""Shared helpers for chain adapters: HTTP with retries, scan-state storage, the deposit event shape."""
import logging
import threading
import time
from contextlib import contextmanager

import httpx

from .. import db

log = logging.getLogger("aw.chains")


class ChainError(Exception):
    pass


class NotSent(ChainError):
    """Nothing left the wallet and nothing can still land later: trying again is safe."""


class Maybe(ChainError):
    """The connection broke while broadcasting: the transaction may or may not be on its way."""


def ambiguous(e: Exception) -> bool:
    """True when a broadcast failed without the node saying no (timeout, dropped connection, 5xx)."""
    cause = e.__cause__
    if isinstance(cause, httpx.HTTPStatusError):
        return cause.response.status_code >= 500
    return isinstance(cause, httpx.TransportError)


def _retry(fn, tries: int = 3):
    last = None
    for i in range(tries):
        try:
            return fn()
        except (httpx.TransportError, httpx.HTTPStatusError) as e:
            last = e
            status = getattr(getattr(e, "response", None), "status_code", 0)
            if status and status < 500 and status != 429:
                break
            if i + 1 < tries:
                time.sleep((1.3 if status == 429 else 0.6) * (2 ** i))
    raise ChainError(str(last)) from last


def http_get(url: str, params: dict | None = None, headers: dict | None = None, timeout: float = 20):
    def go():
        r = httpx.get(url, params=params, headers=headers or {}, timeout=timeout)
        r.raise_for_status()
        return r.json()

    return _retry(go)


def http_post(url: str, body=None, headers: dict | None = None, timeout: float = 25, raw: str | None = None):
    def go():
        if raw is not None:
            r = httpx.post(url, content=raw, headers=headers or {}, timeout=timeout)
        else:
            r = httpx.post(url, json=body, headers=headers or {}, timeout=timeout)
        r.raise_for_status()
        ct = r.headers.get("content-type", "")
        return r.json() if "json" in ct else r.text

    return _retry(go)


def first_ok(urls: list[str], call):
    """Try each provider in turn; the one that answered last time goes first."""
    last = []
    for u in sorted(urls, key=lambda x: _BAD.get(x, 0) > time.time()):
        try:
            return call(u)
        except ChainError as e:
            last.append(e)
            _BAD[u] = time.time() + 60
    if len(last) == 1:
        raise last[0]
    raise ChainError(" | ".join(str(e)[:160] for e in last) or "no provider configured") from (last[-1] if last else None)


_BAD: dict[str, float] = {}
_LOCAL = threading.local()


@contextmanager
def cursors():
    """While a chain is scanned, its "read up to here" marks are only collected. The caller writes them once every
    deposit found is safely stored, so a crash in between re-reads the same range instead of losing it."""
    _LOCAL.pending = {}
    try:
        yield _LOCAL.pending
    finally:
        _LOCAL.pending = None


def save_cursors(pending: dict):
    with db.tx():
        for k, v in pending.items():
            _write(k, v)


def due(family: str, rotation: int = 5) -> list[dict]:
    """Addresses to read this cycle: opened in the last two hours → always; the rest take turns, so nobody is forgotten
    and free providers are not flooded."""
    rows = db.q("SELECT user_id, address, memo, hd_index, watch_until FROM deposit_addresses WHERE family=? ORDER BY user_id", (family,))
    fresh = db.now() + 7 * 86400 - 2 * 3600
    hot = [r for r in rows if (r["watch_until"] or 0) > fresh]
    rest = [r for r in rows if (r["watch_until"] or 0) <= fresh]
    if rest:
        cur = int(state_get(f"{family}:turn", 0)) % len(rest)
        hot += (rest + rest)[cur:cur + min(rotation, len(rest))]
        state_set(f"{family}:turn", (cur + rotation) % len(rest))
    return hot


def state_get(key: str, default=None):
    pending = getattr(_LOCAL, "pending", None)
    if pending and key in pending:
        return pending[key]
    v = db.val("SELECT value FROM scan_state WHERE key=?", (key,))
    return default if v is None else v


def state_set(key: str, value):
    pending = getattr(_LOCAL, "pending", None)
    if pending is not None:
        pending[key] = str(value)
    else:
        _write(key, value)


def _write(key: str, value):
    db.x("INSERT INTO scan_state(key, value, updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
         (key, str(value), db.now()))


def event(network: str, txid: str, idx, address: str, raw_amount: int, contract: str | None, *, block: int | None = None,
          confirmations: int = 0, memo: str | None = None, from_address: str | None = None, final: bool = False,
          decimals: int | None = None) -> dict:
    """A detected incoming transfer. `final=True` means the source already guarantees finality."""
    return {"network": network, "txid": txid, "idx": str(idx), "address": address, "raw_amount": int(raw_amount),
            "contract": contract, "block": block, "confirmations": confirmations, "memo": memo,
            "from_address": from_address, "final": final, "decimals": decimals}


def watched(family: str) -> list[dict]:
    """Addresses to scan this cycle: recently active ones every cycle, everyone else on the slow full pass."""
    now = db.now()
    return db.q("SELECT user_id, address, memo, hd_index FROM deposit_addresses WHERE family=? AND watch_until>?", (family, now))


def all_addresses(family: str) -> list[dict]:
    return db.q("SELECT user_id, address, memo, hd_index FROM deposit_addresses WHERE family=?", (family,))
