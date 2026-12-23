---
name: wallet-security
description: Security checklist for Zohra Wallet. Read before changing sign-in, PIN, admin, uploads, releases, headers, keys or anything that moves coins, and when asked to look for holes. Triggers — ثغرات، حماية، أمان، security.
---
# Security of Zohra Wallet

- **Keys:** the 24 words and all signing keys stay encrypted on the server. Never print, log, commit or ask for them. The Android signing key never leaves the server; GitHub holds no secret.
- **Every money request:** signed-in user → feature switch → PIN/limits → idempotency key → one database transaction with a guarded `UPDATE ... WHERE status=?`. Check `rowcount`.
- **Races:** any "read, decide, write" on a counter, balance or voucher must be one atomic statement. Write a test with threads.
- **Admin:** roles are checked in the handler, not only in the page. Balance additions without real coins: owner only, always alerted.
- **Input:** amounts through `money.D` (no NaN, no negative, precision), addresses through the chain adapter, links through an allow-list.
- **Uploads:** none for app builds. `deploy/fetch-apps.sh` pulls, checks SHA-256, signs, publishes.
- **Browser:** `deploy/headers.conf` must be included in every nginx location (a location with its own `add_header` loses inherited ones).
- **App shells:** only our origin inside the window, camera only for our origin, no Node in the page, no clear-text traffic.
- **Logs and chat alerts:** no tokens, no private data.
- The repository is public: never commit server details, customer data or anything from `.env`.

Look for a hole by trying it: write the failing test first, fix, keep the test.
