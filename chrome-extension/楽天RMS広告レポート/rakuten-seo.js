// 楽天の検索順位を、1日1回このPCのChromeから取ってツールへ送る。
// 楽天の検索はRenderなどのデータセンターからだとブロックされるので、自分のPCから見る。
// 拡張が「取りに行く」ときだけ開く画面（URLに crk_seo の印）でだけ動く。
// 人がふつうに楽天で検索しているときは何もしない。
(function () {
  if (!/crk_seo/.test(location.href)) return;

  const DEFAULT_BACKEND = "https://china-import-tool.onrender.com";
  const SHOP_ID = "411150";
  const MAX_PAGES = 2;       // 90位まで
  const WORKERS = 3;         // 同時に見るキーワードの数
  const SEND_EVERY = 20;     // 途中で閉じても、ここまでは残る
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  async function cfgGet() {
    const c = await chrome.storage.local.get(["backend", "token", "pc_id"]);
    return { backend: c.backend || DEFAULT_BACKEND, token: c.token, who: c.pc_id || "" };
  }

  async function post(cfg, path, payload) {
    const res = await chrome.runtime.sendMessage(
      { type: "rows", backend: cfg.backend, token: cfg.token, path, payload });
    return res && res.ok ? res.data : null;
  }

  async function rankOf(keyword) {
    const ranks = [];
    let total = null;
    for (let page = 1; page <= MAX_PAGES; page++) {
      const url = `/search/mall/${encodeURIComponent(keyword)}/` + (page > 1 ? `?p=${page}` : "");
      const res = await fetch(url, { credentials: "omit", cache: "no-cache" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const html = await res.text();
      if (page === 1) {
        const m = html.match(/([\d,]{2,})\s*件/);
        if (m) total = Number(m[1].replace(/,/g, ""));
      }
      const doc = new DOMParser().parseFromString(html, "text/html");
      let cards = doc.querySelectorAll(
        "[data-track-container] .searchresultitem, .dui-card.searchresultitem, div.searchresultitem");
      if (!cards.length) cards = doc.querySelectorAll("[class*='searchresultitem']");
      if (!cards.length) break;
      // 頭に並ぶ広告（cpc）は順位に数えない。ブラウザで見ると広告が5件ほど
      // 先頭に入るので、数えると自然検索の順位より5つ下に出てしまう
      const organic = [...cards].filter(
        (c) => (c.getAttribute("data-card-type") || "item") !== "cpc");
      organic.forEach((card, i) => {
        if (String(card.getAttribute("data-shop-id") || "") === SHOP_ID) {
          ranks.push({ rank: (page - 1) * 45 + i + 1, page,
                       card_type: card.getAttribute("data-card-type") || "item" });
        }
      });
      if (ranks.length || organic.length < 45) break;   // 見つかった／最後のページ
      await sleep(800);
    }
    return { ranks, total };
  }

  async function run() {
    const cfg = await cfgGet();
    if (!cfg.token) return;
    const claim = await post(cfg, `/api/seo/daily-claim?who=${encodeURIComponent(cfg.who)}`, {});
    if (!claim || !claim.go) return;
    const list = claim.keywords || [];
    let pending = [];
    let idx = 0;

    const flush = async () => {
      if (!pending.length) return;
      const batch = pending;
      pending = [];
      const ok = await post(cfg, "/api/seo/rankings/bulk",
                            { checked_at: claim.checked_at, results: batch });
      if (!ok) pending = batch.concat(pending);   // 次の区切りで送り直す
    };

    const worker = async () => {
      while (idx < list.length) {
        const kw = list[idx++];
        const base = { seo_keyword_id: kw.id, keyword: kw.keyword,
                       product_sku: kw.product_sku || null };
        try {
          const r = await rankOf(kw.keyword);
          if (r.ranks.length) {
            for (const x of r.ranks) {
              pending.push(Object.assign({}, base, { rank: x.rank, page: x.page,
                total_items: r.total, card_type: x.card_type }));
            }
          } else {
            pending.push(Object.assign({}, base, { rank: null, page: null,
              total_items: r.total, card_type: null }));
          }
        } catch (e) {
          // 取れなかったものは送らない（次の回に残りとしてもう一度取る）
        }
        if (pending.length >= SEND_EVERY) await flush();
        await sleep(500);
      }
    };
    await Promise.all(Array.from({ length: WORKERS }, worker));
    await flush();
    await post(cfg, `/api/seo/daily-release?who=${encodeURIComponent(cfg.who)}`, {});
  }

  run().catch(() => {}).finally(() => {
    try { chrome.runtime.sendMessage({ type: "seo-finished" }); } catch (e) { /* 閉じられなくても困らない */ }
  });
})();
