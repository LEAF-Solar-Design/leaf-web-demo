// Props are a frozen contract shared by Studio Lite and Full; change only with a version bump.
// SYNTHESIS block: CadStatusBar (CAD-03, CAD-10): X, Y with $INSUNITS units, no fake scale, target, connection, last run, reserved modes and command-line slots.
'use client';
import { useEffect, useRef } from 'react';

/** Default window event carrying world { x, y } under the pointer. */
export const CAD_STATUS_CURSOR_EVENT = 'leaf:cad-cursor';

/**
 * @typedef {object} CadStatusCursorDetail
 * @property {number} x
 * @property {number} y
 */

/**
 * @typedef {object} CadStatusTarget
 * @property {string} label Host name, e.g. AutoCAD.
 * @property {string} ariaLabel
 * @property {() => void} onActivate
 * @property {boolean} [disabled]
 * @property {string} [keyHint] Keyboard hint shown as a key cap, e.g. T.
 */

/**
 * @typedef {object} CadStatusConnection
 * @property {string} word Sentence-case state word, e.g. connected, Linked, not connected.
 * @property {string} narrowWord One or two words shown when the bar is very narrow.
 * @property {string} tone ok, info, warn, bad or idle; drives the dot colour through data-tone.
 * @property {string} title
 * @property {string} ariaLabel
 * @property {() => void} [onActivate]
 * @property {string | null} [setupLabel] Quiet call to action after the word (e.g. Set up); omitted when null.
 */

/**
 * @typedef {object} CadStatusLastRun
 * @property {string} text Short text, e.g. "Panel layout v3, Passed".
 * @property {string} title Full sentence for the tooltip.
 * @property {string} tone
 */

/** Host class names; every key is optional so a host can style only what it needs. */
/**
 * @typedef {object} CadStatusBarClassNames
 * @property {string} [root]
 * @property {string} [coords]
 * @property {string} [shrink]
 * @property {string} [spacer]
 * @property {string} [target]
 * @property {string} [accent]
 * @property {string} [keyCap]
 * @property {string} [slot]
 * @property {string} [connection]
 * @property {string} [dot]
 * @property {string} [wide]
 * @property {string} [narrow]
 * @property {string} [lastRun]
 */

/**
 * @typedef {object} CadStatusBarProps
 * @property {string | null} unitsLabel Drawing units from $INSUNITS; null prints "units unknown" (never a guessed unit or scale).
 * @property {string} spaceLabel Space label, e.g. Model or 3D orbit.
 * @property {CadStatusTarget} target
 * @property {CadStatusConnection} connection
 * @property {CadStatusLastRun | null} [lastRun] undefined hides the item; null says no run yet.
 * @property {(element: HTMLElement | null) => void} [syncSlotRef] Host slot next to Target (Lite portals drawing sync here).
 * @property {import('react').ReactNode} [statusModes] Full fills Grid, Snap, Ortho here. Empty or hidden reserves zero footprint (decision D2).
 * @property {boolean} [statusModesHidden]
 * @property {import('react').ReactNode} [commandLine] Full floats the 25 px command line here while a CAD command owns typing. Hidden in Lite.
 * @property {boolean} [commandLineHidden]
 * @property {string} [cursorEvent] Window event name for the cursor readout.
 * @property {CadStatusBarClassNames} [classNames]
 */

/** CS1 geometry: 31 px status bar. Items wrap instead of clipping in a narrow column. */
/** @type {import('react').CSSProperties} */
const ROOT_STYLE = {
  position: 'relative',
  boxSizing: 'border-box',
  minHeight: 31,
  minWidth: 0,
  maxWidth: '100%',
};

/** @param {number} value */
function formatCoord(value) {
  return Number.isFinite(value) ? value.toFixed(2) : '0.00';
}

/** @param {...(string | undefined | false)} names */
function cx(...names) {
  const joined = names.filter(Boolean).join(' ');
  return joined || undefined;
}

/** @param {CadStatusBarProps} props */
export function CadStatusBar({
  unitsLabel,
  spaceLabel,
  target,
  connection,
  lastRun,
  syncSlotRef,
  statusModes = null,
  statusModesHidden = true,
  commandLine = null,
  commandLineHidden = true,
  cursorEvent = CAD_STATUS_CURSOR_EVENT,
  classNames = {},
}) {
  const c = classNames;
  const xRef = useRef(/** @type {HTMLSpanElement | null} */ (null));
  const yRef = useRef(/** @type {HTMLSpanElement | null} */ (null));

  // Cursor readout is written straight to the DOM so pointer moves never re-render the host.
  useEffect(() => {
    /** @param {Event} event */
    const onCursor = (event) => {
      const detail = /** @type {CustomEvent<CadStatusCursorDetail>} */ (event).detail;
      if (!detail) return;
      if (xRef.current) xRef.current.textContent = formatCoord(detail.x);
      if (yRef.current) yRef.current.textContent = formatCoord(detail.y);
    };
    window.addEventListener(cursorEvent, onCursor);
    return () => window.removeEventListener(cursorEvent, onCursor);
  }, [cursorEvent]);

  const unit = unitsLabel ? ` ${unitsLabel}` : null;
  const modesShown = !statusModesHidden && statusModes != null;
  const commandShown = !commandLineHidden && commandLine != null;

  return (
    <div className={cx('leaf-cad', c.root)} style={ROOT_STYLE} data-testid="cad-status-bar">
      {commandShown ? (
        <div className={c.slot} data-testid="cad-status-command-line">{commandLine}</div>
      ) : (
        <div hidden data-testid="cad-status-command-line" />
      )}
      <span
        className={c.coords}
        title={unitsLabel ? `Cursor X, Y (${unitsLabel}, from the drawing's $INSUNITS)` : 'Cursor X, Y (the drawing does not declare $INSUNITS)'}
        data-testid="cad-status-coords"
      >
        X <span ref={xRef}>0.00</span>{unit}
        {'  '}Y <span ref={yRef}>0.00</span>{unit}
        {unitsLabel ? null : <span className={c.shrink} data-testid="cad-status-units">{'  '}units unknown</span>}
      </span>
      <span className={c.shrink}>{spaceLabel}</span>
      {modesShown ? (
        <span className={c.slot} role="group" aria-label="Drafting modes" data-testid="cad-status-modes">{statusModes}</span>
      ) : (
        <span hidden data-testid="cad-status-modes" />
      )}
      {lastRun !== undefined ? (
        <span className={cx(c.lastRun, c.shrink)} data-tone={lastRun?.tone ?? 'idle'} title={lastRun?.title ?? 'No test run yet'} data-testid="cad-status-last-run">
          Last run <span className={c.accent}>{lastRun?.text ?? 'none yet'}</span>
        </span>
      ) : null}
      <span className={c.spacer} />
      <button
        type="button"
        className={c.target}
        onClick={target.onActivate}
        disabled={target.disabled}
        aria-label={target.ariaLabel}
        data-testid="cad-status-target"
      >
        Target <span className={c.accent}>{target.label}</span>
        {target.keyHint ? <> <span className={c.keyCap}>{target.keyHint}</span></> : null}
      </button>
      {syncSlotRef ? <span ref={syncSlotRef} className={c.slot} data-testid="cad-status-sync" /> : null}
      <button
        type="button"
        className={c.connection}
        data-testid="cad-status-bridge"
        data-tone={connection.tone}
        disabled={!connection.onActivate}
        onClick={() => connection.onActivate?.()}
        title={connection.title}
        aria-label={connection.ariaLabel}
      >
        <span className={c.dot} aria-hidden="true" />
        <span className={c.wide} data-testid="cad-status-bridge-word">CADbridge: {connection.word}</span>
        <span className={c.narrow}>{connection.narrowWord}</span>
        {connection.setupLabel ? (
          <span data-testid="cad-status-setup"><span aria-hidden="true">{'·'}</span> <span className={c.accent}>{connection.setupLabel}</span></span>
        ) : null}
      </button>
    </div>
  );
}
