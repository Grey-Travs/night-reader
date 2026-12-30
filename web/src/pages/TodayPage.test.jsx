import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import TodayPage from './TodayPage'
import NewNovelPage from './NewNovelPage'
import PostSeveral from '../components/PostSeveral'
import { api } from '../api'

vi.mock('../api', () => ({
  api: {
    today: vi.fn(), lookForNewChapters: vi.fn(), takeNewChapters: vi.fn(), connectMeikoPage: vi.fn(), saveMeikoPage: vi.fn(),
    setupLook: vi.fn(), setupNovel: vi.fn(), batchPlan: vi.fn(), startBatch: vi.fn(),
  },
}))

const inRouter = (ui) => render(<MemoryRouter>{ui}</MemoryRouter>)
const TODAY = {
  ready: [{ sid: 's1', name: 'Alpha', ready: 2, side_ready: 1, numbers: [[4, 5]] }],
  review: [], notes: [], activity: { queued: 0, jobs: [] },
  unlinked: [{ sid: 's2', pid: null, name: 'Beta', done: 9, synopsis: 'Words.', page: null }],
  new_chapters: { found: [{ id: 'p3', name: 'Gamma', count: 2, first: 11 }], changed: [], errors: [], look: { running: false }, last_look: null },
}

beforeEach(() => { vi.clearAllMocks(); api.today.mockResolvedValue(TODAY) })

describe('Today', () => {
  it('leads to Posting with the novel picked, and takes new chapters in', async () => {
    api.takeNewChapters.mockResolvedValue({})
    inRouter(<TodayPage />)
    expect((await screen.findByRole('link', { name: 'Alpha' })).getAttribute('href')).toBe('/posting?sid=s1')
    expect(screen.getByText('ch 4–5 · 1 side chapter')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Translate' }))
    await waitFor(() => expect(api.takeNewChapters).toHaveBeenCalledWith('p3'))
  })

  it('will not save a meiko page until free chapters and price are given', async () => {
    api.saveMeikoPage.mockResolvedValue({})
    inRouter(<TodayPage />)
    const save = await screen.findByText('Save')
    expect(save.disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('Free through chapter'), { target: { value: '0' } })
    expect(save.disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('Coins after that'), { target: { value: '55' } })
    fireEvent.click(save)
    await waitFor(() => expect(api.saveMeikoPage).toHaveBeenCalledWith(
      { sid: 's2', title: 'Beta', synopsis: 'Words.', free_through: 0, coin_price: 55 }))
  })
})

describe('A novel already on meiko', () => {
  it('is offered to connect, not a new page', async () => {
    api.connectMeikoPage.mockResolvedValue({})
    api.today.mockResolvedValue({ ...TODAY, unpriced: [{ sid: 's5', name: 'Delta', read: false }],
      unlinked: [{ sid: null, pid: 'p7', name: 'Pop', done: 3, synopsis: '', page: null, match: { name: 'Pop', url: 'u' } }] })
    inRouter(<TodayPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Connect Pop' }))
    await waitFor(() => expect(api.connectMeikoPage).toHaveBeenCalledWith({ pid: 'p7' }))
    expect(screen.queryByText('Not on meiko yet')).toBeNull()
    expect(screen.getByRole('link', { name: 'Delta' }).getAttribute('href')).toBe('/posting?sid=s5')
  })
})

describe('Adding a novel', () => {
  it('shows what it carries on from and can be told it does not', async () => {
    api.setupLook.mockResolvedValue({ title: 'Alpha 2', chapters: 30, series: { kind: 'series', id: 's1', name: 'Alpha', next_chapter: 31 } })
    api.setupNovel.mockResolvedValue({ id: 'p9', series_id: null, names: 4, unsure: ['Zeo'], queued: 30, problems: [] })
    inRouter(<NewNovelPage />)
    fireEvent.change(screen.getByLabelText('Google Docs link'), { target: { value: 'link' } })
    fireEvent.click(screen.getByText('Next'))
    fireEvent.click(await screen.findByLabelText(/Carries on from/))
    fireEvent.click(screen.getByText('Set it up'))
    await screen.findByText(/Not sure how to spell: Zeo/)
    expect(api.setupNovel.mock.calls[0][0]).toMatchObject({ url: 'link', name: 'Alpha 2', continues: null, translate: true })
  })
})

describe('Posting several', () => {
  const rows = [{ sid: 'a', name: 'A', ready: 1 }, { sid: 'b', name: 'B', ready: 2 }]
  const pick = async () => {
    inRouter(<PostSeveral rows={rows} />)
    fireEvent.click(screen.getByText('Post several novels in one go'))
    fireEvent.click(screen.getByLabelText(/^A/)); fireEvent.click(screen.getByLabelText(/^B/))
    fireEvent.click(screen.getByText('Show what will be posted'))
    return screen.findByText(/^Post \d+ chapters/)
  }
  const line = { count: 1, free: 0, paid: 1, coins: 55, first: 'Chapter 1', last: 'Chapter 1', problem: '' }

  it('starts only after the summary', async () => {
    api.batchPlan.mockResolvedValue({ novels: [{ ...line, sid: 'a', name: 'A' }, { ...line, sid: 'b', name: 'B' }] })
    api.startBatch.mockResolvedValue({})
    fireEvent.click(await pick())
    await waitFor(() => expect(api.startBatch).toHaveBeenCalledWith(['a', 'b']))
  })

  it('refuses while any novel has a problem', async () => {
    api.batchPlan.mockResolvedValue({ novels: [{ ...line, sid: 'a', name: 'A' }, { ...line, sid: 'b', name: 'B', problem: 'No price.' }] })
    expect((await pick()).disabled).toBe(true)
    expect(screen.getByText('No price.')).toBeTruthy()
  })
})
