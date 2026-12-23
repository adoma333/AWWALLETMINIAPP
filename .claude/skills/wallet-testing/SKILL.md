---
name: wallet-testing
description: How to test and release Zohra Wallet and its Windows, Mac and Android apps. Read before a push, an update of the server, a new app version, or when asked to test everything. Triggers — اختبر، حدّث، APK، ويندوز، ماك، release.
---
# Test and release

1. **Backend:** `cd backend && AW_TESTING=1 python -m pytest -q`. The files are independent, run them side by side.
2. **Screens:** `cd frontend && npm run build`, then the checks in the `wallet-ui` skill.
3. **Push** to the working branch. CI runs the tests, *Web build* makes the ready web files.
4. **Apps:** change `apps/VERSION` only when the shell in `apps/` changed. *Build apps* installs and opens the app on Android 10 and 14, Windows and both Mac types (`apps/test/`). Look at the pictures in the run's artifacts, green alone is not enough.
5. **Server:** back up the database first, try the migration on a copy, run `deploy/update.sh`, then check: services active, `/`, `/get/`, `/admin/`, `/api/health` answer 200, `ledger.audit()` clean, downloads match their SHA-256.
6. **Live money check is read-only:** exchange quotes with `dry=true`, holdings, scan positions, last errors of the worker. Never send coins to test without the owner.

Report plainly: tested / not tested. A real transfer that nobody made is "not tested".
