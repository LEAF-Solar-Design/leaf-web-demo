// R06 v1, Studio 8c242db. Regenerate the complete brief from validated numbers.
// Only bounded integer literals from the validated plan may enter the script.
const prefix="Build an editable Archicad solar panel layout tool using Studio R06 v1. Metres, origin at lower left. ";
const keys=["setback_mm","panel_width_mm","panel_depth_mm","gap_x_mm","gap_y_mm","watts"];

export function solarDefaults(text:string){
  if(!text.startsWith(prefix)||text.length>4096) return;
  const inputs=text.slice(prefix.length).split(" W DC each.")[0].match(/\d+(?:\.\d+)?/g);
  if(inputs?.length!==8) return;
  const values=inputs.map(Number);
  const watts=values.pop()!;
  const mm=values.map(v=>Math.round(v*1000));
  if(!Number.isInteger(watts)||watts<1||watts>100000||
    mm.some((n,i)=>n>100000000||n/1000!==values[i])) return;
  const [w,h,s,a,b,gx,gy]=mm;
  if(!a||!b||a+gx>100000000||b+gy>100000000||w-2*s<a||h-2*s<b) return;
  const columns=1+Math.floor((w-2*s-a)/(a+gx)),rows=1+Math.floor((h-2*s-b)/(b+gy));
  if(columns*rows>2000) return;
  const match=/ exclusion (\[[\d.,\[\]]*\])\. Allow edge contact\./.exec(text);
  if(!match) return;
  let boxes:unknown;
  try { boxes=JSON.parse(match[1]); } catch { return; }
  if(!Array.isArray(boxes)||boxes.length>33) return;
  const blocked:number[][]=[];
  for(const box of boxes){
    if(!Array.isArray(box)||box.length!==4||box.some(n=>typeof n!=="number")) return;
    const rect=box.map(n=>Math.round(n*1000));
    const [l,d,r,t]=rect;
    if(rect.some((v,i)=>v/1000!==box[i])||l>=r||d>=t||r>w||t>h) return;
    blocked.push(rect);
  }
  let skipped=0;
  for(let y=s;y+b<=h-s;y+=b+gy) for(let x=s;x+a<=w-s;x+=a+gx){
    if(blocked.some(([l,d,r,t])=>x<r&&x+a>l&&y<t&&y+b>d)) skipped++;
  }
  const count=columns*rows-skipped;
  const [width,depth,setback,pw,pd,gapX,gapY]=values;
  const expected=prefix+"Site "+width+" by "+depth+", all edge setbacks "+setback+". Panel footprint "+pw+" by "+pd+
    ", clear gaps X "+gapX+" and Y "+gapY+", "+watts+" W DC each. "+
    "Start at the inset lower left. Fill rows in increasing Y, then columns in increasing X. Keep full panels inside the inset. "+
    "Skip positive-area overlap with any [left,bottom,right,top] exclusion "+JSON.stringify(boxes)+". Allow edge contact. "+
    "Check "+count+" panels, "+skipped+" skipped, "+count*watts/1000+" kW DC. Preview only. Do not change the drawing.";
  if(!count||expected!==text) return;
  return {w,h,blocked,defaults:[s,a,b,gx,gy,watts]};
}

export function solarProposal(text:string,name?:string){
  const p=solarDefaults(text);
  if(!p) return;
  const fields=keys.map((key,i)=>[key,{type:"integer",default:p.defaults[i],
    minimum:[1,2,5].includes(i)?1:0,maximum:i===5?100000:100000000}]);
  return {
    name:name??"solar-field",version:"1.0.0",
    description:"Preview panel footprints and rated DC capacity on the saved site with fixed exclusions. Edit dimensions in millimetres and power in watts per panel. Coordinates are metres from the lower left.",
    params:{type:"object",additionalProperties:false,properties:Object.fromEntries(fields)},
    returns:{type:"object",required:["panels","skipped","capacity_kw_dc","boxes_m"],properties:{
      panels:{type:"integer"},skipped:{type:"integer"},capacity_kw_dc:{type:"number"},
      boxes_m:{type:"array",items:{type:"array",minItems:4,maxItems:4,items:{type:"number"}}},
    }},
    capabilities:[],hosts:{archicad_min:28},timeout_ms:30000,idempotent:true,lib:{},
    main_csx:"int w = "+p.w+", h = "+p.h+";\n"+
      "var blocked = new int[] { "+p.blocked.flat().join(", ")+" };\n"+
      "var defaults = new int[] { "+p.defaults.join(", ")+" };\n"+source,
  };
}

const source=String.raw`int Read(string key, int fallback, int minimum, int maximum) {
    var token = Ctx.Args[key];
    if (token == null) return fallback;
    if (token.Type != JTokenType.Integer || (long)token < minimum || (long)token > maximum)
        throw new ArgumentException(key);
    return (int)token;
}
int s = Read("setback_mm", defaults[0], 0, 100000000);
int a = Read("panel_width_mm", defaults[1], 1, 100000000);
int b = Read("panel_depth_mm", defaults[2], 1, 100000000);
int dx = a + Read("gap_x_mm", defaults[3], 0, 100000000);
int dy = b + Read("gap_y_mm", defaults[4], 0, 100000000);
int watts = Read("watts", defaults[5], 1, 100000);
if (dx>100000000 || dy>100000000 || w-2*s<a || h-2*s<b ||
    (1L+(w-2*s-a)/dx)*(1L+(h-2*s-b)/dy)>2000)
    throw new ArgumentException("Check setbacks, spacing and the 2000 position limit.");
int skipped = 0;
var boxes_m = new List<double[]>();
for (int y=s; y+b<=h-s; y+=dy) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    for (int x=s; x+a<=w-s; x+=dx) {
        bool skip = false;
        for (int i=0; i<blocked.Length; i+=4) {
            if (x<blocked[i+2] && x+a>blocked[i] && y<blocked[i+3] && y+b>blocked[i+1]) {
                skip = true;
                break;
            }
        }
        if (skip) skipped++;
        else boxes_m.Add(new double[] { x/1000d, y/1000d, (x+a)/1000d, (y+b)/1000d });
    }
}
int panels = boxes_m.Count;
double capacity_kw_dc = panels * watts / 1000d;
return new { panels, skipped, capacity_kw_dc, boxes_m };
`;
