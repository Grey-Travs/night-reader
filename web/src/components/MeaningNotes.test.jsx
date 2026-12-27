import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import MeaningNotes, { paragraphOf } from './MeaningNotes'
import { api } from '../api'

vi.mock('../api', () => ({ api: { dismissMeaning: vi.fn() } }))

const WRONG = { kind: 'wrong-meaning', korean: '열지 않았다.', english: 'He "opened" the door.', reason: 'He did not open it.' }
const MISSING = { kind: 'missing', korean: '비가 왔다.', english: '', reason: 'The rain is left out.' }
const BLOCKS = [{ text: 'Morning.' }, { text: 'He “opened” *the door*. Then he left.' }]

describe('MeaningNotes', () => {
  beforeEach(() => { api.dismissMeaning.mockReset().mockResolvedValue({ ok: true, left: 0 }) })

  it('shows nothing when there is nothing to look at', () => {
    const { container } = render(<MeaningNotes pid="p" index={1} issues={[]} />)
    expect(container.innerHTML).toBe('')
  })

  it('finds the paragraph whatever the quotes and emphasis look like', () => {
    expect(paragraphOf(WRONG, BLOCKS)).toBe(1)
    expect(paragraphOf(MISSING, BLOCKS)).toBe(-1)
  })

  it('opens the right paragraph, and offers no rewrite for a missing line', () => {
    const onRewrite = vi.fn()
    render(<MeaningNotes pid="p" index={1} issues={[WRONG, MISSING]} blocks={BLOCKS} onRewrite={onRewrite} />)
    const buttons = screen.getAllByText('Rewrite this paragraph')
    expect(buttons).toHaveLength(1)
    fireEvent.click(buttons[0])
    expect(onRewrite).toHaveBeenCalledWith(1)
  })

  it('sets one finding aside, or all of them', async () => {
    const onChanged = vi.fn()
    render(<MeaningNotes pid="p" index={3} issues={[WRONG, MISSING]} blocks={BLOCKS} onChanged={onChanged} />)
    fireEvent.click(screen.getAllByText('It’s fine')[1])
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
    expect(api.dismissMeaning).toHaveBeenCalledWith('p', 3, { korean: '비가 왔다.', english: '' })
    fireEvent.click(screen.getByText('All fine'))
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(2))
    expect(api.dismissMeaning).toHaveBeenLastCalledWith('p', 3, null)
  })
})
