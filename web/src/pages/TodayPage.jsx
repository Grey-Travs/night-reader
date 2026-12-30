import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../api'
import { clockTime } from '../activity'
import { formatRuns } from '../posting'
import { SkeletonRows } from '../components/ui'

// What there is to do, each line leading to where it is done.

const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`

function Section({ title, count, action, children }) {
  return (
    <section className="card mb-4 p-4" aria-label={title}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-medium">{title}{count != null && <span className="ml-2 text-sm text-muted">{count}</span>}</h2>
        {action}
      </div>
      {children}
    </section>
  )
}

function Row({ to, name, children }) {
  return (
    <li className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 py-2 text-sm">
      <Link to={to} className="min-w-0 font-medium hover:text-accent-text hover:underline">{name}</Link>
      <span className="text-xs text-muted">{children}</span>
    </li>
  )
}

const List = ({ children }) => <ul className="mt-1 divide-y divide-[var(--border)]">{children}</ul>

export default function TodayPage() {
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')

  const load = useCallback(() => api.today().then((d) => { setData(d); setError('') })
    .catch((e) => setError(e.message || 'Today could not be loaded.')), [])
  const looking = !!data?.new_chapters?.look?.running
  useEffect(() => {
    load()
    const id = setInterval(load, looking ? 3000 : 30000)
    return () => clearInterval(id)
  }, [load, looking])

  const run = async (key, fn) => {
    setBusy(key)
    try { await fn(); await load() } catch (e) { setError(e.message || 'That did not work.') } finally { setBusy('') }
  }

  if (!data) return <div className="page page-narrow">{error ? <p role="alert" className="text-sm text-danger">{error}</p> : <SkeletonRows rows={5} />}</div>

  const { ready, review, unpriced = [], new_chapters: fresh, notes, activity } = data
  const known = data.unlinked.filter((u) => u.match)
  const unlinked = data.unlinked.filter((u) => !u.match)
  const total = ready.reduce((n, r) => n + r.ready + r.side_ready, 0)
  const jobs = activity?.jobs || []
  const { look } = fresh

  return (
    <div className="page page-narrow">
      <div className="mb-6 flex flex-wrap items-center justify-between gap-3">
        <h1 className="font-reading text-2xl font-medium">Today</h1>
        <Link to="/new" className="btn btn-primary px-3 py-1.5 text-sm">Add a new novel</Link>
      </div>
      {error && <p role="alert" className="mb-3 text-sm text-danger">{error}</p>}

      <Section title="Ready to post" count={total || null}
        action={ready.length > 0 && <Link to="/posting" className="btn btn-ghost px-3 py-1 text-xs">Open Posting</Link>}>
        {ready.length === 0 ? <p className="mt-1 text-sm text-hint">Nothing is waiting to be posted.</p> : (
          <List>
            {ready.map((r) => (
              <Row key={r.sid} to={`/posting?sid=${r.sid}`} name={r.name}>
                {[r.ready > 0 && `ch ${formatRuns(r.numbers)}`, r.side_ready > 0 && plural(r.side_ready, 'side chapter')].filter(Boolean).join(' · ')}
              </Row>
            ))}
          </List>
        )}
      </Section>

      <Section title="New chapters"
        action={(
          <button className="btn btn-ghost px-3 py-1 text-xs" disabled={looking || busy === 'look'}
            onClick={() => run('look', api.lookForNewChapters)}>
            {looking ? `Checking ${look.done} of ${look.total}…` : 'Check now'}
          </button>
        )}>
        {look.error && <p className="mt-1 text-sm text-danger">The Google Docs couldn’t be checked: {look.error}</p>}
        {fresh.found.length === 0 && <p className="mt-1 text-sm text-hint">None waiting.{fresh.last_look ? ` Last checked around ${clockTime(fresh.last_look)}.` : ''}</p>}
        {fresh.found.length > 0 && (
          <List>
            {fresh.found.map((f) => (
              <li key={f.id} className="flex items-center justify-between gap-3 py-2 text-sm">
                <span><Link to={`/novel/${f.id}`} className="font-medium hover:underline">{f.name}</Link> <span className="text-xs text-muted">{plural(f.count, 'new chapter')}, from tab {f.first}</span></span>
                <button className="btn btn-ghost px-2 py-1 text-xs" disabled={busy === f.id} onClick={() => run(f.id, () => api.takeNewChapters(f.id))}>Translate</button>
              </li>
            ))}
          </List>
        )}
        {fresh.changed.map((c) => (
          <p key={c.id} className="mt-1 text-xs text-hint">
            <Link to={`/novel/${c.id}`} className="hover:underline">{c.name}</Link>: the Korean changed in {plural(c.chapters.length, 'translated chapter')} ({c.chapters.slice(0, 8).join(', ')}{c.chapters.length > 8 ? '…' : ''}). Translate again if it matters.
          </p>
        ))}
        {fresh.errors.map((e) => <p key={e.id} className="mt-1 text-xs text-hint">{e.name}: {e.error}</p>)}
      </Section>

      <Section title="Translating" count={activity?.queued || null}
        action={<Link to="/activity" className="btn btn-ghost px-3 py-1 text-xs">Open Activity</Link>}>
        {jobs.length === 0 ? <p className="mt-1 text-sm text-hint">Nothing is running.</p> : (
          <List>{jobs.map((j) => <Row key={j.pid} to={`/novel/${j.pid}/activity`} name={j.name}>{plural(j.in_queue, 'chapter')} left</Row>)}</List>
        )}
      </Section>

      <Section title="Needs a look" count={review.reduce((n, r) => n + r.chapters.length, 0) || null}
        action={review.length > 0 && <Link to="/review" className="btn btn-ghost px-3 py-1 text-xs">Open Review</Link>}>
        {review.length === 0 ? <p className="mt-1 text-sm text-hint">No flagged chapters.</p> : (
          <List>{review.map((r) => <Row key={r.pid} to={`/novel/${r.pid}`} name={r.name}>ch {r.chapters.slice(0, 12).join(', ')}{r.chapters.length > 12 ? '…' : ''}</Row>)}</List>
        )}
      </Section>

      {known.length > 0 && (
        <Section title="On meiko, not connected" count={known.length}>
          <p className="mt-1 text-xs text-hint">Your meiko list has a novel with the same title. Connecting changes nothing on meiko.</p>
          <List>
            {known.map((u) => (
              <li key={u.sid || u.pid} className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm">
                <Link to={u.sid ? `/series/${u.sid}` : `/novel/${u.pid}`} className="font-medium hover:underline">{u.name}</Link>
                <span className="flex items-center gap-2 text-xs text-muted">{plural(u.done, 'chapter')} done
                  <button className="btn btn-ghost px-3 py-1 text-xs" disabled={!!busy} aria-label={`Connect ${u.name}`}
                    onClick={() => run(`c${u.sid || u.pid}`, () => api.connectMeikoPage(u.sid ? { sid: u.sid } : { pid: u.pid }))}>Connect</button>
                </span>
              </li>
            ))}
          </List>
        </Section>
      )}

      {unpriced.length > 0 && (
        <Section title="Needs its price" count={unpriced.length}>
          <p className="mt-1 text-xs text-hint">First open meiko.studio and press Read every novel in the Night Reader panel. Then set the free chapters and coins on Posting.</p>
          <List>{unpriced.map((u) => <Row key={u.sid} to={`/posting?sid=${u.sid}`} name={u.name}>{u.read ? 'read, set the price' : 'not read yet'}</Row>)}</List>
        </Section>
      )}

      {unlinked.length > 0 && (
        <Section title="Not on meiko yet" count={unlinked.length}>
          <p className="mt-1 text-xs text-hint">Translated novels with no meiko page connected.</p>
          <List>
            {unlinked.map((u) => (
              <li key={u.sid || u.pid} className="py-2 text-sm">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <Link to={u.sid ? `/series/${u.sid}` : `/novel/${u.pid}`} className="font-medium hover:underline">{u.name}</Link>
                  <span className="text-xs text-muted">{plural(u.done, 'chapter')} done</span>
                </div>
                <MeikoPageForm novel={u} onSaved={load} />
              </li>
            ))}
          </List>
        </Section>
      )}

      {notes.length > 0 && (
        <Section title="Your notes">
          <List>{notes.map((n) => <li key={n.pid} className="py-2 text-sm"><Link to={`/novel/${n.pid}/settings`} className="font-medium hover:underline">{n.name}</Link><p className="whitespace-pre-wrap text-muted">{n.notes}</p></li>)}</List>
        </Section>
      )}
    </div>
  )
}

// What goes on a new novel's meiko page. Price and free chapters start empty on purpose:
// they are always asked, never guessed.
export function MeikoPageForm({ novel, onSaved }) {
  const page = novel.page || {}
  const [form, setForm] = useState({
    title: page.title || novel.name, synopsis: page.synopsis || novel.synopsis || '',
    free: page.free_through ?? '', coins: page.coin_price ?? '',
  })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const set = (k) => (e) => setForm((f) => ({ ...f, [k]: e.target.value }))
  const asked = /^\d+$/.test(form.free) && /^\d+$/.test(form.coins)

  async function save(e) {
    e.preventDefault()
    setBusy(true); setError('')
    try {
      await api.saveMeikoPage({
        ...(novel.sid ? { sid: novel.sid } : { pid: novel.pid }),
        title: form.title, synopsis: form.synopsis,
        free_through: Number(form.free), coin_price: Number(form.coins),
      })
      onSaved?.()
    } catch (err) { setError(err.message || 'It could not be saved.') } finally { setBusy(false) }
  }

  return (
    <details className="mt-1">
      <summary className="cursor-pointer text-xs text-accent-text">{novel.page ? 'Page written, not on meiko yet' : 'Set up its meiko page'}</summary>
      <form onSubmit={save} className="mt-2 space-y-2">
        <label className="block text-xs text-muted">Title<input className="input mt-1 w-full" value={form.title} onChange={set('title')} /></label>
        <label className="block text-xs text-muted">Synopsis in English, for readers<textarea className="input mt-1 w-full" rows={4} value={form.synopsis} onChange={set('synopsis')} /></label>
        <div className="flex flex-wrap items-end gap-3">
          <label className="text-xs text-muted">Free through chapter<input className="input mt-1 block w-28" inputMode="numeric" value={form.free} onChange={set('free')} /></label>
          <label className="text-xs text-muted">Coins after that<input className="input mt-1 block w-28" inputMode="numeric" value={form.coins} onChange={set('coins')} /></label>
          <button className="btn btn-primary px-3 py-1.5 text-xs" disabled={busy || !asked || !form.title.trim()}>{busy ? 'Saving…' : 'Save'}</button>
        </div>
        {!asked && <p className="text-xs text-hint">Say how many chapters are free and what the rest cost.</p>}
        {error && <p role="alert" className="text-xs text-danger">{error}</p>}
        {novel.page && (
          <p className="text-xs text-hint">
            Next: on meiko.studio, open the form for a new series and press <strong>Fill the form</strong> in the
            Night Reader panel. Check it, add the cover and create it yourself. Then open the new page and press{' '}
            <strong>This is its page</strong>.
          </p>
        )}
      </form>
    </details>
  )
}
