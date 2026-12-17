const i = { image: "（图在屏幕上）", code: "（代码在屏幕上）", link: "（链接在屏幕上）", path: "（路径在屏幕上）" };
function o(t, e = i) {
  let r = t;
  for (let n = ""; n !== r; )
    n = r, r = r.replace(/<!--[\s\S]*?-->/g, "");
  return r.replace(/^\s*\[OPTIONS:.*\]\s*$/gm, "").replace(/<mcwidget[\s\S]*?<\/mcwidget>/g, e.image).replace(/```[\s\S]*?```/g, e.code).replace(/^\s*\|.*\|\s*$/gm, "").replace(/!\[[^\]]*\]\([^)]*\)/g, "").replace(/\[([^\]]+)\]\([^)]*\)/g, "$1").replace(/https?:\/\/\S+/g, e.link).replace(/`([^`]*)`/g, (n, s) => s.includes("/") ? e.path : s).replace(/[*_#<>]/g, "").replace(/^\s*[-•]\s+/gm, "").replace(/\n{2,}/g, `
`).trim();
}
const u = new RegExp(
  "^(" + [
    "谢谢(大家|观看|收看)?[。!！]*",
    "字幕.*",
    "请不吝点赞.*",
    ".*独播剧场.*",
    ".*YoYo Television.*",
    ".*(Amara\\.org|Sous-titrage|ご視聴ありがとうございました).*",
    "thank you\\.?",
    "thanks for watching.*",
    "terima kasih[.!]?( terima kasih[.!]?)*",
    "you",
    "\\.+",
    "。+"
  ].join("|") + ")$",
  "i"
), l = /^[嗯啊哦呃唔哼哈嘿喂诶欸额噢呀啦吧了呵哎唉呜嘛恩昂嗷nmhaoeuNMHAOEU，。！？!?,.~…\-\s]+$/;
function c(t) {
  const e = t.trim();
  return e.length === 0 || u.test(e);
}
function p(t) {
  const e = t.trim();
  return !e || l.test(e) ? !1 : /[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af\u0600-\u06ff]/.test(e) ? !0 : new RegExp("\\p{L}{2,}", "u").test(e);
}
function f(t) {
  const e = t.split(new RegExp("(?<=[。！？!?；;\\n])")), r = [];
  for (const n of e) {
    const s = n.trim();
    s && (s.length > 80 ? r.push(...s.split(new RegExp("(?<=[，,])")).map((a) => a.trim()).filter(Boolean)) : r.push(s));
  }
  return r;
}
function g(t) {
  const e = t.replace(/[\s，。！？,.!?~…]/g, "");
  return !e || e.length > 16 ? null : /(正常|恢复|原来|默认)(的)?(语速|速度)|^normalspeed$|^resetspeed$/i.test(e) ? "reset" : /^(你)?(说|讲|念|读)?(得)?(慢|满)(一)?(点|些)(说|讲|念|读)?(吧|啊|呀|好吗)?$|^(你)?(说|讲|念|读)(得)?太快(了)?|^太快了$|^(speak|talk)?slower(please)?$|^slowdown(please)?$/i.test(e) ? "slower" : /^(你)?(说|讲|念|读)(得)?快(一)?(点|些)(吧|啊|呀|好吗)?$|^快(一)?(点|些)(说|讲|念|读)$|^(你)?(说|讲|念|读)(得)?太慢(了)?|^(speak|talk)?faster(please)?$|^speedup(please)?$/i.test(e) ? "faster" : null;
}
function m(t, e) {
  if (e === "reset") return 1;
  const r = Math.min(1.6, Math.max(0.6, t * (e === "slower" ? 0.85 : 1.15)));
  return Math.round(r * 100) / 100;
}
function h(t, e, r, n, s = !1) {
  const a = e + r;
  return t < a ? Math.max(500, a - t) : s && t < a + 3e4 || n && t < a + 8e3 ? 400 : 0;
}
export {
  p as a,
  h as b,
  o as f,
  c as i,
  m as n,
  g as r,
  f as s
};
