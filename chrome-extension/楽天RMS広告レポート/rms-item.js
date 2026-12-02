// 楽天RMSの商品名に、SSクーポンの期間だけ【SS限定○%OFFクーポン】を付け、終わったら戻す。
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

  async function writeTitle(mn, item, title) {
    const body = JSON.parse(JSON.stringify(item));
    body.itemBasicInfo.title = Object.assign({}, body.itemBasicInfo.title, { fieldValue: title });
    const res = await fetch(`/shops/${SHOP}/sku-items/${encodeURIComponent(mn)}/partial`, {
      method: "PUT", credentials: "same-origin", cache: "no-cache",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!res.ok) {
      const t = await res.text().catch(() => "");
      throw new Error(`保存できません HTTP ${res.status} ${t.slice(0, 200)}`);
    }
    const after = await readItem(mn);
    const now = after.itemBasicInfo.title.fieldValue || "";
    if (now !== title) throw new Error("保存したはずが、商品名が変わっていません");
  }

  async function doOne(job) {
    const item = await readItem(job.manage_number);
    const cur = (item.itemBasicInfo.title || {}).fieldValue || "";
    if (job.action === "apply") {
      // もう付いている（前回の途中で止まった等）なら、そのまま付けたことにする
      if (cur.startsWith(job.prefix)) {
        return { original: cur.slice(job.prefix.length), applied: cur };
      }
      const next = fit(job.prefix, cur);
      await writeTitle(job.manage_number, item, next);
      return { original: cur, applied: next };
    }
    // 戻す：付けたままなら元へ。人が書き換えていたら、頭の印だけ外す
    let next = null;
    if (cur === job.applied && job.original) next = job.original;
    else if (cur.startsWith(job.prefix)) next = cur.slice(job.prefix.length);
    if (next !== null && next !== cur) await writeTitle(job.manage_number, item, next);
    return {};
  }

  async function run() {
    const q = await ask("/api/rakuten/growth/title-queue");
    const items = (q && q.items) || [];
    const results = [];
    for (const job of items) {
      try {
        const r = await doOne(job);
        results.push(Object.assign({ id: job.id, action: job.action, ok: true }, r));
      } catch (e) {
        results.push({ id: job.id, action: job.action, ok: false,
                       error: String(e.message || e) });
      }
      await sleep(800);
    }
    if (results.length) await ask("/api/rakuten/growth/title-done", { results });
  }

  const finished = () => {
    try { chrome.runtime.sendMessage({ type: "finished" }); } catch (e) { /* 閉じられなくても困らない */ }
  };
  run().catch(() => {}).finally(finished);
})();
