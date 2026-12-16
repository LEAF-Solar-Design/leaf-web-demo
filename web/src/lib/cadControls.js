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
  now = () => performance.now(), windowMs = 400, slopPx = 6,
} = {}) {
  let previous = null
  function onPointerDown(event) {
    if (event.button !== 1) return
    const time = now()
    const { clientX: x, clientY: y } = event
    if (previous && time - previous.time <= windowMs &&
        Math.hypot(x - previous.x, y - previous.y) <= slopPx) {
      previous = null
      event.preventDefault()
      onFit()
      return
    }
    previous = { time, x, y }
  }
  element.addEventListener('pointerdown', onPointerDown)
  return () => element.removeEventListener('pointerdown', onPointerDown)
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
