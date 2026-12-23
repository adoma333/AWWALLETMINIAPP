---
name: wallet-ui
description: Design rules and checks for the Zohra Wallet screens, landing page and app shells. Read before changing frontend/ or apps/. Triggers — الواجهة، التصميم، الأزرار، الخط، صفحة الهبوط، glass.
---
# Zohra Wallet screens

The owner likes the **glass look: keep it**. Black ground, orange #FF8A00 → #FF5A00, thin light borders, blur only on a few layers per screen.

- No emojis and no default browser buttons: icons come from `components/Icon.jsx`, gifts from `GiftArt`.
- Arabic uses Readex Pro. Layout uses logical properties (`inline-start`), numbers and addresses stay left-to-right.
- Touch targets at least 44 px. Text never under 12 px. Respect `prefers-reduced-motion`.
- Every text exists in all 14 files of `src/locales`; `{name}` placeholders must match English.
- An error tells the person what to do next (`err_<code>` with its params). Never a bare "something went wrong" for a known cause.
- Show network cost and service fee separately, and what arrives.
- P2P, KYC and Earn are off through `config.features`; a hidden feature must also be closed in the API (`guard.feature`).
- Landing page: only claims that are true, live prices, no content that is invisible until scrolled.

## Before saying it is done
Build, then open all pages at 360 px and on desktop, in Arabic and English: no script error, no sideways scrolling, and look at the pictures yourself.
