import { useEffect, useState } from 'react'
import { useOutletContext } from 'react-router-dom'
import { api } from '../api'
import { Dot } from '../components/ui'
import RemoteAccess from '../components/RemoteAccess'
import TelegramBot from '../components/TelegramBot'
import ThisComputer from '../components/ThisComputer'
import Backups from '../components/Backups'

const MODELS = [
  { id: 'claude-opus-5-5', label: 'Opus 5.5 — best quality (recommended)' },
  { id: 'claude-sonnet-5-5', label: 'Sonnet 5.5 — near-Opus quality, faster' },
  { id: 'claude-haiku-4-5', label: 'Haiku 4.5 — fastest, simplest' },
]
const EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max']

export default function SettingsPage() {
  const { status, setStatus, onSetup } = useOutletContext()
  const [s, setS] = useState(null)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState(null)
  const [connecting, setConnecting] = useState(false)

  useEffect(() => { api.settings().then(setS).catch((e) => setError(String(e.message || e))) }, [])

  async function save(patch) {
    setError(null)
    const prev = s  // snapshot for rollback if the save fails
    setS((p) => ({ ...p, ...patch }))
    try {
      await api.updateSettings(patch)
      setSaved(true)
      setTimeout(() => setSaved(false), 1800)
    } catch (e) {
      setS(prev)  // don't leave the UI showing a value that was never persisted
      setError(String(e.message || e))
    }
  }

  // `write` also asks for permission to CREATE documents, which the Google Doc export
  // needs. It has to be passed all the way down: a cached read-only token stays perfectly
  // valid, so without it the consent screen is never reached and pressing this appears to
  // do nothing at all.
  async function reconnectGoogle(write = false) {
    setConnecting(write ? 'write' : 'read'); setError(null)
    try {
      await api.googleLogin(write)
      setStatus?.(await api.status())
    } catch (e) {
      setError(String(e.message || e))
    } finally {
      setConnecting(false)
    }
  }

  return (
    <div className="page page-narrow">
      <h1 className="mb-6 font-reading text-2xl font-medium">Settings</h1>
      {error && <div className="mb-4 rounded-btn px-3 py-2 text-sm pill-review">{error}</div>}

      <section className="card mb-6 space-y-5 p-6">
        <h2 className="text-base font-medium">Translation</h2>
        {!s ? (
          <div className="text-hint">Loading…</div>
        ) : (
          <>
            <label className="block">
              <span className="text-sm font-medium">Translation model</span>
              <select value={s.model} onChange={(e) => save({ model: e.target.value })} className="input mt-1 w-full">
                {MODELS.map((m) => <option key={m.id} value={m.id}>{m.label}</option>)}
                {!MODELS.some((m) => m.id === s.model) && <option value={s.model}>{s.model}</option>}
              </select>
            </label>

            <label className="block">
              <span className="text-sm font-medium">Effort</span>
              <select value={s.effort} onChange={(e) => save({ effort: e.target.value })} className="input mt-1 w-full">
                {EFFORTS.map((e) => <option key={e} value={e}>{e}</option>)}
              </select>
              <span className="mt-1 block text-xs text-hint">Higher effort = more careful translation, more plan usage. “high” is a good default.</span>
            </label>

            <label className="block">
              <span className="text-sm font-medium">AI deep-check after translation</span>
              <select value={s.deep_check || 'flagged'} onChange={(e) => save({ deep_check: e.target.value })} className="input mt-1 w-full">
                <option value="off">Off — fast checks only</option>
                <option value="flagged">Flagged chapters only (cheaper)</option>
                <option value="always">Every chapter (max safety)</option>
              </select>
              <span className="mt-1 block text-xs text-hint">
                A second AI pass that reads each finished chapter for stray notes/leaks the fast checks can miss, and removes them automatically.
                “Every chapter” catches the most but adds ~1 Claude call per chapter.
              </span>
            </label>

            <label className="flex items-start gap-3">
              <input
                type="checkbox" className="mt-1" checked={s.story_memory !== false}
                onChange={(e) => save({ story_memory: e.target.checked })}
              />
              <span>
                <span className="text-sm font-medium">Remember the story from chapter to chapter</span>
                <span className="mt-0.5 block text-xs text-hint">
                  Each chapter is translated knowing what came before and who is who, so names, pronouns and voices stay the same. Adds one small Claude call per chapter.
                </span>
              </span>
            </label>

            <label className="flex items-start gap-3">
              <input
                type="checkbox" className="mt-1" checked={s.polish !== false}
                onChange={(e) => save({ polish: e.target.checked })}
              />
              <span>
                <span className="text-sm font-medium">Smooth stiff lines</span>
                <span className="mt-0.5 block text-xs text-hint">
                  Claude rereads each chapter beside the Korean and rewrites only the lines that sound stiff, keeping their meaning. Adds one Claude call per chapter.
                </span>
              </span>
            </label>

            <label className="flex items-start gap-3">
              <input
                type="checkbox" className="mt-1" checked={s.meaning_check !== false}
                onChange={(e) => save({ meaning_check: e.target.checked })}
              />
              <span>
                <span className="text-sm font-medium">Check the meaning against the Korean</span>
                <span className="mt-0.5 block text-xs text-hint">
                  After each new chapter, Claude compares it with the Korean and points out
                  wrong meanings, missing lines or the wrong speaker. It changes nothing by
                  itself. Adds one Claude call per chapter.
                </span>
              </span>
            </label>

            <label className="flex items-start gap-3">
              <input
                type="checkbox" className="mt-1" checked={s.quick_look !== false}
                onChange={(e) => save({ quick_look: e.target.checked })}
              />
              <span>
                <span className="text-sm font-medium">Quick look at each photo while you shoot</span>
                <span className="mt-0.5 block text-xs text-hint">
                  A fast model glances at each page photo the phone app takes, so one that
                  can’t be read is flagged while the book is still open at that page. Uses a
                  little of your Claude plan.
                </span>
              </span>
            </label>

            <div className="text-xs text-hint">
              Validation thresholds and other tunables live in <code className="rounded px-1 font-mono" style={{ background: 'var(--b-muted-bg)' }}>config.toml</code>.
            </div>
            {saved && <div className="text-sm" style={{ color: 'var(--accent-text)' }}>Saved · applies to the next chapter.</div>}
          </>
        )}
      </section>

      <section className="card space-y-4 p-6">
        <h2 className="text-base font-medium">Connections</h2>
        <div className="flex flex-wrap items-center gap-4 text-sm">
          <span className="flex items-center gap-1.5"><Dot ok={status?.google_logged_in} /> Google {status?.google_logged_in ? 'connected' : 'not connected'}</span>
          <span className="flex items-center gap-1.5"><Dot ok={status?.claude_logged_in} /> Claude {status?.claude_logged_in ? 'connected' : 'not connected'}</span>
        </div>
        <div className="flex flex-wrap gap-2">
          <button onClick={() => reconnectGoogle(false)} disabled={!!connecting} className="btn btn-ghost px-4 py-2 text-sm">{connecting === 'read' ? 'Opening Google…' : 'Reconnect Google'}</button>
          {status?.google_logged_in && !status?.google_can_write && (
            <button onClick={() => reconnectGoogle(true)} disabled={!!connecting} className="btn btn-ghost px-4 py-2 text-sm" title="Asks Google for permission to create documents, which the Google Doc export needs. It reaches only files this app creates — never anything already in your Drive.">
              {connecting === 'write' ? 'Opening Google…' : 'Allow writing to Docs'}
            </button>
          )}
          <button onClick={() => onSetup?.()} className="btn btn-ghost px-4 py-2 text-sm">Run full setup…</button>
        </div>
        <p className="text-xs text-hint">
          Google is needed only for reading Google Docs. Pasted-text novels work without it.
          {status?.google_logged_in && !status?.google_can_write
            && ' Writing is a separate permission, asked for only if you want the Google Doc export.'}
          {status?.google_can_write
            && ' Night Reader can also create documents — it reaches only the files it creates itself.'}
        </p>
      </section>

      <RemoteAccess />
      <TelegramBot />
      <ThisComputer />
      <Backups />
    </div>
  )
}
