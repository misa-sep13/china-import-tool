/* 「この実物で作ってください」を入れる画面。
 *
 * 画像の指示書に1688のURLしか載せておらず、同じページの別の型を見て
 * 画像が作られた（a07：実物に無い天窓が全画像に入った）。
 * 仕入れる型の写真・名前・サイズ・あるもの/ないものを、送る前に必ずそろえる。
 *
 * リサーチシート（sheet.html）と「画像作成の依頼」の両方が同じものを使う。
 *   FactCard.open({api, headers, items, value}) → 決まれば中身、やめたら null
 */
(function(){
  'use strict';
  const FIELDS = [['image','実物の写真'],['cn','型の名前'],['size','サイズ'],['set','セット数']];

  // 足りないものを言葉で返す（サーバーの image_facts.missing と同じ決まり）
  function missing(v){
    const items = (v && v.items) || [];
    if(!items.length) return ['実物の情報'];
    const out = [];
    items.forEach((x, i) => {
      const who = x.color || (items.length > 1 ? (i + 1) + 'つ目' : '');
      FIELDS.forEach(f => { if(!String(x[f[0]] || '').trim()) out.push((who ? '［' + who + '］' : '') + f[1]); });
    });
    if(!String((v && v.has) || '').trim()) out.push('あるもの');
    if(!String((v && v.hasnot) || '').trim()) out.push('ないもの');
    return out;
  }

  // 説明文から、商品の大きさらしい書き方だけを拾う（梱包サイズと、語の無い「約3.5cm」は拾わない）
  function sizesIn(text){
    const L = '(?:(?:幅|奥行き?|高さ|縦|横|厚み|厚さ|直径|長さ)\\s*)?(?:約\\s*)?', N = '\\d+(?:\\.\\d+)?', U = '\\s*(?:cm|mm|センチ)';
    const many = new RegExp(L + N + '(?:' + U + ')?(?:\\s*[×xX✕*＊]\\s*' + L + N + '(?:' + U + ')?){1,2}', 'g');
    const one = new RegExp('(?:幅|奥行き?|高さ|縦|横|厚み|厚さ|直径|長さ)\\s*(?:約\\s*)?' + N + U, 'g');
    const t = String(text || '').split(/[\n。]/).filter(s => !/梱包|外箱/.test(s)).join('\n');
    const uniq = a => a.map(s => s.trim()).filter((s, i, l) => l.indexOf(s) === i);
    const m = uniq((t.match(many) || []).filter(s => /(?:cm|mm|センチ)$/.test(s)));
    if(m.length) return m;
    const o = uniq(t.match(one) || []);
    return o.length ? [o.join('・')] : [];
  }

  // セット数の下書き。rows は同じ商品に入る型の数。分からないときは空
  function setText(x, rows){
    const n = x.count, u = x.unit || '個';
    if(!n) return '';
    const base = rows > 1 ? (n === rows ? 'この型を1' + u + '（全部で' + n + u + 'セット）' : '全部で' + n + u + 'セット')
      : n === 1 ? '1' + u : (x.from && x.known && !x.acc ? '同じ型を' : '') + n + u + 'セット';
    return base + (x.acc ? '（付属品：' + x.acc + '）' : '');
  }

  function el(tag, css, text){
    const e = document.createElement(tag);
    if(css) e.style.cssText = css;
    if(text !== undefined) e.textContent = text;
    return e;
  }
  function img(src, size){
    const i = el('img', 'width:' + size + 'px;height:' + size + 'px;object-fit:contain;background:#fff;'
      + 'border:1px solid #cbd5e1;border-radius:6px;display:block');
    i.referrerPolicy = 'no-referrer'; i.src = src; i.alt = '';
    return i;
  }
  function shrinkFile(file){
    return new Promise((ok, ng) => {
      const u = URL.createObjectURL(file), i = new Image();
      i.onload = () => {
        const k = Math.min(1, 600 / Math.max(i.width, i.height));
        const c = document.createElement('canvas');
        c.width = Math.max(1, Math.round(i.width * k)); c.height = Math.max(1, Math.round(i.height * k));
        const g = c.getContext('2d'); g.fillStyle = '#fff'; g.fillRect(0, 0, c.width, c.height);
        g.drawImage(i, 0, 0, c.width, c.height);
        URL.revokeObjectURL(u); ok(c.toDataURL('image/jpeg', .82));
      };
      i.onerror = () => { URL.revokeObjectURL(u); ng(new Error('画像として読めませんでした')); };
      i.src = u;
    });
  }

  function open(opt){
    return new Promise(resolve => {
      const old = opt.value || {};
      const key = x => String(x.color || '').trim();
      // 前に入れたものを残しつつ、今の色の顔ぶれに合わせる
      const src = (opt.items && opt.items.length) ? opt.items : (old.items || []);
      const v = {has: old.has || '', hasnot: old.hasnot || '', ng: old.ng || '',
        items: (src.length ? src : [{}]).map(x => {
          const o = (old.items || []).find(y => key(y) === key(x)) || {};
          // 仕入れる型が変わっていたら、前の写真は使わない
          const same = !x.cn || !o.from || o.from === x.cn;
          return {color: x.color || o.color || '', sku: x.sku || o.sku || '', url: x.url || o.url || '',
            cn: same ? (o.cn || x.cn || '') : x.cn, from: x.cn || o.from || '',
            image: same ? (o.image || '') : '', size: same ? (o.size || '') : '',
            set: o.set || x.set || '', count: x.count || 0, known: !!x.known, unit: x.unit || '', acc: x.acc || '',
            sizes: x.sizes || []};
        })};
      // 1つの商品に型が2つ以上入るもの（黒・紺・赤の3個セットなど）で足した型
      if(opt.items && opt.items.length) (old.items || []).forEach(o => {
        if(!o.extra) return;
        const at = v.items.map(key).lastIndexOf(key(o));
        if(at >= 0) v.items.splice(at + 1, 0, Object.assign({}, o, {url: o.url || v.items[at].url}));
      });
      let cands = {};
      // 空いている所だけ下書きを入れる。手で直したら、もう触らない
      const auto = new Map();
      v.items.forEach(x => {
        const a = {set: !x.set};
        if(!x.size && (x.sizes || []).length === 1){ x.size = x.sizes[0]; a.size = true; }
        auto.set(x, a);
      });

      const back = el('div', 'position:fixed;inset:0;z-index:99999;background:rgba(15,23,42,.6);'
        + 'display:flex;align-items:center;justify-content:center;padding:16px');
      const box = el('div', 'background:#fff;color:#0f172a;border-radius:10px;width:min(980px,100%);max-height:94vh;'
        + 'overflow:auto;padding:18px;font-size:13px;line-height:1.6;box-sizing:border-box');
      back.appendChild(box); document.body.appendChild(back);
      const close = r => {
        // 下書きの材料は保存しない
        if(r) r.items.forEach(x => ['count', 'known', 'unit', 'acc', 'sizes'].forEach(k => delete x[k]));
        document.removeEventListener('paste', onPaste); back.remove(); resolve(r);
      };

      box.appendChild(el('div', 'font-size:17px;font-weight:700', 'この実物で作ってください'));
      box.appendChild(el('div', 'color:#475569;margin-bottom:10px',
        '指示書の1ページ目に載ります。写真が「実際に仕入れる型」と同じか、必ず目で確かめてください。'));
      const state = el('div', 'color:#475569;margin-bottom:8px'); box.appendChild(state);
      const list = el('div'); box.appendChild(list);

      const inCss = 'width:100%;box-sizing:border-box;padding:6px 8px;border:1px solid #cbd5e1;border-radius:6px;'
        + 'font-size:13px;font-family:inherit;background:#fff;color:#0f172a';
      let pasteTo = null;
      const onPaste = e => {
        if(!pasteTo) return;
        const f = Array.from((e.clipboardData || {}).items || []).filter(i => i.type.startsWith('image/'))[0];
        if(!f) return;
        e.preventDefault();
        shrinkFile(f.getAsFile()).then(d => { pasteTo.image = d; cb.checked = false; draw(); }, err => { state.textContent = err.message; });
      };
      document.addEventListener('paste', onPaste);

      function field(label, x, k, ph){
        const w = el('label', 'display:block;margin-bottom:6px');
        w.appendChild(el('span', 'font-size:12px;color:#475569', label));
        const i = el('input', inCss); i.value = x[k] || ''; i.placeholder = ph || '';
        i.addEventListener('input', () => { x[k] = i.value; if(auto.get(x)) auto.get(x)[k] = false; judge(); });
        w.appendChild(i); return w;
      }
      function draw(){
        list.textContent = '';
        v.items.forEach(x => {
          const a = auto.get(x) || {};
          if(a.set) x.set = setText(x, v.items.filter(y => key(y) === key(x)).length);
          const row = el('div', 'display:flex;gap:14px;border:1px solid #e2e8f0;border-radius:8px;padding:12px;margin-bottom:10px;flex-wrap:wrap');
          const left = el('div', 'width:170px');
          if(x.image) left.appendChild(img(x.image, 168));
          else left.appendChild(el('div', 'width:168px;height:168px;border:2px dashed #dc2626;border-radius:6px;color:#dc2626;'
            + 'display:flex;align-items:center;justify-content:center;text-align:center', '実物の写真が\nありません'));
          const fl = el('label', 'display:block;margin-top:6px;color:#2563eb;cursor:pointer;font-size:12px', '写真を選ぶ');
          const fi = el('input', 'display:none'); fi.type = 'file'; fi.accept = 'image/*';
          fi.addEventListener('change', () => { if(fi.files[0]) shrinkFile(fi.files[0])
            .then(d => { x.image = d; cb.checked = false; draw(); }, err => { state.textContent = err.message; }); });
          fl.appendChild(fi); left.appendChild(fl);
          const pb = el('button', 'margin-top:4px;font-size:12px', pasteTo === x ? 'Ctrl+V で貼り付け' : '写真を貼り付ける');
          pb.type = 'button'; pb.addEventListener('click', () => { pasteTo = x; pb.textContent = 'Ctrl+V で貼り付け'; });
          left.appendChild(pb);
          row.appendChild(left);

          const right = el('div', 'flex:1;min-width:260px');
          right.appendChild(el('div', 'font-weight:700;font-size:14px;margin-bottom:4px',
            [x.color || '（色なし）', x.sku].filter(Boolean).join('　')));
          const ul = el('div', 'margin-bottom:6px;font-size:12px;color:#475569;word-break:break-all', '仕入先のURL：');
          if(/^https?:\/\//.test(x.url || '')){
            const link = el('a', 'color:#2563eb', x.url.split('?')[0]);
            link.href = x.url; link.target = '_blank'; link.rel = 'noopener noreferrer';
            ul.appendChild(link);
          }else ul.appendChild(el('span', 'color:#b91c1c', '入っていません'));
          right.appendChild(ul);
          right.appendChild(field('型の名前（仕入先ページの表記）', x, 'cn', '帽子盒黑色【42*22*17cm】'));
          right.appendChild(field('サイズ', x, 'size', '例：約22×42×17cm'));
          if(a.size) right.appendChild(el('div', 'color:#b45309;font-size:12px;margin:-4px 0 6px',
            '商品説明文から入れました。仕入先のページと合っているか確かめてください'));
          else if(!x.size && (x.sizes || []).length > 1){
            const sb = el('div', 'font-size:12px;color:#475569;margin:-4px 0 6px', '商品説明文にあるサイズ：');
            x.sizes.slice(0, 6).forEach(s => {
              const b = el('button', 'font-size:12px;margin:0 4px 4px 0', s); b.type = 'button';
              b.addEventListener('click', () => { x.size = s; draw(); }); sb.appendChild(b);
            });
            right.appendChild(sb);
          }
          right.appendChild(field('セット数・付属品', x, 'set', '例：同じ色を2個セット'));
          const cs = ((cands[x.url] || {}).items) || [];
          if(cs.length){
            const d = el('details'); d.open = !x.image;
            d.appendChild(el('summary', 'cursor:pointer;color:#2563eb',
              '仕入先ページの型から選ぶ（' + cs.length + '種類）'));
            const g = el('div', 'display:flex;flex-wrap:wrap;gap:6px;margin-top:6px;max-height:260px;overflow:auto');
            cs.forEach(c => {
              const b = el('button', 'width:104px;padding:4px;border-radius:6px;cursor:pointer;background:#fff;color:#0f172a;border:2px solid '
                + (c.cn === x.cn ? '#16a34a' : '#e2e8f0'));
              b.type = 'button';
              if(c.image) b.appendChild(img(c.image, 90));
              b.appendChild(el('div', 'font-size:10px;line-height:1.3;word-break:break-all', c.cn));
              b.addEventListener('click', () => { x.cn = c.cn; x.image = c.image || ''; if(c.size){ x.size = c.size; a.size = false; } cb.checked = false; draw(); });
              g.appendChild(b);
            });
            d.appendChild(g); right.appendChild(d);
          }else if((cands[x.url] || {}).error){
            right.appendChild(el('div', 'color:#b45309;font-size:12px', '仕入先のページを読めませんでした。写真は手で入れてください'));
          }
          const bar = el('div', 'margin-top:6px;display:flex;gap:8px');
          const add = el('button', 'font-size:12px', '＋ この商品に入る型をもう1つ足す'); add.type = 'button';
          add.title = '黒・紺・赤の3個セットのように、1つの商品に違う型が入るとき';
          add.addEventListener('click', () => {
            const y = Object.assign({}, x, {cn: '', image: '', extra: '1'});
            auto.set(y, Object.assign({}, a));
            v.items.splice(v.items.indexOf(x) + 1, 0, y);
            cb.checked = false; draw();
          });
          bar.appendChild(add);
          if(x.extra){
            const del = el('button', 'font-size:12px', 'この型を外す'); del.type = 'button';
            del.addEventListener('click', () => { v.items.splice(v.items.indexOf(x), 1); draw(); });
            bar.appendChild(del);
          }
          right.appendChild(bar);
          row.appendChild(right); list.appendChild(row);
        });
        judge();
      }

      function area(label, k, ph){
        const w = el('label', 'display:block;margin-bottom:8px');
        w.appendChild(el('span', 'font-weight:700', label));
        const t = el('textarea', inCss + ';min-height:56px;resize:vertical'); t.value = v[k]; t.placeholder = ph;
        t.addEventListener('input', () => { v[k] = t.value; touched[k] = true; judge(); });
        // 空のまま離れたら「なし」にする（「ほかに注意」は空でよい）
        if(k !== 'ng') t.addEventListener('blur', () => {
          if(touched[k] && !t.value.trim()){ t.value = v[k] = 'なし'; judge(); }
        });
        tas[k] = t; w.appendChild(t); return w;
      }
      // 「あるもの」「ないもの」の下書き。写真から読み、無ければ「なし」。手で入れた所は触らない
      const tas = {}, touched = {};
      const wordNote = el('div', 'font-size:12px;color:#b45309;margin:4px 0');
      let wordsAsked = false;
      function draftWords(){
        const want = ['has', 'hasnot'].filter(k => !v[k].trim() && !touched[k]);
        const imgs = v.items.map(x => x.image).filter((s, i, l) => s && l.indexOf(s) === i);
        if(wordsAsked || !want.length || !imgs.length) return;
        wordsAsked = true;
        wordNote.textContent = '写真を読んで「あるもの」「ないもの」を書いています…（30秒ほど）';
        fetch(opt.api + '/image-requests/facts-words', {method: 'POST',
          headers: Object.assign({'Content-Type': 'application/json'}, opt.headers || {}),
          body: JSON.stringify({images: imgs.slice(0, 4), names: v.items.map(x => x.color || x.cn), note: opt.note || ''})})
          .then(r => r.ok ? r.json() : Promise.reject(new Error('HTTP ' + r.status)))
          .catch(e => ({error: '写真を読めませんでした（' + e.message + '）'}))
          .then(d => {
            want.forEach(k => { if(!touched[k] && !v[k].trim()) tas[k].value = v[k] = d[k] || 'なし'; });
            wordNote.textContent = d.error ? '⚠ ' + d.error + '。「なし」を入れたので、あれば書き足してください'
              : '「あるもの」「ないもの」は写真から入れました。実物と合っているか確かめてください';
            judge();
          });
      }
      box.appendChild(wordNote);
      box.appendChild(area('あるもの（形・部品と、その場所）', 'has', '例：透明窓は前の斜めの面に1か所。横に持ち手とラベル入れ。前にダブルファスナー'));
      box.appendChild(area('ないもの（間違えやすいもの。無ければ「なし」）', 'hasnot', '例：上の面に窓はない。充電式ではない（USBにつないでいる間だけ温まる）'));
      box.appendChild(area('ほかに注意してほしいこと（空でもよい）', 'ng', '例：同じページの「加宽版」は別の型なので使わない'));

      const foot = el('div', 'display:flex;gap:10px;align-items:center;position:sticky;bottom:-18px;background:#fff;padding:10px 0;border-top:1px solid #e2e8f0;flex-wrap:wrap');
      const conf = el('label', 'cursor:pointer'), cb = el('input'); cb.type = 'checkbox';
      conf.appendChild(cb); conf.appendChild(document.createTextNode(' 写真は、実際に仕入れる型で間違いない'));
      cb.addEventListener('change', judge);
      const okB = el('button', 'padding:8px 18px;border:0;border-radius:6px;font-weight:700;color:#fff;background:#2563eb'
        + ';cursor:pointer', opt.okLabel || 'この内容にする'); okB.type = 'button';
      const noB = el('button', 'padding:8px 14px;border:1px solid #cbd5e1;border-radius:6px;background:#fff;color:#0f172a;cursor:pointer', 'やめる'); noB.type = 'button';
      const lack = el('span', 'color:#b91c1c;flex:1;min-width:200px');
      [conf, okB, noB, lack].forEach(x => foot.appendChild(x)); box.appendChild(foot);
      function judge(){
        const m = missing(v);
        lack.textContent = m.length ? '足りないもの：' + m.join('・') : (cb.checked ? '' : '写真を確かめて、印を付けてください');
        okB.disabled = !!m.length || !cb.checked; okB.style.opacity = okB.disabled ? .45 : 1;
        // 全部の型の写真がそろってから読む（途中で読むと、選び直す前の型で書いてしまう）
        if(v.items.every(x => x.image)) draftWords();
      }
      noB.addEventListener('click', () => close(null));
      okB.addEventListener('click', () => { if(!missing(v).length && cb.checked) close(v); });
      draw();

      const ask = v.items.filter(x => x.url);
      if(ask.length){
        state.textContent = '仕入先のページから、型の写真を読んでいます…';
        const asked = v.items.slice(), names = asked.map(x => x.cn);
        fetch(opt.api + '/image-requests/facts-draft', {method: 'POST',
          headers: Object.assign({'Content-Type': 'application/json'}, opt.headers || {}),
          body: JSON.stringify({items: v.items.map(x => ({color: x.color, sku: x.sku, cn: x.cn, url: x.url}))})})
          .then(r => r.ok ? r.json() : Promise.reject(new Error('HTTP ' + r.status)))
          .then(d => {
            cands = d.candidates || {};
            (d.items || []).forEach((y, i) => {
              const x = asked[i];
              // 待っている間に手で直したものは上書きしない
              if(!x || x.image || x.cn !== names[i]) return;
              if(y.matched){ x.image = y.image || ''; x.cn = y.cn || x.cn; }
              const a = auto.get(x) || {};
              // 型の名前に寸法があれば、説明文から拾ったものより正しい
              if(y.size && (!x.size || a.size)){ x.size = y.size; a.size = false; }
            });
            state.textContent = v.items.some(x => !x.image)
              ? '⚠ どの型か決められない色があります。写真を見て選んでください' : '型の写真を入れました。合っているか確かめてください';
            draw();
          })
          .catch(e => { state.textContent = '仕入先のページを読めませんでした（' + e.message + '）。写真は手で入れてください'; });
      }
    });
  }

  window.FactCard = {open: open, missing: missing, sizesIn: sizesIn, setText: setText};
})();
