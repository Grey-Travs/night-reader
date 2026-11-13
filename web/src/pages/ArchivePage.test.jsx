import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import ArchivePage, { groupBySeries } from './ArchivePage'
import { api } from '../api'

// The Archive: finished stories in an area of their own, each series' parts together and
// in order, and everything else under "Not finished". Novels on the library shelf are
// not the Archive's.

vi.mock('../api', () => ({ api: { listProjects: vi.fn(), updateProject: vi.fn(), deleteProject: vi.fn() } }))
vi.mock('../prefs', () => ({ getLastRead: () => null }))

const novel = (id, name, over = {}) => ({
  id, name, archived: true, status: 'ongoing', status_from: 'novel', series_id: null,
  series_name: null, chapter_count: 100, translated: 100, needs_review: 0, cost_usd: 0,
  source_type: 'gdoc', ...over,
})
const part = (id, name, sid, series) => novel(id, name, {
  status: 'completed', status_from: 'series', series_id: sid, series_name: series,
})

const LIBRARY = [
  part('d2', 'Deflower me if you can 2', 's-d', 'Deflower Me If You Can'),
  part('a1', 'Are You Out Of Your Mind?', 's-a', 'Are You Out of Your Mind?'),
  part('d1', 'Deflower Me If You Can', 's-d', 'Deflower Me If You Can'),
  novel('t1', 'Triple Marriage', { status: 'completed' }),
  novel('o1', 'Accidental Marriage'),
  novel('o2', 'Collateral Kitty', { status: 'hiatus' }),
  novel('shelf', 'When That Day Comes 1', { archived: false, status: 'completed' }),
]

const page = () => render(<MemoryRouter><ArchivePage /></MemoryRouter>)

describe('ArchivePage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.listProjects.mockResolvedValue({ projects: LIBRARY })
    api.updateProject.mockResolvedValue({})
  })

  it('gathers a series and puts its parts in order', () => {
    const groups = groupBySeries(LIBRARY.filter((p) => p.status === 'completed' && p.archived))
    expect(groups.map((g) => g.name)).toEqual(['Are You Out of Your Mind?', 'Deflower Me If You Can', 'Triple Marriage'])
    expect(groups[1].novels.map((p) => p.id)).toEqual(['d1', 'd2'])
  })

  it('shows completed series in their own area, apart from the rest', async () => {
    page()
    const done = await screen.findByRole('group', { name: 'Completed' })
    expect(within(done).getByText('Completed series (3)')).toBeTruthy()
    const deflower = within(done).getByRole('region', { name: 'Deflower Me If You Can' })
    expect(deflower.textContent).toContain('2 parts · 200 chapters')
    const rest = screen.getByRole('group', { name: 'Not finished' })
    expect(within(rest).getByText('Not finished (2 novels)')).toBeTruthy()
    expect(rest.textContent).toContain('Collateral Kitty')
    expect(rest.textContent).not.toContain('Triple Marriage')
    // Still on the library shelf, so not here at all.
    expect(screen.queryByText('When That Day Comes 1')).toBeNull()
  })

  it('searches both areas, by novel or series name', async () => {
    page()
    fireEvent.change(await screen.findByLabelText('Search archived novels by name'), { target: { value: 'deflower' } })
    expect(screen.getByRole('group', { name: 'Completed' }).textContent).toContain('Deflower me if you can 2')
    expect(screen.queryByRole('group', { name: 'Not finished' })).toBeNull()
  })
})
