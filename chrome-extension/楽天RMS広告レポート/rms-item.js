// 楽天RMSの商品名に、クーポンの期間だけ【4日20時〜○%OFFクーポン】を付け、終わったら戻す。
// 期間限定の値下げ（売価そのものを下げて、終わったら戻す）も同じやり方でやる。
//
// RMSの商品APIがまだ使えないので、商品編集の画面が使っているのと同じ口を呼ぶ。
//   ・読む … GET /shops/{店舗}/sku-items/{商品管理番号}
//   ・書く … PUT /shops/{店舗}/sku-items/{商品管理番号}/partial（一覧の一括編集と同じ）
// 書いたあとにもう一度読んで、本当に変わったかを確かめてからツールへ報告する。
// 何をやるかはツールが決める（/api/rakuten/growth/title-queue）。ここは言われたものだけやる。
(function () {
  const DEFAULT_BACKEND = "https://china-import-tool.onrender.com";
  const m = location.pathname.match(/\/rms-sku\/shops\/(\d+)\//);
  if (!m) return;
  const SHOP = m[1];
  const MAX_BYTES = 255;   // 楽天の商品名は全角127文字（255バイト）まで
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  const bytes = (s) => [...s].reduce((n, c) => n + (c.charCodeAt(0) < 128 ? 1 : 2), 0);

  // 頭に付けて長すぎたら、元の商品名の後ろの言葉から削る（頭の大事な言葉は残す）
  function fit(prefix, title) {
    let words = title.split(/([ 　])/);
    let out = prefix + title;
    while (bytes(out) > MAX_BYTES && words.length > 1) {
      words = words.slice(0, -2);
      out = prefix + words.join("").trim();
    }
    if (bytes(out) > MAX_BYTES) {
      let t = title;
      while (t && bytes(prefix + t) > MAX_BYTES) t = t.slice(0, -1);
      out = prefix + t;
    }
    return out;
  }

  async function ask(path, body) {
    const cfg = await chrome.storage.local.get(["backend", "token"]);
    if (!cfg.token) return null;
    const res = await chrome.runtime.sendMessage(body
      ? { type: "rows", backend: cfg.backend || DEFAULT_BACKEND, token: cfg.token,
          path, payload: body }
      : { type: "ask", backend: cfg.backend || DEFAULT_BACKEND, token: cfg.token, path });
    return res && res.ok ? res.data : null;
  }

  async function readItem(mn) {
    const res = await fetch(`/shops/${SHOP}/sku-items/${encodeURIComponent(mn)}`, {
      credentials: "same-origin", headers: { Accept: "application/json" }, cache: "no-cache" });
    if (!res.ok) throw new Error(`読めません HTTP ${res.status}`);
    const j = await res.json();
    if (!j.skuItem) throw new Error("商品の形が違います");
    return j.skuItem;
  }

  // 読んだものをそのまま返して、変えたいところだけ差し替えて送る。
  // 項目を抜いて送ると抜いたぶんが消えるので、必ず全部入れたまま送る。
  async function save(mn, item, change) {
    const body = JSON.parse(JSON.stringify(item));
    change(body);
    const res = await fetch(`/shops/${SHOP}/sku-items/${encodeURIComponent(mn)}/partial`, {
      method: "PUT", credentials: "same-origin", cache: "no-cache",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!res.ok) {
      const t = await res.text().catch(() => "");
      throw new Error(`保存できません HTTP ${res.status} ${t.slice(0, 200)}`);
    }
    return await readItem(mn);
  }

  async function writeTitle(mn, item, title) {
    const after = await save(mn, item, (b) => {
      b.itemBasicInfo.title = Object.assign({}, b.itemBasicInfo.title,
                                            { fieldValue: title });
    });
    const now = after.itemBasicInfo.title.fieldValue || "";
    if (now !== title) throw new Error("保存したはずが、商品名が変わっていません");
  }

  // 売価は SKU ごと。{SKU管理番号: 売価} を渡したものだけ書き換える
  function prices(item) {
    const out = {};
    for (const v of (item.itemPriceInfo || {}).itemPriceInfoVariants || []) {
      const sku = (v.skuManageNumber && v.skuManageNumber.fieldValue) || v.skuManageNumber;
      const p = v.standardPrice && v.standardPrice.fieldValue;
      if (sku && p != null) out[String(sku)] = Number(p);
    }
    return out;
  }

  async function writePrices(mn, item, want) {
    const after = await save(mn, item, (b) => {
      for (const v of b.itemPriceInfo.itemPriceInfoVariants) {
        const sku = String((v.skuManageNumber && v.skuManageNumber.fieldValue)
                           || v.skuManageNumber);
        if (want[sku] != null) {
          v.standardPrice = Object.assign({}, v.standardPrice,
                                          { fieldValue: String(want[sku]) });
        }
      }
    });
    const now = prices(after);
    for (const sku of Object.keys(want)) {
      if (Number(now[sku]) !== Number(want[sku])) {
        throw new Error(`保存したはずが、${sku} の売価が ${now[sku]} のままです`);
      }
    }
  }

  // 値下げを当てる・戻す。元の売価と商品名はツールに控えてもらう
  async function doSale(job) {
    const item = await readItem(job.manage_number);
    const now = prices(item);
    const cur = (item.itemBasicInfo.title || {}).fieldValue || "";

    if (job.action === "apply") {
      const want = {};
      for (const sku of Object.keys(now)) {
        if (job.new_price == null) break;
        if (job.only_price == null || Number(now[sku]) === Number(job.only_price)) {
          want[sku] = Number(job.new_price);
        }
      }
      if (job.new_price != null && !Object.keys(want).length) {
        throw new Error(`売価${job.only_price}円のSKUがありません（いま：`
                        + JSON.stringify(now) + "）");
      }
      const was = {};
      for (const sku of Object.keys(want)) was[sku] = now[sku];
      if (Object.keys(want).length) await writePrices(job.manage_number, item, want);

      let applied = cur;
      if (job.prefix && !cur.startsWith(job.prefix)) {
        applied = fit(job.prefix, cur);
        await writeTitle(job.manage_number, await readItem(job.manage_number), applied);
      }
      return { prices: was, original: cur, applied };
    }

    // 戻す：控えてある売価を書き戻し、商品名の印を外す
    const want = {};
    for (const sku of Object.keys(job.prices || {})) {
      if (now[sku] != null) want[sku] = Number(job.prices[sku]);
    }
    if (Object.keys(want).length) await writePrices(job.manage_number, item, want);

    let next = null;
    if (cur === job.applied && job.original) next = job.original;
    else if (job.prefix && cur.startsWith(job.prefix)) next = cur.slice(job.prefix.length);
    if (next !== null && next !== cur) {
      await writeTitle(job.manage_number, await readItem(job.manage_number), next);
    }
    return {};
  }

  async function doOne(job) {
    const item = await readItem(job.manage_number);
    const cur = (item.itemBasicInfo.title || {}).fieldValue || "";
    if (job.action === "apply") {
      // もう付いている（前回の途中で止まった等）なら、そのまま付けたことにする
      if (cur.startsWith(job.prefix)) {
        return { original: cur.slice(job.prefix.length), applied: cur };
      }
      // 前の期間の印がまだ外れていなければ、先に外してから付ける。
      // クーポンを初日・5日・10日に割ると、外すのと付けるのが同じ回に
      // 来ることがあり、そのまま付けると印が二重になってしまう
      const bare = cur.replace(/^【[^】]*クーポン】/, "");
      const next = fit(job.prefix, bare);
      await writeTitle(job.manage_number, item, next);
      return { original: bare, applied: next };
    }
    // 戻す：付けたままなら元へ。人が書き換えていたら、頭の印だけ外す
    let next = null;
    if (cur === job.applied && job.original) next = job.original;
    else if (cur.startsWith(job.prefix)) next = cur.slice(job.prefix.length);
    if (next !== null && next !== cur) await writeTitle(job.manage_number, item, next);
    return {};
  }

  // 言われたものを順にやって、できた・できないをツールへ返す
  async function runQueue(queuePath, donePath, one) {
    const q = await ask(queuePath);
    const items = (q && q.items) || [];
    const results = [];
    for (const job of items) {
      try {
        const r = await one(job);
        results.push(Object.assign({ id: job.id, action: job.action, ok: true }, r));
      } catch (e) {
        results.push({ id: job.id, action: job.action, ok: false,
                       error: String(e.message || e) });
      }
      await sleep(800);
    }
    if (results.length) await ask(donePath, { results });
  }

  async function run() {
    await runQueue("/api/rakuten/growth/title-queue",
                   "/api/rakuten/growth/title-done", doOne);
    await runQueue("/api/rakuten/growth/sale-queue",
                   "/api/rakuten/growth/sale-done", doSale);
  }

  const finished = () => {
    try { chrome.runtime.sendMessage({ type: "finished" }); } catch (e) { /* 閉じられなくても困らない */ }
  };
  run().catch(() => {}).finally(finished);
})();
