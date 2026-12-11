// セラーセントラルの「メッセージ」から、まだ返信していない問い合わせを読んでツールへ送る。
// ツールはそれを「やること」に立てる（返信漏れを防ぐだけ。返信はしない）。
//
// SP-APIのMessaging APIは注文に紐づく決まった用途しか送れず、問い合わせを
// 読む口も返信する口も無い。なので画面が使っているのと同じ口を読む。
//   一覧  /messaging/api/global/cases?filterList=ACTION_NEEDED
//   中身  /messaging/api/global/cases/{caseId}
// 読むだけで、何も書き換えない。
(function () {
  const DEFAULT_BACKEND = "https://china-import-tool.onrender.com";

  async function get(path) {
    const res = await fetch(path, {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
      cache: "no-cache",
    });
    if (!res.ok) throw new Error(`${path} が読めません HTTP ${res.status}`);
    return await res.json();
  }

  // 1件の中身から、購入者が最後に書いた本文を取り出す
  async function body(caseId) {
    try {
      const j = await get(`/messaging/api/global/cases/${caseId}`);
      const arts = (j.partyCase || {}).caseArtifacts || [];
      const buyer = arts.filter(
        (a) => a.artifactType === "MESSAGE"
          && ((a.creator || {}).partyRole === "BUYER")
          && a.message && a.message.messageBody);
      if (!buyer.length) return "";
      buyer.sort((a, b) => (a.createdDate || 0) - (b.createdDate || 0));
      return String(buyer[buyer.length - 1].message.messageBody || "").slice(0, 600);
    } catch (e) {
      return ""; // 本文が取れなくても、やることは立てたい
    }
  }

  async function cases() {
    const out = [];
    let token = null;
    for (let page = 0; page < 10; page++) {
      const q = token ? `&nextToken=${encodeURIComponent(token)}` : "";
      const j = await get(
        `/messaging/api/global/cases?filterList=ACTION_NEEDED&sortDirection=ASCENDING${q}`);
      const got = j.cases || [];
      const before = out.length;
      for (const c of got) {
        if (!c.caseId) continue;
        if (out.some((x) => x.case_id === c.caseId)) continue;
        out.push({
          case_id: c.caseId,
          topic: c.topic || "",
          subject: (c.subject || "").slice(0, 200),
          buyer_name: (c.buyerName || "").slice(0, 80),
          asin: (c.asinIds || [])[0] || "",
          sla: c.slaLabel || "",
          action_needed_at: c.actionNeeded || null,
          body: "",
        });
      }
      if (!j.nextToken || j.nextToken === token || out.length === before) break;
      token = j.nextToken;
    }
    // 本文は1件ずつ。多くても数件なので順番に取る
    for (const c of out.slice(0, 30)) c.body = await body(c.case_id);
    return out;
  }

  async function run() {
    const cfg = await chrome.storage.local.get(["backend", "token"]);
    if (!cfg.token) return;
    const items = await cases();
    const res = await chrome.runtime.sendMessage({
      type: "rows",
      backend: cfg.backend || DEFAULT_BACKEND,
      token: cfg.token,
      path: "/api/secretary/inbox/cases",
      payload: { items },
    });
    if (res && res.ok) {
      await chrome.storage.local.set({ inbox_at: Date.now() });
    }
  }

  chrome.runtime.onMessage.addListener((msg) => {
    if (msg && msg.type === "run") run().catch(() => {});
  });

  // 読むだけなので、人が開いたときも送ってよい
  run().catch(() => {}).finally(() => {
    try { chrome.runtime.sendMessage({ type: "finished" }); } catch (e) { /* 閉じられなくても困らない */ }
  });
})();
