// Read-only G08 stationing. Only validated integer millimetres enter the script.
const request = /^(?:build|create|make) (?:a read-only |an )archicad (?:plugin|tool) (?:to |for )?(?:preview |measure )?(?:a )?route (?:through|along) (\[[\d.,\[\] +\-]+\]) (?:in )?(?:metres|meters|m)[,.]? (?:with )?(?:markers|stations) every (\d+(?:\.\d{1,3})?) (mm|m)(?:[,.]? (?:and )?count (\d+(?:\.\d{1,3})?) (mm|m) stock lengths per segment)?[.!]?$/i;

function mm(text: string, unit: string) {
  const n = Number(text) * (unit.toLowerCase() === "m" ? 1000 : 1);
  return n >= 1 && n <= 100000000 && Math.abs(Math.round(n)-n)<1e-7 ? Math.round(n) : 0;
}

export function routeDefaults(text: string) {
  if (text.length>4096) return;
  const m = request.exec(text);
  if (!m) return;
  const step = mm(m[2],m[3]);
  const stock = m[4] ? mm(m[4],m[5]) : undefined;
  if (!step || stock===0 || !/^\[\s*\[\s*-?\d+(?:\.\d{1,3})?\s*,\s*-?\d+(?:\.\d{1,3})?\s*\](?:\s*,\s*\[\s*-?\d+(?:\.\d{1,3})?\s*,\s*-?\d+(?:\.\d{1,3})?\s*\])+\s*\]$/.test(m[1])) return;
  let path: number[][];
  try { path=JSON.parse(m[1]); } catch { return; }
  if (path.length>100 || path.some(pair=>pair.some(n=>Math.abs(n)>10000))) return;
  const points=path.map(pair=>pair.map(n=>Math.round(n*1000)));
  let total=0;
  for(let i=1;i<points.length;i++){
    const [x,y]=points[i], [a,b]=points[i-1];
    if(x===a && y===b) return;
    total+=Math.hypot(x-a,y-b);
  }
  const closed=points[0][0]===points.at(-1)![0] && points[0][1]===points.at(-1)![1];
  if(Math.ceil((total-1e-6)/step)+(closed?0:1)>2000) return;
  return {step,stock,points};
}

export function routeProposal(text:string,name?:string) {
  const p=routeDefaults(text);
  if(!p) return;
  const input=(value:number)=>({type:"integer",default:value,minimum:1,maximum:100000000});
  const results={
    length_m:{type:"number"},segment_count:{type:"integer"},
    stations_m:{type:"array",items:{type:"array",minItems:2,maxItems:2,items:{type:"number"}}},
    ...(p.stock?{stock_lengths:{type:"integer"}}:{}),
  };
  return {
    name:name??"route-takeoff",version:"1.0.0",
    description:"Measure a fixed route in metres. Markers continue across bends and include the end unless it closes the loop. Edit spacing in millimetres. Limit 2,000 markers."+
      (p.stock?" Count whole stock lengths per segment without sharing offcuts.":""),
    params:{type:"object",additionalProperties:false,properties:{
      step_mm:input(p.step),...(p.stock?{stock_mm:input(p.stock)}:{}),
    }},
    returns:{type:"object",required:Object.keys(results),properties:results},
    capabilities:[],hosts:{archicad_min:28},timeout_ms:30000,idempotent:true,lib:{},
    main_csx:"int[] xy = new int[] { "+p.points.flat().join(", ")+" };\n"+
      'int step = Read("step_mm", '+p.step+');\n'+
      (p.stock?'int stock = Read("stock_mm", '+p.stock+');\n':'int stock = 0;\n')+
      source+"return new { length_m, segment_count, stations_m"+(p.stock?", stock_lengths":"")+" };\n",
  };
}

const source=String.raw`int Read(string key, int fallback) {
    var token = Ctx.Args[key];
    if (token == null) return fallback;
    if (token.Type != JTokenType.Integer || (long)token < 1 || (long)token > 100000000)
        throw new ArgumentException(key);
    return (int)token;
}
var stations_m = new List<double[]>();
void Mark(double x, double y) {
    if (stations_m.Count >= 2000) throw new ArgumentException("Increase spacing for at most 2000 markers.");
    stations_m.Add(new double[] { x/1000, y/1000 });
}
double distance = 0;
long stock_lengths = 0;
int segment_count = xy.Length/2-1;
for (int i=2; i<xy.Length; i+=2) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    double x=xy[i-2], y=xy[i-1], dx=xy[i]-x, dy=xy[i+1]-y;
    double edge=Math.Sqrt(dx*dx+dy*dy);
    if (stock>0) stock_lengths+=(long)Math.Ceiling(edge/stock);
    while ((long)stations_m.Count*step < distance+edge-0.000001) {
        double fraction=Math.Max(0, ((long)stations_m.Count*step-distance)/edge);
        Mark(x+dx*fraction, y+dy*fraction);
    }
    distance+=edge;
}
int last=xy.Length-2;
if (xy[0]!=xy[last] || xy[1]!=xy[last+1]) Mark(xy[last],xy[last+1]);
double length_m=distance/1000;
`;
