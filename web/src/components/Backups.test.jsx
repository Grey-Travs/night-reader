import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import Backups from './Backups'
import { api } from '../api'

vi.mock('../api', () => ({ api: { autoBackup: vi.fn(), updateAutoBackup: vi.fn(), runAutoBackup: vi.fn() } }))

const state = (over = {}) => ({
  on: false, folder: '', suggested: 'G:\\My Drive\\Night Reader Backups', every_days: 7, keep: 4,
  running: false, uploaded: null, last: {}, ...over })
const OK = { ok_at: 1800000000, bytes: 134000000, novels: 96, file: 'x' }

beforeEach(() => { vi.clearAllMocks(); api.autoBackup.mockResolvedValue(state()) })

describe('backups', () => {
  it('switches on with the Google Drive folder it found', async () => {
    api.updateAutoBackup.mockResolvedValue(state({ on: true, folder: 'G:\\My Drive\\Night Reader Backups' }))
    render(<Backups />)
    const box = await screen.findByRole('checkbox', { name: /Back everything up/ })
    fireEvent.click(box)
    await waitFor(() => expect(api.updateAutoBackup).toHaveBeenCalledWith(
      { on: true, folder: 'G:\\My Drive\\Night Reader Backups' }))
    await waitFor(() => expect(box).toBeChecked())
  })

  it('says when the last one was and whether Google has it', async () => {
    api.autoBackup.mockResolvedValue(state({ on: true, folder: 'G:\\x', last: OK, uploaded: false }))
    render(<Backups />)
    expect(await screen.findByText(/96 novels · 134 MB · still uploading/)).toBeTruthy()
  })

  it('shows a failure newer than the last good one, and only then', async () => {
    api.autoBackup.mockResolvedValue(state({ folder: 'G:\\x', last: { ...OK, failed_at: OK.ok_at + 9, error: 'Drive is closed' } }))
    const { unmount } = render(<Backups />)
    expect(await screen.findByText(/didn’t work: Drive is closed/)).toBeTruthy()
    unmount()
    api.autoBackup.mockResolvedValue(state({ folder: 'G:\\x', last: { ...OK, failed_at: OK.ok_at - 9, error: 'Drive is closed' } }))
    render(<Backups />)
    await screen.findByText(/96 novels/)
    expect(screen.queryByText(/didn’t work/)).toBeNull()
  })
})
