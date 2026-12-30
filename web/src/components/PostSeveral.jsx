import { useState } from 'react'
import { api } from '../api'

// Several novels in one press: tick them, read the one summary, start. The extension then
// goes from page to page, and stops everything at the first thing that goes wrong.
export default function PostSeveral({ rows, onStarted }) {
  const [open, setOpen] = useState(false)
  const [picked, setPicked] = useState(() => new Set())
  const [plan, setPlan] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  if (rows.length < 2) return null
  if (!open) return <button className="btn btn-ghost mb-6 px-3 py-1.5 text-xs" onClick={() => setOpen(true)}>Post several novels in one go</button>

  const attempt = async (fn) => {
    setBusy(true); setError('')
    try { await fn() } catch (e) { setError(e.message || 'That did not work.') } finally { setBusy(false) }
  }
  const toggle = (sid) => { setPlan(null); setPicked((s) => { const n = new Set(s); n.has(sid) ? n.delete(sid) : n.add(sid); return n }) }
  const sids = rows.map((r) => r.sid).filter((s) => picked.has(s))
  const bad = (plan || []).some((n) => n.problem)
  const total = (plan || []).reduce((n, r) => n + r.count, 0)

  return (
    <section className="card mb-6 p-3" aria-label="Post several novels">
      <h3 className="text-sm font-medium">Post several novels in one go</h3>
      <div className="mt-2 space-y-1">
        {rows.map((r) => (
          <label key={r.sid} className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={picked.has(r.sid)} onChange={() => toggle(r.sid)} /> {r.name}
            <span className="text-xs text-muted">{r.ready + (r.side_ready || 0)} ready</span>
          </label>
        ))}
      </div>
      {plan && (
        <ul className="mt-3 divide-y divide-[var(--border)] border-t border-line text-sm" aria-label="What will be posted">
          {plan.map((n) => (
            <li key={n.sid} className="py-2">
              <span className="font-medium">{n.name}</span>{' '}
              {n.count > 0 && <span className="text-muted">{n.first}{n.count > 1 ? ` → ${n.last}` : ''} · {n.free} free, {n.paid} at {n.coins} coins</span>}
              {n.problem && <span className="block text-danger">{n.problem}</span>}
            </li>
          ))}
        </ul>
      )}
      {error && <p role="alert" className="mt-2 text-sm text-danger">{error}</p>}
      <div className="mt-3 flex items-center gap-3">
        {!plan ? (
          <button className="btn btn-ghost px-3 py-1.5 text-xs" disabled={busy || !sids.length}
            onClick={() => attempt(async () => setPlan((await api.batchPlan(sids)).novels))}>Show what will be posted</button>
        ) : (
          <button className="btn btn-primary px-3 py-1.5 text-xs" disabled={busy || bad || !total}
            onClick={() => attempt(async () => { await api.startBatch(sids); setPlan(null); setPicked(new Set()); onStarted?.(sids[0], total) })}>
            Post {total} chapters, public
          </button>
        )}
        <span className="text-xs text-hint">Keep one meiko.studio tab open. If anything goes wrong, the novels after it are called off.</span>
      </div>
    </section>
  )
}
