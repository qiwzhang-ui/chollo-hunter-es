// web/api/product-price.mjs
// Vercel Serverless Function: 校验本人 Supabase 登录态后调用 SerpApi Google Shopping (ES)

const USED_WORDS = ['reacondicionado', 'segunda mano', 'seminuevo', 'refurbished', 'usado'];

function cleanUrl(u) {
  const s = String(u || '').trim();
  return /^https?:\/\//i.test(s) ? s : '';
}

function parseBody(body) {
  if (!body) return {};
  if (typeof body === 'string') {
    try { return JSON.parse(body); } catch { return {}; }
  }
  return body;
}

export default async function handler(req, res) {
  if (req.method !== 'POST') {
    return res.status(405).json({ ok: false, error: '仅支持 POST 请求' });
  }

  const sbUrl = (process.env.SUPABASE_URL || '').replace(/\/+$/, '');
  const sbAnon = process.env.SUPABASE_ANON_KEY || '';
  const serpKey = process.env.SERPAPI_API_KEY || '';
  const ownerEmail = (process.env.OWNER_EMAIL || '').trim().toLowerCase();

  const missing = [];
  if (!sbUrl) missing.push('SUPABASE_URL');
  if (!sbAnon) missing.push('SUPABASE_ANON_KEY');
  if (!serpKey) missing.push('SERPAPI_API_KEY');
  if (!ownerEmail) missing.push('OWNER_EMAIL');
  if (missing.length) {
    return res.status(500).json({ ok: false, error: `Vercel 缺少环境变量: ${missing.join(', ')}` });
  }

  // 1. 校验 Supabase 登录令牌与本人邮箱，防止外人盗刷 SerpApi 额度
  const authHeader = req.headers.authorization || '';
  if (!authHeader.startsWith('Bearer ')) {
    return res.status(401).json({ ok: false, error: '未登录，请重新登录监控台' });
  }

  try {
    const userRes = await fetch(`${sbUrl}/auth/v1/user`, {
      headers: { apikey: sbAnon, Authorization: authHeader },
    });
    if (!userRes.ok) {
      return res.status(401).json({ ok: false, error: '登录状态已失效，请重新登录' });
    }
    const user = await userRes.json();
    const userEmail = String(user?.email || '').trim().toLowerCase();
    if (!userEmail || userEmail !== ownerEmail) {
      return res.status(403).json({ ok: false, error: '无权调用查价接口（邮箱不匹配）' });
    }
  } catch (err) {
    return res.status(502).json({ ok: false, error: `校验登录态失败: ${err.message}` });
  }

  // 2. 构建搜索词并调用 SerpApi Google Shopping (西班牙区)
  const body = parseBody(req.body);
  const productId = body.product_id;
  const keywords = Array.isArray(body.keywords)
    ? body.keywords.map(k => String(k || '').trim().toLowerCase()).filter(Boolean)
    : [];
  const excludes = Array.isArray(body.exclude_keywords)
    ? body.exclude_keywords.map(k => String(k || '').trim().toLowerCase()).filter(Boolean)
    : [];
  const targetPrice = Number(body.target_price) || 0;
  const query = String(body.name || '').trim() || keywords.join(' ');

  if (!query) {
    return res.status(400).json({ ok: false, error: '商品名称或关键词为空，无法搜索' });
  }

  const params = new URLSearchParams({
    engine: 'google_shopping',
    q: query,
    gl: 'es',
    hl: 'es',
    direct_link: 'true',
    api_key: serpKey,
  });

  let raw = [];
  try {
    const serpRes = await fetch(`https://serpapi.com/search.json?${params.toString()}`);
    const data = await serpRes.json();
    if (!serpRes.ok || data.error) {
      return res.status(502).json({ ok: false, error: `SerpApi 报错: ${data.error || serpRes.status}` });
    }
    raw = Array.isArray(data.shopping_results) ? data.shopping_results : [];
  } catch (err) {
    return res.status(502).json({ ok: false, error: `请求 SerpApi 失败: ${err.message}` });
  }

  // 3. 过滤配件词与二手/翻新，再按价格升序取前 3 家最低报价
  const queryLower = query.toLowerCase();
  const allowUsed = USED_WORDS.some(w => queryLower.includes(w) || keywords.some(k => k.includes(w)));

  const parsed = raw
    .map(item => {
      const price = Number(item.extracted_price);
      const title = String(item.title || '').trim();
      const titleLower = title.toLowerCase();
      return {
        title,
        titleLower,
        price,
        merchant: String(item.source || '未知商家').trim(),
        url: cleanUrl(item.link || item.product_link),
        delivery: String(item.delivery || '').trim(),
        isUsed: Boolean(item.second_hand_condition) || USED_WORDS.some(w => titleLower.includes(w)),
        kwHits: keywords.filter(k => titleLower.includes(k)).length,
      };
    })
    .filter(it => Number.isFinite(it.price) && it.price > 0)
    .filter(it => !excludes.some(ex => it.titleLower.includes(ex)))
    .filter(it => allowUsed || !it.isUsed);

  let pool = parsed;
  if (keywords.length > 0) {
    const fullMatch = pool.filter(it => it.kwHits === keywords.length);
    const anyMatch = pool.filter(it => it.kwHits >= 1);
    if (fullMatch.length) pool = fullMatch;
    else if (anyMatch.length) pool = anyMatch;
  }

  // 目标价 >= 40 欧元时，尽量过滤掉低于目标价 25% 的壳膜/配件噪音
  if (targetPrice >= 40) {
    const realistic = pool.filter(it => it.price >= targetPrice * 0.25);
    if (realistic.length) pool = realistic;
  }

  pool.sort((a, b) => a.price - b.price);

  const seen = new Set();
  const topOffers = [];
  for (const it of pool) {
    const key = `${it.merchant.toLowerCase()}|${it.price.toFixed(2)}`;
    if (seen.has(key)) continue;
    seen.add(key);
    topOffers.push({
      title: it.title,
      price: Math.round(it.price * 100) / 100,
      merchant: it.merchant,
      url: it.url,
      delivery: it.delivery,
    });
    if (topOffers.length >= 3) break;
  }

  const lowest = topOffers[0] || null;
  const checkedAt = new Date().toISOString();

  // 4. 用用户本人的令牌写回 watch_products（无需把 service_role 放进 Vercel）
  let saved = false;
  let saveError = '';
  if (productId !== undefined && productId !== null && String(productId) !== '') {
    try {
      const patchRes = await fetch(
        `${sbUrl}/rest/v1/watch_products?id=eq.${encodeURIComponent(String(productId))}`,
        {
          method: 'PATCH',
          headers: {
            apikey: sbAnon,
            Authorization: authHeader,
            'Content-Type': 'application/json',
            Prefer: 'return=representation',
          },
          body: JSON.stringify({
            latest_price: lowest ? lowest.price : null,
            latest_title: lowest ? lowest.title : null,
            latest_merchant: lowest ? lowest.merchant : null,
            latest_url: lowest ? lowest.url : null,
            latest_offers: topOffers,
            latest_checked_at: checkedAt,
          }),
        }
      );
      if (patchRes.ok) {
        const rows = await patchRes.json();
        saved = Array.isArray(rows) && rows.length > 0;
        if (!saved) saveError = '未匹配到商品记录或 RLS 拒绝更新';
      } else {
        saveError = `写回数据库失败 (${patchRes.status})`;
      }
    } catch (err) {
      saveError = err.message;
    }
  }

  return res.status(200).json({
    ok: true,
    query,
    lowest,
    offers: topOffers,
    checked_at: checkedAt,
    total_candidates: raw.length,
    saved,
    save_error: saveError || undefined,
    message: lowest ? undefined : '未找到匹配报价，建议把商品名称写得更具体（品牌+型号）并减少限制词',
  });
}
