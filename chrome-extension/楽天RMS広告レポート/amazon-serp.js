// Amazonの検索1ページ目を読んでツールへ送る（リサーチの精査で「似た商品が何個あるか」を見るため）。
// 拡張が「取りに行く」ときだけ開く画面（URLに crk_serp の印）でだけ動く。
// 人がふつうにAmazonを見ているときは何もしない。読むだけで、何も押さない・買わない。
(function () {
  if (!/crk_serp/.test(location.href)) return;

  const DEFAULT_BACKEND = "https://china-import-tool.onrender.com";
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  async function cfgGet() {
    const c = await chrome.storage.local.get(["backend", "token"]);
    return { backend: c.backend || DEFAULT_BACKEND, token: c.token };
  }
  async function ask(cfg, path) {
    const res = await chrome.runtime.sendMessage(
      { type: "ask", backend: cfg.backend, token: cfg.token, path });
    return res && res.ok ? res.data : null;
  }
  async function post(cfg, path, payload) {
    const res = await chrome.runtime.sendMessage(
      { type: "rows", backend: cfg.backend, token: cfg.token, path, payload });
    return res && res.ok ? res.data : null;
  }

  const txt = (el) => (el ? el.textContent.replace(/\s+/g, " ").trim() : "");

  function parse(html) {
    const doc = new DOMParser().parseFromString(html, "text/html");
    const cards = [...doc.querySelectorAll('div[data-component-type="s-search-result"][data-asin]')]
      .filter((c) => c.getAttribute("data-asin"));
    const items = cards.map((c, i) => {
      const img = c.querySelector("img.s-image");
      const title = txt(c.querySelector("h2")) || (img && img.getAttribute("alt")) || "";
      // 広告：「スポンサー」の札、または広告の印のついたカード
      const sponsored = !!(c.querySelector(".puis-sponsored-label-text, .s-sponsored-label-text,"
        + " [aria-label='スポンサー広告'], [data-component-type='sp-sponsored-result']")
        || /AdHolder/.test(c.className) || /スポンサー/.test(txt(c.querySelector(".a-row.a-spacing-micro"))));
      const prime = !!c.querySelector("i.a-icon-prime, [aria-label*='プライム'], [aria-label*='Prime']");
      const starAlt = txt(c.querySelector("i[class*='a-star'] span.a-icon-alt, span.a-icon-alt"));
      const rm = starAlt.match(/([\d.]+)\s*$/) || starAlt.match(/うち\s*([\d.]+)/);
      let reviews = null;
      const rv = c.querySelector("a[href*='customerReviews'] span, span.s-underline-text, [aria-label$='件の評価']");
      if (rv) {
        const m = (rv.getAttribute("aria-label") || txt(rv)).replace(/[,()]/g, "").match(/(\d+(?:\.\d+)?)(万)?/);
        if (m) reviews = Math.round(Number(m[1]) * (m[2] ? 10000 : 1));
      }
      const price = txt(c.querySelector(".a-price:not(.a-text-price) .a-offscreen"));
      return {
        pos: i + 1, asin: c.getAttribute("data-asin"), title: title.slice(0, 160),
        image: img ? img.getAttribute("src") : "", sponsored, prime,
        price, rating: rm ? Number(rm[1]) : null, reviews,
      };
    });
    const total = txt(doc.querySelector("[data-component-type='s-result-info-bar'] h1 span, .s-desktop-toolbar h1 span"));
    return { items, total };
  }

  async function run() {
    const cfg = await cfgGet();
    if (!cfg.token) return;
    const q = await ask(cfg, "/api/amazon-serp/queue");
    for (const kw of (q && q.keywords) || []) {
      try {
        const res = await fetch(`/s?k=${encodeURIComponent(kw)}`,
          { credentials: "same-origin", cache: "no-cache" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const html = await res.text();
        if (/captcha|validateCaptcha/i.test(html) && !/s-search-result/.test(html)) {
          throw new Error("Amazonに確認画面（ロボット確認）を出されました。しばらく待ってからやり直します");
        }
        const { items, total } = parse(html);
        if (!items.length) throw new Error("検索結果が読めませんでした（画面の形が変わったかもしれません）");
        await post(cfg, "/api/amazon-serp/result", { keyword: kw, items, total });
      } catch (e) {
        await post(cfg, "/api/amazon-serp/result", { keyword: kw, items: [], error: String(e).slice(0, 300) });
      }
      await sleep(4000 + Math.random() * 3000);   // 続けて読みすぎない
    }
    chrome.runtime.sendMessage({ type: "serp-finished" }).catch(() => {});
  }

  run();
})();
