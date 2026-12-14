const schema = 'leaf.revit-footprint/v1'
const invalid = message => { throw new Error(message) }
const coordinate = value => Number.isFinite(value) && Math.abs(value) <= 10000
const same = (a, b) => a[0] === b[0] && a[1] === b[1]
const cross = ([x, y], [u, v], [i, j]) => (u - x) * (j - y) - (v - y) * (i - x)

export function outline(points) {
  if (!Array.isArray(points) || points.length > 129 || points.some(p =>
    !Array.isArray(p) || p.length !== 2 || !p.every(coordinate))) {
    invalid('Use X,Y pairs within 10000 metres of the origin.')
  }
  const ring = points.slice()
  if (ring.length && same(ring[0], ring.at(-1))) ring.pop()
  const n = ring.length
  if (n < 3 || n > 128) invalid('Use 3 to 128 corners.')
  let twiceArea = 0
  for (let i = 0; i < n; i++) {
    const a = ring[i], b = ring[(i + 1) % n]
    if (Math.hypot(a[0] - b[0], a[1] - b[1]) < 0.01) invalid('Each side must be at least 0.01 m.')
    twiceArea += cross(ring[0], a, b)
    for (let j = i + 2; j < n; j++) {
      if (i === 0 && j === n - 1) continue
      const c = ring[j], d = ring[(j + 1) % n]
      if ([0, 1].some(k => Math.min(a[k], b[k]) > Math.max(c[k], d[k]) ||
        Math.min(c[k], d[k]) > Math.max(a[k], b[k]))) continue
      if (cross(a, b, c) * cross(a, b, d) <= 0 && cross(c, d, a) * cross(c, d, b) <= 0)
        invalid('The outline cannot cross or touch itself.')
    }
  }
  if (Math.abs(twiceArea) < 1e-8) invalid('The outline needs an enclosed area.')
  return { ring, area: Math.abs(twiceArea) / 2 }
}

export function readOutline(footprint) {
  if (footprint.custom) {
    return outline(footprint.text.trim().split(/\r?\n/).map(line =>
      line.split(',').map(token => token.trim() ? Number(token) : NaN)))
  }
  const w = Number(footprint.width), d = Number(footprint.depth)
  if (![w, d].every(n => n >= 0.01 && n <= 10000))
    invalid('Enter width and depth between 0.01 and 10000 metres.')
  return outline([[0, 0], [w, 0], [w, d], [0, d]])
}

export function drawingSeed(footprint) {
  const { ring } = readOutline(footprint)
  return { polylines: [{ handle: 'outline', points: [...ring, ring[0]] }], selectedIds: ['outline'] }
}

export function footprintFile(ring, values) {
  const data = { schema, units: 'm', points: outline(ring).ring }
  if (values) {
    data.lowerHeight = Number(values.lowerHeight || 3.2)
    data.upperHeight = Number(values.upperHeight || 3)
    if (![data.lowerHeight, data.upperHeight].every(h => Number.isFinite(h) && h > 0.2 && h <= 100))
      invalid('Both heights must be above 0.2 m and at most 100 m.')
  }
  return JSON.stringify(data, null, 2)
}

export function parseFootprint(text) {
  let data
  try { data = JSON.parse(text) } catch { invalid('Choose a footprint JSON file.') }
  if (data?.schema !== schema || data.units !== 'm') invalid('Expected a Leaf Revit footprint in metres.')
  const { ring } = outline(data.points)
  const { lowerHeight, upperHeight } = data
  let heights
  if (lowerHeight !== undefined || upperHeight !== undefined) {
    if (![lowerHeight, upperHeight].every(h => Number.isFinite(h) && h > 0.2 && h <= 100))
      invalid('The file needs two valid numeric heights in metres.')
    heights = { lowerHeight: String(lowerHeight), upperHeight: String(upperHeight) }
  }
  return { text: ring.map(p => p.join(', ')).join('\n'), heights }
}
