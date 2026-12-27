import { render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'

import SiteHealth from './SiteHealth'
import { api } from '../api'

vi.mock('../api', () => ({ api: { siteHealth: vi.fn() } }))
const hoursAgo = (n) => Date.now() / 1000 - n * 3600

it('says it is working, and when that was checked', async () => {
  api.siteHealth.mockResolvedValue({ status: 'ok', problems: [], checked_at: hoursAgo(2) })
  render(<SiteHealth />)
  expect(await screen.findByText(/working normally · checked 2h ago/)).toBeTruthy()
})

it('warns when meiko has changed, with what is different', async () => {
  api.siteHealth.mockResolvedValue({ status: 'changed', problems: ['The table moved.'], checked_at: hoursAgo(1), ok_at: hoursAgo(5) })
  render(<SiteHealth />)
  expect(await screen.findByRole('alert')).toHaveTextContent(/Hold off posting.*The table moved\..*last working 5h ago/)
})
