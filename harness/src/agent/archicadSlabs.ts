// R02 v1. Accept only a byte-for-byte round trip of Studio's metric brief.
// Extract numbers as candidates only. No customer text enters executable source.
const keys = ["width","height","x","y","slabWidth","slabDepth","pitchX","pitchY","thickness",
  "left","bottom","right","top"];
export const slabPrefix = "Build an editable Archicad slab array tool using Studio R02 v1.";

export function slabDefaults(text: string) {
  if (!text.startsWith(slabPrefix) || text.length > 1200) return;
  const values = text.split("Check the defaults")[0].match(/\d+(?:\.\d+)?/g)?.slice(4,13).map(Number);
  if (!values || values.length !== 9) return;
  const hole = text.match(/top\] (\[[\d.,]+\])/);
  if (hole) values.push(...hole[1].slice(1,-1).split(",").map(Number));
  if (values.length !== (hole ? 13 : 9)) return;
  const mm = values.map(n => Math.round(n*1000));
  if (mm.some((n,i) => n > 100000000 || n/1000 !== values[i])) return;
  const [w,h,x,y,a,b,dx,dy,t,l,d,r,u] = mm;
  if (!a || !b || !t || dx<a || dy<b || x+a>w || y+b>h) return;
  if (hole && (l>=r || d>=u || r>w || u>h)) return;
  const cols = 1+Math.floor((w-x-a)/dx), rows = 1+Math.floor((h-y-b)/dy);
  if (cols*rows>2000) return;
  let skipped = 0;
  for (let j=y; j+b<=h; j+=dy) for (let i=x; i+a<=w; i+=dx) {
    if (hole && i<r && i+a>l && j<u && j+b>d) skipped++;
  }
  const count = cols*rows-skipped;
  if (!count) return;
  const [width,height,startX,startY,sw,sd,px,py,thickness] = values;
  const expected = [
    slabPrefix+" All dimensions are in metres.",
    "Boundary from (0,0) to ("+width+","+height+"). Start each slab at its lower left, beginning at ("+startX+","+startY+").",
    "Size "+sw+" by "+sd+", pitch X "+px+", pitch Y "+py+", thickness "+thickness+", level 0.",
    "Keep full footprints inside the boundary. Enumerate rows then columns in increasing Y then X.",
    hole ? "Skip positive-area overlap with opening [left,bottom,right,top] "+JSON.stringify(values.slice(9))+". Edge contact is allowed." : "No opening.",
    "Check the defaults against "+count+" slabs, "+skipped+" skipped and "+count*a*b/1e6+" square metres before writing.",
    "Use Leaf.Archicad.Pt and CreateSlabs(outlines, level, thickness) with closed outlines. Preview first. Require approval before changes.",
  ].join(" ");
  return expected === text ? mm : undefined;
}

export function slabProposal(text: string, name?: string) {
  const mm = slabDefaults(text);
  if (!mm) return;
  const fields = mm.map((n,i) => [keys[i]+"_mm", { type: "integer", default: n, minimum: 0, maximum: 100000000 }]);
  return {
    name: name ?? "slab-array", version: "1.0.0",
    description: "Preview full slabs at level zero. Edit dimensions in millimetres. Review the plan before copying its code into approved_plan and enabling draw_on_review_copy. Requires a review copy without existing slabs.",
    params: { type: "object", additionalProperties: false, properties: {
      ...Object.fromEntries(fields), approved_plan: { type: "string", default: "" },
      draw_on_review_copy: { type: "boolean", default: false },
    } },
    returns: { type: "object", properties: {
      slabs: {type:"integer"}, skipped: {type:"integer"}, area_m2: {type:"number"}, volume_m3: {type:"number"},
      created: {type:"integer"}, plan: {type:"string"},
    }, required: ["slabs","skipped","area_m2","volume_m3","created","plan"] },
    capabilities: ["drawing.read","drawing.write"], hosts: { archicad_min: 28 },
    timeout_ms: 30000, idempotent: false, lib: {},
    main_csx: "var dimensions = new int[] { " + mm.map((n,i) => 'Metric("'+keys[i]+'_mm", '+n+')').join(", ") + " };\n" + source,
  };
}

const source = String.raw`int Metric(string key, int fallback) {
    var token = Ctx.Args[key];
    if (token == null) return fallback;
    if (token.Type != JTokenType.Integer) throw new ArgumentException(key);
    long n = (long)token;
    if (n < 0 || n > 100000000) throw new ArgumentException(key);
    return (int)n;
}
var p = dimensions;
int w=p[0], h=p[1], x=p[2], y=p[3], a=p[4], b=p[5], dx=p[6], dy=p[7], t=p[8];
if (a==0 || b==0 || t==0 || dx<a || dy<b || x+a>w || y+b>h ||
    (1L+(w-x-a)/dx)*(1L+(h-y-b)/dy)>2000)
    throw new ArgumentException("Check dimensions, spacing and the 2000 position limit.");
bool hole = p.Length==13;
if (hole && (p[9]>=p[11] || p[10]>=p[12] || p[11]>w || p[12]>h))
    throw new ArgumentException("Check opening bounds.");
var outlines = new List<IReadOnlyList<Pt>>();
int skipped = 0;
for (int j=y; j+b<=h; j+=dy) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    for (int i=x; i+a<=w; i+=dx) {
        if (hole && i<p[11] && i+a>p[9] && j<p[12] && j+b>p[10]) { skipped++; continue; }
        double left=i/1000d, right=(i+a)/1000d, bottom=j/1000d, top=(j+b)/1000d;
        outlines.Add(new Pt[] {new Pt(left,bottom),new Pt(right,bottom),new Pt(right,top),new Pt(left,top),new Pt(left,bottom)});
    }
}
int slabs = outlines.Count, created = 0;
if (slabs==0) throw new ArgumentException("Opening excludes all positions.");
double area_m2 = (double)slabs*a*b/1000000;
double volume_m3 = area_m2*t/1000;
string plan = "R02-v1-" + string.Join("-", dimensions);
if (Ctx.Args["draw_on_review_copy"]?.Type == JTokenType.Boolean && (bool)Ctx.Args["draw_on_review_copy"]) {
    if (Ctx.Args["approved_plan"]?.Type != JTokenType.String || (string)Ctx.Args["approved_plan"] != plan)
        throw new ArgumentException("Preview and approve these dimensions first.");
    if (Ctx.Ac.GetElements("Slab").Count != 0)
        throw new InvalidOperationException("Use a review copy with no existing slabs.");
    Ctx.Cancel.ThrowIfCancellationRequested();
    created = Ctx.Ac.CreateSlabs(outlines, 0, t/1000d).Count;
    if (created != slabs) throw new InvalidOperationException("Unexpected slab count. Inspect the review copy before retrying.");
}
return new { slabs, skipped, area_m2, volume_m3, created, plan };
`;
