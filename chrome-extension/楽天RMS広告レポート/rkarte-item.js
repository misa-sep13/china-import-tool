// 楽天R-Karte「商品ページ分析」の日次（商品ごとのアクセス人数・転換率・売上・お気に入り・在庫）を
// ツールへ送る。ツールに「まだ入っていない日」を聞いて、その日だけ取る（前日まで・最大35日さかのぼる）。
// 画面が使っているのと同じ口（/access/item/get-item-list/）を読むだけで、何も書き換えない。
(function () {
  const DEFAULT_BACKEND = "https://china-import-tool.onrender.com";
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  async function ask(cfg, path, payload) {
    const msg = payload
      ? { type: "rows", backend: cfg.backend, token: cfg.token, path, payload }
      : { type: "ask", backend: cfg.backend, token: cfg.token, path };
    const res = await chrome.runtime.sendMessage(msg);
    return res && res.ok ? res.data : null;
  }

  async function run() {
    const c = await chrome.storage.local.get(["backend", "token"]);
    if (!c.token) return;
    const cfg = { backend: c.backend || DEFAULT_BACKEND, token: c.token };
    const q = await ask(cfg, "/api/rakuten/growth/item-daily/missing");
    const days = (q && q.days) || [];
    let ok = 0;
    for (const d of days) {
      const ymd = d.replace(/-/g, "");
      const res = await fetch(`/access/item/get-item-list/?period=daily&device=all`
        + `&startDate=${ymd}&endDate=${ymd}`,
        { credentials: "same-origin", headers: { Accept: "application/json" }, cache: "no-cache" });
      if (!res.ok) break;                    // ログイン切れなど。次の回にやり直す
      const j = await res.json().catch(() => null);
      const items = (j && j.data) || [];
      if (!items.length) continue;           // その日のデータがまだ無い
      const sent = await ask(cfg, "/api/rakuten/growth/item-daily", { day: d, items });
      if (!sent) break;
      ok++;
      await sleep(1500);
    }
    if (ok === days.length) {
      await chrome.storage.local.set({ karte_day: new Date().toDateString() });
    }
  }

  chrome.runtime.onMessage.addListener((msg) => {
    if (msg && msg.type === "run") run().catch(() => {});
  });
  run().catch(() => {}).finally(() => {
    try { chrome.runtime.sendMessage({ type: "finished" }); } catch (e) { /* 閉じられなくても困らない */ }
  });
})();
