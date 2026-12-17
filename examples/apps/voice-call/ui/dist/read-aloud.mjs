import { s as p, f as h } from "./text.mjs";
const c = (n, o, e) => n.fetch(o, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(e) });
function y(n, o, e) {
  const r = n.theme() === "dark";
  document.body.innerHTML = `<div style="padding:10px;font:13px system-ui;color:${r ? "#eee" : "#222"}">
    <button id="go" style="font:inherit;padding:6px 14px;border-radius:8px;border:0;background:#9046ff;color:#fff">▶ 朗读</button>
    <span id="st" style="margin-left:8px;opacity:.7"></span></div>`, e.resize({ width: 240, height: 52 });
  let t = null;
  document.getElementById("go").onclick = async () => {
    t = t ?? new AudioContext(), await t.resume();
    const d = document.getElementById("st");
    for (let i = 0; i < o.length; i++) {
      d.textContent = `${i + 1} / ${o.length}`;
      const a = await c(n, "tts", { text: o[i] });
      if (!a.ok) {
        e.error(`朗读失败：HTTP ${a.status}`);
        return;
      }
      const u = await t.decodeAudioData(await a.arrayBuffer());
      await new Promise((f) => {
        const s = t.createBufferSource();
        s.buffer = u, s.connect(t.destination), s.onended = () => f(), s.start();
      }), e.resize({ width: 240, height: 52 });
    }
    e.close();
  };
}
function g(n) {
  return {
    async invoke(o, e) {
      const r = p(h(o.text));
      if (!r.length) {
        e.error("这条消息里没有能读的文字");
        return;
      }
      const t = await c(n, "speak", { parts: r }).catch(() => null);
      if (t != null && t.ok) {
        e.close();
        return;
      }
      if ((t == null ? void 0 : t.status) === 409) {
        y(n, r, e);
        return;
      }
      e.error(`朗读失败：${t ? `HTTP ${t.status}` : "后端没响应"}`);
    }
  };
}
function l(n) {
  return {
    async invoke(o, e) {
      await c(n, "speak/stop", {}).catch(() => null), e.close();
    }
  };
}
export {
  g as activate,
  l as activateStop
};
