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
//   /shop/preview の a#transfer      「お店へ反映する」。「適用する」のあと
//                                    ここへ飛ぶ。これを押すまで店には出ない
//                                    （2026-12-28。ここで止まっていて、
//                                    LINEだけ「切り替えました」と届いていた）
//   /users/sign_in                   ログインが切れているとここへ飛ぶ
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

async function cpApply(li, pending) {
  li.querySelector('button.btn-change-ds-modal').click();
  // モーダルは押してから中身が入る
  for (let i = 0; i < 20; i++) {
    await cpWait(400);
    const m = document.querySelector('#modal_design');
    const go = m && [...m.querySelectorAll('button')]
      .find(b => (b.innerText || '').trim() === '適用する');
    if (go) {
      // 押すとcompassがプレビュー画面へ飛んでこの script は終わる。
      // 続き（お店へ反映する）は飛んだ先の cpPublish がやるので、控えを渡す
      await chrome.storage.local.set({ compass_publish: { ...pending, at: Date.now() } });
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

const cpShown = (id) => {
  const m = document.getElementById(id);
  return !!m && getComputedStyle(m).display !== 'none';
};

// プレビュー画面で「お店へ反映する」を押し、終わるまで見届ける。
// 自分で「適用する」を押した直後だけ動く（人が開いたプレビューは触らない）
async function cpPublish() {
  const { compass_publish: job } = await chrome.storage.local.get(['compass_publish']);
  if (!job || Date.now() - job.at > 10 * 60 * 1000) return false;
  const fail = (note) => cpReport({ action: 'error', theme: job.theme, note });
  const btn = document.querySelector('#transfer');
  if (!btn) { fail('「お店へ反映する」がありませんでした'); return true; }
  btn.click();
  for (let i = 0; i < 180; i++) {
    await cpWait(1000);
    if (cpShown('modal_ftp_done')) {
      await chrome.storage.local.remove('compass_publish');
      cpReport({ action: 'applied', theme: job.theme, before: job.before, note: job.note || '' });
      return true;
    }
    // スマホページの上書きは元に戻せないので、人に任せる
    if (cpShown('modal_alert_apply_sp_page')) {
      fail('スマホページを上書きするかの確認が出たので止めました');
      return true;
    }
    if (cpShown('modal_ftp_check') || cpShown('modal_ftp_check_first')) {
      fail('FTPパスワードの確認が出たので止めました');
      return true;
    }
  }
  fail('「お店へ反映する」が3分待っても終わりませんでした');
  return true;
}

// ログインが切れていたら、Chromeが保存済みのIDとパスワードを入れるのを待って
// 「ログイン」を押す。中身は読まないし、こちらでは入れない。1回だけ試す
async function cpLogin() {
  const { compass_login_tried } = await chrome.storage.local.get(['compass_login_tried']);
  const pw = document.querySelector('#user_password');
  const go = document.querySelector('#new_user input[type="submit"]');
  if (!compass_login_tried && pw && go) {
    for (let i = 0; i < 10; i++) {
      await cpWait(1000);
      if (pw.matches(':autofill') || pw.value) {
        await chrome.storage.local.set({ compass_login_tried: true });
        go.click();
        await cpWait(15000);     // 入れたら別の画面へ移り、ここは終わる
        break;
      }
    }
  }
  cpReport({ action: 'error', note: 'compassのログインが切れていて、自動では入れませんでした。一度ログインしてください。' });
}

// 戻り値 true … 別の画面へ移って続きをやる（タブをまだ閉じない）
async function cpRun() {
  const before = cpCurrentTheme();
  // 前回「適用する」まで進んで、店への反映が終わっていないとき
  const { compass_publish: left } = await chrome.storage.local.get(['compass_publish']);
  const resume = async (title) => {
    if (!left || left.theme !== title) return false;
    await chrome.storage.local.set({ compass_publish: { ...left, at: Date.now() } });
    location.href = '/shop/preview';
    return true;
  };
  const want = cpTodaysTheme();

  if (want === 'ambiguous') {
    cpLog('候補が複数あるので触りません');
    return;
  }
  if (want) {
    const title = (want.querySelector('.title').innerText || '').trim();
    if (title === before) { cpLog('すでに', title); return resume(title); }
    cpLog('切り替えます →', title);
    const ok = await cpApply(want, { theme: title, before });
    if (!ok) cpReport({ action: 'error', theme: title, note: '「適用する」が出ませんでした' });
    return ok;
  }
  // 今日やる企画が無い。常設の「5と0のつく日」に戻す
  const base = cpBaseTheme();
  if (base) {
    const title = (base.querySelector('.title').innerText || '').trim();
    if (title === before) { cpLog('すでに常設バナー'); return resume(title); }
    cpLog('企画が無いので常設バナーに戻します');
    const ok = await cpApply(base, { theme: title, before, note: 'base' });
    if (!ok) cpReport({ action: 'error', theme: title, note: '「適用する」が出ませんでした' });
    return ok;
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
const cpFinish = async () => {
  await cpWait(3000);
  chrome.runtime.sendMessage({ type: 'compass-finished' }, () => void chrome.runtime.lastError);
};
(async () => {
  const path = location.pathname;
  try {
    if (path.startsWith('/shop/preview')) {
      if (await cpPublish()) await cpFinish();
      return;
    }
    const { compass_auto } = await chrome.storage.local.get(['compass_auto']);
    if (path.startsWith('/users/sign_in')) {
      if (!compass_auto) return;
      await cpLogin();
      await cpFinish();
      return;
    }
    if (!path.startsWith('/menu') || (!compass_auto && !cpManual)) return;
    await chrome.storage.local.remove(['compass_auto', 'compass_login_tried']);
    // 移った先で続きをやるときは、ここでタブを閉じさせない
    if (await cpRun()) return;
  } catch (e) { cpLog('失敗', e); }
  await cpFinish();
})();
