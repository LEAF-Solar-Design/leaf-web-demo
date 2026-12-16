import { openMyTickets, openTicketDraft } from './myTickets.js'

// Local hints only. Never send a message as a report without the user's review.
const symptoms = [
  /\b(?:crashed|crashes|freezes|froze|frozen|broken|stuck|disappeared)\b/,
  /\b(?:keeps? (?:failing|spinning|loading)|stopped working|nothing happens?|nothing happened|failed to)\b/,
  /\b(?:getting|got|shows?|throws?|gives? me) (?:an? |the )?(?:error|exception)\b/,
  /\b(?:save|load|export|import|upload|download|build|request) (?:fails|failed)\b/,
  /\b(?:wrong|incorrect) (?:counts?|units?|results?|dimensions?|scale)\b/,
  /\b(?:lost|deleted) my (?:work|drawing|project|changes)\b/,
  /\b(?:want|need|please|make|get)\b.{0,60}\bwork again\b/,
  /\b(?:doesn'?t|didn'?t|won'?t|can'?t|cannot|isn'?t|not|never|no longer) (?:do anything|work(?:ing)?|respond(?:ing)?|load(?:ing)?|sav(?:e|ing)|open(?:ing)?|export(?:ing)?|import(?:ing)?|send(?:ing)?|upload(?:ing)?|download(?:ing)?|show(?:ing)?|run(?:ning)?|updat(?:e|ing))\b/,
];

function suggestsBug(message) {
  const text = message.toLowerCase().replace(/[’‘]/g, "'").replace(/\s+/g, " ").trim();
  if (/\b(?:no (?:more )?(?:bugs?|errors?|issues?)|(?:bug|error|issue) (?:is )?(?:gone|fixed|resolved)|works (?:fine|now|again|perfectly))\b/.test(text)) return false;
  if (/\b(?:report (?:a |this )?bug|found a bug|looks like a bug|this is a bug)\b/.test(text)) return true;
  if (/^(?:how (?:do|can|should)|what (?:is|are)|(?:can you |please )?(?:create|build|write|make|add|design) (?:a |an )?(?:tool|command|script|button|test))\b/.test(text)) return false;
  return symptoms.some((pattern) => pattern.test(text));
}

// Only offer a feature report for requests about Studio itself or broad CAD capabilities.
// A normal instruction to build the user's own tool belongs in the conversation.
function suggestsGoal(message) {
  // A design question and a workspace preference can jointly match every
  // keyword without asking for a product change. Evaluate each request alone.
  return message.toLowerCase().split(/[.!?;]+(?:\s+|$)|\n+/).some((sentence) => {
    const text = sentence.replace(/\s+/g, ' ').trim();
    if (/^(?:how (?:do|does|can|could|should|would)|what (?:is|are|should)|should (?:i|we|my)|could (?:i|we|my))\b/.test(text)) return false;
    return requestsCapability(text);
  });
}

function requestsCapability(text) {
  if (!/\b(?:studio|cad|autocad|dwg|dxf|revit|bim)\b/.test(text)) return false;
  if (/\b(?:create|build|write|make) (?:me )?(?:a |an )?(?:tool|command|script|plugin)\b/.test(text)) return false;
  const asks = /\b(?:i wish|i want|we need|i need|please|could|should|add|support|integrate|enable|feature request|build)\b/;
  const capability = /\b(?:support|integration|integrate|collaboration|multi-user|offline|real[- ]time|engine|system|platform|native|automatically|feature|redesign|every|all|across|entire|full(?! studio\b))\b/;
  return asks.test(text) && capability.test(text);
}

const frustration = [
  /\b(?:this|that|it)(?:'s| is| was) (?:wrong|not right|incorrect|broken|useless|terrible|awful)\b/,
  /\bthat'?s not what i (?:asked|wanted|meant|said)\b/,
  /\bnot what i (?:asked|wanted|meant)\b/,
  /\bwhy (?:did|does|would|is|isn'?t|didn'?t|won'?t|can'?t) (?:it|you|this|that|studio)\b/,
  /\b(?:you|it) (?:ignored|missed|forgot|broke|deleted|removed|changed) (?:my|the|what)\b/,
  /\b(?:frustrat\w*|annoying|ridiculous|wtf|ugh+|come on)\b/,
  /\bi (?:already|just) (?:told|said|asked)\b/,
  /\bstill (?:wrong|broken|not working|doesn'?t work)\b/,
];

const correction = [
  /^no[,.!]/,
  /^(?:nope|wrong|incorrect)\b/,
  /\b(?:it|you|this|that) should(?: have|'ve)\b/,
  /\bshould(?: have|'ve) (?:been|used|done|kept|made|put|asked)\b/,
  /\b(?:i meant|what i meant|i said)\b/,
  /\binstead(?: of)?\b/,
  /\b(?:undo|revert) (?:that|this|it)\b/,
  /\bthat'?s not (?:right|correct)\b/,
];

const productNoun = /\b(?:studio|leaf|the app|this app|the chat|this chat|the (?:button|menu|panel|page|sidebar|toolbar|canvas|settings|editor|workspace)|my tickets|credits?|openrouter)\b/;
const questionLead = /^(?:how|why|where|what|when|can|could|does|do|is|are|will|would)\b/;

function normalize(message) {
  return message
    .toLowerCase()
    .replace(/[’‘]/g, "'")
    .replace(/\s+/g, ' ')
    .trim();
}

/** Classifies one user message. Pure and synchronous; never sends anything. */
function detectFeedbackIntent(message) {
  if (typeof message !== 'string') return null;
  const text = normalize(message).slice(0, 4000);
  if (!text) return null;

  if (frustration.some((pattern) => pattern.test(text))) return 'frustration';
  if (correction.some((pattern) => pattern.test(text))) return 'correction';
  if (suggestsBug(text)) return 'bug';
  if (suggestsGoal(text)) return 'feature';
  // Questions about Studio itself, not CAD questions the assistant should answer.
  const asks = text.endsWith('?') || questionLead.test(text);
  if (asks && productNoun.test(text)) return 'question';
  return null;
}

const KIND_LABEL = {
  frustration: 'Frustration',
  correction: 'Correction',
  question: 'Question about Studio',
  bug: 'Possible bug',
  feature: 'Feature request',
};

const REPORT_LIMIT = 2000;

function turnExcerpts(turn) {
  const said = (turn.userText ?? '').trim().slice(0, 900);
  const reply = turn.assistantText.replace(/\s+/g, ' ').trim();
  const replyExcerpt = reply.length > 600 ? reply.slice(0, 600) + '...' : reply;
  const out = [];
  if (said) out.push({ id: 'asked', label: 'What I asked', text: said });
  if (replyExcerpt) out.push({ id: 'reply', label: 'What Studio replied', text: replyExcerpt });
  return out;
}

/** Builds the editable ticket draft from the user message and the reply it answered, minus removed excerpts. */
export function ticketDraftFromTurn(
  turn,
  kind,
  omit = new Set(),
) {
  const parts = [kind ? `${KIND_LABEL[kind]} from chat.` : 'From chat.'];
  for (const excerpt of turnExcerpts(turn)) {
    if (!omit.has(excerpt.id)) parts.push(`${excerpt.label}: ${excerpt.text}`);
  }
  parts.push('What I expected instead: ');
  return parts.join('\n\n').slice(0, REPORT_LIMIT);
}

export const CHAT_ACTIONS = {
  submitFeedback: {
    id: 'submit-feedback',
    label: 'Draft feedback',
    doneLabel: 'Feedback sent for review',
    excerpts: turnExcerpts,
    helper: {
      before: 'Opens an editable ',
      link: 'ticket',
      after: ' draft for the Leaf Automation team. Nothing is sent until you submit it.',
      onLink: openMyTickets,
    },
    run(turn, { kind, omit }) {
      openTicketDraft({ report: ticketDraftFromTurn(turn, kind, omit), source: turn.turnId });
    },
  },
};

/** Decides which actions a finished turn offers. Pure; safe to call on every render. */
export function chatActionsForTurn(turn, env) {
  if (!turn.completed || !turn.userText) return [];
  const offers = [];
  if (env.ticketsEnabled) {
    const kind = detectFeedbackIntent(turn.userText);
    if (kind) offers.push({ action: CHAT_ACTIONS.submitFeedback, kind });
  }
  return offers;
}
