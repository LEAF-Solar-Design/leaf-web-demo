// R06 v1, Studio 8c242db. Regenerate the complete brief from validated numbers.
// Only bounded integer literals from the validated plan may enter the script.
const prefix="Build an editable Archicad solar panel layout tool using Studio R06 v1. Metres, origin at lower left. ";
const keys=["setback_mm","panel_width_mm","panel_depth_mm","gap_x_mm","gap_y_mm","watts"];

// Only a complete request to build a preview plugin qualifies. Every clause
// must be consumed once. Unrecognized work stays on the ordinary model path.
const lengthToken=String.raw`(\d{1,9}(?:\.\d{1,3})?) *(mm|cm|m|metres?|meters?)`;
const pair=lengthToken+" *(?:by|x|×) *"+lengthToken;
const sitePattern=new RegExp("^(?:build|create|make) (?:me )?an? (?:editable )?(?:archicad )?(?:tool|plugin) to preview (?:a )?(?:solar panel (?:layout|array|field)|pv array) (?:on|for) (?:a )?"+pair+" (?:site|rectangle) (?:with|using) (.+)$","i");
const panelPattern=new RegExp("^"+pair+" panels (?:rated (?:at )?|at )(\\d{1,6}) *(?:w|watts?)(?: dc)?(?: each)?$","i");
const spacingPattern=new RegExp("^(?:a )?"+lengthToken+" ((?:edge )?setbacks?|column gaps?|row gaps?)$","i");
const aislePattern=new RegExp("^(?:a )?"+lengthToken+" (?:wide )?full-depth aisle starting at x *= *"+lengthToken+"$","i");

// Convert decimal units as integers so submillimetre input is never rounded.
function metric(match:RegExpExecArray,index:number){
  const [whole,fraction=""]=match[index].split(".");
  const scale=({mm:1,cm:10} as Record<string,number>)[match[index+1].toLowerCase()]??1000;
  return Number(whole+fraction)*scale/(10**fraction.length);
}

function previewRequest(text:string){
  const site=sitePattern.exec(text.replace(/[.!]$/,""));
  if(!site) return;
  const w=metric(site,1),h=metric(site,3);
  let a:number|undefined,b:number|undefined,watts:number|undefined;
  let setback:number|undefined,gx:number|undefined,gy:number|undefined;
  const blocked:number[][]=[];
  for(const clause of site[5].split(/, *(?:and )?| and /i)){
    const panel=panelPattern.exec(clause);
    if(panel && a===undefined){
      a=metric(panel,1); b=metric(panel,3); watts=Number(panel[5]);
      continue;
    }
    const gap=spacingPattern.exec(clause);
    if(gap){
      const key=gap[3].toLowerCase();
      if(key.includes("setback") && setback===undefined) setback=metric(gap,1);
      else if(key.startsWith("column") && gx===undefined) gx=metric(gap,1);
      else if(key.startsWith("row") && gy===undefined) gy=metric(gap,1);
      else return;
      continue;
    }
    const aisle=aislePattern.exec(clause);
    if(!aisle || blocked.length) return;
    const x=metric(aisle,3),width=metric(aisle,1);
    if(!Number.isInteger(x)||!Number.isInteger(width)) return;
    blocked.push([x,0,x+width,h].map(n=>n/1000));
  }
  if(a===undefined||b===undefined||watts===undefined||setback===undefined||gx===undefined||gy===undefined) return;
  const dims=[w,h,setback,a,b,gx,gy];
  if(!dims.every(Number.isInteger)) return;
  return {values:[...dims.map(n=>n/1000),watts],boxes:blocked};
}

function pickerRequest(text:string){
  if(!text.startsWith(prefix)) return;
  const inputs=text.slice(prefix.length).split(" W DC each.")[0].match(/\d+(?:\.\d+)?/g);
  const match=/ exclusion (\[[\d.,\[\]]*\])\. Allow edge contact\./.exec(text);
  if(inputs?.length!==8||!match) return;
  try { return {values:inputs.map(Number),boxes:JSON.parse(match[1]) as unknown}; }
  catch { return; }
}

export function solarDefaults(text:string){
  if(text.length>4096) return;
  const picker=text.startsWith(prefix);
  const parsed=picker?pickerRequest(text):previewRequest(text);
  if(!parsed) return;
  const layout=checkedLayout(parsed.values,parsed.boxes);
  if(!layout || (picker && layout.description!==text)) return;
  return layout.defaults;
}

// Only the complete, single-node R06 contract has this deterministic authoring path.
export function solarBuildInput(params:Record<string,unknown>){
  const dims=["site_width_mm","site_depth_mm",...keys].map(key=>params[key]);
  if(!dims.every((n):n is number=>typeof n==="number" && Number.isSafeInteger(n) && n>=0)) return;
  const layout=checkedLayout(dims.map((n,i)=>i===7?n:n/1000),params.exclusions??[]);
  if(!layout || layout.description.length>4096) return;
  return {author_tool:{target:"archicad",mode:"build",description:layout.description},
    preview:{panels:layout.count,skipped:layout.skipped,capacity_kw_dc:layout.capacity}};
}

function checkedLayout(values:number[],boxes:unknown){
  const watts=values.pop()!;
  const mm=values.map(v=>Math.round(v*1000));
  if(!Number.isInteger(watts)||watts<1||watts>100000||
    mm.some((n,i)=>n>100000000||n/1000!==values[i])) return;
  const [w,h,s,a,b,gx,gy]=mm;
  if(!a||!b||a+gx>100000000||b+gy>100000000||w-2*s<a||h-2*s<b) return;
  const columns=1+Math.floor((w-2*s-a)/(a+gx)),rows=1+Math.floor((h-2*s-b)/(b+gy));
  if(columns*rows>2000) return;
  if(!Array.isArray(boxes)||boxes.length>33) return;
  const blocked:number[][]=[];
  for(const box of boxes){
    if(!Array.isArray(box)||box.length!==4||box.some(n=>typeof n!=="number")) return;
    const rect=box.map(n=>Math.round(n*1000));
    const [l,d,r,t]=rect;
    if(rect.some((v,i)=>v<0||v/1000!==box[i])||l>=r||d>=t||r>w||t>h) return;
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
  if(!count) return;
  return {description:expected,count,skipped,capacity:count*watts/1000,defaults:{w,h,blocked,defaults:[s,a,b,gx,gy,watts]}};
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
