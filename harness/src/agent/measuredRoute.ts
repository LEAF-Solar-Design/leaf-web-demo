import { previewInput, previewRefs } from "./library/previewInput.js";
import { calculatedProposal } from "./calculatedProposal.js";

const unit = "(mm|cm|m|millimet(?:re|er)s?|centimet(?:re|er)s?|met(?:re|er)s?)";
const magnitude = String.raw`\d{1,9}(?:\.\d{1,3})?`;
const decimal = "("+magnitude+")";
const coordinate = new RegExp("^\\( *(-?"+magnitude+") *, *(-?"+magnitude+") *\\) *"+unit+"$");
const interval = new RegExp("^"+decimal+" *"+unit+" (?:marker|station) spacing$");
const every = new RegExp("^(?:markers|stations) every "+decimal+" *"+unit+"$");
const stock = new RegExp("^"+decimal+" *"+unit+" stock(?: lengths?)? per segment$");

function millimetres(value:string, units:string) {
  const [whole, fraction=""]=value.split(".");
  const scale=/^(mm|millimet)/.test(units)?1:/^(cm|centimet)/.test(units)?10:1000;
  return Number(whole+fraction)*scale/10**fraction.length;
}

// Consume the entire request. No model arguments or inferred coordinate units.
export function measuredRoute(text:string) {
  const [body, calculation, extra]=text.split(/\. (?:also )?calculate /i);
  if (extra!==undefined || calculation==="") return;
  const [intent,...parts]=body.toLowerCase().replace(/\.$/,"").split(/[.;] /);
  if (!/^(?:build|create|make) (?:a read-only |an )archicad (?:(?:route|path) (?:plugin|tool)|(?:tool|plugin) (?:that counts the stock needed for (?:my|the) route|to (?:measure|preview) (?:my|the|a) route))$/.test(intent)) return;
  let points:number[][]|undefined, step_mm:number|undefined, stock_mm:number|undefined;
  for (const part of parts) {
    const start=/^(?:start at|from|route from) (.+)$/.exec(part);
    if (start && !points) {
      points=[];
      for (const pair of start[1].split(/(?:,? (?:and go to|then go to|then|via|to) |, )(?=\()/)) {
        const m=coordinate.exec(pair);
        if (!m) return;
        const xy=[millimetres(m[1],m[3]),millimetres(m[2],m[3])];
        if (!xy.every(Number.isSafeInteger)) return;
        points.push(xy.map(n=>n/1000));
      }
      continue;
    }
    for (const item of part.replace(/^(?:use|count) /,"").split(/, | and /)) {
      const spacing=interval.exec(item) ?? every.exec(item);
      const material=stock.exec(item);
      if (spacing && step_mm===undefined) step_mm=millimetres(spacing[1],spacing[2]);
      else if (material && stock_mm===undefined) stock_mm=millimetres(material[1],material[2]);
      else return;
    }
  }
  if (!points || !Number.isSafeInteger(step_mm) || (stock_mm!==undefined && !Number.isSafeInteger(stock_mm)) ||
      (intent.includes("stock") && stock_mm===undefined)) return;
  const proposal=previewInput(previewRefs.get("route-takeoff")!,{points,step_mm,stock_mm});
  if (!proposal) return;
  const base=proposal.author_tool.description;
  if (calculation===undefined) return {description:base};
  const description=base+" Also calculate "+calculation;
  if (calculatedProposal(description)) return {description};
}
