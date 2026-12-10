const ACI_INDEX_0_9 = [0x000000, 0xFF0000, 0xFFFF00, 0x00FF00, 0x00FFFF, 0x0000FF, 0xFF00FF, 0xFFFFFF, 0x808080, 0xC0C0C0];

const generateACIRGB = () => {
  const rgb = new Uint32Array(256);
  for (let i = 0; i < 10; i++) rgb[i] = ACI_INDEX_0_9[i];

  let idx = 10;
  for (let hue = 0; hue < 24; hue++) {
    const sector = Math.floor(hue / 4);
    const offset = hue % 4;
    const ramp = [
      [4, offset, 0],
      [4 - offset, 4, 0],
      [0, 4, offset],
      [0, 4 - offset, 4],
      [offset, 0, 4],
      [4, 0, 4 - offset]
    ][sector];

    const intensities = [255, 165, 127, 76, 38];
    for (const intensity of intensities) {
      // First 5 (intensity)
      const r1 = Math.floor((ramp[0] * intensity) / 4);
      const g1 = Math.floor((ramp[1] * intensity) / 4);
      const b1 = Math.floor((ramp[2] * intensity) / 4);
      rgb[idx++] = (r1 << 16) | (g1 << 8) | b1;

      // Second 5 (based on intensity/8 formula)
      const r2 = Math.floor(((4 + ramp[0]) * intensity) / 8);
      const g2 = Math.floor(((4 + ramp[1]) * intensity) / 8);
      const b2 = Math.floor(((4 + ramp[2]) * intensity) / 8);
      rgb[idx++] = (r2 << 16) | (g2 << 8) | b2;
    }
  }

  // Greys
  const greys = [51, 91, 132, 173, 214, 255];
  for (const v of greys) {
    rgb[idx++] = (v << 16) | (v << 8) | v;
  }
  return Object.freeze(Array.from(rgb));
};

export const ACI_RGB = generateACIRGB();

export function aciToHex(aci) {
  if (typeof aci !== 'number' || aci < 1 || aci > 255 || !Number.isInteger(aci)) {
    return null;
  }
  return ACI_RGB[aci];
}

export function polylineDrawColor(pl, properties) {
  if (!pl) return null;
  if (pl.color && typeof pl.color === 'object' && Array.isArray(pl.color) && pl.color.length === 3) {
    const [r, g, b] = pl.color;
    if (Number.isInteger(r) && Number.isInteger(g) && Number.isInteger(b) &&
        r >= 0 && r <= 255 && g >= 0 && g <= 255 && b >= 0 && b <= 255) {
      return (r << 16) | (g << 8) | b;
    }
  }
  if (typeof pl.color === 'number' && Number.isInteger(pl.color)) {
    return aciToHex(pl.color);
  }

  if (properties) {
    const handle = pl.sourceHandle ?? pl.handle;
    const prop = properties[handle];
    if (prop) {
      if (prop.rgb && Array.isArray(prop.rgb) && prop.rgb.length === 3) {
        const [r, g, b] = prop.rgb;
        if (Number.isInteger(r) && Number.isInteger(g) && Number.isInteger(b) &&
            r >= 0 && r <= 255 && g >= 0 && g <= 255 && b >= 0 && b <= 255) {
          return (r << 16) | (g << 8) | b;
        }
      }
      if (typeof prop.aci === 'number' && Number.isInteger(prop.aci)) {
        return aciToHex(prop.aci);
      }
    }
  }
  return null;
}

export function partitionByDrawColor(polys, properties) {
  const map = new Map();
  for (const pl of polys) {
    const color = polylineDrawColor(pl, properties);
    if (!map.has(color)) {
      map.set(color, []);
    }
    map.get(color).push(pl);
  }
  return map;
}
