// Keep the common system prefix cacheable. Select only static hints, never copy
// tenant data, credentials or model output into the system instructions.
const PACKAGE_GUIDE = `
Branch submission checklist for this build:
Use the actual submitBranchToolProposal tool. Never print a proposal in chat.
Keep description to one short sentence under 180 characters. Put code only in main_csx or lib.
Use only capabilities the task needs. For a read-only report open model space for read.
Use the exact helper signatures above. Omit unused code. Check each argument name
against params and each returned field against returns. Validate bounds before work.
Keep counts and totals consistent with the rows included. Handle empty input and preserve
valid values when other entries are skipped. On refusal, correct the reported cause
without dropping a requirement. A successful submission ends the turn as instructed.`;

const POLYLINE_GUIDE = `
AutoCAD boundary types have different members. Check Closed before measuring area.
Lightweight Polyline has NumberOfVertices, Length and GetPoint2dAt. Legacy Polyline2d
has NONE of those members. Both have Area. For ordinary legacy 2D outlines, enumerate
ObjectId values in the same transaction and read Vertex2d.Position and Vertex2d.Bulge.
For length, preserve arcs and the closing edge. Example for simple legacy polylines:
double LegacyLength(Transaction tr, Polyline2d entity) {
    using (var path = new Polyline()) {
        foreach (ObjectId id in entity) {
            Ctx.Cancel.ThrowIfCancellationRequested();
            var v = (Vertex2d)tr.GetObject(id, OpenMode.ForRead);
            path.AddVertexAt(path.NumberOfVertices, new Point2d(v.Position.X, v.Position.Y), v.Bulge, 0, 0);
        }
        path.Closed = entity.Closed;
        return path.Length;
    }
}
Use only for simple 2D geometry. Do not silently treat fitted curves as straight segments.`;

const AREA_GUIDE = `
For closed polylines, two vertices can enclose a circle with two bulged arcs. Never require three vertices. Check for at least two and finite positive area and length for both types.`;

export function compatibleBranchGuide(description: string): string {
  const polyline = /\b(?:polylines?2d|(?:legacy|2d|heavyweight)\s+polylines?|lwpolyline|polylines?)\b/i.test(description);
  if (!polyline) return PACKAGE_GUIDE;
  const area = /\bareas?\b/i.test(description);
  return PACKAGE_GUIDE + POLYLINE_GUIDE + (area ? AREA_GUIDE : "");
}
