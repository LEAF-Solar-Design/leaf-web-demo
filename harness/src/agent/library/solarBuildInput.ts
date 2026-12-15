import { solarDefaults } from "../archicadSolar.js";

// Project the catalog dimensions into the immutable R06 brief. The pinned compiler
// independently checks every clause, count and exclusion before it can be offered.
const prefix="Build an editable Archicad solar panel layout tool using Studio R06 v1. Metres, origin at lower left. ";
const keys=["setback_mm","panel_width_mm","panel_depth_mm","gap_x_mm","gap_y_mm","watts"];

// Only the complete, single-node R06 contract has this deterministic authoring path.
export function solarBuildInput(params:Record<string,unknown>){
  const dims=["site_width_mm","site_depth_mm",...keys].map(key=>params[key]);
  if(!dims.every((n):n is number=>typeof n==="number" && Number.isSafeInteger(n) && n>=0)) return;
  const layout=checkedLayout(dims.map((n,i)=>i===7?n:n/1000),params.exclusions??[]);
  if(!layout || !solarDefaults(layout.description)) return;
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
  return {description:expected,count,skipped,capacity:count*watts/1000};
}

// Parse only complete preview requests with an explicit coordinate origin.
// The pinned parser still owns the site, panel dimensions, gaps and optional aisle.
const corner = String.raw`\( *(\d{1,9}(?:\.\d{1,3})?) *(mm|cm|m) *, *(\d{1,9}(?:\.\d{1,3})?) *(mm|cm|m) *\)`;
const rectangle = new RegExp("^from "+corner+" to "+corner+"$","i");

export function solarExclusionRequest(text:string) {
  const parts = text.split(/\. (?:exclude|leave out) (?:the )?rectangles? /i);
  if (parts.length !== 2 || !/ measured from the lower left\.?$/i.test(parts[1])) return;
  const site = solarDefaults(parts[0]);
  if (!site) return;
  const exclusions = site.blocked.map(box => box.map(mm => mm/1000));
  for (const clause of parts[1].replace(/ measured from the lower left\.?$/i,"").split(/ and |; /i)) {
    const match = rectangle.exec(clause);
    if (!match || exclusions.length >= 33) return;
    const box = [];
    for (const i of [1,3,5,7]) {
      const [whole, fraction=""] = match[i].split(".");
      const unit = match[i+1].toLowerCase();
      const mm = Number(whole+fraction)*(unit==="mm"?1:unit==="cm"?10:1000)/10**fraction.length;
      if (!Number.isSafeInteger(mm) || mm>100000000) return;
      box.push(mm/1000);
    }
    exclusions.push(box);
  }
  const layout = solarBuildInput({
    site_width_mm:site.w, site_depth_mm:site.h, exclusions,
    ...Object.fromEntries(keys.map((key,i)=>[key,site.defaults[i]])),
  });
  if (layout) return {description:layout.author_tool.description};
}
