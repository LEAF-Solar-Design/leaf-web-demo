const HOSTS = { autocad: 'AutoCAD', archicad: 'Archicad', revit: 'Revit' }

export function hostFromLocation(search = globalThis.location?.search || '') {
  const value = new URLSearchParams(search).get('host')
  return Object.hasOwn(HOSTS, value) ? value : 'autocad'
}

export function hostLabel(host) { return HOSTS[host] || 'AutoCAD' }

export function hostCommand(host) { return host === 'archicad' ? 'the Leaf Studio companion' : host === 'revit' ? 'the Leaf Studio pane' : 'the LEAFPLATFORM command' }
