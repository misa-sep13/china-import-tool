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

// ---- 1時間ごとに、RMSの画面を裏で開いて動かす ----
// 楽天のRPPは日予算が無い。在庫0の商品を止める・戻ったら再開する予約や、
// SSクーポンに合わせた商品名の付け外しは、この拡張がRMSの画面にいるときにしか
// 実行できないので、開くのを待たずに自分で開きに行く。開いた画面は終わったら閉じる。
const DEFAULT_BACKEND_BG = "https://china-import-tool.onrender.com";
const RPP_URL = "https://ad.rms.rakuten.co.jp/rpp/reports";
const KARTE_URL = "https://datatool.rms.rakuten.co.jp/access/item";
const VINE_URL = "https://sellercentral.amazon.co.jp/vine/enrollments";
const INBOX_URL = "https://sellercentral.amazon.co.jp/messaging/inbox";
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

async function openedTabs() {
  const { opened_tabs } = await chrome.storage.local.get(["opened_tabs"]);
  return opened_tabs || [];
}
async function closeTab(id) {
  await chrome.tabs.remove(id).catch(() => {});
  const list = (await openedTabs()).filter((x) => x !== id);
  await chrome.storage.local.set({ opened_tabs: list });
}
async function openInBack(url) {
  const tab = await chrome.tabs.create({ url, active: false });
  await chrome.storage.local.set({ opened_tabs: [...(await openedTabs()), tab.id] });
  chrome.alarms.create("rms-close", { delayInMinutes: CLOSE_AFTER_MIN });
}

// 自分で開いた画面がまだ残っていれば使い、無ければ裏で開く
async function runOn(pattern, url, mine) {
  const tabs = await chrome.tabs.query({ url: pattern });
  const open = tabs.find((t) => !mine.includes(t.id));
  if (open) {
    chrome.tabs.sendMessage(open.id, { type: "run" }).catch(() => {});
    return;
  }
  await openInBack(url);
}

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === "rms-close") {
    for (const id of await openedTabs()) await closeTab(id);
    return;
  }
  if (alarm.name !== "rpp-run") return;
  const cfg = await chrome.storage.local.get(["token", "auto", "backend"]);
  if (!cfg.token || cfg.auto === false) return;
  // 前回開いたまま残った画面は閉じてからやり直す
  for (const id of await openedTabs()) await closeTab(id);
  const mine = [];

  await runOn("https://ad.rms.rakuten.co.jp/*", RPP_URL, mine);

  // 商品名の付け外しか、期間限定の値下げがあるときだけ、商品の画面も開く
  try {
    const base = cfg.backend || DEFAULT_BACKEND_BG;
    const hd = { headers: { Authorization: `Bearer ${cfg.token}` } };
    let shop = null, todo = 0;
    for (const path of ["title-queue", "sale-queue"]) {
      const res = await fetch(`${base}/api/rakuten/growth/${path}`, hd);
      const q = res.ok ? await res.json() : null;
      if (!q) continue;
      shop = shop || q.shop_id;
      todo += (q.items || []).length;
    }
    if (shop && todo) {
      await runOn("https://item.rms.rakuten.co.jp/rms-sku/*",
        `https://item.rms.rakuten.co.jp/rms-sku/shops/${shop}/items`, mine);
    }
  } catch (e) { /* ツールに届かなければ次の回にやる */ }

  // 1日1回、Amazonの「Vine」の一覧を見て、レビュー数をツールへ送る。
  // レビュー待ちの商品があるときだけ。送れたら sc-vine.js が今日の印を付ける
  try {
    const { vine_day } = await chrome.storage.local.get(["vine_day"]);
    if (vine_day !== new Date().toDateString() && new Date().getHours() >= 8) {
      const base = cfg.backend || DEFAULT_BACKEND_BG;
      const res = await fetch(`${base}/api/ads/auto/vine-needed`,
        { headers: { Authorization: `Bearer ${cfg.token}` } });
      const q = res.ok ? await res.json() : null;
      if (q && q.needed) {
        await runOn("https://sellercentral.amazon.co.jp/vine/*", VINE_URL, mine);
      }
    }
  } catch (e) { /* 次の回にやる */ }

  // 1時間に1回、購入者からの問い合わせ（まだ返信していないもの）を見る。
  // Amazonは24時間以内の返信を求めるが、メールは数が多くて埋もれる。
  // 夜中に開いても意味がないので、起きている時間だけ
  try {
    const h = new Date().getHours();
    if (h >= 8 && h <= 22) {
      await runOn("https://sellercentral.amazon.co.jp/messaging/*", INBOX_URL, mine);
    }
  } catch (e) { /* 次の回にやる */ }

  // 1日1回、R-Karteの商品ごとの日次（アクセス・転換率など）を取る。
  // 前日分は朝に出そろうので9時以降。送れたら rkarte-item.js が今日の印を付ける
  try {
    const { karte_day } = await chrome.storage.local.get(["karte_day"]);
    if (karte_day !== new Date().toDateString() && new Date().getHours() >= 9) {
      await runOn("https://datatool.rms.rakuten.co.jp/access/item*", KARTE_URL, mine);
    }
  } catch (e) { /* 次の回にやる */ }

  // 1日1回、楽天の検索順位を取る（会社・自宅のどちらか、開いている方が取る）
  try { await startSeo(cfg); } catch (e) { /* 次の回にやる */ }
});

// ---- 楽天の検索順位 ----
// 取り終わるまで20分ほどかかるので、ほかの画面（15分で閉じる）とは別に扱う
const SEO_URL = "https://search.rakuten.co.jp/search/mall/%E3%82%B9%E3%83%86%E3%83%B3%E3%83%AC%E3%82%B9/?crk_seo=1";
const SEO_CLOSE_MIN = 120;

async function pcId() {
  let { pc_id } = await chrome.storage.local.get(["pc_id"]);
  if (!pc_id) {
    pc_id = "pc-" + Math.random().toString(36).slice(2, 10);
    await chrome.storage.local.set({ pc_id });
  }
  return pc_id;
}

async function startSeo(cfg) {
  if (new Date().getHours() < 5) return;
  const { seo_tab } = await chrome.storage.local.get(["seo_tab"]);
  if (seo_tab) {
    const alive = await chrome.tabs.get(seo_tab).catch(() => null);
    if (alive) return;   // まだ取っている途中
  }
  const base = cfg.backend || DEFAULT_BACKEND_BG;
  const who = await pcId();
  const res = await fetch(`${base}/api/seo/daily-claim?who=${encodeURIComponent(who)}`,
    { method: "POST", headers: { Authorization: `Bearer ${cfg.token}` } });
  const q = res.ok ? await res.json() : null;
  if (!q || !q.go) return;
  const tab = await chrome.tabs.create({ url: SEO_URL, active: false });
  await chrome.storage.local.set({ seo_tab: tab.id });
  chrome.alarms.create("seo-close", { delayInMinutes: SEO_CLOSE_MIN });
}

async function closeSeo() {
  const { seo_tab } = await chrome.storage.local.get(["seo_tab"]);
  if (seo_tab) await chrome.tabs.remove(seo_tab).catch(() => {});
  await chrome.storage.local.remove("seo_tab");
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "seo-close") closeSeo();
});
chrome.runtime.onMessage.addListener((msg, sender) => {
  if (msg && msg.type === "seo-finished" && sender.tab) {
    chrome.storage.local.get(["seo_tab"]).then(({ seo_tab }) => {
      if (seo_tab === sender.tab.id) closeSeo();
    });
  }
});

// 画面側が終わったら、自分で開いた画面だけ閉じる
chrome.runtime.onMessage.addListener((msg, sender) => {
  if (!msg || msg.type !== "finished" || !sender.tab) return;
  openedTabs().then((list) => {
    if (list.includes(sender.tab.id)) closeTab(sender.tab.id);
  });
});

// ---- Amazonの検索1ページ目（リサーチの精査用） ----
// ツールに「このキーワードの1ページ目を見たい」が入っていたら、裏でAmazonを開いて
// amazon-serp.js に読ませる。精査の途中で待たせないよう、5分ごとに見に行く。
const SERP_URL = "https://www.amazon.co.jp/?crk_serp=1";
const SERP_EVERY_MIN = 5;
const SERP_CLOSE_MIN = 20;

function ensureSerpAlarm() {
  chrome.alarms.get("serp-check", (a) => {
    if (!a) chrome.alarms.create("serp-check", { delayInMinutes: 1, periodInMinutes: SERP_EVERY_MIN });
  });
}
chrome.runtime.onInstalled.addListener(ensureSerpAlarm);
chrome.runtime.onStartup.addListener(ensureSerpAlarm);
ensureSerpAlarm();

async function closeSerp() {
  const { serp_tab } = await chrome.storage.local.get(["serp_tab"]);
  if (serp_tab) await chrome.tabs.remove(serp_tab).catch(() => {});
  await chrome.storage.local.remove("serp_tab");
}

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === "serp-close") { closeSerp(); return; }
  if (alarm.name !== "serp-check") return;
  try {
    const cfg = await chrome.storage.local.get(["token", "auto", "backend"]);
    if (!cfg.token || cfg.auto === false) return;
    const { serp_tab } = await chrome.storage.local.get(["serp_tab"]);
    if (serp_tab && await chrome.tabs.get(serp_tab).catch(() => null)) return;  // 読んでいる途中
    const base = cfg.backend || DEFAULT_BACKEND_BG;
    const res = await fetch(`${base}/api/amazon-serp/queue`,
      { headers: { Authorization: `Bearer ${cfg.token}` } });
    const q = res.ok ? await res.json() : null;
    if (!q || !(q.keywords || []).length) return;
    const tab = await chrome.tabs.create({ url: SERP_URL, active: false });
    await chrome.storage.local.set({ serp_tab: tab.id });
    chrome.alarms.create("serp-close", { delayInMinutes: SERP_CLOSE_MIN });
  } catch (e) { /* 次の回にやる */ }
});

chrome.runtime.onMessage.addListener((msg, sender) => {
  if (msg && msg.type === "serp-finished" && sender.tab) {
    chrome.storage.local.get(["serp_tab"]).then(({ serp_tab }) => {
      if (serp_tab === sender.tab.id) closeSerp();
    });
  }
});

// ---- compassのテーマ（楽天の看板バナー）を自動で切り替える ----
// セールの始まりと終わりの切り替えを毎回忘れていた。compassはほとんど
// 開かないので、こちらで裏にタブを開いて切り替え、終わったら閉じる。
// 1日1回でよいが、Chromeを開く時間が決まっていないので1時間ごとに見て、
// その日まだやっていなければ動かす。
const COMPASS_URL = "https://www.compass-next.com/menu?theme=1";
const COMPASS_EVERY_MIN = 60;
const COMPASS_CLOSE_MIN = 5;

function ensureCompassAlarm() {
  chrome.alarms.get("compass-check", (a) => {
    if (!a) chrome.alarms.create("compass-check", { delayInMinutes: 3, periodInMinutes: COMPASS_EVERY_MIN });
  });
}
chrome.runtime.onInstalled.addListener(ensureCompassAlarm);
chrome.runtime.onStartup.addListener(ensureCompassAlarm);
ensureCompassAlarm();

async function closeCompass() {
  const { compass_tab } = await chrome.storage.local.get(["compass_tab"]);
  if (compass_tab) await chrome.tabs.remove(compass_tab).catch(() => {});
  await chrome.storage.local.remove(["compass_tab", "compass_auto", "compass_login_tried"]);
}

// 時間切れでも手を付けられていなければ知らせる。黙って終わると
// 「切り替わっていない」ことに誰も気づけない（2026-12-28）
async function compassTimeout() {
  const c = await chrome.storage.local.get(["compass_tab", "compass_auto", "token", "backend"]);
  if (c.compass_tab && c.compass_auto && c.token) {
    await fetch(`${c.backend || "https://china-import-tool.onrender.com"}/api/rakuten/compass/theme-report`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${c.token}` },
      body: JSON.stringify({ action: "error", note: "compassの画面が開けませんでした（ログイン切れかもしれません）" }),
    }).catch(() => {});
  }
  await closeCompass();
}

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === "compass-close") { compassTimeout(); return; }
  if (alarm.name !== "compass-check") return;
  try {
    const cfg = await chrome.storage.local.get(["auto", "compass_off", "compass_done", "compass_tab"]);
    if (cfg.auto === false || cfg.compass_off) return;
    const today = new Date().toLocaleDateString("sv-SE");   // 2026-12-17
    if (cfg.compass_done === today) return;
    if (cfg.compass_tab && await chrome.tabs.get(cfg.compass_tab).catch(() => null)) return;
    // 人がcompassを見ている最中だけ避ける。裏に開きっぱなしだと
    // いつまでも動けなくなるので、表に出ているときだけ見送る
    const open = await chrome.tabs.query({ url: "https://www.compass-next.com/*", active: true });
    if (open.length) return;
    await chrome.storage.local.set({ compass_done: today, compass_auto: true });
    const tab = await chrome.tabs.create({ url: COMPASS_URL, active: false });
    await chrome.storage.local.set({ compass_tab: tab.id });
    chrome.alarms.create("compass-close", { delayInMinutes: COMPASS_CLOSE_MIN });
  } catch (e) { /* 次の回にやる */ }
});

chrome.runtime.onMessage.addListener((msg, sender) => {
  if (msg && msg.type === "compass-finished" && sender.tab) {
    chrome.storage.local.get(["compass_tab"]).then(({ compass_tab }) => {
      if (compass_tab === sender.tab.id) closeCompass();
    });
  }
});
