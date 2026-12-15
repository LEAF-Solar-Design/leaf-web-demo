import { solarDefaults } from "../archicadSolar.js";
import { metricDescription } from "../metricDescription.js";
import { calculatedPreview } from "../calculatedProposal.js";
import { gridDefaults } from "../archicadGrid.js";
import { routeDefaults } from "../archicadRoute.js";
import { solarBuildInput, solarExclusionRequest } from "./solarBuildInput.js";

export const previewRefs = new Map([
  ["route-takeoff","leaf.recipe.archicad.route-takeoff@1.0.2"],
  ["grid-takeoff","leaf.recipe.archicad.grid-takeoff@1.0.2"],
  ["solar-field","leaf.recipe.archicad.solar-field@1.0.0"],
]);

// Called only after the public graph has checked types, required ports and permissions.
// Round-trip through the pinned parser before returning any authoring arguments.
export function previewInput(ref:string, p:Record<string,unknown>) {
  if (ref===previewRefs.get("solar-field")) return solarBuildInput(p);
  if (ref===previewRefs.get("route-takeoff")) {
    const description="Build an Archicad plugin to measure a route through "+JSON.stringify(p.points)+
      " in metres with markers every "+p.step_mm+" mm"+
      (p.stock_mm===undefined?"":" and count "+p.stock_mm+" mm stock lengths per segment")+".";
    const route=routeDefaults(description);
    if (!route) return;
    let mm=0, stock=0;
    for (let i=1;i<route.points.length;i++) {
      const [x,y]=route.points[i], [a,b]=route.points[i-1];
      const edge=Math.sqrt((x-a)**2+(y-b)**2);
      mm+=edge;
      if (route.stock) stock+=Math.ceil(edge/route.stock);
    }
    return {author_tool:{target:"archicad",mode:"build",description},
      preview:{length_m:mm/1000,segment_count:route.points.length-1,...(route.stock?{stock_lengths:stock}:{})}};
  }
  if (ref!==previewRefs.get("grid-takeoff")) return;
  const description="Build an Archicad plugin to preview a "+p.site_width_mm+" mm by "+p.site_depth_mm+
    " mm grid with "+p.width_mm+" mm by "+p.depth_mm+" mm tiles, "+p.margin_mm+" mm margins, "+
    p.gap_mm+" mm gaps, stagger alternate rows by "+(p.shift_mm??0)+" mm, exclude "+
    JSON.stringify(p.exclusions??[])+", add "+(p.spare_percent??0)+"% spare.";
  const grid=gridDefaults(description);
  if (!grid) return;
  const {w,h,blocked,defaults:d}=grid;
  const {width_mm:a,depth_mm:b,margin_mm:m,gap_mm:gap,shift_mm:shift}=d;
  let pieces=0,skipped=0,row=0;
  for(let y=m;y+b<=h-m;y+=b+gap,row++) {
    for(let x=m+(row%2)*shift;x+a<=w-m;x+=a+gap) {
      let omit=false;
      for(let i=0;i<blocked.length;i+=4) {
        if(x<blocked[i+2] && x+a>blocked[i] && y<blocked[i+3] && y+b>blocked[i+1]) { omit=true; break; }
      }
      if(omit) skipped++; else pieces++;
    }
  }
  return {author_tool:{target:"archicad",mode:"build",description},
    preview:{pieces,skipped,area_m2:pieces*a*b/1e6,order_quantity:pieces+Math.ceil(pieces*d.spare_percent/100)}};
}

// Reconstruct the same numeric inputs from a complete compiler brief.
// No sampling, execution or model-supplied preview values.
export function directPreview(description:string) {
  if (description.length>4096) return;
  const parts=description.split(/\. (?:also )?(?:calculate|return) /i);
  const base=parts[0].replace(/\.$/,"")+".";
  const metric=metricDescription(base) ?? base;
  const route=routeDefaults(metric);
  const grid=gridDefaults(metric);
  const solar=solarDefaults(solarExclusionRequest(base)?.description ?? base);
  let result;
  if (route) result=previewInput(previewRefs.get("route-takeoff")!,{
    points:route.points.map(pair=>pair.map(n=>n/1000)),step_mm:route.step,stock_mm:route.stock || undefined,
  });
  if (grid) {
    const exclusions=[];
    for (let i=0;i<grid.blocked.length;i+=4)
      exclusions.push(grid.blocked.slice(i,i+4).map(n=>n/1000));
    result=previewInput(previewRefs.get("grid-takeoff")!,{
      ...grid.defaults,site_width_mm:grid.w,site_depth_mm:grid.h,exclusions,
    });
  }
  if (solar) {
    const [setback_mm,panel_width_mm,panel_depth_mm,gap_x_mm,gap_y_mm,watts]=solar.defaults;
    result=solarBuildInput({site_width_mm:solar.w,site_depth_mm:solar.h,
      setback_mm,panel_width_mm,panel_depth_mm,gap_x_mm,gap_y_mm,watts,
      exclusions:solar.blocked.map(box=>box.map(n=>n/1000))});
  }
  if (!result) return;
  return parts.length===1 ? result.preview : calculatedPreview(description,result.preview) ?? null;
}
