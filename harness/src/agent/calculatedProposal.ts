import { metricDescription } from "./metricDescription.js";
import { gridProposal } from "./archicadGrid.js";
import { routeProposal } from "./archicadRoute.js";
import { solarProposal } from "./archicadSolar.js";
import { solarExclusionRequest } from "./library/solarBuildInput.js";

// Only these precompiled numeric locals are available to arithmetic. Never
// copy a user expression into the script. Division requires a positive literal.
const outputs = ["pieces","skipped","area_m2","order_quantity","panels","capacity_kw_dc",
  "length_m","segment_count","stock_lengths"] as const;

type Term = {source:string, value:number};
function combine(left:Term, op:string, right:Term):Term {
  const a=left.value, b=right.value;
  return {source:"("+left.source+op+right.source+")",
    value:op==="+"?a+b:op==="-"?a-b:op==="*"?a*b:a/b};
}

function arithmetic(text:string, available:readonly string[], preview?:object) {
  const tokens=text.match(/[a-z_][a-z_0-9]*|[0-9]+(?:\.[0-9]+)?|[^ ]/g) ?? [];
  if (!tokens.length || tokens.length>31) return;
  let pos=0, used=false;
  function number():Term {
    const token=tokens[pos++];
    if (!/^(?:0|[1-9]\d{0,5})(?:\.\d{1,6})?$/.test(token)) throw Error();
    return {source:String(Number(token))+"d",value:Number(token)};
  }
  function atom():Term {
    const token=tokens[pos];
    if (token==="(") {
      pos++;
      const nested=sum();
      if (tokens[pos++]!==")") throw Error();
      return nested;
    }
    const local=outputs.find(name=>name===token && available.includes(name));
    if (!local) return number();
    pos++;
    used=true;
    const value=preview && Object.hasOwn(preview,local) ? Reflect.get(preview,local) : undefined;
    if (preview && !Number.isFinite(value)) throw Error();
    return {source:"((double)"+local+")",value:value ?? 0};
  }
  function product():Term {
    let value=atom();
    while (tokens[pos]==="*" || tokens[pos]==="/") {
      const op=tokens[pos++];
      const rhs=op==="/"?number():atom();
      if (rhs.value===0 && op==="/") throw Error();
      value=combine(value,op,rhs);
    }
    return value;
  }
  function sum():Term {
    let value=product();
    while (tokens[pos]==="+" || tokens[pos]==="-") {
      const op=tokens[pos++];
      value=combine(value,op,product());
    }
    return value;
  }
  try {
    const value=sum();
    if (used && pos===tokens.length) return value;
  } catch { return; }
}

export function calculatedProposal(request:string,name?:string) {
  return calculation(request,name)?.proposal;
}

export function calculatedPreview(request:string, preview:object) {
  const result=calculation(request,undefined,preview);
  if (result && Number.isFinite(result.value)) return {...preview,[result.field]:result.value};
}

function calculation(request:string,name?:string,preview?:object) {
  if (request.length>4096) return;
  const parts=request.trim().replace(/\s+/g," ").split(/\. (?:also )?(?:calculate|return) /i);
  if (parts.length!==2 || !/^(?:build|make|create) /i.test(parts[0])) return;
  const match=/^([a-z][a-z0-9_]{0,31}) *= *(.{1,160})$/.exec(parts[1].replace(/\.$/,""));
  if (!match) return;
  const [,field,formula]=match;
  const metric=metricDescription(parts[0]) ?? parts[0];
  const base=gridProposal(metric,name) ?? routeProposal(metric,name) ??
    solarProposal(solarExclusionRequest(parts[0])?.description ?? parts[0]+".",name);
  if (!base || base.capabilities.length || Object.hasOwn(base.returns.properties,field) ||
      Object.hasOwn(base.params.properties,field) || field==="constructor" || field==="prototype") return;
  const tail=/return new \{ ([a-z0-9_, ]+) \};\s*$/.exec(base.main_csx);
  if (!tail) return;
  const names=tail[1].split(", ");
  if (!names.some(key=>["length_m","area_m2","capacity_kw_dc"].includes(key))) return;
  const expression=arithmetic(formula,names,preview);
  if (!expression) return;
  return {field,value:expression.value,proposal:{...base,description:base.description+" Calculate "+field+" = "+formula+".",
    returns:{...base.returns,required:[...base.returns.required,field],
      properties:{...base.returns.properties,[field]:{type:"number"}}},
    main_csx:base.main_csx.slice(0,tail.index)+"return new { "+tail[1]+", @"+field+" = "+expression.source+" };\n"}};
}
