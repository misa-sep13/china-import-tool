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
      // 日本のAmazonは a-icon-prime-jp など名前が少し違う。印の名前の一部で探す
      const prime = !!c.querySelector("[class*='a-icon-prime'], [class*='prime-logo'], [class*='s-prime'],"
        + " [aria-label*='プライム'], [aria-label*='Prime'], [aria-label*='prime'], img[alt*='prime'], img[alt*='Prime']");
      const starAlt = txt(c.querySelector("i[class*='a-star'] span.a-icon-alt, span.a-icon-alt"));
      const rm = starAlt.match(/([\d.]+)\s*$/) || starAlt.match(/うち\s*([\d.]+)/);
      let reviews = null;
      const rv = c.querySelector("a[href*='customerReviews'] span, span.s-underline-text, [aria-label$='件の評価']");
      if (rv) {
        const m = (rv.getAttribute("aria-label") || txt(rv)).replace(/[,()]/g, "").match(/(\d+(?:\.\d+)?)(万)?/);
        if (m) reviews = Math.round(Number(m[1]) * (m[2] ? 10000 : 1));
      }
      const price = txt(c.querySelector(".a-price:not(.a-text-price) .a-offscreen"));
      // お届けの案内（「明日 12月9日 にお届け」など）。検索画面にはprimeの印が
      // 出ないことがあるので、primeかどうかはこの文から判断する
      const dl = c.querySelector("[data-cy='delivery-recipe'], .udm-primary-delivery-message, .s-align-children-center");
      const delivery = txt(dl).slice(0, 120);
      return {
        pos: i + 1, asin: c.getAttribute("data-asin"), title: title.slice(0, 160),
        image: img ? img.getAttribute("src") : "", sponsored, prime,
        price, rating: rm ? Number(rm[1]) : null, reviews, delivery,
      };
    });
    const total = txt(doc.querySelector("[data-component-type='s-result-info-bar'] h1 span, .s-desktop-toolbar h1 span"));
    return { items, total };
  }

  // 印つきの検索ページ（/s?k=…&crk_serp=1）を表示し終えてから、その画面をそのまま読む。
  // 元データだけを取ると、あとから出てくる広告やprimeの印が入らないため
  function kwOf(url) {
    try { return new URL(url).searchParams.get("k") || ""; } catch (e) { return ""; }
  }
  function nextUrl(kw) {
    return `/s?k=${encodeURIComponent(kw)}&crk_serp=1`;
  }

  // 広告・primeの見分けを確かめるための手がかり（最初の数件だけ）
  function hints(c) {
    const cls = new Set();
    c.querySelectorAll("[class]").forEach((e) => {
      String(e.className || "").split(/\s+/).forEach((x) => {
        if (/prime|sponsor|adholder|puis-label|ad-/i.test(x)) cls.add(x);
      });
    });
    const labels = [...c.querySelectorAll("[aria-label]")].map((e) => e.getAttribute("aria-label"))
      .filter((x) => /prime|プライム|スポンサー|広告/i.test(x)).slice(0, 5);
    return { card: String(c.className || "").slice(0, 200), cls: [...cls].slice(0, 15), labels };
  }

  async function run() {
    const cfg = await cfgGet();
    if (!cfg.token) return;
    const here = kwOf(location.href);
    if (here && location.pathname === "/s") {
      await sleep(3500);   // あとから出てくる部分を待つ
      window.scrollTo(0, document.body.scrollHeight);
      await sleep(1500);
      try {
        const html = document.documentElement.outerHTML;
        if (/validateCaptcha/i.test(html) && !document.querySelector('[data-component-type="s-search-result"]')) {
          throw new Error("Amazonに確認画面（ロボット確認）を出されました。しばらく待ってからやり直します");
        }
        const { items, total } = parse(html);
        if (!items.length) throw new Error("検索結果が読めませんでした（画面の形が変わったかもしれません）");
        const cards = [...document.querySelectorAll('div[data-component-type="s-search-result"][data-asin]')]
          .filter((c) => c.getAttribute("data-asin"));
        const debug = cards.slice(0, 6).map(hints);
        debug.forEach((h, i) => { if (items[i]) items[i].hints = h; });
        await post(cfg, "/api/amazon-serp/result", { keyword: here, items, total, debug });
      } catch (e) {
        await post(cfg, "/api/amazon-serp/result", { keyword: here, items: [], error: String(e).slice(0, 300) });
      }
    }
    // 次のキーワードへ。無ければおしまい
    const q = await ask(cfg, "/api/amazon-serp/queue");
    const next = ((q && q.keywords) || []).find((k) => k !== here);
    if (next) {
      await sleep(4000 + Math.random() * 3000);   // 続けて読みすぎない
      location.href = nextUrl(next);
      return;
    }
    chrome.runtime.sendMessage({ type: "serp-finished" }).catch(() => {});
  }

  run();
})();
