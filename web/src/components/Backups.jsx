import { useEffect, useState } from 'react'
import { api } from '../api'

// Settings → Backups: a copy of every novel, setting and key, made every week and put in
// a folder that Google Drive (or anything else) carries off this computer.

const when = (s) => new Date(s * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })

export default function Backups() {
  const [state, setState] = useState(null)
  const [folder, setFolder] = useState('')
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(null)

  function take(s) { setState(s); setFolder(s.folder || s.suggested || '') }
  useEffect(() => { api.autoBackup().then(take).catch((e) => setError(e.message || String(e))) }, [])

  async function act(what, call) {
    setBusy(what); setError(null)
    try { take(await call()) }
    catch (e) {
      setError(e.message || String(e))
      api.autoBackup().then(setState).catch(() => {})
    } finally { setBusy(null) }
  }

  const last = state?.last || {}
  const failed = last.failed_at && last.failed_at > (last.ok_at || 0)

  return (
    <section className="card mt-6 space-y-4 p-6" aria-label="Backups">
      <h2 className="text-base font-medium">Backups</h2>
      {error && <div className="rounded-btn px-3 py-2 text-sm pill-review">{error}</div>}
      {!state ? (!error && <div className="text-hint">Loading…</div>) : (
        <>
          <label className="flex items-start gap-3 text-sm">
            <input type="checkbox" className="mt-0.5" checked={state.on} disabled={!!busy}
              onChange={(e) => act('save', () => api.updateAutoBackup({ on: e.target.checked, folder }))} />
            <span>
              <span className="font-medium">Back everything up by itself</span>
              <span className="mt-0.5 block text-xs text-hint">
                Every novel, setting and key, in one zip that is tested before it’s kept. It
                waits until nothing is being translated, and tells you if one fails. The zip
                holds your keys, so don’t share the folder.
              </span>
            </span>
          </label>

          <label className="block text-sm">
            <span className="font-medium">Folder</span>
            <span className="mt-1 flex gap-2">
              <input className="input min-w-0 flex-1" value={folder} placeholder="G:\My Drive\Night Reader Backups"
                onChange={(e) => setFolder(e.target.value)} />
              {folder !== state.folder && (
                <button className="btn btn-ghost px-3 py-1.5 text-xs" disabled={!!busy || !folder.trim()}
                  onClick={() => act('save', () => api.updateAutoBackup({ folder }))}>Save</button>
              )}
            </span>
          </label>

          <div className="flex flex-wrap gap-4 text-sm">
            <label>Every{' '}
              <select className="input" value={state.every_days} disabled={!!busy}
                onChange={(e) => act('save', () => api.updateAutoBackup({ every_days: Number(e.target.value) }))}>
                {[...new Set([1, 3, 7, 14, state.every_days])].sort((a, b) => a - b).map((n) => <option key={n} value={n}>{n === 1 ? 'day' : `${n} days`}</option>)}
              </select>
            </label>
            <label>Keep the newest{' '}
              <select className="input" value={state.keep} disabled={!!busy}
                onChange={(e) => act('save', () => api.updateAutoBackup({ keep: Number(e.target.value) }))}>
                {[...new Set([2, 4, 8, 12, state.keep])].sort((a, b) => a - b).map((n) => <option key={n} value={n}>{n}</option>)}
              </select>
            </label>
          </div>

          <div className="text-sm">
            {last.ok_at ? (
              <div>
                Last backup: {when(last.ok_at)} · {last.novels} novels · {Math.round(last.bytes / 1e6)} MB
                {state.uploaded === true && ' · uploaded to Google'}
                {state.uploaded === false && ' · still uploading to Google'}
              </div>
            ) : <div className="text-hint">No backup made here yet.</div>}
            {failed && (
              <div className="mt-1 rounded-btn px-3 py-2 pill-review">
                The backup on {when(last.failed_at)} didn’t work: {last.error}
              </div>
            )}
          </div>

          <button className="btn btn-ghost px-4 py-2 text-sm" disabled={!!busy || state.running || !state.folder}
            onClick={() => act('run', () => api.runAutoBackup())}>
            {busy === 'run' || state.running ? 'Backing up… this takes a few minutes' : 'Back up now'}
          </button>
        </>
      )}
    </section>
  )
}
