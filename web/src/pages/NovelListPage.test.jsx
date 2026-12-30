import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import NovelListPage from './NovelListPage'
import { api } from '../api'

vi.mock('../api', () => ({
  api: { novels: vi.fn(), editNovel: vi.fn(), setNovelPicture: vi.fn(), writeSynopsis: vi.fn(), novelPictureUrl: (id, v) => `/pic/${id}?v=${v}` },
}))

const row = (over) => ({
  id: 'a1', series: true, name: 'Alpha', status: 'ongoing', archived: false, nu_url: 'https://www.novelupdates.com/series/alpha/',
  meiko_url: 'https://meiko.studio/page/x/series/y/', chapters: 10, on_meiko: 8, synopsis: '', picture: null, ...over,
})
const show = () => render(<MemoryRouter><NovelListPage /></MemoryRouter>)

beforeEach(() => {
  vi.clearAllMocks()
  api.novels.mockResolvedValue({ novels: [row(), row({ id: 'b2', name: 'Beta', series: false, nu_url: '', meiko_url: '', on_meiko: 0, picture: 5 })] })
})

describe('The novel list', () => {
  it('leaves a put-away copy out of what is missing, and offers the cover to save', async () => {
    api.novels.mockResolvedValue({ novels: [row({ picture: 5 }), row({ id: 'c3', name: 'Old', series: false, archived: true, nu_url: '', meiko_url: '' })] })
    show()
    expect(await screen.findByText('Old copy, archived')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Not on meiko 0' })).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Cover ↓' }).getAttribute('href')).toBe('/pic/a1?v=5&download=true')
  })

  it('shows both links and the counts, and narrows to what is missing', async () => {
    show()
    expect((await screen.findByRole('link', { name: 'NovelUpdates ↗' })).getAttribute('href')).toContain('/series/alpha/')
    expect(screen.getByRole('link', { name: 'meiko ↗' }).getAttribute('href')).toContain('meiko.studio')
    expect(screen.getByText(/10 chapters · 8 on meiko/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'No NovelUpdates link 1' }))
    expect(screen.queryByText('Alpha')).toBeNull()
    expect(screen.getByRole('link', { name: 'Beta' }).getAttribute('href')).toBe('/novel/b2')
  })

  it('writes a synopsis into the box and keeps it only on Save', async () => {
    api.writeSynopsis.mockResolvedValue({ synopsis: 'A hook.' })
    api.editNovel.mockResolvedValue(row({ synopsis: 'A hook.' }))
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Edit Alpha' }))
    fireEvent.click(screen.getByRole('button', { name: 'Write one for me' }))
    await waitFor(() => expect(screen.getByLabelText(/Synopsis in English/).value).toBe('A hook.'))
    expect(api.editNovel).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(api.editNovel).toHaveBeenCalledWith('a1', { nu_url: row().nu_url, synopsis: 'A hook.' }))
  })

  it('offers to put a Korean synopsis into English', async () => {
    api.writeSynopsis.mockResolvedValue({ synopsis: 'English.' })
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Edit Alpha' }))
    fireEvent.change(screen.getByLabelText(/Synopsis in English/), { target: { value: '한국어 소개' } })
    fireEvent.click(screen.getByRole('button', { name: 'Put it into English' }))
    await waitFor(() => expect(api.writeSynopsis).toHaveBeenCalledWith('a1', '한국어 소개'))
  })
})
