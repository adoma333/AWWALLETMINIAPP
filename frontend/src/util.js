// Recognise what was scanned/pasted: an AW gift/deep link, a payment URI, or a raw address of a known family.
export function detectFamily(a) {
  const s = String(a || '').trim();
  if (/^0x[0-9a-fA-F]{40}$/.test(s)) return 'evm';
  if (/^T[1-9A-HJ-NP-Za-km-z]{33}$/.test(s)) return 'tron';
  if (/^(bc1[02-9ac-hj-np-z]{11,71}|[13][1-9A-HJ-NP-Za-km-z]{25,34})$/i.test(s)) return 'btc';
  if (/^(ltc1[02-9ac-hj-np-z]{11,71}|[LM][1-9A-HJ-NP-Za-km-z]{33})$/.test(s) || /^LTC1[02-9AC-HJ-NP-Z]{11,71}$/.test(s)) return 'ltc';
  if (/^(EQ|UQ|kQ|0Q)[A-Za-z0-9_-]{46}$/.test(s) || /^-?\d:[0-9a-fA-F]{64}$/.test(s)) return 'ton';
  if (/^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(s)) return 'sol';
  return null;
}

export const FAMILY_NETWORKS = { evm: ['bsc', 'eth', 'polygon', 'arbitrum', 'base', 'avax'], tron: ['tron'], btc: ['btc'], ltc: ['ltc'], ton: ['ton'], sol: ['sol'] };

export function parseScan(raw) {
  const s = String(raw || '').trim();
  const gift = s.match(/startapp=g_([A-Za-z0-9]+)/);
  if (gift) return { route: `/gift/${gift[1]}` };
  const req = s.match(/startapp=r_([A-Za-z0-9]+)/);
  if (req) return { route: `/request/${req[1]}` };
  const payme = s.match(/startapp=u_([A-Za-z0-9_]+)/) || s.match(/#\/send\/user\?to=([A-Za-z0-9_]+)/);
  if (payme) return { route: `/send/user?to=${payme[1]}` };
  const tonUri = s.match(/^ton:\/\/transfer\/([^?]+)(\?.*)?$/);
  if (tonUri) {
    const q = new URLSearchParams(tonUri[2] || '');
    return { address: tonUri[1], network: 'ton', memo: q.get('text') || '' };
  }
  const uri = s.match(/^(ethereum|bitcoin|litecoin|tron|solana):([^?@]+)/i);
  if (uri) {
    // bitcoin:/litecoin: invoices carry the exact amount to pay in whole coins (BIP-21)
    const coin = { bitcoin: 'BTC', litecoin: 'LTC' }[uri[1].toLowerCase()];
    const pay = coin && (s.match(/[?&]amount=(\d+(?:\.\d+)?)/) || [])[1];
    return { address: uri[2], family: detectFamily(uri[2]), ...(coin && { asset: coin, network: coin.toLowerCase() }), ...(pay && { amount: pay }) };
  }
  const fam = detectFamily(s);
  if (fam) return { address: s, family: fam };
  const user = s.match(/^@?([A-Za-z0-9_]{5,32})$/);
  if (user) return { route: `/send/user?to=${user[1]}` };
  return null;
}

/** What was typed or pasted in an amount field → "1234.56". Arabic digits count. "1,234" pasted alone can be 1234 or 1.234: left empty, to be typed. */
export function amountText(raw) {
  let s = String(raw ?? '').replace(/[\u0660-\u0669]/g, (c) => c.charCodeAt(0) - 0x660).replace(/[\u06f0-\u06f9]/g, (c) => c.charCodeAt(0) - 0x6f0)
    .replace(/\u066b/g, '.').replace(/[^\d.,]/g, '');
  if (/^[1-9]\d{0,2},\d{3}$/.test(s)) return '';
  if (/^[1-9]\d{0,2}(,\d{3})+(\.\d*)?$/.test(s)) s = s.replace(/,/g, '');
  else if (/^[1-9]\d{0,2}(\.\d{3})+,\d+$/.test(s)) s = s.replace(/\./g, '').replace(',', '.');
  else s = s.replace(/,/g, '.');
  const [i, ...rest] = s.split('.');
  return rest.length ? `${i}.${rest.join('')}` : i;
}
