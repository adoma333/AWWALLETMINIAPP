"""App releases: Android, Windows and macOS builds, served from /dl/.

GitHub Actions builds and tests the apps and puts them in a GitHub release. This server fetches them itself
(deploy/fetch-apps.sh), checks the checksums, signs the Android app with a key that never leaves this machine and
publishes them. Nothing can be uploaded from outside, and GitHub holds no secret of ours.
"""
import hashlib
import json
import os
import re
import secrets
import subprocess
from base64 import b64decode, b64encode
from pathlib import Path

from . import config, db
from .money import AppError
from .notify import admin_alert
from .security import seal, unseal

DIR = Path(os.getenv("AW_RELEASES_DIR", str(config.DATA_DIR.parent / "releases")))  # public files only (nginx serves /dl/)
FILES = {"zohra-wallet.apk": "android", "zohra-wallet-setup.exe": "windows", "zohra-wallet-mac-arm64.dmg": "mac_arm",
         "zohra-wallet-mac-x64.dmg": "mac_x64"}


def _manifest_path():
    return DIR / "latest.json"


def latest() -> dict:
    try:
        return json.loads(_manifest_path().read_text())
    except (OSError, ValueError):
        return {"version": None, "files": {}}


def _run(cmd: list[str], **env) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, env={**os.environ, **env})
    if r.returncode:
        raise RuntimeError(f"{Path(cmd[0]).name} failed: {(r.stderr or r.stdout)[-400:]}")
    return r.stdout


def sign_apk(apk: Path, work: Path) -> str:
    """Sign with the server's own key (made on the first release) and return the certificate fingerprint."""
    ks, store = keystore(), work / "release.p12"
    try:
        if ks:
            store.touch(mode=0o600)
            store.write_bytes(b64decode(ks["b64"]))
        else:
            ks = {"password": secrets.token_hex(16)}
            _run(["keytool", "-genkeypair", "-keystore", str(store), "-storetype", "PKCS12", "-alias", "zohra", "-keyalg", "RSA", "-keysize", "4096",
                  "-validity", "36500", "-storepass:env", "KS", "-keypass:env", "KS", "-dname", "CN=Zohra Wallet, O=Zohra Wallet"], KS=ks["password"])
            store_keystore(b64encode(store.read_bytes()).decode(), ks["password"])
        _run(["apksigner", "sign", "--ks", str(store), "--ks-key-alias", "zohra", "--ks-pass", "env:KS", str(apk)], KS=ks["password"])
    finally:
        store.unlink(missing_ok=True)
    m = re.search(r"SHA-256 digest: ([0-9a-f]{64})", _run(["apksigner", "verify", "--print-certs", str(apk)]))
    if not m:
        raise RuntimeError("the signed app did not verify")
    return m[1]


def take(folder: str, version: str, notes: str = "") -> dict:
    """Publish the files of a finished build that deploy/fetch-apps.sh put into `folder`."""
    src = Path(folder)
    found = [n for n in FILES if (src / n).is_file()]
    if not found:
        raise RuntimeError("no app files in " + folder)
    if "zohra-wallet.apk" in found:
        print("android signing certificate", sign_apk(src / "zohra-wallet.apk", src))
    DIR.mkdir(parents=True, exist_ok=True)
    for n in found:
        tmp = DIR / (n + ".part")
        tmp.write_bytes((src / n).read_bytes())
        tmp.chmod(0o644)
        tmp.replace(DIR / n)
    return publish(version, notes)


def publish(version: str, notes: str = "") -> dict:
    if not re.fullmatch(r"\d{1,3}\.\d{1,3}\.\d{1,4}", version or ""):
        raise AppError("bad_request")
    m = latest()
    files = m.get("files") or {}
    for name, key in FILES.items():
        p = DIR / name
        if p.exists() and p.stat().st_mtime > (m.get("published_ts") or 0) - 1:
            sha = hashlib.sha256(p.read_bytes()).hexdigest()
            files[key] = {"url": f"/dl/{name}?v={version}", "size": p.stat().st_size, "version": version, "sha256": sha}
    m.update({"version": version, "notes": (notes or "")[:2000], "files": files, "published_at": db.now(), "published_ts": db.now()})
    _manifest_path().write_text(json.dumps(m, indent=2))
    links = "\n".join(f"• {k}: {config.WEBAPP_URL}{v['url']}" for k, v in files.items() if v.get("version") == version)
    admin_alert(f"Zohra Wallet {version} is published\n{links}\nDownload page: {config.WEBAPP_URL}/get/", "info", "release")
    return m


# ───────────── Android signing key (kept server-side, encrypted) ─────────────
def keystore() -> dict | None:
    from .chains.base import state_get

    raw = state_get("release:keystore", "")
    if not raw:
        return None
    return json.loads(unseal(raw))


def store_keystore(b64: str, password: str):
    from .chains.base import state_set

    if keystore():
        raise AppError("bad_state")  # never replace a signing key: Android would refuse the next update
    if not re.fullmatch(r"[A-Za-z0-9+/=\s]{100,20000}", b64 or "") or not re.fullmatch(r"[A-Za-z0-9]{16,64}", password or ""):
        raise AppError("bad_request")
    state_set("release:keystore", seal(json.dumps({"b64": re.sub(r"\s", "", b64), "password": password})))
