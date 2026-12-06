/**
 * S10 agent transcript: each tool step is one ledger row with its state as a
 * WORD (not only a dot colour), reasoning between steps collapses to one pulse
 * plus a verb, a "Jump to latest" chip appears only when the reader scrolls
 * up past the 48 px bottom lock, and a machine summary the payload marks
 * carries a quiet "Written by Claude" chip. `../converse.js` is mocked so the
 * stream is driven event by event through the panel's own onEvent handler.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

vi.mock('../telemetry.js', () => ({ track: vi.fn() }))
vi.mock('../converse.js', () => ({
  openStream: vi.fn(() => ({ close: vi.fn() })),
  postMessage: vi.fn(),
  resolveApproval: vi.fn(),
  listPendingApprovals: vi.fn(() => Promise.resolve([])),
  cancelTurn: vi.fn(),
  classifyAgentError: vi.fn(() => 'unreachable'),
}))

import * as converse from '../converse.js'
import ConversePanel from './ConversePanel.jsx'

const event = (type, turn_id, data = {}) => ({ type, turn_id, data })

const push = async (...events) => {
  await act(async () => {
    const handlers = converse.openStream.mock.calls.at(-1)[2]
    events.forEach(handlers.onEvent)
  })
}

const setup = async (events = []) => {
  const view = render(<ConversePanel sessionId="session-1" onDismiss={vi.fn()} />)
  await push(...events)
  return view
}

const steps = () => [...document.querySelectorAll('.converse-step')]
const stateWord = (row) => row.querySelector('.converse-step-state')?.textContent
const reasoningRows = () => screen.queryAllByTestId('converse-reasoning')
const jumpChip = () => screen.queryByRole('button', { name: /jump to latest/i })
const log = () => screen.getByRole('log', { name: 'Assistant conversation' })

// jsdom lays nothing out, so the log's scroll geometry is set by hand.
const geometry = (el, { scrollHeight, clientHeight, scrollTop }) => {
  Object.defineProperty(el, 'scrollHeight', { configurable: true, value: scrollHeight })
  Object.defineProperty(el, 'clientHeight', { configurable: true, value: clientHeight })
  Object.defineProperty(el, 'scrollTop', { configurable: true, writable: true, value: scrollTop })
}
const scrollTo = (el, scrollTop) => {
  fireEvent.wheel(el)
  el.scrollTop = scrollTop
  fireEvent.scroll(el)
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('durable user text replay', () => {
  const recovered = [
    event('turn_started', 'stored-turn', { text: 'Count the panels in this project.' }),
    event('text_delta', 'stored-turn', { text: 'There are 64 panels.' }),
    event('job_linked', 'stored-turn', { job_id: 'existing-job', tool: 'count_panels' }),
    event('proposed_run', 'stored-turn', {
      confirmation_id: 'existing-approval', tool: 'move_panel',
      capability: 'drawing.write', params: { handle: 'A100' },
    }),
    event('turn_complete', 'stored-turn', { stop_reason: 'end_turn' }),
  ]
  const userBubbles = () => [...document.querySelectorAll('.converse-msg.user')]
  const noReplayExecution = () => {
    expect(converse.postMessage).not.toHaveBeenCalled()
    expect(converse.resolveApproval).not.toHaveBeenCalled()
    expect(converse.cancelTurn).not.toHaveBeenCalled()
  }

  it('remounts an existing session with its user, assistant, job and approval', async () => {
    const first = await setup(recovered)
    expect(userBubbles()).toHaveLength(1)
    first.unmount()
    await setup(recovered)
    expect(converse.openStream).toHaveBeenCalledTimes(2)
    expect(converse.openStream.mock.calls.map(([sessionId]) => sessionId)).toEqual(['session-1', 'session-1'])
    expect(userBubbles()).toHaveLength(1)
    expect(userBubbles()[0]).toHaveTextContent('Count the panels in this project.')
    expect(screen.getByText('There are 64 panels.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Attach' })).toBeInTheDocument()
    expect(screen.getByText('move_panel')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument()
    noReplayExecution()
  })

  it('uses one bubble per turn and renders repeated durable text literally', async () => {
    const text = '<img src=x onerror="alert(1)">'
    await setup([
      event('turn_started', 'same-turn', { text }),
      event('turn_started', 'same-turn', { text }),
      event('turn_complete', 'same-turn', { stop_reason: 'end_turn' }),
    ])
    expect(userBubbles()).toHaveLength(1)
    expect(userBubbles()[0].textContent).toBe(text)
    expect(userBubbles()[0].querySelector('img')).toBeNull()
    noReplayExecution()
  })

  it('retains App-dispatched local text precedence over its durable fallback', async () => {
    render(<ConversePanel sessionId="session-1" userTurns={[{ turnId: 'same-turn', text: 'Current local text' }]} />)
    await push(
      event('turn_started', 'same-turn', { text: 'Durable fallback text' }),
      event('turn_complete', 'same-turn', { stop_reason: 'end_turn' }),
    )
    expect(userBubbles()).toHaveLength(1)
    expect(userBubbles()[0].textContent).toBe('Current local text')
    expect(screen.queryByText('Durable fallback text')).toBeNull()
    noReplayExecution()
  })

  it('retains a panel-sent reply without posting it again during replay', async () => {
    converse.postMessage.mockResolvedValueOnce({ turn_id: 'reply-turn', status: 'started' })
    await setup()
    const composer = screen.getByRole('textbox', { name: 'Reply to the assistant' })
    fireEvent.change(composer, { target: { value: 'My local reply' } })
    fireEvent.keyDown(composer, { key: 'Enter' })
    await waitFor(() => expect(converse.postMessage).toHaveBeenCalledTimes(1))
    await push(
      event('turn_started', 'reply-turn', { text: 'Stored fallback reply' }),
      event('turn_complete', 'reply-turn', { stop_reason: 'end_turn' }),
    )
    expect(userBubbles()).toHaveLength(1)
    expect(userBubbles()[0].textContent).toBe('My local reply')
    expect(converse.postMessage).toHaveBeenCalledTimes(1)
    expect(converse.resolveApproval).not.toHaveBeenCalled()
    expect(converse.cancelTurn).not.toHaveBeenCalled()
  })

  it.each([
    ['missing', {}],
    ['empty', { text: '' }],
    ['blank', { text: ' \n ' }],
    ['null', { text: null }],
    ['number', { text: 64 }],
    ['object', { text: { user: 'not a string' } }],
    ['image-only', { images: [{ media_type: 'image/png' }] }],
    ['confirmation', { confirm: { confirmationId: 'existing-approval', approved: true } }],
  ])('does not invent user text for a %s turn', async (kind, data) => {
    await setup([
      event('turn_started', 'no-user-text', data),
      event('turn_complete', 'no-user-text', { stop_reason: 'end_turn' }),
    ])
    expect(userBubbles()).toHaveLength(0)
    noReplayExecution()
  })
})

describe('an approval that answered 410 stays expired', () => {
  const EXPIRED = 'Expired. Ask the assistant to propose it again.'
  const proposal = [
    event('turn_started', 'stale-turn', { text: 'Move the panel.' }),
    event('proposed_run', 'stale-turn', {
      confirmation_id: 'expired-approval', tool: 'move_panel',
      capability: 'drawing.write', params: { handle: 'A100' },
    }),
    event('turn_complete', 'stale-turn', { stop_reason: 'awaiting_approval' }),
  ]
  const stalePending = {
    confirmation_id: 'expired-approval', session_id: 'session-1', turn_id: 'stale-turn',
    tool: 'move_panel', params: { handle: 'A100' }, capability: 'drawing.write',
    rationale: 'moves a panel', kind: 'proposed_run', payload: null,
    decided: false, approved: null, resume_required: false,
  }
  const tick = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
  const region = () => screen.queryByRole('region', { name: 'Pending approvals' })
  const noDecisionButtons = () => {
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Deny' })).toBeNull()
  }

  it('offers no Approve or Deny after a stale poll and a replay', async () => {
    vi.useFakeTimers()
    const expired = Object.assign(new Error('confirmation expired'), { status: 410 })
    converse.resolveApproval.mockRejectedValueOnce(expired)
    converse.classifyAgentError.mockImplementation((e) => (e?.status === 410 ? 'confirmation_expired' : 'unreachable'))
    try {
      await setup(proposal)
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Approve' })) })
      expect(converse.resolveApproval).toHaveBeenCalledTimes(1)
      expect(screen.getByText(/That confirmation expired/)).toBeInTheDocument()
      noDecisionButtons()
      expect(log()).toHaveTextContent(EXPIRED)

      // The next poll still returns the id (the server's view lagged).
      converse.listPendingApprovals.mockResolvedValue([stalePending])
      await tick(5000)
      expect(converse.listPendingApprovals.mock.calls.length).toBeGreaterThanOrEqual(2)
      expect(region()).not.toBeNull()
      expect(region()).toHaveTextContent(EXPIRED)
      expect(region().querySelectorAll('button')).toHaveLength(0)
      noDecisionButtons()

      // The transcript replays the proposal from seq 0.
      await push(...proposal)
      await tick(5000)
      noDecisionButtons()
      expect(screen.getAllByText(EXPIRED).length).toBeGreaterThanOrEqual(1)
      expect(converse.resolveApproval).toHaveBeenCalledTimes(1)

      // The server drops the id: the timeline card keeps the terminal state.
      converse.listPendingApprovals.mockResolvedValue([])
      await tick(5000)
      expect(region()).toBeNull()
      expect(log()).toHaveTextContent(EXPIRED)
      noDecisionButtons()
    } finally {
      converse.listPendingApprovals.mockImplementation(() => Promise.resolve([]))
      converse.classifyAgentError.mockImplementation(() => 'unreachable')
      vi.useRealTimers()
    }
  })

  it('keeps Expired when the recorded decision resolves after the confirm answered 410', async () => {
    // The decision was recorded just before the deadline, the confirm landed
    // just after it: the 410 wins over the confirmation_resolved event.
    const expired = Object.assign(new Error('confirmation expired'), { status: 410 })
    converse.resolveApproval.mockRejectedValueOnce(expired)
    converse.classifyAgentError.mockImplementation((e) => (e?.status === 410 ? 'confirmation_expired' : 'unreachable'))
    try {
      await setup(proposal)
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Approve' })) })
      expect(log()).toHaveTextContent(EXPIRED)
      await push({ type: 'confirmation_resolved', data: { confirmation_id: 'expired-approval', approved: true, by: 'operator' } })
      expect(log()).toHaveTextContent(EXPIRED)
      expect(log()).not.toHaveTextContent('Approved')
      noDecisionButtons()
    } finally {
      converse.classifyAgentError.mockImplementation(() => 'unreachable')
    }
  })
})

describe('an approval that answered 409 already decided is retired', () => {
  const STALE = 'That request was already decided. Ask the assistant to propose it again.'
  // Stored before #4102: no expires_at, and no confirmation_resolved event.
  const legacy = [
    event('turn_started', 'legacy-turn', { text: 'Publish it.' }),
    event('confirmation_required', 'legacy-turn', {
      confirmation_id: 'legacy-confirm', kind: 'publish', payload: { name: 'x' },
    }),
    event('turn_complete', 'legacy-turn', { stop_reason: 'awaiting_approval' }),
  ]
  const stalePending = {
    confirmation_id: 'legacy-confirm', session_id: 'session-1', turn_id: 'legacy-turn',
    tool: null, params: null, capability: null, rationale: 'publish it', kind: 'publish',
    payload: { name: 'x' }, decided: false, approved: null, resume_required: false,
  }
  const tick = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
  const region = () => screen.queryByRole('region', { name: 'Pending approvals' })
  const decisionRows = () => [...document.querySelectorAll('[data-converse-role="decision"]')]
  const noDecisionButtons = () => {
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Deny' })).toBeNull()
  }
  const alreadyDecided = () => Object.assign(new Error('approval not resolvable'), {
    status: 409, errorCode: 'bad_params',
  })
  const classify = (e) => (e?.status === 409 && e?.errorCode === 'bad_params' ? 'approval_stale'
    : e?.status === 410 ? 'confirmation_expired' : 'unreachable')

  it('retires a replayed legacy confirmation after an already-decided 409', async () => {
    vi.useFakeTimers()
    converse.resolveApproval.mockRejectedValueOnce(alreadyDecided())
    converse.classifyAgentError.mockImplementation(classify)
    try {
      await setup(legacy)
      expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument()
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Approve' })) })
      expect(converse.resolveApproval).toHaveBeenCalledTimes(1)
      noDecisionButtons()
      expect(decisionRows()).toHaveLength(1)
      expect(decisionRows()[0]).toHaveTextContent(STALE)
      expect(decisionRows()[0].querySelectorAll('button')).toHaveLength(0)
      expect(screen.queryByText('Waiting on your decision above.')).toBeNull()

      // A later poll still lists the id (the server's view lagged).
      converse.listPendingApprovals.mockResolvedValue([stalePending])
      await tick(5000)
      expect(converse.listPendingApprovals.mock.calls.length).toBeGreaterThanOrEqual(2)
      expect(region()).not.toBeNull()
      expect(region()).toHaveTextContent(STALE)
      expect(region().querySelectorAll('button')).toHaveLength(0)
      noDecisionButtons()

      // The transcript replays the legacy card from seq 0.
      await push(...legacy)
      await tick(5000)
      noDecisionButtons()
      expect(converse.resolveApproval).toHaveBeenCalledTimes(1)

      // The server drops the id: the timeline card keeps the terminal state.
      converse.listPendingApprovals.mockResolvedValue([])
      await tick(5000)
      expect(region()).toBeNull()
      expect(log()).toHaveTextContent(STALE)
      noDecisionButtons()
    } finally {
      converse.listPendingApprovals.mockImplementation(() => Promise.resolve([]))
      converse.classifyAgentError.mockImplementation(() => 'unreachable')
      vi.useRealTimers()
    }
  })

  it('lets a real resolved event win over an already-decided 409', async () => {
    converse.resolveApproval.mockRejectedValueOnce(alreadyDecided())
    converse.classifyAgentError.mockImplementation(classify)
    try {
      await setup(legacy)
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Approve' })) })
      expect(decisionRows()[0]).toHaveTextContent(STALE)
      await push({ type: 'confirmation_resolved', data: { confirmation_id: 'legacy-confirm', approved: false, by: 'operator' } })
      expect(decisionRows()[0]).toHaveTextContent('Denied · operator')
      expect(decisionRows()[0]).not.toHaveTextContent(STALE)
      noDecisionButtons()
    } finally {
      converse.classifyAgentError.mockImplementation(() => 'unreachable')
    }
  })
})

describe('a replayed card past its recorded expiry stays expired', () => {
  const EXPIRED = 'Expired. Ask the assistant to propose it again.'
  const noDecisionButtons = () => {
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Deny' })).toBeNull()
  }

  it('renders a reloaded proposal and confirmation whose expiry passed with no buttons', async () => {
    await setup([
      event('turn_started', 'old-turn', { text: 'Move the panel.' }),
      event('proposed_run', 'old-turn', {
        confirmation_id: 'old-proposal', tool: 'move_panel', capability: 'drawing.write',
        params: { handle: 'A100' }, expires_at: new Date(Date.now() - 60_000).toISOString(),
      }),
      event('confirmation_required', 'old-turn', {
        confirmation_id: 'old-confirm', kind: 'publish', payload: { name: 'x' },
        expires_at: Math.floor((Date.now() - 60_000) / 1000),
      }),
      event('turn_complete', 'old-turn', { stop_reason: 'awaiting_approval' }),
    ])
    noDecisionButtons()
    expect(screen.getAllByText(EXPIRED)).toHaveLength(2)
    expect(converse.resolveApproval).not.toHaveBeenCalled()
    expect(converse.postMessage).not.toHaveBeenCalled()
  })

  it('keeps Approve and Deny on a replayed card whose expiry is still ahead', async () => {
    await setup([
      event('turn_started', 'fresh-turn', { text: 'Move the panel.' }),
      event('proposed_run', 'fresh-turn', {
        confirmation_id: 'fresh-proposal', tool: 'move_panel', capability: 'drawing.read',
        params: { handle: 'A100' }, expires_at: new Date(Date.now() + 600_000).toISOString(),
      }),
      event('turn_complete', 'fresh-turn', { stop_reason: 'awaiting_approval' }),
    ])
    expect(screen.getByRole('button', { name: 'Approve' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Deny' })).toBeInTheDocument()
    expect(screen.queryByText(EXPIRED)).toBeNull()
  })
})

describe('an Approve that lands during an active turn retries once when the turn ends', () => {
  const WAITING = 'Waiting for the current reply to finish...'
  const liveProposal = [
    event('turn_started', 'live-turn', { text: 'Build me a tool.' }),
    event('text_delta', 'live-turn', { text: 'Here is the plan so far' }),
    event('proposed_run', 'live-turn', {
      confirmation_id: 'busy-approval', tool: 'count_panels',
      capability: 'drawing.read', params: { layer: 'roof' },
    }),
  ]
  const resumeRow = {
    confirmation_id: 'busy-approval', session_id: 'session-1', turn_id: 'live-turn',
    tool: 'count_panels', params: { layer: 'roof' }, capability: 'drawing.read',
    rationale: 'counts panels', kind: 'proposed_run', payload: null,
    decided: true, approved: true, resume_required: true,
  }
  const busyError = () => Object.assign(new Error('Wait for the active turn to finish, then retry.'), {
    status: 409, errorCode: 'turn_in_progress', retryable: true,
  })
  const tick = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
  const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(0) })
  const resumeButton = () => screen.queryByRole('button', { name: /resum/i })
  const region = () => screen.queryByRole('region', { name: 'Pending approvals' })

  const approveDuringTurn = async () => {
    converse.classifyAgentError.mockImplementation((e) => (e?.errorCode === 'turn_in_progress' ? 'busy'
      : e?.status === 410 ? 'confirmation_expired' : 'unreachable'))
    converse.resolveApproval.mockRejectedValueOnce(busyError())
    await setup(liveProposal)
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Approve' })) })
    expect(converse.resolveApproval).toHaveBeenCalledTimes(1)
    expect(converse.resolveApproval.mock.calls[0].slice(0, 4)).toEqual(['busy-approval', 'session-1', true, false])
    // The card waits; it never parks on Resume and never offers Approve again.
    expect(screen.getByText(WAITING)).toBeInTheDocument()
    expect(resumeButton()).toBeNull()
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
    // No busy banner either: the wait is the card's own line.
    expect(screen.queryByText(/Wait for the (reply|active turn) to finish/)).toBeNull()

    // The poll now reports the recorded approval as resume-required: the row
    // shows the waiting line, still no Resume button and no second confirm.
    converse.listPendingApprovals.mockResolvedValue([resumeRow])
    await tick(5000)
    expect(region()).not.toBeNull()
    expect(region()).toHaveTextContent(WAITING)
    expect(region().querySelectorAll('button')).toHaveLength(0)
    expect(resumeButton()).toBeNull()
    expect(converse.resolveApproval).toHaveBeenCalledTimes(1)
  }

  const restore = () => {
    converse.listPendingApprovals.mockImplementation(() => Promise.resolve([]))
    converse.classifyAgentError.mockImplementation(() => 'unreachable')
    converse.resolveApproval.mockReset()
    vi.useRealTimers()
  }

  it('sends exactly one more confirm after the active turn completes', async () => {
    vi.useFakeTimers()
    try {
      await approveDuringTurn()
      converse.resolveApproval.mockResolvedValueOnce({ turn_id: 'resume-turn', status: 'started' })
      converse.listPendingApprovals.mockResolvedValue([])
      await push(event('turn_complete', 'live-turn', { stop_reason: 'end_turn' }))
      await settle()
      expect(converse.resolveApproval).toHaveBeenCalledTimes(2)
      // The retry carries the already-recorded decision: confirm only.
      expect(converse.resolveApproval.mock.calls[1].slice(0, 4)).toEqual(['busy-approval', 'session-1', true, true])
      expect(screen.queryByText(WAITING)).toBeNull()
      expect(resumeButton()).toBeNull()
      expect(log()).toHaveTextContent('Approved')

      // Later turns and polls never send it again.
      await push(
        event('turn_started', 'resume-turn', { confirm: { confirmationId: 'busy-approval', approved: true } }),
        event('turn_complete', 'resume-turn', { stop_reason: 'end_turn' }),
      )
      await tick(10000)
      expect(converse.resolveApproval).toHaveBeenCalledTimes(2)
    } finally {
      restore()
    }
  })

  it('falls back to the Resume button when that one retry also fails', async () => {
    vi.useFakeTimers()
    try {
      await approveDuringTurn()
      // A failure other than 409 turn_in_progress ends the automatic retries
      // at once (a 409 re-parks; see the three-send test below).
      converse.resolveApproval.mockRejectedValueOnce(new Error('network down'))
      await push(event('turn_complete', 'live-turn', { stop_reason: 'end_turn' }))
      await settle()
      expect(converse.resolveApproval).toHaveBeenCalledTimes(2)
      expect(screen.queryByText(WAITING)).toBeNull()
      expect(screen.getByRole('button', { name: 'Resume approved request' })).toBeInTheDocument()

      // No further automatic confirm: the next turn ending or poll sends nothing.
      await push(
        event('turn_started', 'other-turn', { text: 'Something else.' }),
        event('turn_complete', 'other-turn', { stop_reason: 'end_turn' }),
      )
      await tick(10000)
      expect(converse.resolveApproval).toHaveBeenCalledTimes(2)
      expect(screen.getByRole('button', { name: 'Resume approved request' })).toBeInTheDocument()
    } finally {
      restore()
    }
  })

  it('re-parks a retry the server still refuses with 409 and retries on the next poll', async () => {
    vi.useFakeTimers()
    try {
      await approveDuringTurn()
      // The browser saw turn_complete, but the server has not released the
      // turn lock yet: the retry answers 409 again.
      converse.resolveApproval.mockRejectedValueOnce(busyError())
      await push(event('turn_complete', 'live-turn', { stop_reason: 'end_turn' }))
      await settle()
      expect(converse.resolveApproval).toHaveBeenCalledTimes(2)
      expect(screen.getAllByText(WAITING).length).toBeGreaterThanOrEqual(1)
      expect(resumeButton()).toBeNull()

      converse.resolveApproval.mockResolvedValueOnce({ turn_id: 'resume-turn', status: 'started' })
      await tick(5000)
      await settle()
      expect(converse.resolveApproval).toHaveBeenCalledTimes(3)
      expect(converse.resolveApproval.mock.calls[2].slice(0, 4)).toEqual(['busy-approval', 'session-1', true, true])
      expect(screen.queryByText(WAITING)).toBeNull()
      expect(resumeButton()).toBeNull()
      expect(log()).toHaveTextContent('Approved')
    } finally {
      restore()
    }
  })

  it('stops after three confirm sends that all answer 409 and offers Resume', async () => {
    vi.useFakeTimers()
    try {
      await approveDuringTurn()
      converse.resolveApproval.mockRejectedValueOnce(busyError()).mockRejectedValueOnce(busyError())
      await push(event('turn_complete', 'live-turn', { stop_reason: 'end_turn' }))
      await settle()
      expect(converse.resolveApproval).toHaveBeenCalledTimes(2)
      expect(resumeButton()).toBeNull()

      await tick(5000)
      await settle()
      expect(converse.resolveApproval).toHaveBeenCalledTimes(3)
      expect(screen.queryByText(WAITING)).toBeNull()
      expect(screen.getByRole('button', { name: 'Resume approved request' })).toBeInTheDocument()

      // Three sends in total: later polls and turns send nothing more.
      await push(
        event('turn_started', 'other-turn', { text: 'Something else.' }),
        event('turn_complete', 'other-turn', { stop_reason: 'end_turn' }),
      )
      await tick(15000)
      expect(converse.resolveApproval).toHaveBeenCalledTimes(3)
    } finally {
      restore()
    }
  })

  it('a poll read before the retry succeeded never brings Resume back', async () => {
    vi.useFakeTimers()
    try {
      await approveDuringTurn()
      let releasePoll
      converse.listPendingApprovals.mockImplementationOnce(() => new Promise((resolve) => { releasePoll = resolve }))
      await tick(5000)
      expect(typeof releasePoll).toBe('function')

      converse.resolveApproval.mockResolvedValueOnce({ turn_id: 'resume-turn', status: 'started' })
      await push(event('turn_complete', 'live-turn', { stop_reason: 'end_turn' }))
      await settle()
      expect(converse.resolveApproval).toHaveBeenCalledTimes(2)

      // The stale poll (still resume_required) lands after the success.
      await act(async () => { releasePoll([resumeRow]) })
      await settle()
      expect(resumeButton()).toBeNull()
      await tick(10000)
      expect(resumeButton()).toBeNull()
      expect(converse.resolveApproval).toHaveBeenCalledTimes(2)
    } finally {
      restore()
    }
  })

  it('retries at once when a turn started and finished between the click and its 409', async () => {
    vi.useFakeTimers()
    converse.classifyAgentError.mockImplementation((e) => (e?.errorCode === 'turn_in_progress' ? 'busy' : 'unreachable'))
    // Every approvals poll fails: only the panel's own turn signal can wake it.
    converse.listPendingApprovals.mockRejectedValue(new Error('poll down'))
    try {
      let rejectClick
      converse.resolveApproval.mockImplementationOnce(() => new Promise((_, reject) => { rejectClick = reject }))
      await setup([
        event('turn_started', 'idle-turn', { text: 'Count the panels.' }),
        event('proposed_run', 'idle-turn', {
          confirmation_id: 'busy-approval', tool: 'count_panels',
          capability: 'drawing.read', params: { layer: 'roof' },
        }),
        event('turn_complete', 'idle-turn', { stop_reason: 'awaiting_approval' }),
      ])
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Approve' })) })
      expect(converse.resolveApproval).toHaveBeenCalledTimes(1)

      // Another turn starts and finishes before the 409 reaches the panel.
      await push(
        event('turn_started', 'other-turn', { text: 'Something else.' }),
        event('turn_complete', 'other-turn', { stop_reason: 'end_turn' }),
      )
      converse.resolveApproval.mockResolvedValueOnce({ turn_id: 'resume-turn', status: 'started' })
      await act(async () => { rejectClick(busyError()) })
      await settle()
      expect(converse.resolveApproval).toHaveBeenCalledTimes(2)
      expect(converse.resolveApproval.mock.calls[1].slice(0, 4)).toEqual(['busy-approval', 'session-1', true, true])
      expect(screen.queryByText(WAITING)).toBeNull()
    } finally {
      restore()
    }
  })
})

describe('a decision from an earlier session never touches the next one', () => {
  const proposalIn = (turnId, confirmationId) => [
    event('turn_started', turnId, { text: 'Count the panels.' }),
    event('proposed_run', turnId, {
      confirmation_id: confirmationId, tool: 'count_panels',
      capability: 'drawing.read', params: { layer: 'roof' },
    }),
    event('turn_complete', turnId, { stop_reason: 'awaiting_approval' }),
  ]
  const restore = () => {
    converse.resolveApproval.mockReset()
    converse.postMessage.mockReset()
  }

  it('never posts a denial confirm for session A after the panel moved to B', async () => {
    try {
      let releaseA
      // The real resolveApproval: record, then the isCurrent hold, then the
      // approval-only beforeResume hold, then the confirm message.
      converse.resolveApproval.mockImplementationOnce(async (id, sid, approved, recorded, opts = {}) => {
        await new Promise((resolve) => { releaseA = resolve })
        if (opts.isCurrent && !opts.isCurrent()) return { held: true, recorded: true }
        if (approved && opts.beforeResume && (await opts.beforeResume()) === false) return { held: true, recorded: true }
        return converse.postMessage(sid, { confirm: { confirmationId: id, approved: !!approved } })
      })
      const view = render(<ConversePanel sessionId="session-a" onDismiss={vi.fn()} />)
      await push(...proposalIn('a-turn', 'a-approval'))
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Deny' })) })
      expect(converse.resolveApproval).toHaveBeenCalledTimes(1)

      view.rerender(<ConversePanel sessionId="session-b" onDismiss={vi.fn()} />)
      await act(async () => { releaseA() })
      expect(converse.postMessage).not.toHaveBeenCalled()
    } finally {
      restore()
    }
  })

  it("a late error and finally from session A leave B's banner and deciding alone", async () => {
    try {
      let rejectA
      converse.resolveApproval
        .mockImplementationOnce(() => new Promise((_, reject) => { rejectA = reject }))
        .mockImplementationOnce(() => new Promise(() => {}))
      const view = render(<ConversePanel sessionId="session-a" onDismiss={vi.fn()} />)
      await push(...proposalIn('a-turn', 'a-approval'))
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Approve' })) })

      view.rerender(<ConversePanel sessionId="session-b" onDismiss={vi.fn()} />)
      await push(...proposalIn('b-turn', 'b-approval'))
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Approve' })) })
      expect(converse.resolveApproval).toHaveBeenCalledTimes(2)
      expect(converse.resolveApproval.mock.calls[1][0]).toBe('b-approval')
      // B is deciding: its Approve reads Sending… and both buttons are disabled.
      expect(screen.getByRole('button', { name: 'Sending…' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Deny' })).toBeDisabled()

      await act(async () => { rejectA(new Error('network down')) })
      expect(screen.queryByText(/reach the assistant/)).toBeNull()
      // A's finally must not clear B's deciding state.
      expect(screen.getByRole('button', { name: 'Sending…' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Deny' })).toBeDisabled()
      expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
    } finally {
      restore()
    }
  })
})

describe('tool steps render as ledger rows with a state word', () => {
  it.each(['{"contract":"x"}', '  [1,2]'])('keeps a structured summary out of the done chip: %s', async (summary) => {
    await setup([
      event('turn_started', 't1'),
      event('tool_call', 't1', { tool: 'count_panels', args: { layer: 'roof' } }),
      event('tool_result', 't1', { tool: 'count_panels', ok: true, summary, result: { contract: 'x' } }),
    ])
    const [row] = steps()
    expect(row).toHaveAttribute('data-state', 'done')
    expect(row).not.toHaveTextContent(summary.trim())
    fireEvent.click(row.querySelector('button'))
    expect(row.querySelector('.converse-tool-detail')).toHaveTextContent('"contract": "x"')
  })

  it.each([[true, '3 panels'], [false, '{"contract":"x"}']])('retains the outcome for ok=%s and summary=%s', async (ok, summary) => {
    await setup([
      event('turn_started', 't1'),
      event('tool_call', 't1', { tool: 'count_panels' }),
      event('tool_result', 't1', { tool: 'count_panels', ok, summary }),
    ])
    expect(steps()[0]).toHaveTextContent(summary)
  })

  it('reads Running, then Done, with the verb and its object', async () => {
    await setup([
      event('turn_started', 't1'),
      event('tool_call', 't1', { tool: 'count_panels', args_summary: 'layer roofline' }),
    ])
    let [row] = steps()
    expect(steps()).toHaveLength(1)
    expect(row).toHaveAttribute('data-state', 'running')
    expect(stateWord(row)).toBe('Running')
    expect(row.querySelector('.dot.live.pulse')).not.toBeNull()
    expect(row.querySelector('.converse-step-verb')).toHaveTextContent('count panels')
    expect(row.querySelector('.converse-step-object')).toHaveTextContent('layer roofline')

    await push(event('tool_result', 't1', { tool: 'count_panels', ok: true, summary: '42 panels' }))
    ;[row] = steps()
    expect(steps()).toHaveLength(1)
    expect(row).toHaveAttribute('data-state', 'done')
    expect(stateWord(row)).toBe('Done')
    expect(row.querySelector('.dot.live')).toBeNull()
    expect(row).toHaveTextContent('layer roofline')
    expect(row).toHaveTextContent('42 panels')
  })

  it('reads Failed for a step whose result is not ok', async () => {
    await setup([
      event('turn_started', 't1'),
      event('tool_call', 't1', { tool: 'read-layers', args_summary: 'all' }),
      event('tool_result', 't1', { tool: 'read-layers', ok: false, summary: 'drawing unreadable' }),
    ])
    const [row] = steps()
    expect(row).toHaveAttribute('data-state', 'failed')
    expect(stateWord(row)).toBe('Failed')
    expect(row.querySelector('.dot.red')).not.toBeNull()
    expect(row.querySelector('.converse-step-verb')).toHaveTextContent('read layers')
    expect(row).toHaveTextContent('drawing unreadable')
  })

  it('keeps one row per step, in order', async () => {
    await setup([
      event('turn_started', 't1'),
      event('tool_call', 't1', { tool: 'count_panels', args_summary: 'roofline' }),
      event('tool_result', 't1', { tool: 'count_panels', ok: true, summary: '42' }),
      event('tool_call', 't1', { tool: 'measure_roof', args_summary: 'north face' }),
    ])
    expect(steps().map(stateWord)).toEqual(['Done', 'Running'])
  })
})

describe('reasoning collapses to one pulse plus a verb', () => {
  it('shows only between visible steps of the active turn', async () => {
    await setup([event('turn_started', 't1')])
    expect(reasoningRows()).toHaveLength(1)
    expect(reasoningRows()[0]).toHaveTextContent('thinking…')
    expect(reasoningRows()[0].querySelector('.dot.live.pulse')).not.toBeNull()

    // A running step carries its own pulse, so the reasoning row folds away.
    await push(event('tool_call', 't1', { tool: 'count_panels', args_summary: 'roofline' }))
    expect(reasoningRows()).toHaveLength(0)

    // The step settled; the agent is reasoning again: still ONE row.
    await push(event('tool_result', 't1', { tool: 'count_panels', ok: true, summary: '42' }))
    expect(reasoningRows()).toHaveLength(1)

    // Streaming prose is its own evidence.
    await push(event('text_delta', 't1', { text: 'There are 42 panels.' }))
    expect(reasoningRows()).toHaveLength(0)

    await push(event('turn_complete', 't1', { stop_reason: 'end_turn' }))
    expect(reasoningRows()).toHaveLength(0)
  })

  it('never shows for a finished turn', async () => {
    await setup([
      event('turn_started', 't1'),
      event('tool_call', 't1', { tool: 'count_panels' }),
      event('tool_result', 't1', { tool: 'count_panels', ok: true }),
      event('turn_complete', 't1', { stop_reason: 'end_turn' }),
    ])
    expect(reasoningRows()).toHaveLength(0)
  })
})

describe('Jump to latest', () => {
  const finished = [
    event('turn_started', 't1'),
    event('text_delta', 't1', { text: 'First answer.' }),
    event('turn_complete', 't1', { stop_reason: 'end_turn' }),
  ]

  it('appears only when the reader scrolls past the 48 px lock', async () => {
    await setup(finished)
    const el = log()
    geometry(el, { scrollHeight: 1000, clientHeight: 200, scrollTop: 800 })
    expect(jumpChip()).toBeNull()

    scrollTo(el, 790) // 10 px from the end
    expect(jumpChip()).toBeNull()
    scrollTo(el, 753) // 47 px: still inside the lock
    expect(jumpChip()).toBeNull()
    scrollTo(el, 752) // 48 px: scrolled away
    expect(jumpChip()).not.toBeNull()
    expect(jumpChip().querySelector('kbd.key')).toHaveTextContent('End')

    // Scrolling back by hand retires it.
    scrollTo(el, 800)
    expect(jumpChip()).toBeNull()
  })

  it('does not yank a reader who scrolled away, and the chip jumps them back', async () => {
    await setup(finished)
    const el = log()
    geometry(el, { scrollHeight: 1000, clientHeight: 200, scrollTop: 800 })
    scrollTo(el, 300)
    expect(jumpChip()).not.toBeNull()

    await push(event('turn_started', 't2'), event('text_delta', 't2', { text: 'More.' }))
    expect(el.scrollTop).toBe(300)
    expect(jumpChip()).not.toBeNull()

    fireEvent.click(jumpChip())
    expect(el.scrollTop).toBe(1000)
    expect(jumpChip()).toBeNull()
  })

  it('its End keycap is live, but never inside the reply field', async () => {
    await setup(finished)
    const el = log()
    geometry(el, { scrollHeight: 1000, clientHeight: 200, scrollTop: 800 })
    scrollTo(el, 100)

    fireEvent.keyDown(screen.getByRole('textbox', { name: 'Reply to the assistant' }), { key: 'End' })
    expect(el.scrollTop).toBe(100)
    expect(jumpChip()).not.toBeNull()

    fireEvent.keyDown(document.body, { key: 'End' })
    expect(el.scrollTop).toBe(1000)
    expect(jumpChip()).toBeNull()
  })
})

describe('Written by Claude', () => {
  it('attributes exactly the marked machine summary, never plain prose', async () => {
    await setup([
      event('turn_started', 't1'),
      event('text_delta', 't1', { text: 'Plain prose from the turn.' }),
      event('text_delta', 't1', { text: 'Summary: 42 panels on the roofline.', written_by: 'claude' }),
      event('turn_complete', 't1', { stop_reason: 'end_turn' }),
    ])
    const chips = screen.getAllByTestId('converse-written-by')
    expect(chips).toHaveLength(1)
    expect(chips[0]).toHaveTextContent('Written by Claude')
    const marked = chips[0].closest('.converse-msg')
    expect(marked).toHaveTextContent('Summary: 42 panels on the roofline.')
    expect(marked).not.toHaveTextContent('Plain prose from the turn.')
    const plain = screen.getByText('Plain prose from the turn.').closest('.converse-msg')
    expect(plain.querySelector('[data-testid="converse-written-by"]')).toBeNull()
  })

  it('attributes a marked step result and leaves unmarked ones alone', async () => {
    await setup([
      event('turn_started', 't1'),
      event('tool_call', 't1', { tool: 'summarize_layout', args_summary: 'roof' }),
      event('tool_result', 't1', { tool: 'summarize_layout', ok: true, summary: 'three rows', machine_summary: true }),
      event('tool_call', 't1', { tool: 'count_panels', args_summary: 'roof' }),
      event('tool_result', 't1', { tool: 'count_panels', ok: true, summary: '42', written_by: 'operator' }),
      event('turn_complete', 't1', { stop_reason: 'end_turn' }),
    ])
    const [summarized, counted] = steps()
    expect(summarized.querySelector('[data-testid="converse-written-by"]')).toHaveTextContent('Written by Claude')
    expect(counted.querySelector('[data-testid="converse-written-by"]')).toBeNull()
    expect(screen.getAllByTestId('converse-written-by')).toHaveLength(1)
  })
})
