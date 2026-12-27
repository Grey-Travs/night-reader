import { useEffect, useState } from 'react'
import { api } from '../api'
import { ago } from '../posting'

// Whether meiko still works the way posting expects, as last seen by the extension.
export default function SiteHealth() {
  const [health, setHealth] = useState(null)
  useEffect(() => {
    let alive = true
    const look = () => api.siteHealth().then((h) => { if (alive) setHealth(h) }).catch(() => {})
    look()
    const id = setInterval(look, 30000)
    return () => { alive = false; clearInterval(id) }
  }, [])
  if (!health) return null

  if (health.status === 'changed') {
    return (
      <div role="alert" className="mb-4 rounded-card px-4 py-3 text-sm pill-review">
        <div className="font-medium">meiko has changed. Hold off posting until this is fixed.</div>
        <ul className="mt-1 list-disc pl-5">{(health.problems || []).map((p) => <li key={p}>{p}</li>)}</ul>
        <div className="mt-1 text-xs opacity-80">
          Seen {ago(health.checked_at * 1000)}{health.ok_at ? `, last working ${ago(health.ok_at * 1000)}` : ''}.
          Show this message to Claude to have it fixed.
        </div>
      </div>
    )
  }
  const [dot, text] = health.status === 'signed-out'
    ? ['var(--b-review-tx)', 'Your meiko sign-in has run out. Refresh the meiko tab.']
    : health.status !== 'ok' ? ['var(--line-strong)', 'meiko not checked yet. Open a series page on meiko.studio.']
      : health.stale ? ['var(--line-strong)', `meiko was working ${ago(health.checked_at * 1000)}. Open a series page there to check again.`]
        : ['var(--accent)', `meiko is working normally · checked ${ago(health.checked_at * 1000)}`]
  return (
    <div className="mb-4 flex items-center gap-2 text-xs text-hint">
      <span aria-hidden="true" className="inline-block h-2 w-2 shrink-0 rounded-full" style={{ background: dot }} />
      {text}
    </div>
  )
}
