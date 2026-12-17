// Message actions "朗读" and "停止朗读".
//
// On a computer running Kiro Crew locally, the app backend plays the reply on
// the computer's own speakers, so this frame hands the text over and closes at
// once: one click, nothing left on screen, and reading goes on while the user
// scrolls, clicks elsewhere or switches chats. Where the backend has no
// speakers (KiroCrew on AgentCore), it falls back to playing inside the frame.
import { forSpeech, splitSentences } from './text'

interface Call {
  resize(size: { width: number; height: number }): void
  close(): void
  error(message: string): void
}
interface Message { text: string; truncated: boolean }
interface Ctx {
  theme(): 'dark' | 'light'
  fetch(path: string, init?: RequestInit): Promise<Response>
}

const post = (ctx: Ctx, path: string, body: unknown) =>
  ctx.fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })

/** Fallback: play in the frame with Web Audio (needs one click in the frame). */
function framePlayer(ctx: Ctx, parts: string[], call: Call) {
  const dark = ctx.theme() === 'dark'
  document.body.innerHTML = `<div style="padding:10px;font:13px system-ui;color:${dark ? '#eee' : '#222'}">
    <button id="go" style="font:inherit;padding:6px 14px;border-radius:8px;border:0;background:#9046ff;color:#fff">▶ 朗读</button>
    <span id="st" style="margin-left:8px;opacity:.7"></span></div>`
  call.resize({ width: 240, height: 52 })
  let audio: AudioContext | null = null
  ;(document.getElementById('go') as HTMLButtonElement).onclick = async () => {
    audio = audio ?? new AudioContext()
    await audio.resume()
    const st = document.getElementById('st') as HTMLElement
    for (let i = 0; i < parts.length; i++) {
      st.textContent = `${i + 1} / ${parts.length}`
      const r = await post(ctx, 'tts', { text: parts[i] })
      if (!r.ok) { call.error(`朗读失败：HTTP ${r.status}`); return }
      const buf = await audio.decodeAudioData(await r.arrayBuffer())
      await new Promise<void>((done) => {
        const s = audio!.createBufferSource()
        s.buffer = buf
        s.connect(audio!.destination)
        s.onended = () => done()
        s.start()
      })
      call.resize({ width: 240, height: 52 })
    }
    call.close()
  }
}

export function activate(ctx: Ctx) {
  return {
    async invoke(message: Message, call: Call) {
      const parts = splitSentences(forSpeech(message.text))
      if (!parts.length) { call.error('这条消息里没有能读的文字'); return }
      const r = await post(ctx, 'speak', { parts }).catch(() => null)
      if (r?.ok) { call.close(); return }
      if (r?.status === 409) { framePlayer(ctx, parts, call); return }
      call.error(`朗读失败：${r ? `HTTP ${r.status}` : '后端没响应'}`)
    },
  }
}

/** Second action: stop whatever is being read. */
export function activateStop(ctx: Ctx) {
  return {
    async invoke(_m: Message, call: Call) {
      await post(ctx, 'speak/stop', {}).catch(() => null)
      call.close()
    },
  }
}
