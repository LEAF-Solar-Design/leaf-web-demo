import { afterEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useLayoutEffect } from 'react'
import * as converse from '../../converse.js'
import { track } from '../../telemetry.js'
import PlanCard from './PlanCard.jsx'

vi.mock('../../telemetry.js', async original => ({ ...await original(), track: vi.fn(), trackErrorShown: vi.fn() }))

const plan = { title: 'Label the roof', target: 'branch', change_kind: 'revise', target_tool_name: 'roof-label',
  summary: '<img src=x>', behavior: ['Find roof panels', 'Label matching panels'],
  inputs: [{ name: 'threshold', type: 'number', default: 0, description: 'Minimum area' }],
  output: 'A count', capabilities: ['drawing.write', 'drawing.read'], undo: 'Use Undo',
  assumptions: ['A drawing is open'], acceptance: ['Every panel has a label'],
  answers: { q1: { labels: ['Selected'] }, q2: { other: 'Roof layer' } } }
const props = { sessionId: 'session', proposal: { confirmation_id: 'plan', revision: 2, plan } }
const response = (status, data) => ({ status, ok: status < 300, json: async () => data })
const button = name => screen.getByRole('button', { name })
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); vi.clearAllMocks(); vi.restoreAllMocks() })

it('renders the plan contract as plain text and reports the replaced revision', () => {
  const view = render(<PlanCard {...props} />)
  for (const text of ['Label the roof', 'Runs inside AutoCAD', 'Revise roof-label', '<img src=x>',
    'A count', 'Changes your drawing', 'Reads your drawing', 'Use Undo', 'A drawing is open', 'Every panel has a label', 'Selected', 'Roof layer']) {
    expect(screen.getByText(text)).toBeVisible()
  }
  expect(screen.getByText('Find roof panels').parentElement.tagName).toBe('OL')
  expect(screen.getByText('What to check after you run it')).toBeVisible()
  expect(screen.getByText('Studio compiles this tool but does not run it. Its first run is in AutoCAD, on your drawing.')).toBeVisible()
  expect(screen.getByRole('table')).toHaveTextContent('thresholdnumber0Minimum area')
  expect(document.querySelector('img')).toBeNull()
  expect(screen.queryByText(/q[12] · /)).toBeNull()
  view.rerender(<PlanCard {...props} replacedBy={3} />)
  expect(screen.getByRole('status')).toHaveTextContent('Replaced by revision 3')
  expect(screen.queryByRole('button')).toBeNull()
})

it('shows a pick input as a pick in the drawing, not a typed default', () => {
  const pick = { name: 'handle', type: 'pick', default: null, description: 'Outline to mark',
    prompt: 'Pick a closed polyline', dxf: ['LWPOLYLINE'], closed: true }
  render(<PlanCard {...props} proposal={{ ...props.proposal, plan: { ...plan, inputs: [pick, ...plan.inputs] } }} />)
  const row = screen.getByText('Pick in drawing: Pick a closed polyline').closest('tr')
  expect(row).toHaveTextContent('handlePick in drawing: Pick a closed polylineOutline to mark')
  expect(row).not.toHaveTextContent('none')
  expect(screen.getByRole('table')).toHaveTextContent('thresholdnumber0Minimum area')
})

it('shows the Studio target and omits an empty answers section', () => {
  render(<PlanCard {...props} proposal={{ ...props.proposal, plan: { ...plan, target: 'studio', answers: {} } }} />)
  expect(screen.getByText('Runs in Studio')).toBeVisible()
  expect(screen.getByText('Acceptance checks')).toBeVisible()
  expect(screen.queryByText('Studio compiles this tool but does not run it. Its first run is in AutoCAD, on your drawing.')).toBeNull()
  expect(screen.queryByRole('heading', { name: 'Your answers' })).toBeNull()
})

it.each([
  ['Approve and build', true, undefined, 'plan.approved'],
  ['Keep planning', false, 'Use a table', 'plan.revised'],
  ['Cancel', false, undefined, 'plan.cancelled'],
])('%s records a decision and then posts one confirm turn', async (label, approved, feedback, event) => {
  const fetch = vi.fn().mockResolvedValueOnce(response(200, { resolved: true }))
    .mockResolvedValueOnce(response(202, { turn_id: 'next' }))
  vi.stubGlobal('fetch', fetch)
  render(<PlanCard {...props} />)
  const action = button(label)
  action.focus()
  expect(action).toHaveFocus()
  await act(async () => action.click())
  if (feedback) {
    expect(fetch).not.toHaveBeenCalled()
    const box = screen.getByRole('textbox', { name: /What should change/ })
    expect(box.maxLength).toBe(1000)
    expect(button('Send feedback')).toBeDisabled()
    fireEvent.change(box, { target: { value: feedback } })
    await act(async () => fireEvent.click(button('Send feedback')))
  }
  expect(fetch.mock.calls.map(([url, opts]) => [new URL(url, 'http://test').pathname, JSON.parse(opts.body)]))
    .toEqual([['/api/agent/approvals/plan', { approved }], ['/api/sessions/session/messages',
      { confirm: { confirmationId: 'plan', approved, ...(feedback ? { feedback } : {}) } }]])
  expect(track.mock.calls).toContainEqual(approved ? [event, { revision: 2 }] : [event])
  expect(screen.queryByRole('button')).toBeNull()
})

it('approves on the first click before passive mount effects', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response(200, { resolved: true }))
    .mockResolvedValueOnce(response(202, { turn_id: 'next' }))
  vi.stubGlobal('fetch', fetch)
  const onResumed = vi.fn()
  function ClickOnMount() {
    useLayoutEffect(() => {
      button('Approve and build').click()
      expect(fetch).toHaveBeenCalledTimes(1)
    }, [])
    return <PlanCard {...props} onResumed={onResumed} />
  }
  render(<ClickOnMount />)
  expect(await screen.findByText('Approved')).toBeVisible()
  expect(onResumed).toHaveBeenCalledExactlyOnceWith('next', true)
})

it('shows the saved approval and auto-resumes once under rapid clicks', async () => {
  let finishResume
  const confirm = new Promise(resolve => { finishResume = resolve })
  const resolveApproval = vi.spyOn(converse, 'resolveApproval')
    .mockResolvedValueOnce({ held: true, recorded: true })
    .mockReturnValueOnce(confirm)
  const onResumed = vi.fn()
  render(<PlanCard {...props} onResumed={onResumed} />)
  const approve = button('Approve and build')
  await act(async () => {
    approve.click()
    approve.click()
  })
  expect(screen.getByRole('status')).toHaveTextContent('Approval saved. Continuing...')
  expect(screen.queryByRole('button', { name: 'Resume approval' })).toBeNull()
  expect(resolveApproval.mock.calls.map(args => args.slice(0, 4))).toEqual([
    ['plan', 'session', true, false], ['plan', 'session', true, true],
  ])
  await act(async () => finishResume({ turn_id: 'next' }))
  expect(screen.getByRole('status')).toHaveTextContent('Approved')
  expect(onResumed).toHaveBeenCalledExactlyOnceWith('next', true)
  expect(resolveApproval).toHaveBeenCalledTimes(2)
})

it('keeps manual resume available with a reason when automatic resume is held', async () => {
  const resolveApproval = vi.spyOn(converse, 'resolveApproval')
    .mockResolvedValueOnce({ held: true, recorded: true })
    .mockResolvedValueOnce({ held: true, recorded: true })
    .mockResolvedValueOnce({ turn_id: 'next' })
  render(<PlanCard {...props} />)
  await act(async () => button('Approve and build').click())
  expect(screen.getByRole('alert')).toHaveTextContent('The saved decision could not continue. Try resuming it.')
  expect(resolveApproval).toHaveBeenCalledTimes(2)
  await act(async () => button('Resume approval').click())
  expect(resolveApproval.mock.calls.map(args => args[3])).toEqual([false, true, true])
  expect(screen.getByRole('status')).toHaveTextContent('Approved')
})

it('shows build progress, not Resume approval, while the recorded approval posts its confirm turn', async () => {
  let finishConfirm
  const confirm = new Promise(resolve => { finishConfirm = resolve })
  const resolveApproval = vi.spyOn(converse, 'resolveApproval')
    .mockImplementationOnce((id, session, approved, recorded, { onRecorded }) => { onRecorded(); return confirm })
  const onResumed = vi.fn()
  render(<PlanCard {...props} onResumed={onResumed} />)
  await act(async () => button('Approve and build').click())
  expect(screen.getByRole('status')).toHaveTextContent('Approving and starting the build...')
  expect(screen.queryByRole('button', { name: 'Resume approval' })).toBeNull()
  expect(screen.queryByText('Please wait for the current action to finish.')).toBeNull()
  await act(async () => finishConfirm({ turn_id: 'next' }))
  expect(screen.getByRole('status')).toHaveTextContent('Approved')
  expect(onResumed).toHaveBeenCalledExactlyOnceWith('next', true)
  expect(resolveApproval).toHaveBeenCalledTimes(1)
})

it('shows saving progress, not Resume denial, while a recorded denial posts its confirm turn', async () => {
  let finishConfirm
  const confirm = new Promise(resolve => { finishConfirm = resolve })
  vi.spyOn(converse, 'resolveApproval')
    .mockImplementationOnce((id, session, approved, recorded, { onRecorded }) => { onRecorded(); return confirm })
  render(<PlanCard {...props} />)
  await act(async () => button('Cancel').click())
  expect(screen.getByRole('status')).toHaveTextContent('Saving your answer...')
  expect(screen.queryByRole('button', { name: 'Resume denial' })).toBeNull()
  await act(async () => finishConfirm({ turn_id: 'next' }))
  expect(screen.getByRole('status')).toHaveTextContent('Denied')
})

it('shows progress during the first click and before any decision is recorded', async () => {
  let finishFirst
  vi.spyOn(converse, 'resolveApproval').mockReturnValueOnce(new Promise(resolve => { finishFirst = resolve }))
  render(<PlanCard {...props} />)
  await act(async () => button('Approve and build').click())
  expect(screen.getByRole('status')).toHaveTextContent('Approving and starting the build...')
  expect(screen.queryByRole('button', { name: 'Resume approval' })).toBeNull()
  expect(button('Approve and build')).toBeDisabled()
  await act(async () => finishFirst({ turn_id: 'next' }))
  expect(screen.getByRole('status')).toHaveTextContent('Approved')
})

it.each([
  ['rejects', finish => finish.reject(new Error('offline')), 'Could not complete the plan decision. Try again.'],
  ['is held again', finish => finish.resolve({ held: true, recorded: true }), 'The saved decision could not continue. Try resuming it.'],
])('offers an enabled Resume approval only after the auto-resume %s', async (_, settle, alertText) => {
  const finish = {}
  const autoResume = new Promise((resolve, reject) => Object.assign(finish, { resolve, reject }))
  vi.spyOn(converse, 'resolveApproval')
    .mockResolvedValueOnce({ held: true, recorded: true })
    .mockReturnValueOnce(autoResume)
  render(<PlanCard {...props} />)
  await act(async () => button('Approve and build').click())
  expect(screen.getByRole('status')).toHaveTextContent(/Approval saved\. Continuing\.\.\.|Approving and starting the build\.\.\./)
  expect(screen.queryByRole('button', { name: 'Resume approval' })).toBeNull()
  expect(screen.queryByText('Please wait for the current action to finish.')).toBeNull()
  await act(async () => settle(finish))
  expect(screen.getByRole('alert')).toHaveTextContent(alertText)
  expect(button('Resume approval')).toBeEnabled()
})

it('keeps the wait reason and a disabled Resume button when another action holds the card', () => {
  render(<PlanCard {...props} pending={{ approved: true, resume_required: true }} disabled />)
  expect(button('Resume approval')).toBeDisabled()
  expect(screen.getByRole('status')).toHaveTextContent('Please wait for the current action to finish.')
})

it('explains an expired click before the expiration timer runs', () => {
  vi.useFakeTimers()
  const fetch = vi.fn()
  vi.stubGlobal('fetch', fetch)
  const deadline = Date.now() + 1000
  render(<PlanCard {...props} expiresAt={deadline} />)
  vi.setSystemTime(deadline)
  fireEvent.click(button('Approve and build'))
  expect(screen.getByRole('alert')).toHaveTextContent('Expired, ask to re-propose')
  expect(fetch).not.toHaveBeenCalled()
})

it('retries only the missing confirm turn with the original feedback', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response(200, { resolved: true }))
    .mockRejectedValueOnce(new Error()).mockResolvedValueOnce(response(202, { turn_id: 'next' }))
  vi.stubGlobal('fetch', fetch)
  render(<PlanCard {...props} />)
  fireEvent.click(button('Keep planning'))
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Use green labels' } })
  await act(async () => fireEvent.click(button('Send feedback')))
  await act(async () => fireEvent.click(button('Resume denial')))
  expect(fetch.mock.calls[2][0]).toBe(fetch.mock.calls[1][0])
  expect(fetch.mock.calls[2][1].body).toBe(fetch.mock.calls[1][1].body)
  expect(screen.queryByRole('button')).toBeNull()
})

it('restores the recorded denial feedback on reload and removes it after the confirm turn', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response(200, { resolved: true }))
    .mockRejectedValueOnce(new Error('Disconnected'))
    .mockResolvedValue(response(202, { turn_id: 'resumed' }))
  vi.stubGlobal('fetch', fetch)
  const first = render(<PlanCard {...props} />)
  fireEvent.click(button('Keep planning'))
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Group by layer' } })
  await act(async () => fireEvent.click(button('Send feedback')))
  first.unmount()

  const pending = { approved: false, resume_required: true }
  const reloaded = render(<PlanCard {...props} pending={pending} />)
  await act(async () => fireEvent.click(button('Resume denial')))
  expect(fetch).toHaveBeenCalledTimes(3)
  expect(fetch.mock.calls[2][0]).toBe(fetch.mock.calls[1][0])
  expect(JSON.parse(fetch.mock.calls[2][1].body)).toEqual({
    confirm: { confirmationId: 'plan', approved: false, feedback: 'Group by layer' },
  })
  expect(track).toHaveBeenCalledWith('plan.revised')
  reloaded.unmount()
  expect(Object.keys(sessionStorage).some(key => sessionStorage.getItem(key).includes('Group by layer'))).toBe(false)
})

it('expires an outstanding plan while it is visible', () => {
  vi.useFakeTimers()
  render(<PlanCard {...props} expiresAt={Date.now() + 1000} />)
  expect(button('Approve and build')).toBeEnabled()
  act(() => vi.advanceTimersByTime(1000))
  expect(screen.getByRole('status')).toHaveTextContent('Expired, ask to re-propose')
  expect(screen.queryByRole('button')).toBeNull()
})

it('checks freeform feedback before recording a denial', async () => {
  const fetch = vi.fn()
  vi.stubGlobal('fetch', fetch)
  render(<PlanCard {...props} />)
  fireEvent.click(button('Keep planning'))
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'api_key: ' + 'x'.repeat(24) } })
  await act(async () => fireEvent.click(button('Send feedback')))
  expect(screen.getByRole('alert')).toBeVisible()
  expect(fetch).not.toHaveBeenCalled()
  expect(button('Cancel')).toBeEnabled()
})

const refuseConfirm = async (second) => {
  const fetch = vi.fn().mockResolvedValueOnce(response(200, { resolved: true }))
  if (second instanceof Error) fetch.mockRejectedValueOnce(second)
  else fetch.mockResolvedValueOnce(second)
  vi.stubGlobal('fetch', fetch)
  render(<PlanCard {...props} />)
  await act(async () => fireEvent.click(button('Approve and build')))
  return screen.getByRole('alert')
}

it('shows the server reason when the confirm turn is refused', async () => {
  const alert = await refuseConfirm(response(409, { error: { error_code: 'BAD_PARAMS',
    message: "confirmation_id 'plan' was already consumed", retryable: false } }))
  expect(alert).toHaveTextContent(
    "Could not complete the plan decision: confirmation_id 'plan' was already consumed (HTTP 409).")
})

it('shows the status when a refusal has no reason', async () => {
  const alert = await refuseConfirm(response(409, null))
  expect(alert).toHaveTextContent('Could not complete the plan decision (HTTP 409). Try again.')
})

it('keeps the generic text for a network failure', async () => {
  const alert = await refuseConfirm(new Error('offline'))
  expect(alert).toHaveTextContent('Could not complete the plan decision. Try again.')
})

it('cuts a long reason', async () => {
  const alert = await refuseConfirm(response(409, { error: { error_code: 'BAD_PARAMS', message: 'a'.repeat(300), retryable: false } }))
  expect(alert.textContent).toContain('a'.repeat(200) + '...')
  expect(alert.textContent).not.toContain('a'.repeat(201))
})
