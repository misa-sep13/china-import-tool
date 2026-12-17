// compassの「テーマの切り替え」を自動でやる。
//
// 楽天のセール（スーパーSALE・お買い物マラソン・大感謝祭など）のたびに、
// 始まる前と終わった後に手で切り替えていて、毎回忘れていた。
// 終わったセールのバナーが店の看板下に出たままになる（2026-12-17）。
//
// 画面の作り（2026-12-17に確かめた）
//   li.ds-item                       テーマ1件
//     .title                         20261219_楽天大感謝祭…-(全店舗共通宣伝バナー)
//     .schedule                      12/19 - 12/24
//     button.btn-change-ds-modal     「選ぶ」→ #modal_design が開く
//     data-design-always="false"     期間もの（true は常設）
//     class ds-type-RAKUTEN          楽天企画
//   #modal_design .change_design     「適用する」。開始日時・終了日時は
//                                    セール期間が入った状態で出る
//   ul.ds-item-info > li.title       利用中のテーマ名
//   a[data-target="#design_default"] 「はずす」→ #design_default の「解除する」
//
// 触るのは「(全店舗共通宣伝バナー)」だけ。ポイント2倍・5倍・10倍は
// 店の施策なので、人が選ぶ。候補が1つに決まらなければ何もしない。

const CP_MARK = '(全店舗共通宣伝バナー)';
// 企画が無いときに戻す先。楽天の常設バナー（「いつでも」）
const CP_BASE = '毎月5と0のつく日';
const DEFAULT_BACKEND = 'https://china-import-tool.onrender.com';

const cpLog = (...a) => console.log('[compass]', ...a);

// 「12/19 - 12/24」→ {from: Date, to: Date}。年は書いていないので、
// 今より半年以上前の月なら来年とみなす（年またぎ対策）
function cpPeriod(text) {
  const m = String(text || '').match(/(\d{1,2})\/(\d{1,2})\s*[-–~〜]\s*(\d{1,2})\/(\d{1,2})/);
  if (!m) return null;
  const now = new Date();
  const y = now.getFullYear();
  const mk = (mo, d) => {
    let yy = y;
    if (mo < now.getMonth() + 1 - 6) yy = y + 1;
    if (mo > now.getMonth() + 1 + 6) yy = y - 1;
    return new Date(yy, mo - 1, d);
  };
  const from = mk(+m[1], +m[2]);
  const to = mk(+m[3], +m[4]);
  to.setHours(23, 59, 59);
  return { from, to };
}

function cpCurrentTheme() {
  const h = [...document.querySelectorAll('h3')]
    .find(x => /利用中のテーマ/.test(x.innerText || ''));
  if (!h) return '';
  const ul = h.closest('ul');
  const t = ul && ul.querySelector('.title');
  return t ? (t.innerText || '').trim() : '';
}

// 一覧の「今日」の行だけを見る。同じテーマが「明日」の行にも並ぶので、
// そのまま拾うと隠れている方を押してしまう
function cpItems() {
  return [...document.querySelectorAll('li.ds-item')]
    .filter(li => /ds-today/.test(li.className) && /ds-type-RAKUTEN/.test(li.className));
}

// 出すべき企画の「全店舗共通宣伝バナー」。
// 期間中のものが最優先。まだ始まっていなくても、告知が解禁されて
// 一覧に出ていれば先に出しておく（楽天はセール前から告知する。
// 始まってから貼ると出遅れる）。1つに決まらなければ 'ambiguous'
function cpTodaysTheme() {
  const today = new Date();
  const cands = cpItems().map((li) => {
    if (li.getAttribute('data-design-always') === 'true') return null;
    const title = ((li.querySelector('.title') || {}).innerText || '').trim();
    if (!title.includes(CP_MARK)) return null;
    const p = cpPeriod((li.querySelector('.schedule') || {}).innerText);
    return p ? { li, title, p } : null;
  }).filter(Boolean);

  const now = cands.filter(c => c.p.from <= today && today <= c.p.to);
  const soon = cands.filter(c => c.p.from > today)
    .sort((a, b) => a.p.from - b.p.from);
  let pick = now;
  if (!pick.length && soon.length) {
    // 一番近い企画だけにする。先の企画まで混ぜない
    const first = +soon[0].p.from;
    pick = soon.filter(c => +c.p.from === first);
  }
  const names = new Set(pick.map(c => c.title));
  if (names.size !== 1) return names.size ? 'ambiguous' : null;
  return pick[0].li;
}

// 企画が無いときの定位置。楽天の常設バナー（「いつでも」）
function cpBaseTheme() {
  return cpItems().find(li =>
    li.getAttribute('data-design-always') === 'true' &&
    ((li.querySelector('.title') || {}).innerText || '').includes(CP_BASE)) || null;
}

const cpWait = (ms) => new Promise(r => setTimeout(r, ms));

async function cpApply(li, beforeConfirm) {
  li.querySelector('button.btn-change-ds-modal').click();
  // モーダルは押してから中身が入る
  for (let i = 0; i < 20; i++) {
    await cpWait(400);
    const m = document.querySelector('#modal_design');
    const go = m && [...m.querySelectorAll('button')]
      .find(b => (b.innerText || '').trim() === '適用する');
    if (go) {
      // 押すとcompassがプレビュー画面へ飛んでこの script は終わる。
      // 知らせは押す前に送っておく
      if (beforeConfirm) beforeConfirm();
      await cpWait(600);
      go.click();
      return true;
    }
  }
  return false;
}

async function cpRemove() {
  const a = document.querySelector('a[data-target="#design_default"]');
  if (!a) return false;
  a.click();
  for (let i = 0; i < 20; i++) {
    await cpWait(400);
    const m = document.querySelector('#design_default');
    const go = m && [...m.querySelectorAll('button')]
      .find(b => (b.innerText || '').trim() === '解除する');
    if (go && m.offsetParent !== null) { go.click(); return true; }
  }
  return false;
}

function cpReport(body) {
  chrome.storage.local.get(['token', 'backend'], (cfg) => {
    if (!cfg.token) return;
    chrome.runtime.sendMessage({
      type: 'rows', backend: cfg.backend || DEFAULT_BACKEND,
      path: '/api/rakuten/compass/theme-report',
      token: cfg.token, payload: body,
    }, () => void chrome.runtime.lastError);
  });
}

async function cpRun() {
  const before = cpCurrentTheme();
  const want = cpTodaysTheme();

  if (want === 'ambiguous') {
    cpLog('候補が複数あるので触りません');
    return;
  }
  if (want) {
    const title = (want.querySelector('.title').innerText || '').trim();
    if (title === before) { cpLog('すでに', title); return; }
    cpLog('切り替えます →', title);
    const ok = await cpApply(want,
      () => cpReport({ action: 'applied', theme: title, before }));
    if (!ok) cpReport({ action: 'error', theme: title, note: '「適用する」が出ませんでした' });
    return;
  }
  // 今日やる企画が無い。常設の「5と0のつく日」に戻す
  const base = cpBaseTheme();
  if (base) {
    const title = (base.querySelector('.title').innerText || '').trim();
    if (title === before) { cpLog('すでに常設バナー'); return; }
    cpLog('企画が無いので常設バナーに戻します');
    const ok = await cpApply(base,
      () => cpReport({ action: 'applied', theme: title, before, note: 'base' }));
    if (!ok) cpReport({ action: 'error', theme: title, note: '「適用する」が出ませんでした' });
    return;
  }
  // 常設バナーが見つからないときだけ、期間ものを外す（出しっぱなしを防ぐ）
  if (before && /^\d{8}_/.test(before)) {
    cpLog('常設バナーが見つからないので外します:', before);
    const ok = await cpRemove();
    cpReport(ok ? { action: 'removed', before }
                : { action: 'error', theme: before, note: '「解除する」が出ませんでした' });
    return;
  }
  cpLog('やることなし');
}

// 自分で開いたときだけ動く。人が見ている画面を勝手に操作しない。
// ただし ?crk=1 を付けて開いたときは、その場でやる（待たずに試す用）
const cpManual = /[?&]crk=1/.test(location.search);
chrome.storage.local.get(['compass_auto'], async ({ compass_auto }) => {
  if (!compass_auto && !cpManual) return;
  await chrome.storage.local.remove('compass_auto');
  try { await cpRun(); } catch (e) { cpLog('失敗', e); }
  await cpWait(3000);
  chrome.runtime.sendMessage({ type: 'compass-finished' }, () => void chrome.runtime.lastError);
});
