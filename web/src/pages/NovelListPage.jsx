import { useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../api'
import { SkeletonRows } from '../components/ui'
import SynopsisBox from '../components/SynopsisBox'

// Every novel in one place: its NovelUpdates and meiko pages, how many chapters, its picture.

// An archived document outside any series is a put-away copy: nothing is missing from it.
const putAway = (n) => n.archived && !n.series

const FILTERS = [
  { id: 'all', label: 'All', keep: () => true },
  { id: 'nu', label: 'No NovelUpdates link', keep: (n) => !n.nu_url && !putAway(n) },
  { id: 'meiko', label: 'Not on meiko', keep: (n) => !n.meiko_url && !putAway(n) },
  { id: 'picture', label: 'No picture', keep: (n) => !n.picture && !putAway(n) },
]

function SiteLink({ href, children, missing }) {
  if (!href) return <span className="text-hint">{missing}</span>
  return <a href={href} target="_blank" rel="noopener noreferrer" className="text-accent-text hover:underline">{children}</a>
}

function Edit({ novel, onSaved }) {
  const [link, setLink] = useState(novel.nu_url)
  const [synopsis, setSynopsis] = useState(novel.synopsis)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function save(e) {
    e.preventDefault()
    setBusy(true); setError('')
    try { onSaved(await api.editNovel(novel.id, { nu_url: link, synopsis })) }
    catch (err) { setError(err.message || 'It could not be saved.') } finally { setBusy(false) }
  }

  return (
    <form onSubmit={save} className="mt-3 space-y-2">
      <label className="block text-xs text-muted">NovelUpdates link
        <input className="input mt-1 w-full" value={link} placeholder="https://www.novelupdates.com/series/…" onChange={(e) => setLink(e.target.value)} />
      </label>
      <SynopsisBox novelId={novel.id} value={synopsis} onChange={setSynopsis} />
      <button className="btn btn-primary px-3 py-1.5 text-xs" disabled={busy}>{busy ? 'Saving…' : 'Save'}</button>
      {error && <p role="alert" className="text-xs text-danger">{error}</p>}
    </form>
  )
}

function Novel({ novel, onSaved }) {
  const [open, setOpen] = useState(false)
  const [error, setError] = useState('')
  const picker = useRef(null)

  async function picture(file) {
    if (!file) return
    setError('')
    try { onSaved(await api.setNovelPicture(novel.id, file)) }
    catch (e) { setError(e.message || 'The picture could not be saved.') }
  }

  return (
    <li className="card flex gap-3 p-3" onDragOver={(e) => e.preventDefault()}
      onDrop={(e) => { e.preventDefault(); picture(e.dataTransfer.files?.[0]) }}>
      <button type="button" onClick={() => picker.current.click()} aria-label={`${novel.picture ? 'Change' : 'Add'} the picture of ${novel.name}`}
        className="flex h-28 w-20 shrink-0 items-center justify-center overflow-hidden rounded-md border border-[var(--border)] text-center text-xs text-hint hover:text-accent-text">
        {novel.picture
          ? <img src={api.novelPictureUrl(novel.id, novel.picture)} alt="" loading="lazy" className="h-full w-full object-cover" />
          : 'Add picture'}
      </button>
      <input ref={picker} type="file" accept="image/jpeg,image/png,image/webp" hidden
        onChange={(e) => { picture(e.target.files?.[0]); e.target.value = '' }} />
      <div className="min-w-0 flex-1 text-sm">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <Link to={novel.series ? `/series/${novel.id}` : `/novel/${novel.id}`} className="font-medium hover:underline">{novel.name}</Link>
          <button type="button" className="btn btn-ghost px-2 py-1 text-xs" aria-expanded={open} aria-label={`Edit ${novel.name}`} onClick={() => setOpen(!open)}>{open ? 'Close' : 'Edit'}</button>
        </div>
        <p className="text-xs text-muted">
          {novel.chapters} chapter{novel.chapters === 1 ? '' : 's'} · {novel.on_meiko ? `${novel.on_meiko} on meiko` : 'none on meiko'} · {novel.status}{novel.archived ? ' · archived' : ''}
        </p>
        <p className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs">
          <SiteLink href={novel.nu_url} missing="No NovelUpdates link">NovelUpdates ↗</SiteLink>
          <SiteLink href={novel.meiko_url} missing={putAway(novel) ? 'Old copy, archived' : 'Not on meiko'}>meiko ↗</SiteLink>
          {novel.picture && <a href={`${api.novelPictureUrl(novel.id, novel.picture)}&download=true`} download className="text-accent-text hover:underline">Cover ↓</a>}
        </p>
        {novel.synopsis && !open && <p className="mt-1 line-clamp-2 text-xs text-hint">{novel.synopsis}</p>}
        {error && <p role="alert" className="mt-1 text-xs text-danger">{error}</p>}
        {open && <Edit novel={novel} onSaved={(row) => { onSaved(row); setOpen(false) }} />}
      </div>
    </li>
  )
}

export default function NovelListPage() {
  const [novels, setNovels] = useState(null)
  const [error, setError] = useState('')
  const [filter, setFilter] = useState('all')
  const [search, setSearch] = useState('')

  useEffect(() => {
    api.novels().then((d) => setNovels(d.novels)).catch((e) => setError(e.message || 'The list could not be loaded.'))
  }, [])

  const shown = useMemo(() => {
    const words = search.trim().toLowerCase()
    const { keep } = FILTERS.find((f) => f.id === filter)
    return (novels || []).filter((n) => keep(n) && n.name.toLowerCase().includes(words))
  }, [novels, filter, search])

  if (!novels) return <div className="page page-narrow">{error ? <p role="alert" className="text-sm text-danger">{error}</p> : <SkeletonRows rows={6} />}</div>

  const saved = (row) => setNovels((all) => all.map((n) => (n.id === row.id ? row : n)))

  return (
    <div className="page page-narrow">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-xl font-semibold">Novel list <span className="text-sm font-normal text-muted">{novels.length}</span></h1>
        <a href="/api/novels.csv" download className="btn btn-ghost px-3 py-1 text-xs">Download as a spreadsheet</a>
      </div>
      <div className="my-4 flex flex-wrap items-center gap-2">
        <input className="input w-56" type="search" placeholder="Find a novel" aria-label="Find a novel" value={search} onChange={(e) => setSearch(e.target.value)} />
        {FILTERS.map((f) => (
          <button key={f.id} type="button" aria-pressed={filter === f.id} onClick={() => setFilter(f.id)}
            className={`btn px-3 py-1 text-xs ${filter === f.id ? 'btn-primary' : 'btn-ghost'}`}>
            {f.label}{f.id !== 'all' && ` ${novels.filter(f.keep).length}`}
          </button>
        ))}
      </div>
      {shown.length === 0 ? <p className="text-sm text-hint">No novels here.</p>
        : <ul className="space-y-3">{shown.map((n) => <Novel key={n.id} novel={n} onSaved={saved} />)}</ul>}
    </div>
  )
}
