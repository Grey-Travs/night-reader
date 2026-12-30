import { useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../api'

// A link and a synopsis in, a novel being translated out. The first step only reads the
// document, so what it seems to carry on from can be put right before anything is made.
export default function NewNovelPage() {
  const [url, setUrl] = useState('')
  const [found, setFound] = useState(null)
  const [name, setName] = useState('')
  const [synopsis, setSynopsis] = useState('')
  const [joins, setJoins] = useState(true)
  const [translate, setTranslate] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [done, setDone] = useState(null)

  const attempt = async (fn) => {
    setBusy(true); setError(null)
    try { await fn() } catch (e) { setError(e) } finally { setBusy(false) }
  }

  const look = (e) => {
    e.preventDefault()
    attempt(async () => {
      const d = await api.setupLook(url.trim())
      setFound(d); setName(d.title); setJoins(!!d.series)
    })
  }
  const create = (e) => {
    e.preventDefault()
    attempt(async () => setDone(await api.setupNovel({
      url: url.trim(), name, synopsis, translate,
      continues: joins && found.series ? { kind: found.series.kind, id: found.series.id } : null,
    })))
  }

  return (
    <div className="page page-narrow">
      <h1 className="mb-1 font-reading text-2xl font-medium">Add a new novel</h1>
      <p className="mb-5 text-sm text-hint">Paste the link and the synopsis. The series, numbering, glossary and characters are set up for you.</p>
      {error && (
        <p role="alert" className="mb-3 text-sm text-danger">
          {error.detail?.message || error.message}{' '}
          {error.detail?.project_id && <Link className="underline" to={`/novel/${error.detail.project_id}`}>Open it</Link>}
        </p>
      )}

      {done ? <Done done={done} name={name} /> : !found ? (
        <form onSubmit={look} className="card flex flex-col gap-2 p-5 sm:flex-row">
          <input aria-label="Google Docs link" className="input flex-1" placeholder="https://docs.google.com/document/d/…" value={url} onChange={(e) => setUrl(e.target.value)} />
          <button className="btn btn-primary px-5 py-2" disabled={busy || !url.trim()}>{busy ? 'Reading…' : 'Next'}</button>
        </form>
      ) : (
        <form onSubmit={create} className="card space-y-4 p-5">
          <p className="text-sm text-muted">{found.chapters} chapter{found.chapters === 1 ? '' : 's'} in this document.</p>
          <label className="block text-sm font-medium">Name<input className="input mt-1 w-full font-normal" value={name} onChange={(e) => setName(e.target.value)} /></label>
          {found.series && (
            <label className="flex items-start gap-2 text-sm">
              <input type="checkbox" className="mt-1" checked={joins} onChange={(e) => setJoins(e.target.checked)} />
              <span>Carries on from <strong>{found.series.name}</strong>, starting at chapter {found.series.next_chapter}</span>
            </label>
          )}
          <label className="block text-sm font-medium">Synopsis
            <span className="mt-0.5 block text-xs font-normal text-hint">Korean, English or both. Names and pronouns are taken from it.</span>
            <textarea className="input mt-1 w-full font-normal" rows={9} value={synopsis} onChange={(e) => setSynopsis(e.target.value)} />
          </label>
          <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={translate} onChange={(e) => setTranslate(e.target.checked)} /> Start translating right away</label>
          <div className="flex justify-end gap-2">
            <button type="button" className="btn btn-ghost px-4 py-2 text-sm" disabled={busy} onClick={() => setFound(null)}>Back</button>
            <button className="btn btn-primary px-4 py-2 text-sm" disabled={busy || !name.trim()}>{busy ? 'Setting up… about a minute' : 'Set it up'}</button>
          </div>
        </form>
      )}
    </div>
  )
}

function Done({ done, name }) {
  return (
    <div className="card space-y-2 p-5 text-sm">
      <h2 className="text-base font-medium">{name} is set up</h2>
      <p>{done.queued} chapter{done.queued === 1 ? '' : 's'} queued · {done.names} name{done.names === 1 ? '' : 's'} added to the glossary</p>
      {done.unsure.length > 0 && (
        <p className="rounded-btn px-3 py-2 pill-review">
          Not sure how to spell: {done.unsure.join(', ')}. <Link className="underline" to={`/novel/${done.id}/glossary`}>Check them in the glossary</Link>
        </p>
      )}
      {done.problems.map((p) => <p key={p} role="alert" className="rounded-btn px-3 py-2 pill-review">{p}</p>)}
      <div className="flex gap-2 pt-2">
        <Link className="btn btn-primary px-3 py-1.5 text-xs" to={`/novel/${done.id}`}>Open the novel</Link>
        {done.series_id && <Link className="btn btn-ghost px-3 py-1.5 text-xs" to={`/series/${done.series_id}`}>Check the numbering</Link>}
      </div>
    </div>
  )
}
