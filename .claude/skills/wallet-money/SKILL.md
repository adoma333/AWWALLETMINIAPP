---
name: wallet-money
description: How deposits, withdrawals, swaps, fees and balances work in Zohra Wallet and the rules that keep money safe. Read before touching backend/aw/chains, deposits, withdrawals, swap, realswap, treasury, ledger, fees or netcost, or when a deposit, withdrawal or swap is late, refused or wrong. Triggers — السحب، الإيداع، التبديل، الرصيد، الرسوم.
---
# Money in Zohra Wallet

## Rules that are never broken
1. **Never send twice.** `chains.base.NotSent` = certainly nothing left, may be retried. Any other error after broadcast starts = maybe sent: keep the row, look at the chain, never resend. On TON the same seqno may be signed again (one message per seqno).
2. **Credit what arrived**, from the chain, never an estimate. Each event has a unique key; crediting twice is impossible.
3. **Every balance change goes through `ledger`** in one transaction. Never write to `balances` directly. `ledger.audit()` must return no problems.
4. **Never zero or lower a user balance to hide a shortage.** The admin Treasury page shows what is missing ("Coins to add"); the owner adds coins.
5. **No manual approval.** Risky withdrawals get an automatic time hold (`withdrawals._risk`, `release_at`), the user sees a countdown and can cancel.
6. A payout needs real coins: `treasury.covered` first, then the hot wallet (`ready_to_pay`, `pull` from personal addresses).

## Where things are
- Swap: `swap.py` instant only from real stock, else `realswap.py` (NEAR Intents 1Click). It matches tokens by exact contract, never by symbol; rows marked DEPRECATED are skipped.
- The exchange sometimes sets a minimum for one network (seen: $100 from Tron). `price()` tries every wallet that holds the coin, then returns `swap_minimum` with the amount.
- Fee = live network cost × 1.1 + service share (tiers, `fees.py`). Vouchers and VIP lower only the service share. Minimums follow the network cost (`treasury.refresh_gas`).
- Scanners keep a cursor per network and commit it only after the events are stored (`base.cursors`). "Block beyond head" means wait, not skip.

## Limits without paid keys
toncenter 1 request/s; trongrid answers 429 quickly; Bybit refuses this server's country. Slow down, never loop on 429.

## Adding a coin or network
Contract from the issuer's own page, decimals read from the chain, 1Click token present, then tests for deposit, withdrawal and swap, then a read-only check on the server.
