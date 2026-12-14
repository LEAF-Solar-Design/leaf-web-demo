// Translate complete, standalone metric descriptions only. The existing recipe
// validators still enforce coordinate ranges, geometry and resource limits.
const value = String.raw`\d{1,8}(?:\.\d{1,3})?`;
const unit = "(?:mm|cm|m|millimet(?:re|er)s?|centimet(?:re|er)s?|met(?:re|er)s?)";
const length = "("+value+" *"+unit+")";
const point = String.raw`\(-?`+value+", *-?"+value+"\\)";
const list = point+"(?:(?: via | through | to | then | and |, )"+point+")+";
const coordinates = new RegExp("^(?:from |route from |path from |points )("+list+")( back to the start)?,? (?:coordinates |all coordinates )?in met(?:re|er)s$");
const rectangle = new RegExp("^exclude (?:the |a )?rectangle from ("+point+") to ("+point+") (?:in )?met(?:re|er)s$");
const step = new RegExp("^(?:put |place )?markers (?:every |at )"+length+"(?: intervals)?$");
const stock = new RegExp("^count "+length+"(?: stock| stock lengths)(?: separately)? per segment$");
const along = new RegExp("^((?:put |place )?markers (?:every |at ).+?) (from .+)$");
const dimensions = new RegExp("^"+length+"(?: wide)? (?:by|x) "+length+"(?: deep)?$");
const shared = new RegExp("^("+value+") (?:by|x) ("+value+") ("+unit+")$");
const square = new RegExp("^"+length+" square$");
const shift = new RegExp("^(?:shift|offset|stagger) alternate rows (?:by )?"+length+"(?: right)?$");
const margin = new RegExp("^(?:(?:edge )?margin "+length+"|"+length+" (?:edge )?margins?)$");
const gap = new RegExp("^(?:gap "+length+"|"+length+" gaps?)$");

function mm(raw:string) {
  const n=parseFloat(raw);
  const suffix=raw.replace(/^[\d. ]+/, "");
  const scaled=n*(/^(mm|millimet)/.test(suffix)?1:/^(cm|centimet)/.test(suffix)?10:1000);
  return Math.abs(scaled-Math.round(scaled))<1e-7 ? Math.round(scaled) : NaN;
}

function size(raw:string) {
  const pair=dimensions.exec(raw.replace(" wide and "," wide by "));
  if(pair) return [mm(pair[1]),mm(pair[2])];
  const both=shared.exec(raw);
  if(both) return [mm(both[1]+both[3]),mm(both[2]+both[3])];
  const same=square.exec(raw);
  if(same) return [mm(same[1]),mm(same[1])];
}

function points(text:string) {
  return [...text.matchAll(new RegExp(point,"g"))].map(m=>m[0].slice(1,-1).split(",").map(Number));
}

function route(clauses:string[]) {
  let path:number[][]|undefined,spacing:number|undefined,cut:number|undefined;
  const parts=clauses.flatMap(c=>{
    const combined=along.exec(c);
    return combined?[combined[1],combined[2]]:[c];
  });
  for(const c of parts){
    const markers=step.exec(c),material=stock.exec(c),line=coordinates.exec(c);
    if(markers && spacing===undefined) spacing=mm(markers[1]);
    else if(material && cut===undefined) cut=mm(material[1]);
    else if(line && !path){
      path=points(line[1]);
      if(line[2] && String(path[0])!==String(path.at(-1))) path.push(path[0]);
    } else return;
  }
  if(!path||!spacing) return;
  return "Build an Archicad plugin to measure a route through "+JSON.stringify(path)+
    " in metres with markers every "+spacing+" mm"+(cut===undefined?"":" and count "+cut+" mm stock lengths per segment")+".";
}

function grid(clauses:string[]) {
  let site:number[]|undefined,tile:number[]|undefined,inset:number|undefined,space:number|undefined;
  let offset:number|undefined,spare:number|undefined;
  const holes:number[][]=[];
  for(const c of clauses){
    const edge=margin.exec(c),clear=gap.exec(c),move=shift.exec(c),box=rectangle.exec(c);
    const extra=/^(?:add|order) (\d{1,3})(?:%| percent) spare$/.exec(c);
    if(c.startsWith("site ")&&!site){
      site=size(c.slice(5));
      if(!site) return;
    } else if(/^(?:use |each (?:tile|piece) is |tile size )/.test(c)&&!tile){
      tile=size(c.replace(/^(?:use |each (?:tile|piece) is |tile size )/,"").replace(/ (?:tiles|pieces)$/,""));
      if(!tile) return;
    } else if(edge && inset===undefined) inset=mm(edge[1]??edge[2]);
    else if(clear && space===undefined) space=mm(clear[1]??clear[2]);
    else if(/^(?:zero|no) gaps?$/.test(c)&&space===undefined) space=0;
    else if(/^no (?:gaps? or margins?|margins? or gaps?)$/.test(c)&&space===undefined&&inset===undefined) space=inset=0;
    else if(move && offset===undefined) offset=mm(move[1]);
    else if(extra && spare===undefined) spare=Number(extra[1]);
    else if(box) holes.push(points(c).flat());
    else return;
  }
  if(!site||!tile||inset===undefined||space===undefined) return;
  return "Build an Archicad plugin to preview a "+site.join(" mm by ")+" mm grid with "+tile.join(" mm by ")+
    " mm tiles, "+inset+" mm margins, "+space+" mm gaps"+
    (offset===undefined?"":", stagger alternate rows by "+offset+" mm")+
    (holes.length?", exclude "+JSON.stringify(holes):"")+(spare===undefined?"":", add "+spare+"% spare")+".";
}

export function metricDescription(text:string) {
  if(text.length>4096 || !/\barchicad\b/i.test(text)) return;
  const normalized=text.toLowerCase().replace(/\.$/,"").replace(/\. no writes$/,"");
  const [intent,...clauses]=normalized.split(/[.;] /);
  const routeIntent=/^(?:build|create|make|i need) (?:a read-only |an )archicad (?:(?:path|route) (?:tool|plugin)|(?:tool|plugin) for route stationing)$/;
  if(routeIntent.test(intent)){
    const parts=[...clauses];
    const units=parts.findIndex(c=>/^all coordinates in met(?:re|er)s$/.test(c));
    if(units>0) {
      const [suffix]=parts.splice(units,1);
      parts[units-1]+=" "+suffix;
    }
    for(let i=0;i<parts.length;i++){
      if(!/^close a (loop|path|triangle) from /.test(parts[i])) continue;
      const line=parts[i].replace(/^close a (loop|path|triangle) from /,"from ");
      const match=coordinates.exec(line);
      if(!match?.[2]) return;
      const vertices=points(line);
      if(vertices.length<3) return;
      if(parts[i].startsWith("close a triangle")){
        if(vertices.length!==3) return;
        const [[a,b],[c,d],[e,f]]=vertices.map(p=>p.map(v=>Math.round(v*1000)));
        if((c-a)*(f-b)===(d-b)*(e-a)) return;
      }
      parts[i]=line;
    }
    return route(parts);
  }
  const field=/^(?:build|create|make|make me|i need) (?:a read-only |an )archicad (?:tile )?grid preview$/.test(intent);
  const floor=/^preview a (staggered )?grid of (?:tiles|pieces) in archicad on a (.+) floor$/.exec(intent);
  if(!field&&!floor) return;
  if(floor) clauses.unshift("site "+floor[2]);
  const parts=clauses.flatMap(c=>rectangle.test(c)?[c]:c.split(/, | and (?=order |add )/));
  if(floor?.[1]&&!parts.some(c=>mm(shift.exec(c)?.[1]??"")>0)) return;
  return grid(parts);
}
