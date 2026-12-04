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

  // Vineに出せる商品。画面の「Amazon Vineで取り扱うことのできる製品」。
  // numAvailable が「登録したいユニット（在庫あり）」で、0 のあいだは
  // バリエーションが揃っていないので登録できない
  async function eligible() {
    const out = [];
    for (let page = 1; page <= 10; page++) {
      const res = await fetch(
        `/vine/api/get-eligible-asins?sort=APM_RANK_ASC&page_size=50&page_index=${page}`,
        { credentials: "same-origin", headers: { Accept: "application/json" },
          cache: "no-cache" });
      if (!res.ok) throw new Error(`出せる商品の一覧が読めません HTTP ${res.status}`);
      const j = await res.json();
      const got = j.eligibleAsins || [];
      out.push(...got.map((e) => ({
        asin: e.asin,
        name: (e.productName || "").slice(0, 300),
        asin_type: e.asinType || "",
        status: e.status || "",
        num_available: e.numAvailable || 0,
        suggested: e.suggestedEnrollmentQuantity || 0,
        error_code: e.errorCode || "",
      })));
      if (!got.length || out.length >= (j.totalItems || 0)) break;
    }
    return out;
  }

  async function run() {
    const cfg = await chrome.storage.local.get(["backend", "token"]);
    if (!cfg.token) return;
    const items = await list();
    const res = await chrome.runtime.sendMessage({
      type: "rows", backend: cfg.backend || DEFAULT_BACKEND, token: cfg.token,
      path: "/api/ads/auto/vine-reviews", payload: { items } });

    // 出せる商品の一覧は、読めなくてもレビュー数の取り込みは止めない
    try {
      await chrome.runtime.sendMessage({
        type: "rows", backend: cfg.backend || DEFAULT_BACKEND, token: cfg.token,
        path: "/api/ads/auto/vine-eligible", payload: { items: await eligible() } });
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
