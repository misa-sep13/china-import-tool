// Amazonの検索1ページ目を読んでツールへ送る（リサーチの精査で「似た商品が何個あるか」を見るため）。
// 「dp:ASIN」を頼まれたときは、その商品ページのレビュー（上位・低評価・お客様のご意見）を読む。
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
      // 「過去1か月で100点以上購入されました」。月の販売数の目安（無ければnull）
      let bought = null;
      const bm = txt(c).match(/過去1か月で\s*([\d,.]+)\s*(万|千)?\s*点以上購入/);
      if (bm) bought = Math.round(Number(bm[1].replace(/,/g, "")) * (bm[2] === "万" ? 10000 : bm[2] === "千" ? 1000 : 1));
      return {
        pos: i + 1, asin: c.getAttribute("data-asin"), title: title.slice(0, 160),
        image: img ? img.getAttribute("src") : "", sponsored, prime,
        price, rating: rm ? Number(rm[1]) : null, reviews, delivery, bought,
      };
    });
    const total = txt(doc.querySelector("[data-component-type='s-result-info-bar'] h1 span, .s-desktop-toolbar h1 span"));
    return { items, total };
  }

  // 印つきの検索ページ（/s?k=…&crk_serp=1）を表示し終えてから、その画面をそのまま読む。
  // 元データだけを取ると、あとから出てくる広告やprimeの印が入らないため
  // 「dp:ASIN」はレビューの読み取り（商品ページ）。それ以外は検索キーワード
  function kwOf(url) {
    try {
      const u = new URL(url);
      const dp = u.searchParams.get("crk_dp");
      if (dp) return "dp:" + dp;
      return u.searchParams.get("k") || "";
    } catch (e) { return ""; }
  }
  function nextUrl(kw) {
    if (kw.startsWith("dp:")) {
      const asin = kw.slice(3).replace(/[^A-Z0-9]/gi, "");
      return `/dp/${asin}?crk_serp=1&crk_dp=${asin}`;
    }
    return `/s?k=${encodeURIComponent(kw)}&crk_serp=1`;
  }

  // ---- レビュー（ライバル品の商品ページ） ----
  function starOf(el) {
    if (!el) return null;
    const parts = [txt(el), el.getAttribute("aria-label") || ""];
    el.querySelectorAll("[aria-label], .a-icon-alt").forEach((e) => parts.push(e.getAttribute("aria-label") || txt(e)));
    for (const t of parts) {
      const m = t.match(/(?:うち|中)\s*([\d.]+)/) || t.match(/([\d.]+)\s*out of/);
      if (m) return Number(m[1]);
    }
    return null;
  }
  // 部品名が分からないときの逃げ道：題名以外でいちばん長い文のかたまりを本文とみなす
  function longestText(r, title) {
    let best = "";
    r.querySelectorAll("[lang], p, span, div").forEach((e) => {
      if (e.querySelector("div, p")) return;
      const t = txt(e);
      if (t.length > best.length && t !== title && !/レビュー済み|役に立った|報告する|double tap/.test(t)) best = t;
    });
    return best.replace(/続きを読む(表示を減らす)?$/, "").trim();
  }
  function readReviews(root, critical) {
    let nodes = [...root.querySelectorAll('[data-hook="review"]')];
    if (!nodes.length) nodes = [...root.querySelectorAll('[id^="arp-review-"]')];   // 全レビューのページ（新しい形）
    return nodes.map((r) => {
      const star = starOf(r.querySelector('[data-hook="review-star-rating"],'
        + ' [data-hook="cmps-review-star-rating"], i[class*="a-star"], .arp-stars'));
      let title = txt(r.querySelector('[data-hook="review-title"], [data-hook="reviewTitle"], h5, .review-title'))
        .replace(/[\d.]+\s*つ星の(?:うち|中)\s*[\d.]+つ?/g, "").trim();
      const body = txt(r.querySelector('[data-hook="reviewRichContentContainer"], [data-hook="review-body"],'
        + ' [data-hook="reviewText"]'))
        .replace(/^.*?double tap to read brief content\./, "")
        .replace(/続きを読む(表示を減らす)?$/, "").trim() || longestText(r, title);
      return {
        star, title: title.slice(0, 120), body: body.slice(0, 700),
        date: txt(r.querySelector('[data-hook="review-date"]')).slice(0, 60),
        verified: !!r.querySelector('[data-hook="avp-badge"], [data-hook="avp-badge-linkless"]'),
        helpful: txt(r.querySelector('[data-hook="helpful-vote-statement"]')).slice(0, 40),
        critical: !!critical,
      };
    }).filter((x) => x.body || x.title);
  }
  function readSummary(doc) {
    // 「お客様のご意見」（Amazonがレビューから作った要約）
    const sel = ['#product-summary', '[data-hook="cr-insights-widget-summary"]',
      '[data-hook="cr-product-insights-cards"]', '#cr-product-insights-cards'];
    for (const q of sel) {
      const el = doc.querySelector(q);
      if (!el) continue;
      const c = el.cloneNode(true);
      c.querySelectorAll("script, style, noscript").forEach((x) => x.remove());
      const t = txt(c);
      if (t) return t.slice(0, 1200);
    }
    const h = [...doc.querySelectorAll("h2, h3, h4")].find((e) => /お客様のご意見|お客様の声/.test(e.textContent || ""));
    if (h) {
      const box = h.closest("div[id], div[data-hook]") || h.parentElement;
      const c = box.cloneNode(true);
      c.querySelectorAll("script, style, noscript").forEach((x) => x.remove());
      const t = txt(c);
      if (t && !/グローバルレーティング/.test(t)) return t.slice(0, 1200);
    }
    return "";
  }
  function readHistogram(doc) {
    const out = {};
    doc.querySelectorAll('#histogramTable [aria-label], #histogramTable tr, #histogramTable li,'
      + ' #reviewsMedley [aria-label], #averageCustomerReviewsAnchor [aria-label]').forEach((e) => {
      const t = (e.getAttribute("aria-label") || txt(e));
      const m = t.match(/([1-5])\s*つ星.*?(\d+)\s*[%％]/) || t.match(/星\s*([1-5]).*?(\d+)\s*[%％]/)
        || t.match(/^\s*([1-5])\D{0,12}?(\d{1,3})\s*[%％]/);
      if (m && !(m[1] in out)) out[m[1]] = Number(m[2]);
    });
    return out;
  }
  // 商品名の下の「過去1か月で○点以上購入」。関連商品の欄にも同じ文が出るので、
  // この商品の欄だけを見る。出ていなければ null
  function readBought(doc) {
    for (const e of doc.querySelectorAll('#socialProofingAsinFaceout_feature_div, [id^="social-proofing-faceout"]')) {
      const m = txt(e).match(/過去\s*1\s*か月で\s*([\d,.]+)\s*(万|千)?\s*点以上購入/);
      if (m) return Math.round(Number(m[1].replace(/,/g, "")) * (m[2] === "万" ? 10000 : m[2] === "千" ? 1000 : 1));
    }
    return null;
  }
  async function readDp(asin) {
    await sleep(3000);
    // レビュー欄は下の方で後から出てくるので、少しずつ下へ
    for (let i = 1; i <= 6; i++) { window.scrollTo(0, document.body.scrollHeight * i / 6); await sleep(700); }
    await sleep(1500);
    if (/validateCaptcha/i.test(document.documentElement.outerHTML) && !document.querySelector("#productTitle")) {
      throw new Error("Amazonに確認画面（ロボット確認）を出されました。しばらく待ってからやり直します");
    }
    const meta = {
      title: txt(document.querySelector("#productTitle")).slice(0, 200),
      rating: starOf(document.querySelector('[data-hook="rating-out-of-text"], #acrPopover .a-icon-alt')),
      count: txt(document.querySelector('[data-hook="total-review-count"], #acrCustomerReviewText')).slice(0, 40),
      histogram: readHistogram(document),
      summary: readSummary(document),
      critical_note: "",
      bought: readBought(document), bought_checked: true,
    };
    let items = readReviews(document, false);
    // 画面の形を確かめる手がかり（レビュー関係の部品名だけ）
    const hooks = new Set(), ids = new Set();
    document.querySelectorAll("[data-hook]").forEach((e) => hooks.add(e.getAttribute("data-hook")));
    document.querySelectorAll("[id]").forEach((e) => {
      if (/review|cr-|histogram|summary|insight|customer/i.test(e.id)) ids.add(e.id);
    });
    meta.dom = { hooks: [...hooks].slice(0, 120), ids: [...ids].slice(0, 80) };
    meta.dom.pct = [...document.querySelectorAll("#reviewsMedley [aria-label], #averageCustomerReviewsAnchor [aria-label]")]
      .map((e) => e.getAttribute("aria-label")).filter((x) => /[%％]/.test(x)).slice(0, 10);
    const r1 = document.querySelector('[data-hook="review"]');
    if (r1) {
      const c = r1.cloneNode(true);
      c.querySelectorAll("script, style, noscript, img, svg").forEach((x) => x.remove());
      meta.dom.sample = c.outerHTML.replace(/<!--.*?-->/g, "").replace(/\s+/g, " ").slice(0, 4000);
    }
    // 低評価（星1〜3）のページ。ログインしていないと読めない（そのときは上位レビューだけ）
    try {
      const res = await fetch(`/product-reviews/${asin}/?filterByStar=critical&reviewerType=all_reviews&sortBy=helpful`,
        { credentials: "include" });
      const html = await res.text();
      const doc = new DOMParser().parseFromString(html, "text/html");
      const crit = readReviews(doc, true);
      meta.dom.crit = { url: res.url.slice(0, 120), len: html.length, n: crit.length,
        hooks: doc.querySelectorAll("[data-hook]").length,
        title: txt(doc.querySelector("title")).slice(0, 100),
        text: (() => {
          if (!doc.body) return "";
          const c = doc.body.cloneNode(true);
          c.querySelectorAll("script, style, noscript").forEach((x) => x.remove());
          return c.textContent.replace(/\s+/g, " ").slice(0, 400);
        })(),
        sample: (() => {
          const a = doc.querySelector('[id^="arp-review-"]');
          if (!a) return "";
          const c = a.cloneNode(true);
          c.querySelectorAll("script, style, noscript, img, svg").forEach((x) => x.remove());
          return c.outerHTML.replace(/<!--.*?-->/g, "").replace(/\s+/g, " ").slice(0, 3000);
        })(),
        ids: [...doc.querySelectorAll("[id]")].map((e) => e.id).filter((x) => /review|cr-|filter|sign/i.test(x)).slice(0, 40) };
      if (crit.length) {
        const seen = new Set(items.map((x) => x.body.slice(0, 60)));
        crit.forEach((x) => { if (!seen.has(x.body.slice(0, 60))) items.push(x); });
        if (!Object.keys(meta.histogram).length) meta.histogram = readHistogram(doc);
      } else if (/\/ap\/signin/.test(res.url) || doc.querySelector("#ap_email, form[name='signIn']")) {
        meta.critical_note = "低評価ページはAmazonのログインが要るため読めませんでした";
      } else {
        meta.critical_note = "低評価のレビューは見つかりませんでした";
      }
    } catch (e) {
      meta.critical_note = "低評価ページを読めませんでした";
    }
    return { items: items.slice(0, 30), meta };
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
    if (here.startsWith("dp:") && /^\/(.*\/)?dp\//.test(location.pathname)) {
      let got = null;
      try {
        const { items, meta } = got = await readDp(here.slice(3));
        if (!items.length && !meta.summary) {
          throw new Error("レビューが読めませんでした（レビューが無いか、画面の形が変わったかもしれません）");
        }
        await post(cfg, "/api/amazon-serp/result", { keyword: here, items, total: meta.count, debug: [meta] });
      } catch (e) {
        // レビューが無い商品でも、月間販売個数は送る
        await post(cfg, "/api/amazon-serp/result", { keyword: here, items: [], error: String(e).slice(0, 300),
          debug: got && got.meta.title ? [got.meta] : null });
      }
    } else if (here && location.pathname === "/s") {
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
