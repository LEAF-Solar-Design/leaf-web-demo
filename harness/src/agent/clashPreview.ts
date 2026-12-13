import { z } from "zod";

const coordinates = z.array(z.number().finite()).min(2).max(3);
const request = z.strictObject({
  version: z.literal(1),
  units: z.literal("drawing"),
  boxes: z.array(z.strictObject({
    id: z.string().regex(/^[a-zA-Z0-9_:.{}-]{1,80}$/),
    min: coordinates,
    max: coordinates,
  })).min(1).max(1000),
  offset: z.number().int().min(0).max(499500).default(0),
});

const meta = { preview_only: true, version: 1, kind: "bounding_box_candidates" };
const reject = (error: string) => ({ ...meta, valid: false as const, error });

/** Sweep and prune only the supplied axis-aligned boxes. This cannot read a
 * drawing or establish solid intersection. Strict overlap excludes touching. */
export function clashPreview(raw: string) {
  if (Buffer.byteLength(raw) > 32768) return reject("Limit the input to 32 KiB.");
  let data: unknown;
  try { data = JSON.parse(raw); } catch { return reject("Expected JSON."); }
  const parsed = request.safeParse(data);
  if (!parsed.success) return reject("Use version 1, drawing units and 1 to 1000 boxes with short IDs and finite min/max coordinates. Offset is an optional nonnegative integer.");
  const { boxes, offset } = parsed.data;
  const dimensions = boxes[0].min.length;
  const ids = new Set<string>();
  for (const box of boxes) {
    if (ids.has(box.id)) return reject("Each element ID must occur once.");
    ids.add(box.id);
    if (box.min.length !== dimensions || box.max.length !== dimensions ||
        box.min.some((lo, d) => lo >= box.max[d])) {
      return reject("Use a common 2D or 3D frame and strictly increasing bounds on each axis.");
    }
  }

  // Sort once by the left edge and ID so pages are independent of input order.
  // Stop at the first disjoint edge. Dense scenes count all pairs but store one page.
  boxes.sort((a, b) => a.min[0] - b.min[0] || (a.id < b.id ? -1 : 1));
  const pairs: [string, string][] = [];
  let total = 0;
  for (let i = 0; i < boxes.length; i++) {
    const a = boxes[i];
    for (let j = i + 1; j < boxes.length; j++) {
      const b = boxes[j];
      if (b.min[0] >= a.max[0]) break;
      if (a.min[1] >= b.max[1] || b.min[1] >= a.max[1]) continue;
      if (dimensions === 3 && (a.min[2] >= b.max[2] || b.min[2] >= a.max[2])) continue;
      if (total >= offset && pairs.length < 16) pairs.push(a.id < b.id ? [a.id, b.id] : [b.id, a.id]);
      total++;
    }
  }
  if (offset > total) return reject("Offset exceeds the candidate count.");
  const next = offset + pairs.length;
  return { ...meta, valid: true as const, dimensions, elements: boxes.length, total, pairs,
    next_offset: next < total ? next : null, touching_included: false };
}
