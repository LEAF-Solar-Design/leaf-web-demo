export const CAD_MOUSE_PRESETS = ['autocad', 'classic']
export const CAD_MOUSE_PRESET_KEY = 'leaf.cadMousePreset'

export function configureCadControls(controls, {
  mode, preset = 'autocad', editing = false, enabled = true,
}, THREE) {
  const { MOUSE, TOUCH } = THREE
  const rotate = mode === '3d'
  const classic = preset === 'classic'
  controls.enabled = enabled
  controls.screenSpacePanning = true
  controls.zoomSpeed = 1.3
  controls.rotateSpeed = 0.65
  controls.panSpeed = 0.8
  controls.enableRotate = rotate
  controls.zoomToCursor = !classic
  controls.touches = {
    ONE: rotate ? TOUCH.ROTATE : TOUCH.PAN,
    TWO: rotate ? TOUCH.DOLLY_ROTATE : TOUCH.DOLLY_PAN,
  }
  controls.mouseButtons = {
    LEFT: rotate ? MOUSE.ROTATE : (editing && !classic ? -1 : MOUSE.PAN),
    MIDDLE: classic ? MOUSE.DOLLY : MOUSE.PAN,
    RIGHT: MOUSE.PAN,
  }
}

export function attachDoubleMiddleFit(element, onFit, {
  now = () => performance.now(), windowMs = 400, slopPx = 6, isEnabled = () => true,
} = {}) {
  let previous = null
  let press = null
  const withinSlop = (event, start) =>
    Math.hypot(event.clientX - start.x, event.clientY - start.y) <= slopPx

  function onPointerDown(event) {
    if (event.button !== 1) return
    const first = previous
    previous = null
    press = null
    if (!isEnabled()) return
    const time = now()
    press = {
      time, x: event.clientX, y: event.clientY, pointerId: event.pointerId,
      second: first && time - first.time <= windowMs && withinSlop(event, first),
    }
  }

  function onPointerMove(event) {
    if (!press || event.pointerId !== press.pointerId || !(event.buttons & 4)) return
    if (!isEnabled() || !withinSlop(event, press)) press = null
  }

  function onPointerUp(event) {
    if (event.button !== 1 || !press || event.pointerId !== press.pointerId) return
    const start = press
    press = null
    const time = now()
    if (!isEnabled() || time - start.time > windowMs || !withinSlop(event, start)) return
    if (start.second) {
      event.preventDefault()
      onFit()
    } else {
      previous = { time, x: start.x, y: start.y }
    }
  }
  element.addEventListener('pointerdown', onPointerDown)
  element.addEventListener('pointermove', onPointerMove)
  element.addEventListener('pointerup', onPointerUp)
  return () => {
    element.removeEventListener('pointerdown', onPointerDown)
    element.removeEventListener('pointermove', onPointerMove)
    element.removeEventListener('pointerup', onPointerUp)
  }
}

export function readCadMousePreset(storage) {
  try {
    const target = storage === undefined ? globalThis.localStorage : storage
    const preset = target?.getItem(CAD_MOUSE_PRESET_KEY)
    return CAD_MOUSE_PRESETS.includes(preset) ? preset : 'autocad'
  } catch {
    return 'autocad'
  }
}

export function writeCadMousePreset(preset, storage) {
  if (!CAD_MOUSE_PRESETS.includes(preset)) return false
  try {
    const target = storage === undefined ? globalThis.localStorage : storage
    if (!target) return false
    target.setItem(CAD_MOUSE_PRESET_KEY, preset)
    return true
  } catch {
    return false
  }
}
