import { MONOSPACE, canvasFont, textWidth, textOblique } from './fonts.js'
// Adapted from leaf-studio 8866e851 (Lite), lib/cadLabels.ts and components/CadCanvas.tsx.
const DEFAULT_MIN_FONT_PX = 1.5;
const DEFAULT_MAX_FONT_PX = 48;
const DEFAULT_MAX_ITEMS = 2000;
const DEFAULT_MARGIN_PX = 120;
function labelColor(label, layerColor) {
  const color = label.color;
  if (Array.isArray(color) && color.length === 3 && color.every(n => Number.isFinite(n) && n >= 0 && n <= 255)) {
    return `rgb(${color.join(',')})`;
  }
  if (typeof color === 'string' && /^(#|rgb\(|rgba\(|hsl\(|hsla\()/i.test(color)) return color;
  return layerColor(label.colorLayer || label.layer || '0', label);
}
export function projectLabelsToScreen(labels, camera, viewportW, viewportH, layerColor, options = {}) {
  if (!labels.length || !(viewportW > 0) || !(viewportH > 0)) return [];
  const zoom = camera.zoom > 0 ? camera.zoom : 1;
  const halfW = (camera.right - camera.left) / (2 * zoom);
  const halfH = (camera.top - camera.bottom) / (2 * zoom);
  if (!(halfW > 0) || !(halfH > 0) || !Number.isFinite(halfW) || !Number.isFinite(halfH)) {
    return [];
  }
  const pxPerWorldY = viewportH / (2 * halfH);
  const minFontPx = options.minFontPx ?? DEFAULT_MIN_FONT_PX;
  const maxFontPx = options.maxFontPx ?? DEFAULT_MAX_FONT_PX;
  const maxItems = Math.max(0, Math.min(DEFAULT_MAX_ITEMS, Number.isFinite(options.maxItems) ? Math.floor(options.maxItems) : DEFAULT_MAX_ITEMS));
  const marginPx = options.marginPx ?? DEFAULT_MARGIN_PX;
  const candidates = [];
  const windows = new Map();
  const screenPolygon = polygon => {
    if (!windows.has(polygon)) {
      const points = polygon.map(([x, y]) => [
        ((x - camera.originX - camera.posX) / halfW + 1) * 0.5 * viewportW,
        (1 - (y - camera.originY - camera.posY) / halfH) * 0.5 * viewportH
      ]);
      const outside = points.some(p => !p.every(Number.isFinite))
        || points.every(p => p[0] < 0) || points.every(p => p[0] > viewportW)
        || points.every(p => p[1] < 0) || points.every(p => p[1] > viewportH);
      windows.set(polygon, outside ? null : points);
    }
    return windows.get(polygon);
  };
  for (let i = 0; i < labels.length; i += 1) {
    const label = labels[i];
    if (!label?.text || !Array.isArray(label.pt)) continue;
    const rawFontPx = label.height * pxPerWorldY;
    const fitWidthPx = label.fitEnd ? Math.hypot(label.fitEnd[0] - label.pt[0], label.fitEnd[1] - label.pt[1]) * pxPerWorldY : undefined;
    // paintLabels scales aligned text height to fit the anchor span.
    if (!Number.isFinite(rawFontPx) || !(rawFontPx >= minFontPx || (label.halign === 3 && fitWidthPx > 0))) continue;
    const localX = label.pt[0] - camera.originX;
    const localY = label.pt[1] - camera.originY;
    const ndcX = (localX - camera.posX) / halfW;
    const ndcY = (localY - camera.posY) / halfH;
    const sx = (ndcX + 1) * 0.5 * viewportW;
    const sy = (1 - ndcY) * 0.5 * viewportH;
    if (!Number.isFinite(sx) || !Number.isFinite(sy)) continue;
    const clipPolygons = label.clipPolygons?.map(screenPolygon);
    if (clipPolygons?.length) {
      if (clipPolygons.includes(null)) continue;
    } else if (sx < -marginPx || sx > viewportW + marginPx || sy < -marginPx || sy > viewportH + marginPx) {
      continue;
    }
    const fontPx = Math.min(rawFontPx, maxFontPx);
    const rotRad = (Number.isFinite(label.rotDeg) ? label.rotDeg : 0) * Math.PI / 180;
    const lines = label.lines && label.lines.length > 0 ? label.lines : [label.text];
    const widthPx = typeof label.width === 'number' && label.width > 0 ? label.width * pxPerWorldY : undefined;
    candidates.push({
      text: label.text,
      lines,
      sx,
      sy,
      ...(clipPolygons?.length ? { clipPolygons } : {}),
      fontPx,
      ...(widthPx ? {
        widthPx
      } : {}),
      attach: typeof label.attach === 'number' && label.attach >= 1 && label.attach <= 9 ? label.attach : 0,
      bgMask: label.bgMask === true,
      bgOffset: typeof label.bgOffset === 'number' && label.bgOffset > 0 ? label.bgOffset : 1.5,
      rotRad,
      // The optional second argument lets the caller resolve ACI and ByLayer.
      color: labelColor(label, layerColor),
      style: label.style,
      width_factor: label.width_factor,
      oblique: label.oblique,
      halign: label.halign, valign: label.valign,
      fitWidthPx,
      fitRotRad: label.fitEnd ? Math.atan2(label.fitEnd[1] - label.pt[1], label.fitEnd[0] - label.pt[0]) : undefined,
      ...(label.handle ? {
        handle: label.handle
      } : {})
    });
  }
  if (candidates.length <= maxItems) return candidates;
  candidates.sort((a, b) => b.fontPx - a.fontPx);
  return candidates.slice(0, maxItems);
}
export function tessellateDashedSegments(pts, closed, z, pattern, scale, out, maxSegments = 2000) {
  if (!Array.isArray(pts) || pts.length < 2 || !Array.isArray(pattern) || !pattern.length || !Number.isFinite(scale) || !(scale > 0) || !Number.isFinite(z)) return;
  maxSegments = Math.min(2000, Number.isFinite(maxSegments) ? Math.max(0, Math.floor(maxSegments)) : 2000);
  if (!maxSegments || pattern.length > 1_000_000) return;
  const scaled = [];
  let cycleLen = 0;
  for (const raw of pattern) {
    if (!Number.isFinite(raw)) continue;
    const v = raw * scale;
    if (!Number.isFinite(v)) return;
    scaled.push(v);
    cycleLen += Math.abs(v);
  }
  if (!scaled.length || !Number.isFinite(cycleLen) || !(cycleLen > 1e-9) || !scaled.some(v => v >= 0)) return;
  const segCount = Math.min(1_000_000, closed ? pts.length : pts.length - 1);
  let patIdx = 0;
  let patRem = Math.abs(scaled[0]);
  let emitted = 0;
  const before = out.length;
  let steps = 0;
  const maxSteps = 100_000;
  for (let i = 0; i < segCount; i += 1) {
    const a = pts[i];
    const b = pts[(i + 1) % pts.length];
    if (!a || !b || ![a[0], a[1], b[0], b[1]].every(Number.isFinite)) continue;
    const dx = b[0] - a[0];
    const dy = b[1] - a[1];
    const segLen = Math.hypot(dx, dy);
    if (!Number.isFinite(segLen) || !(segLen > 1e-9)) continue;
    const ux = dx / segLen;
    const uy = dy / segLen;
    let dist = 0;
    while (dist < segLen - 1e-9) {
      // Bound gap/dot transitions too, even if no visible dash is emitted.
      if (emitted >= maxSegments || ++steps > maxSteps) {
        // A pathological scale degrades to a continuous stroke. Do not lose
        // the rest of this path when the drawing zooms out.
        out.length = before;
        return;
      }
      const curVal = scaled[patIdx];
      if (curVal === 0) {
        const dotLen = Math.min(cycleLen * 0.04, segLen - dist);
        const x0 = a[0] + ux * dist;
        const y0 = a[1] + uy * dist;
        out.push(x0, y0, z, x0 + ux * dotLen, y0 + uy * dotLen, z);
        emitted += 1;
        patIdx = (patIdx + 1) % scaled.length;
        patRem = Math.abs(scaled[patIdx]);
        continue;
      }
      const step = Math.min(patRem, segLen - dist);
      if (curVal > 0 && step > 1e-9) {
        const x0 = a[0] + ux * dist;
        const y0 = a[1] + uy * dist;
        const x1 = a[0] + ux * (dist + step);
        const y1 = a[1] + uy * (dist + step);
        out.push(x0, y0, z, x1, y1, z);
        emitted += 1;
      }
      if (step > 0 && dist + step === dist) return;
      dist += step;
      patRem -= step;
      if (patRem <= 1e-9) {
        patIdx = (patIdx + 1) % scaled.length;
        patRem = Math.abs(scaled[patIdx]);
      }
    }
  }
}
// Measure complete candidates to retain kerning. Bound both calls and total
// shaping work per paint, falling back to explicit lines if either runs out.
function wrapLines(ctx, lines, limit, budget) {
  if (!(limit > 0) || !Number.isFinite(limit) || typeof ctx.measureText !== 'function') return lines;
  const wrapped = [];
  for (const line of lines) {
    if (typeof line !== 'string' || line.length > 4096 || line.length + 1 > budget.chars || !budget.calls) return lines;
    budget.chars -= line.length + 1;
    budget.calls--;
    if (ctx.measureText(line).width <= limit) {
      wrapped.push(line);
      continue;
    }
    // Keep an indivisible word intact even when it alone exceeds the column.
    let start = 0, end = 0;
    for (const word of line.matchAll(/\S+/g)) {
      const next = word.index + word[0].length;
      if (end) {
        if (!budget.calls || next - start > budget.chars) return lines;
        budget.calls--;
        budget.chars -= next - start;
        if (ctx.measureText(line.slice(start, next)).width > limit) {
          wrapped.push(line.slice(start, end));
          start = word.index;
        }
      }
      end = next;
    }
    wrapped.push(line.slice(start));
  }
  return wrapped;
}
export function paintLabels(ctx, labels, view, width, height, colorForLayer, resolveFont) {
  const items = projectLabelsToScreen(labels, view, width, height, colorForLayer);
  const wrapBudget = { calls: 20000, chars: 1000000 };
  for (const item of items) {
    ctx.save();
    // Intersect windows in screen space before text alignment, rotation and shear.
    for (const polygon of item.clipPolygons || []) {
      ctx.beginPath();
      ctx.moveTo(...polygon[0]);
      for (let i = 1; i < polygon.length; i++) ctx.lineTo(...polygon[i]);
      ctx.closePath();
      ctx.clip();
    }
    ctx.translate(item.sx, item.sy);
    const face = resolveFont?.(item.style) || { family: MONOSPACE, weight: 'normal', slant: 'normal' };
    ctx.font = canvasFont(face, item.fontPx.toFixed(1));
    item.fontFamily = face.family;
    item.fontFallback = face.reason;
    let widthFactor = textWidth(item.width_factor);
    let heightFactor = 1;
    const fit = Number.isFinite(item.fitWidthPx) && item.fitWidthPx > 0 && [3, 5].includes(item.halign);
    if (fit) {
      const advance = ctx.measureText(item.text).width;
      const factor = item.fitWidthPx / (advance * widthFactor);
      if (Number.isFinite(factor) && factor > 0 && factor <= 100) {
        widthFactor *= factor;
        if (item.halign === 3) heightFactor = Math.min(factor, DEFAULT_MAX_FONT_PX / item.fontPx);
      }
    }
    const rotation = fit ? item.fitRotRad : item.rotRad;
    if (Number.isFinite(rotation)) ctx.rotate(-rotation);
    const shear = Math.tan(textOblique(item.oblique) * Math.PI / 180);
    ctx.transform(widthFactor, 0, -shear * heightFactor, heightFactor, 0, 0);
    const attached = item.attach >= 1 && item.attach <= 9;
    const col = attached ? (item.attach - 1) % 3 : fit ? 0 : [1, 4].includes(item.halign) ? 1 : item.halign === 2 ? 2 : 0;
    const row = attached ? Math.floor((item.attach - 1) / 3) : item.halign === 4 ? 1
      : item.valign === 3 ? 0 : item.valign === 2 ? 1 : item.valign === 1 ? 2 : -1;
    ctx.textAlign = col === 1 ? 'center' : col === 2 ? 'right' : 'left';
    ctx.textBaseline = row === 0 ? 'top' : row === 1 ? 'middle' : row === 2 ? 'bottom' : 'alphabetic';
    if (!fit && item.widthPx > 0) {
      item.lines = wrapLines(ctx, item.lines, item.widthPx / widthFactor, wrapBudget);
    }
    const drawLines = item.lines;
    const lineH = item.fontPx * 1.25;
    const blockH = drawLines.length * lineH;
    const startY = row === 0 ? 0 : row === 1 ? -((drawLines.length - 1) * lineH) / 2 : row === 2 ? -(drawLines.length - 1) * lineH : -(drawLines.length - 1) * lineH;
    if (item.bgMask && item.fontPx >= 3) {
      let maxW = 0;
      for (const ln of drawLines) {
        const w = typeof ctx.measureText === 'function' ? ctx.measureText(ln).width : ln.length * item.fontPx * 0.6;
        if (w > maxW) maxW = w;
      }
      const pad = Math.min(item.fontPx * 0.2 * item.bgOffset, item.fontPx * 0.6);
      const rx = col === 1 ? -maxW / 2 - pad : col === 2 ? -maxW - pad : -pad;
      const ry = row === 0 ? -pad : row === 1 ? -blockH / 2 - pad : row === 2 ? -blockH - pad : startY - item.fontPx - pad;
      ctx.fillStyle = '#14181b';
      ctx.fillRect(rx, ry, maxW + pad * 2, blockH + pad * 2);
    }
    ctx.fillStyle = item.color;
    for (let li = 0; li < drawLines.length; li += 1) {
      ctx.fillText(drawLines[li], 0, startY + li * lineH);
    }
    ctx.restore();
  }
  return items;
}
