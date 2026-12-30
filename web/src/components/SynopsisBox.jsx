import { useState } from 'react'
import { api } from '../api'

const KOREAN = /[가-힣]/

/**
 * The English synopsis readers see, with a button for when there isn't one: it is put into
 * English from the Korean in the box, or written from the first chapters when the box is
 * empty. What comes back only fills the box; it is kept when the person saves.
 */
export default function SynopsisBox({ novelId, value, onChange, rows = 5 }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const korean = KOREAN.test(value)

  async function write() {
    setBusy(true); setError('')
    try { onChange((await api.writeSynopsis(novelId, value)).synopsis) }
    catch (e) { setError(e.message || 'It could not be written.') } finally { setBusy(false) }
  }

  return (
    <div>
      <label className="block text-xs text-muted">Synopsis in English, for readers
        <textarea className="input mt-1 w-full" rows={rows} value={value} disabled={busy} onChange={(e) => onChange(e.target.value)} />
      </label>
      {(korean || !value.trim()) && (
        <p className="mt-1 flex flex-wrap items-center gap-2 text-xs text-hint">
          <button type="button" className="btn btn-ghost px-3 py-1 text-xs" disabled={busy} onClick={write}>
            {busy ? 'Writing, about a minute…' : korean ? 'Put it into English' : 'Write one for me'}
          </button>
          {!busy && !korean && 'From the first chapters. Or paste the Korean one here first.'}
        </p>
      )}
      {error && <p role="alert" className="mt-1 text-xs text-danger">{error}</p>}
    </div>
  )
}
