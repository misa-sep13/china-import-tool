// セラーセントラルの「Vine」の一覧から、商品ごとのVineレビュー数を読んでツールへ送る。
// ツールは、レビューが1件以上付いた商品を「レビュー付き」にし、広告を始める（または知らせる）。
// 画面が使っているのと同じ口（/vine/api/list-enrollment-summaries）を読むだけで、何も書き換えない。
(function () {
  const DEFAULT_BACKEND = "https://china-import-tool.onrender.com";

  async function list() {
    const out = [];
    let token = null;
    for (let page = 0; page < 20; page++) {
      const q = token ? `?pagingToken=${encodeURIComponent(token)}` : "";
      const res = await fetch(`/vine/api/list-enrollment-summaries${q}`, {
        credentials: "same-origin", headers: { Accept: "application/json" },
        cache: "no-cache" });
      if (!res.ok) throw new Error(`Vineの一覧が読めません HTTP ${res.status}`);
      const j = await res.json();
      const got = j.enrollmentSummaries || [];
      const before = out.length;
      for (const e of got) {
        if (out.some((x) => x.enrollment_id === e.enrollmentId)) continue;
        out.push({
          enrollment_id: e.enrollmentId,
          asin: e.enrollmentAsin,
          reviews: e.numVineReviews || 0,
          claimed: e.numClaimed || 0,
          enrolled: e.numEnrolled || 0,
          status: e.status,
          name: (e.productName || "").slice(0, 60),
        });
      }
      // 次のページが無い／同じものしか来ない ならおしまい
      if (!j.pagingToken || j.pagingToken === token || out.length === before) break;
      token = j.pagingToken;
    }
    return out;
  }

  // こちらの商品が「いまVineに出せるか」を、1件ずつ聞く。
  //
  // 画面の「Amazon Vineで取り扱うことのできる製品」はAmazonのおすすめで、
  // そこに出ていなくてもASINを入れれば登録できる商品がある。おすすめだけを
  // 見ていると取りこぼすので、こちらの商品を順に聞く。
  // 同じ商品の色違いは1回聞けば全部返ってくるので、見たASINは飛ばす。
  async function variations(asins) {
    const groups = [];
    const seen = new Set();
    for (const asin of asins || []) {
      if (seen.has(asin)) continue;
      let j = null;
      try {
        const res = await fetch(
          `/vine/api/get-product-variations/${encodeURIComponent(asin)}?fba_ingress=false`,
          { credentials: "same-origin", headers: { Accept: "application/json" },
            cache: "no-cache" });
        if (!res.ok) { seen.add(asin); continue; }
        j = await res.json();
      } catch (e) { seen.add(asin); continue; }
      const v = (j && j.productVariations) || [];
      if (!v.length) { seen.add(asin); continue; }
      for (const x of v) seen.add(x.itemAsin);
      groups.push(v.map((x) => ({
        asin: x.itemAsin,
        sku: x.itemSku || "",
        name: (x.productName || "").slice(0, 300),
        num_available: x.numAvailable || 0,
        enrolled: !!(x.enrollmentId || x.enrollmentAsin),
      })));
      await new Promise((r) => setTimeout(r, 400));
    }
    return groups;
  }

  async function run() {
    const cfg = await chrome.storage.local.get(["backend", "token"]);
    if (!cfg.token) return;
    const items = await list();
    const res = await chrome.runtime.sendMessage({
      type: "rows", backend: cfg.backend || DEFAULT_BACKEND, token: cfg.token,
      path: "/api/ads/auto/vine-reviews", payload: { items } });

    // 出せるかどうかの問い合わせは、失敗してもレビュー数の取り込みは止めない
    try {
      const base = cfg.backend || DEFAULT_BACKEND;
      const q = await chrome.runtime.sendMessage({
        type: "ask", backend: base, token: cfg.token,
        path: "/api/ads/auto/vine-targets" });
      const asins = (q && q.ok && q.data && q.data.asins) || [];
      if (asins.length) {
        await chrome.runtime.sendMessage({
          type: "rows", backend: base, token: cfg.token,
          path: "/api/ads/auto/vine-variations",
          payload: { items: await variations(asins) } });
      }
    } catch (e) { /* 次の回にやる */ }

    if (res && res.ok) {
      // 今日はもう見た。失敗したら次の回にもう一度来る
      await chrome.storage.local.set({ vine_day: new Date().toDateString() });
    }
  }

  // 開いたままの画面には、拡張から「もう一度」と言われたらやり直す
  chrome.runtime.onMessage.addListener((msg) => {
    if (msg && msg.type === "run") run().catch(() => {});
  });

  // 読むだけなので、人が開いたときも送ってよい。裏で開いた画面なら終わったら閉じてもらう
  run().catch(() => {}).finally(() => {
    try { chrome.runtime.sendMessage({ type: "finished" }); } catch (e) { /* 閉じられなくても困らない */ }
  });
})();
