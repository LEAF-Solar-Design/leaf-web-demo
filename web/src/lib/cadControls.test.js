import { describe, expect, it, vi } from 'vitest';
import {
  attachDoubleMiddleFit,
  configureCadControls,
  readCadMousePreset,
  writeCadMousePreset,
} from './cadControls.js';

const THREE = {
  MOUSE: { LEFT: 0, MIDDLE: 1, RIGHT: 2, ROTATE: 10, DOLLY: 11, PAN: 12 },
  TOUCH: { ROTATE: 20, PAN: 21, DOLLY_PAN: 22, DOLLY_ROTATE: 23 },
};

const blankControls = () => ({ mouseButtons: {}, touches: {}, zoomToCursor: undefined });

describe('configureCadControls', () => {
  it.each(['3d', '2d'])('%s autocad pans with right and middle and zooms toward the cursor with the wheel', (mode) => {
    const c = blankControls();
    configureCadControls(c, { mode, preset: 'autocad' }, THREE);
    expect(c.mouseButtons.LEFT).toBe(mode === '3d' ? THREE.MOUSE.ROTATE : THREE.MOUSE.PAN);
    expect(c.mouseButtons.RIGHT).toBe(THREE.MOUSE.PAN);
    expect(c.mouseButtons.MIDDLE).toBe(THREE.MOUSE.PAN);
    expect(c.zoomToCursor).toBe(true);
  });

  it.each(['3d', '2d'])('%s classic: middle dollies and does not zoom to cursor', (mode) => {
    const c = blankControls();
    configureCadControls(c, { mode, preset: 'classic', editing: true }, THREE);
    expect(c.mouseButtons.LEFT).toBe(mode === '3d' ? THREE.MOUSE.ROTATE : THREE.MOUSE.PAN);
    expect(c.mouseButtons.RIGHT).toBe(THREE.MOUSE.PAN);
    expect(c.mouseButtons.MIDDLE).toBe(THREE.MOUSE.DOLLY);
    expect(c.zoomToCursor).toBe(false);
  });

  it('2d autocad editing frees LEFT (-1) so selection keeps the click', () => {
    const c = blankControls();
    configureCadControls(c, { mode: '2d', preset: 'autocad', editing: true }, THREE);
    expect(c.mouseButtons.LEFT).toBe(-1);
  });

  it('3d autocad editing leaves LEFT rotating', () => {
    const c = blankControls();
    configureCadControls(c, { mode: '3d', preset: 'autocad', editing: true }, THREE);
    expect(c.mouseButtons.LEFT).toBe(THREE.MOUSE.ROTATE);
  });

  it('defaults to autocad when the preset is omitted or unknown', () => {
    const expected = blankControls();
    configureCadControls(expected, { mode: '3d', preset: 'autocad' }, THREE);

    const omitted = blankControls();
    configureCadControls(omitted, { mode: '3d' }, THREE);
    const unknown = blankControls();
    configureCadControls(unknown, { mode: '3d', preset: 'bogus' }, THREE);

    expect(omitted).toEqual(expected);
    expect(unknown).toEqual(expected);
  });
});

describe('attachDoubleMiddleFit', () => {
  const pointer = (target, type, { button = 1, buttons = 0, x = 0, y = 0 } = {}) => {
    const ev = new Event(type, { cancelable: true });
    Object.assign(ev, { button, buttons, clientX: x, clientY: y });
    target.dispatchEvent(ev);
    return ev;
  };

  const click = (target, options) => {
    pointer(target, 'pointerdown', options);
    return pointer(target, 'pointerup', options);
  };

  const setup = (isEnabled) => {
    let t = 0;
    const now = () => t;
    const el = new EventTarget();
    const onFit = vi.fn();
    const off = attachDoubleMiddleFit(el, onFit, { now, isEnabled });
    return { el, onFit, off, at: (ms) => { t = ms; } };
  };

  it('fits once on a middle double click within 400 ms and 6 px, and prevents the second click', () => {
    const { el, onFit, at } = setup();
    at(1000);
    pointer(el, 'pointerdown', { x: 100, y: 100 });
    at(1200);
    pointer(el, 'pointerup', { x: 100, y: 100 });
    at(1600);
    pointer(el, 'pointerdown', { x: 103, y: 103 });
    expect(onFit).not.toHaveBeenCalled();
    at(1700);
    const second = pointer(el, 'pointerup', { x: 103, y: 103 });
    click(el, { x: 103, y: 103 });
    expect(onFit).toHaveBeenCalledTimes(1);
    expect(second.defaultPrevented).toBe(true);
  });

  it('rejects gaps and presses longer than 400 ms', () => {
    const { el, onFit, at } = setup();
    at(0);
    click(el);
    at(401);
    click(el);
    pointer(el, 'pointerdown');
    at(802);
    pointer(el, 'pointerup');
    click(el);
    expect(onFit).not.toHaveBeenCalled();
  });

  it('rejects clicks more than 6 px apart and drags in either position', () => {
    const { el, onFit, at } = setup();
    at(0);
    click(el, { x: 7 });
    at(100);
    click(el);
    pointer(el, 'pointerdown');
    pointer(el, 'pointermove', { button: -1, buttons: 4, x: 7 });
    pointer(el, 'pointerup');
    click(el);
    pointer(el, 'pointerdown');
    pointer(el, 'pointerup', { y: 7 });
    click(el);
    expect(onFit).not.toHaveBeenCalled();
  });

  it('ignores non-middle buttons and resets pending clicks when disabled', () => {
    let enabled = true;
    const { el, onFit } = setup(() => enabled);
    click(el, { button: 0 });
    click(el, { button: 0 });
    click(el);
    pointer(el, 'pointerdown');
    enabled = false;
    pointer(el, 'pointerup');
    click(el);
    click(el);
    enabled = true;
    click(el);
    expect(onFit).not.toHaveBeenCalled();
  });

  it('cleanup removes all three listeners', () => {
    const { el, onFit, off } = setup();
    const remove = vi.spyOn(el, 'removeEventListener');
    off();
    for (const type of ['pointerdown', 'pointermove', 'pointerup']) {
      expect(remove).toHaveBeenCalledWith(type, expect.any(Function));
    }
    click(el);
    click(el);
    expect(onFit).not.toHaveBeenCalled();
  });
});

describe('cad mouse preset storage', () => {
  const reader = (getItem) => ({ getItem });

  it('readCadMousePreset defaults to autocad when unset', () => {
    expect(readCadMousePreset(reader(() => null))).toBe('autocad');
  });

  it('readCadMousePreset returns a stored valid preset', () => {
    expect(readCadMousePreset(reader(() => 'classic'))).toBe('classic');
  });

  it('readCadMousePreset falls back to autocad for unknown values', () => {
    expect(readCadMousePreset(reader(() => 'bogus'))).toBe('autocad');
  });

  it('readCadMousePreset falls back to autocad when storage throws', () => {
    expect(
      readCadMousePreset(reader(() => {
        throw new Error('denied');
      })),
    ).toBe('autocad');
  });

  it('readCadMousePreset reads the leaf.cadMousePreset key', () => {
    const getItem = vi.fn(() => null);
    readCadMousePreset({ getItem });
    expect(getItem).toHaveBeenCalledWith('leaf.cadMousePreset');
  });

  it('writeCadMousePreset writes a valid preset under the key and returns true', () => {
    const setItem = vi.fn();
    expect(writeCadMousePreset('classic', { setItem })).toBe(true);
    expect(setItem).toHaveBeenCalledWith('leaf.cadMousePreset', 'classic');
  });

  it('writeCadMousePreset rejects unknown presets without writing', () => {
    const setItem = vi.fn();
    expect(writeCadMousePreset('bogus', { setItem })).toBe(false);
    expect(setItem).not.toHaveBeenCalled();
  });

  it('writeCadMousePreset returns false when storage throws', () => {
    const setItem = vi.fn(() => {
      throw new Error('quota');
    });
    expect(writeCadMousePreset('autocad', { setItem })).toBe(false);
  });
});
