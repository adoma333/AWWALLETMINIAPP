"""Operator CLI:  python -m aw.cli <command>

  init-wallet              generate a new 24-word master seed (printed ONCE — write it down offline)
  import-wallet            import an existing 24-word seed (read from stdin)
  hot-wallets              show the hot-wallet (treasury) address of every network family
  balances [--all]         what our addresses really hold on every blockchain (read-only)
  publish-apps DIR VERSION sign and publish the app builds in a folder (used by deploy/fetch-apps.sh)
  add-admin <id> <role>    grant panel access (admin | finance | support | viewer)
  ledger-audit             verify every balance against the journal
  backup <file>            consistent online copy of the database
  seed-catalog             insert default networks/assets/methods (never overwrites edits)
"""
import getpass
import sys

from . import catalog, config, db, keys, ledger, treasury


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 1
    cmd, args = argv[0], argv[1:]
    db.conn()
    if cmd == "init-wallet":
        if keys.has_master():
            print("A master seed already exists — refusing to overwrite it.")
            return 1
        m = keys.generate_mnemonic()
        keys.save_mnemonic(m)
        print("\n================  MASTER RECOVERY PHRASE (24 words)  ================")
        for i, w in enumerate(m.split(), 1):
            print(f"{i:>2}. {w}", end="\n" if i % 4 == 0 else "\t")
        print("=====================================================================")
        print("Write these words on paper and keep them offline. They control ALL funds.")
        print("They will never be shown again by this tool.\n")
        return 0
    if cmd == "import-wallet":
        if keys.has_master():
            print("A master seed already exists — refusing to overwrite it.")
            return 1
        m = sys.stdin.readline().strip() if not sys.stdin.isatty() else getpass.getpass("24 words: ")
        if not keys.validate_mnemonic(m):
            print("Invalid recovery phrase.")
            return 1
        keys.save_mnemonic(m)
        print("Imported.")
        return 0
    if cmd == "publish-apps":
        from . import releases

        m = releases.take(args[0], args[1], " ".join(args[2:]))
        print("published", m["version"], ", ".join(m["files"]))
        return 0
    if cmd == "hot-wallets":
        for fam, addr in treasury.hot_addresses().items():
            print(f"{fam:5} {addr}")
        return 0
    if cmd == "balances":
        from . import onchain

        if not keys.has_master():
            print("No master wallet on this server yet.")
            return 1
        r = onchain.report("--all" in args)
        print(onchain.text(r))
        return 2 if r["unknown"] else 0
    if cmd == "add-admin":
        uid, role = int(args[0]), args[1]
        db.x("INSERT INTO admins(user_id, role, created_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET role=excluded.role", (uid, role, db.now()))
        print("ok")
        return 0
    if cmd == "alert":  # used by deploy/autoheal.sh
        from .notify import admin_alert

        admin_alert(args[0] if args else "", args[1] if len(args) > 1 else "warn", "system")
        return 0
    if cmd == "check-tx":
        from . import deposits
        from .money import AppError

        if len(args) != 2:
            print("usage: aw-wallet check-tx <network> <hash>   (networks: bsc eth polygon arbitrum base avax tron sol btc ltc ton)")
            return 1
        try:
            res = deposits.check_tx(args[0].lower(), args[1])
        except AppError as e:
            print("error:", e.code)
            return 1
        if not res["items"]:
            print("not found — no deposit into a wallet address in this transaction (check the network and the hash)")
            return 1
        for it in res["items"]:
            who = f"user {it['user_id']}" if it["user_id"] else "no owner (address is not one of ours)"
            print(f"{it['status']}: {it['amount']} {it['asset'] or '?'} on {it['network']} → {who}  ({it['confirmations']} confirmations)")
        return 0 if res["status"] == "credited" else 2
    if cmd == "swap-check":  # live price only, nothing is sent
        from . import realswap
        from .money import AppError, D, s

        amount = D(args[0] if args else "20")
        frm, to = (args[1].upper(), args[2].upper()) if len(args) > 2 else ("TON", "LTC")
        try:
            p = realswap.price(frm, to, amount, check_held=False)
        except AppError as e:
            print("not available:", e.code, "(see the log line above)")
            return 1
        print(f"{s(amount)} {frm} ({p['from_network']}) → {s(p['out'])} {to} ({p['to_network']}) on-chain (cost ≈ ${p['cost_usd']:.2f}, ~{p['minutes']} min)")
        return 0
    if cmd == "swap-refund":
        from . import realswap

        ok = bool(args) and realswap.admin_refund(args[0].upper())
        print("refunded" if ok else "not found, or not waiting for you (only a stuck conversion can be refunded)")
        return 0 if ok else 1
    if cmd == "ledger-audit":
        bad = ledger.audit()
        print("OK — ledger consistent" if not bad else bad)
        return 0 if not bad else 2
    if cmd == "backup":
        db.backup(args[0])
        print("backup written:", args[0])
        return 0
    if cmd == "seed-catalog":
        catalog.seed()
        print("ok")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
