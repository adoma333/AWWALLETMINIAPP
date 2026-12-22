"""Address validation / normalisation per chain family (checksums verified, never just regex)."""
from .money import AppError


def _evm(addr: str) -> str:
    from eth_utils import is_address, is_checksum_address, to_checksum_address

    a = addr.strip()
    if not is_address(a):
        raise AppError("bad_address")
    body = a[2:]
    if body != body.lower() and body != body.upper() and not is_checksum_address(a):
        raise AppError("bad_address_checksum")
    return to_checksum_address(a)


def _tron(addr: str) -> str:
    from bip_utils import Base58Decoder

    a = addr.strip()
    try:
        raw = Base58Decoder.CheckDecode(a)
    except Exception:
        raise AppError("bad_address")
    if len(raw) != 21 or raw[0] != 0x41:
        raise AppError("bad_address")
    return a


def _sol(addr: str) -> str:
    from bip_utils import Base58Decoder

    a = addr.strip()
    try:
        raw = Base58Decoder.Decode(a)
    except Exception:
        raise AppError("bad_address")
    if len(raw) != 32:
        raise AppError("bad_address")
    return a


# bech32 prefix, P2PKH version byte, P2SH version byte. Litecoin's old "3…" P2SH form is refused on purpose: it cannot be
# told apart from a Bitcoin address (the modern form of the same address starts with M).
UTXO_PARAMS = {"btc": ("bc", 0x00, 0x05), "ltc": ("ltc", 0x30, 0x32)}


def btc_script(addr: str) -> bytes:
    return utxo_script("btc", addr)


def utxo_script(kind: str, addr: str) -> bytes:
    """scriptPubKey for any mainnet Bitcoin / Litecoin address type."""
    from bip_utils import Base58Decoder, SegwitBech32Decoder

    hrp, p2pkh, p2sh = UTXO_PARAMS[kind]
    a = addr.strip()
    low = a.lower()
    if low.startswith(hrp + "1"):
        try:
            ver, prog = SegwitBech32Decoder.Decode(hrp, low)
        except Exception:
            raise AppError("bad_address")
        if ver == 0 and len(prog) in (20, 32):
            return bytes([0x00, len(prog)]) + prog
        if ver == 1 and len(prog) == 32:
            return bytes([0x51, 0x20]) + prog
        raise AppError("bad_address")
    try:
        raw = Base58Decoder.CheckDecode(a)
    except Exception:
        raise AppError("bad_address")
    if len(raw) != 21:
        raise AppError("bad_address")
    if raw[0] == p2pkh:
        return bytes([0x76, 0xA9, 0x14]) + raw[1:] + bytes([0x88, 0xAC])
    if raw[0] == p2sh:
        return bytes([0xA9, 0x14]) + raw[1:] + bytes([0x87])
    raise AppError("bad_address")


def _utxo(kind: str, addr: str) -> str:
    utxo_script(kind, addr)
    a = addr.strip()
    return a.lower() if a.lower().startswith(UTXO_PARAMS[kind][0] + "1") else a


def _ton(addr: str) -> str:
    from tonsdk.utils import Address

    a = addr.strip()
    try:
        parsed = Address(a)
    except Exception:
        raise AppError("bad_address")
    if parsed.wc not in (0, -1):
        raise AppError("bad_address")
    # keep the user's bounceable flag; normalise to url-safe user-friendly form
    bounceable = not a.startswith(("UQ", "0Q", "kQ")) if len(a) == 48 else True
    return parsed.to_string(True, True, bounceable)


VALIDATORS = {"evm": _evm, "tron": _tron, "sol": _sol, "btc": lambda a: _utxo("btc", a), "ltc": lambda a: _utxo("ltc", a), "ton": _ton}


def normalize(family: str, addr: str) -> str:
    if not isinstance(addr, str) or not addr.strip() or len(addr) > 128:
        raise AppError("bad_address")
    fn = VALIDATORS.get(family)
    if not fn:
        raise AppError("bad_network")
    return fn(addr)


def is_valid(family: str, addr: str) -> bool:
    try:
        normalize(family, addr)
        return True
    except AppError:
        return False


def same(family: str, a: str, b: str) -> bool:
    try:
        if family == "ton":
            from tonsdk.utils import Address

            return Address(a).to_string(False) == Address(b).to_string(False)
        return normalize(family, a).lower() == normalize(family, b).lower() if family == "evm" else normalize(family, a) == normalize(family, b)
    except AppError:
        return False
