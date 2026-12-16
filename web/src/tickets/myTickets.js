import { authHeaders, isMockConversation } from '../api.js'

const path = '/api/studio/tickets'

// Keep a ticket-service 401 local so the user can still email their report.
export async function requestTickets(body, ticketId) {
  const headers = authHeaders()
  if (!headers.Authorization || isMockConversation()) throw new Error('Individual account required')
  const url = ticketId ? path + '/' + encodeURIComponent(ticketId) + '/feedback' : path
  const response = await fetch(url, {
    method: body ? 'POST' : 'GET',
    mode: 'same-origin',
    cache: 'no-store',
    redirect: 'error',
    headers: { ...headers, ...(body && { 'Content-Type': 'application/json' }) },
    body: body && JSON.stringify(body),
  })
  if (!response.ok) throw Object.assign(new Error('Ticket request failed'), { status: response.status })
  return response.json()
}

export function supportEmail(report) {
  const build = typeof __BUILD_HASH__ === 'undefined' ? 'unknown' : __BUILD_HASH__
  const body = [report, 'Route: ' + window.location.pathname, 'Build: ' + build].join('\n\n')
  return 'mailto:hello@leafautomation.ai?subject=Studio%20problem&body=' + encodeURIComponent(body)
}

// Shared entry points into the ticketing system. Any surface (chat actions,
// the profile menu, a toast) opens My tickets through these, never by reaching
// into TicketInbox directly. TicketInbox is the only listener.

export const MY_TICKETS_EVENT = 'studio:open-my-tickets';
export const TICKET_DRAFT_EVENT = 'studio:ticket-draft';
export const TICKET_SUBMITTED_EVENT = 'studio:ticket-submitted';

/** Opens the My tickets dialog. No-op on the server. */
export function openMyTickets() {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(MY_TICKETS_EVENT));
}

/** Opens My tickets with an editable draft. Never submits on its own. */
export function openTicketDraft(detail) {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(TICKET_DRAFT_EVENT, { detail }));
}

export function announceTicketSubmitted(detail) {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(TICKET_SUBMITTED_EVENT, { detail }));
}
