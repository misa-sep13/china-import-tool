// CSVを輸入管理ツールへ送る係。
// RMSの画面から直接送ると別ドメイン扱いで弾かれるので、ここから送る。
chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  // 画面からもらった実績をそのまま送る（CSVを作らせる必要がない道）
  if (msg && msg.type === "rows") {
    (async () => {
      try {
        const path = msg.path || "/api/rakuten/ads/import-json";
        const res = await fetch(`${msg.backend}${path}`, {
          method: "POST",
          headers: { "Content-Type": "application/json",
                     Authorization: `Bearer ${msg.token}` },
          body: JSON.stringify(msg.payload),
        });
        const text = await res.text();
        let data = null;
        try { data = JSON.parse(text); } catch (e) {}
        if (!res.ok) {
          reply({ ok: false, error: (data && data.detail) || text.slice(0, 200) });
          return;
        }
        reply({ ok: true, data });
      } catch (e) {
        reply({ ok: false, error: String(e) });
      }
    })();
    return true;
  }
  // ツールに問い合わせるだけ（どの日が足りないか等）
  if (msg && msg.type === "ask") {
    (async () => {
      try {
        const res = await fetch(`${msg.backend}${msg.path}`, {
          headers: { Authorization: `Bearer ${msg.token}` },
        });
        const data = await res.json().catch(() => null);
        reply(res.ok ? { ok: true, data } : { ok: false, error: `HTTP ${res.status}` });
      } catch (e) {
        reply({ ok: false, error: String(e) });
      }
    })();
    return true;
  }
  if (!msg || msg.type !== "upload") return;
  (async () => {
    try {
      const bin = atob(msg.b64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);

      const fd = new FormData();
      fd.append("file", new Blob([bytes], { type: "text/csv" }),
        msg.name || "rpp-report.csv");

      const res = await fetch(`${msg.backend}/api/rakuten/ads/import`, {
        method: "POST",
        headers: { Authorization: `Bearer ${msg.token}` },
        body: fd,
      });
      const text = await res.text();
      let data = null;
      try { data = JSON.parse(text); } catch (e) {}
      if (!res.ok) {
        const err = (data && data.detail) || text.slice(0, 200);
        await chrome.storage.local.set({
          last_result: { text: `送信できませんでした：${err}`, at: Date.now() } });
        reply({ ok: false, error: err });
        return;
      }
      const kind = data && data.kind === "product" ? "商品ごと" : "毎日の消化";
      await chrome.storage.local.set({
        last_result: {
          text: `取り込みました：${kind} ${(data && data.saved) || 0}行`,
          at: Date.now(),
        },
      });
      reply({ ok: true, data });
    } catch (e) {
      reply({ ok: false, error: String(e) });
    }
  })();
  return true;   // 非同期で返す
});

// ---- 1時間ごとに、広告の画面を裏で開いて取り込む ----
// 楽天のRPPは日予算が無い。在庫0の商品を止める・戻ったら再開する予約は
// この拡張がRPPの画面にいるときにしか実行できないので、開くのを待たずに
// 自分で開きに行く。開いた画面は取り込みが終わったら閉じる。
const RPP_URL = "https://ad.rms.rakuten.co.jp/rpp/reports";
const EVERY_MIN = 60;
const CLOSE_AFTER_MIN = 15;   // ログインが切れて止まった画面を閉じる

function ensureAlarm() {
  chrome.alarms.get("rpp-run", (a) => {
    if (!a) chrome.alarms.create("rpp-run", { delayInMinutes: 2, periodInMinutes: EVERY_MIN });
  });
}
chrome.runtime.onInstalled.addListener(ensureAlarm);
chrome.runtime.onStartup.addListener(ensureAlarm);
ensureAlarm();

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === "rpp-close") {
    const { opened_tab } = await chrome.storage.local.get(["opened_tab"]);
    if (opened_tab) {
      chrome.tabs.remove(opened_tab).catch(() => {});
      await chrome.storage.local.remove("opened_tab");
    }
    return;
  }
  if (alarm.name !== "rpp-run") return;
  const cfg = await chrome.storage.local.get(["token", "auto", "opened_tab"]);
  if (!cfg.token || cfg.auto === false) return;
  // 自分で開いた画面がまだ残っていたら、それは閉じてから開き直す
  if (cfg.opened_tab) await chrome.tabs.remove(cfg.opened_tab).catch(() => {});
  // もう広告の画面を開いているなら、そこで動かす（画面は触らない）
  const tabs = await chrome.tabs.query({ url: "https://ad.rms.rakuten.co.jp/*" });
  const mine = tabs.find((t) => t.id !== cfg.opened_tab);
  if (mine) {
    chrome.tabs.sendMessage(mine.id, { type: "run" }).catch(() => {});
    await chrome.storage.local.remove("opened_tab");
    return;
  }
  const tab = await chrome.tabs.create({ url: RPP_URL, active: false });
  await chrome.storage.local.set({ opened_tab: tab.id });
  chrome.alarms.create("rpp-close", { delayInMinutes: CLOSE_AFTER_MIN });
});

// 画面側の取り込みが終わったら、自分で開いた画面だけ閉じる
chrome.runtime.onMessage.addListener((msg, sender) => {
  if (!msg || msg.type !== "finished" || !sender.tab) return;
  chrome.storage.local.get(["opened_tab"]).then(({ opened_tab }) => {
    if (opened_tab && opened_tab === sender.tab.id) {
      chrome.tabs.remove(opened_tab).catch(() => {});
      chrome.storage.local.remove("opened_tab");
      chrome.alarms.clear("rpp-close");
    }
  });
});
