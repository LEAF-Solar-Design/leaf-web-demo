import { createHash } from "node:crypto";

// Geometry and canonical serializer from Studio 286703cc web/src/lib/wallRun.ts.
// R04 v1. Integer millimetres keep orientation products below 2^53.
type Point = [number, number];
function turn([x,y]:Point,[a,b]:Point,[c,d]:Point) {
  return Math.sign((a-x)*(d-y)-(b-y)*(c-x));
}
function crosses(a:Point,b:Point,c:Point,d:Point) {
  return a.every((_,i)=>Math.max(a[i],b[i])>=Math.min(c[i],d[i]) &&
    Math.max(c[i],d[i])>=Math.min(a[i],b[i])) &&
    turn(a,b,c)*turn(a,b,d)<=0 && turn(c,d,a)*turn(c,d,b)<=0;
}

function wallRun(text:string,closed:boolean,height:number|null,thickness:number|null) {
  if(text.length>4096) throw Error('Use up to 100 points.');
  const lines=text.trim().split(/\r?\n/);
  if(lines.length>100 || lines.length<(closed?3:2))
    throw Error(closed?'Use 3 to 100 points for an outline.':'Use 2 to 100 points for a path.');
  const points=lines.map((line,index):Point=>{
    const pair=line.split(',').map(v=>v.trim());
    if(pair.length!==2 || pair.some(v=>!/^[-+]?\d+(?:\.\d{1,3})?$/.test(v) || Math.abs(Number(v))>10000))
      throw Error('Point '+(index+1)+' needs X,Y in metres within ±10,000 with up to three decimal places.');
    return [Math.round(Number(pair[0])*1000),Math.round(Number(pair[1])*1000)];
  });
  if(new Set(points.map(p=>p.join(','))).size!==points.length)
    throw Error('Use each point once. Select Close outline to join the last point to the first.');
  if(!height || !thickness || [height,thickness].some(n=>n<=0 || n>100 || Math.round(n*1000)/1000!==n))
    throw Error('Use positive height and thickness up to 100 m in whole millimetres.');
  const path=closed?[...points,points[0]]:points;
  const segments=path.slice(1).map((end,i)=>({start:path[i],end}));
  let length=0;
  for(const [i,{start:a,end:b}] of segments.entries()){
    length+=Math.hypot(b[0]-a[0],b[1]-a[1])/1000;
    for(let j=0;j<i;j++){
      const {start:c,end:d}=segments[j];
      if(!crosses(a,b,c,d)) continue;
      if(j===i-1 || (closed && j===0 && i===segments.length-1)){
        const [p,q,r]=j===i-1?[c,a,b]:[a,b,d];
        if(turn(p,q,r)!==0 || (p[0]-q[0])*(r[0]-q[0])+(p[1]-q[1])*(r[1]-q[1])<0) continue;
      }
      throw Error('Segments '+(j+1)+' and '+(i+1)+' cross, touch or overlap.');
    }
  }
  const metres=points.map(p=>p.map(v=>v/1000));
  const brief='Build an editable Archicad wall run using Studio R04 v1. All dimensions are in metres. '+
    (closed?'Closed outline. Join the last point to the first.':'Open path. Leave the ends separate.')+
    ' Ordered XY points '+JSON.stringify(metres)+'. Height '+height+', thickness '+thickness+
    '. Preview '+segments.length+' straight walls. Require explicit approval before calling CreateWalls on a review copy.';
  return {path,length,segments,brief};
}

// Compare against the canonical brief, including point order and wall count.
export function wallDefaults(text:string) {
  if(text.length>4096 || !text.startsWith("Build an editable Archicad wall run using Studio R04 v1.")) return;
  const match=/ Ordered XY points (\[[\d.,\[\]-]+\])\. Height ([\d.]+), thickness ([\d.]+)\. Preview /.exec(text);
  if(!match) return;
  try {
    const pairs:unknown=JSON.parse(match[1]);
    if(!Array.isArray(pairs) || pairs.length>100 ||
       !pairs.every(p=>Array.isArray(p) && p.length===2 && p.every(n=>typeof n==="number"))) return;
    const height=Number(match[2]),thickness=Number(match[3]);
    const run=wallRun(pairs.map(p=>p.join(",")).join("\n"),text.includes("Closed outline."),height,thickness);
    if(run.brief!==text) return;
    return {path:run.path,height:Math.round(height*1000),thickness:Math.round(thickness*1000)};
  } catch { return; }
}

export function wallProposal(text:string,name?:string) {
  const data=wallDefaults(text);
  if(!data) return;
  // Emit validated integer millimetres only. The path digest distinguishes different runs
  // with the same length and number of walls. It is not an authorization credential.
  const coords=data.path.flat().join(", ");
  const key=createHash("sha256").update(coords).digest("hex").slice(0,24);
  const metric=(value:number)=>({type:"integer",minimum:1,maximum:100000,default:value});
  return {
    name:name??"wall-run",version:"1.0.0",
    description:"Preview the wall path and length. Edit height and thickness in millimetres. Review the plan before copying its code to approved_plan and enabling draw_on_review_copy on a copy with no existing walls.",
    params:{type:"object",additionalProperties:false,properties:{
      height_mm:metric(data.height),thickness_mm:metric(data.thickness),
      approved_plan:{type:"string",default:""},draw_on_review_copy:{type:"boolean",default:false},
    }},
    returns:{type:"object",required:["walls","length_m","created","plan"],properties:{
      walls:{type:"integer"},length_m:{type:"number"},created:{type:"integer"},plan:{type:"string"},
    }},
    capabilities:["drawing.read","drawing.write"],hosts:{archicad_min:28},
    timeout_ms:30000,idempotent:false,lib:{},
    main_csx:"var xy = new int[] { "+coords+" };\n"+
      'string pathKey = "R04-v1-'+key+'";\n'+
      'int height = Metric("height_mm", '+data.height+'), thickness = Metric("thickness_mm", '+data.thickness+');\n'+source,
  };
}

const source=String.raw`int Metric(string key, int fallback) {
    var token = Ctx.Args[key];
    if (token == null) return fallback;
    if (token.Type != JTokenType.Integer || (long)token < 1 || (long)token > 100000)
        throw new ArgumentException(key);
    return (int)token;
}
var segments = new List<(Pt Begin, Pt End)>();
double length_m = 0;
for (int i = 2; i < xy.Length; i += 2) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    double dx = xy[i] - xy[i-2], dy = xy[i+1] - xy[i-1];
    length_m += Math.Sqrt(dx*dx + dy*dy)/1000;
    segments.Add((new Pt(xy[i-2]/1000d, xy[i-1]/1000d), new Pt(xy[i]/1000d, xy[i+1]/1000d)));
}
int walls = segments.Count, created = 0;
string plan = pathKey + "-" + height + "-" + thickness;
if (Ctx.Args["draw_on_review_copy"]?.Type == JTokenType.Boolean && (bool)Ctx.Args["draw_on_review_copy"]) {
    if (Ctx.Args["approved_plan"]?.Type != JTokenType.String || (string)Ctx.Args["approved_plan"] != plan)
        throw new ArgumentException("Preview and approve this wall path and dimensions first.");
    if (Ctx.Ac.GetElements("Wall").Count != 0)
        throw new InvalidOperationException("Use a review copy with no existing walls.");
    Ctx.Cancel.ThrowIfCancellationRequested();
    created = Ctx.Ac.CreateWalls(segments, height/1000d, thickness/1000d).Count;
    if (created != walls) throw new InvalidOperationException("Check the review copy before retrying. Unexpected wall count.");
}
return new { walls, length_m, created, plan };
`;
