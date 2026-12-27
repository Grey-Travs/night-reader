import { useState } from 'react'
import { api } from '../api'

// What the meaning check doubted about a finished chapter: the Korean, the English, and
// what differs. It is advice, so every finding can be set aside, and nothing here blocks
// reading or posting.

export const MEANING_LABEL = {
  'wrong-meaning': 'Different meaning',
  'wrong-speaker': 'Wrong person',
  missing: 'Left out',
  added: 'Not in the Korean',
}

const flat = (s) => (s || '')
  .replace(/[“”]/g, '"').replace(/[‘’]/g, "'").replace(/[*_]+/g, '').replace(/\s+/g, ' ').trim()

/** The paragraph a finding is about, or -1 (a missing line has none). */
export function paragraphOf(issue, blocks) {
  const want = flat(issue.english)
  return want ? blocks.findIndex((b) => flat(b.text).includes(want)) : -1
}

export default function MeaningNotes({ pid, index, issues, blocks = [], onRewrite, onChanged }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  if (!issues?.length) return null

  async function dismiss(issue) {
    setBusy(true); setError(null)
    try {
      await api.dismissMeaning(pid, index, issue && { korean: issue.korean, english: issue.english })
      onChanged?.()
    } catch (e) { setError(String(e.message || e)) }
    finally { setBusy(false) }
  }

  return (
    <section aria-label="Possible meaning mistakes" className="mx-auto mb-6 rounded-card border border-line px-4 py-3 text-sm" style={{ maxWidth: '68ch', background: 'var(--b-muted-bg)' }}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="font-medium">
          {issues.length === 1 ? '1 possible meaning mistake' : `${issues.length} possible meaning mistakes`}
        </div>
        {issues.length > 1 && (
          <button onClick={() => dismiss(null)} disabled={busy} className="btn btn-ghost px-2.5 py-1 text-xs">All fine</button>
        )}
      </div>
      <p className="mt-0.5 text-xs text-hint">Claude compared this chapter with the Korean. It can be wrong, so have a look before changing anything.</p>
      <ul className="mt-2 divide-y divide-line">
        {issues.map((issue) => {
          const at = paragraphOf(issue, blocks)
          return (
            <li key={`${issue.korean}|${issue.english}`} className="py-3">
              <div className="text-xs font-medium text-muted">{MEANING_LABEL[issue.kind] || 'Check this'}</div>
              <p className="mt-1">{issue.reason}</p>
              {issue.english && <p className="mt-1 text-muted">English: “{issue.english}”</p>}
              {issue.korean && <p className="mt-1 text-muted" lang="ko">Korean: {issue.korean}</p>}
              <div className="mt-2 flex gap-2">
                {at >= 0 && onRewrite && (
                  <button onClick={() => onRewrite(at)} className="btn btn-ghost px-2.5 py-1 text-xs">Rewrite this paragraph</button>
                )}
                <button onClick={() => dismiss(issue)} disabled={busy} className="btn btn-ghost px-2.5 py-1 text-xs">It’s fine</button>
              </div>
            </li>
          )
        })}
      </ul>
      {error && <div className="mt-2 text-xs" style={{ color: 'var(--b-review-tx)' }}>{error}</div>}
    </section>
  )
}
