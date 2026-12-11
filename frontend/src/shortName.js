/**
 * 商品名を短い呼び名にする。
 *
 * Amazonの商品名は検索に出すためのキーワードを並べてあるので、
 * そのまま並べると表が横に伸びて数字が見えなくなる。画面で要るのは
 * 「どの商品か」だけなので、頭の【売り文句】と後ろのキーワードを落とす。
 * 元の名前は title= でマウスを乗せれば出す。
 */
export function shortName(name) {
  let t = String(name || '').trim()
  if (!t) return '—'
  // 【厚手10cmで腰・お尻快適】のような売り文句は、どれも同じ用途なので落とす
  t = t.replace(/^[【\[][^】\]]*[】\]]\s*/, '').trim()
  // 「帽子収納 キャップ収納 帽子ケース 透明窓 防塵 …」の頭だけ取る
  const words = t.split(/[\s　]+/).filter(Boolean)
  // 頭から3語（だいたい商品の種類が分かる）。足りなければあるだけ
  let out = words.slice(0, 3).join(' ')
  if (out.length > 22) out = out.slice(0, 22)
  return out || t.slice(0, 22)
}
