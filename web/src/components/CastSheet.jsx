import { useEffect, useState } from 'react'
import { api } from '../api'

// Who the characters are, as the translator sees them. Read-only: a name or pronoun fixed
// in the glossary below wins over these notes.
export default function CastSheet({ pid }) {
  const [data, setData] = useState(null)
  useEffect(() => {
    let alive = true
    setData(null)
    api.cast(pid).then((d) => { if (alive) setData(d) }).catch(() => {})
    return () => { alive = false }
  }, [pid])
  if (!data?.cast?.length) return null
  return (
    <details className="card mb-6 p-4">
      <summary className="cursor-pointer text-sm font-medium">
        Characters ({data.cast.length}) <span className="font-normal text-hint">{data.chapter ? `as of chapter ${data.chapter}` : 'from the synopsis'}</span>
      </summary>
      <ul className="mt-2 divide-y divide-[var(--border)] text-sm">
        {data.cast.map((c) => (
          <li key={c.korean || c.english} className="py-1.5">
            <span className="font-medium">{c.english}</span> <span className="text-xs text-hint">{c.korean}</span>
            {c.pronoun && <span className="ml-2 pill pill-queued !px-1.5 !py-0 text-[11px]">{c.pronoun}</span>}
            {(c.relations || c.register) && <div className="text-xs text-muted">{[c.relations, c.register].filter(Boolean).join(' · ')}</div>}
          </li>
        ))}
      </ul>
      {data.so_far && <p className="mt-2 text-xs text-muted"><strong>Story so far:</strong> {data.so_far}</p>}
      <p className="mt-2 text-xs text-hint">To correct a name or pronoun, add or edit it in the glossary. That always wins.</p>
    </details>
  )
}
