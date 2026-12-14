// Read-only rectangular layout. The coordinate origin is the lower left.
// Keep untrusted strings out of the script, including the material name.
const length = String.raw`(\d+(?:\.\d{1,3})?) *(mm|m)`;
const pattern = new RegExp("^(?:build|create|make) (?:an |a read-only )archicad (?:plugin|tool) to preview a "+
  length+" (?:by|x) "+length+" grid with "+length+" (?:by|x) "+length+
  " (?:tiles|pieces|panels), "+length+" margins?, "+length+" gaps?"+
  "(?:, stagger alternate rows by "+length+")?"+
  "(?:, exclude (\\[[\\[\\]0-9,. ]*\\]))?(?:, add (\\d{1,3})% spare)?[.]?$","i");

export function gridDefaults(text:string) {
  if(text.length>4096) return;
  const m=pattern.exec(text);
  if(!m) return;
  const dims=[1,3,5,7,9,11,13].map(i=>{
    if(!m[i]) return 0;
    const v=Number(m[i])*(m[i+1].toLowerCase()==="m"?1000:1);
    return Math.abs(v-Math.round(v))<1e-7 ? Math.round(v) : NaN;
  });
  if(dims.some(n=>!Number.isInteger(n)||n>100000000)) return;
  const [w,h,a,b,margin,gap,shift]=dims;
  const spare=Number(m[16]??0);
  if(!a||!b||w-2*margin<a||h-2*margin<b||shift>=a+gap||spare>100) return;
  const rows=1+Math.floor((h-2*margin-b)/(b+gap));
  const cols=(offset:number)=>1+Math.floor((w-2*margin-a-offset)/(a+gap));
  if(Math.ceil(rows/2)*cols(0)+Math.floor(rows/2)*cols(shift)>2000) return;
  let boxes:unknown;
  try { boxes=JSON.parse(m[15]??"[]"); } catch { return; }
  if(!Array.isArray(boxes)||boxes.length>32) return;
  const blocked:number[]=[];
  for(const box of boxes) {
    if(!Array.isArray(box)||box.length!==4||box.some(v=>typeof v!=="number")) return;
    const rect=box.map(v=>Math.round(v*1000));
    const [l,d,r,t]=rect;
    if(rect.some((v,i)=>v/1000!==box[i])||l>=r||d>=t||r>w||t>h) return;
    blocked.push(...rect);
  }
  return {w,h,blocked,defaults:{width_mm:a,depth_mm:b,margin_mm:margin,gap_mm:gap,shift_mm:shift,spare_percent:spare}};
}

export function gridProposal(text:string,name?:string) {
  const p=gridDefaults(text);
  if(!p) return;
  const fields=Object.entries(p.defaults).map(([key,value])=>[key,{
    type:"integer",default:value,minimum:["width_mm","depth_mm"].includes(key)?1:0,
    maximum:key==="spare_percent"?100:100000000,
  }] as const);
  const properties={
    pieces:{type:"integer"},skipped:{type:"integer"},area_m2:{type:"number"},order_quantity:{type:"integer"},
    boxes_m:{type:"array",items:{type:"array",minItems:4,maxItems:4,items:{type:"number"}}},
  };
  return {
    name:name??"grid-takeoff",version:"1.0.0",
    description:"Preview whole pieces from the lower left. Shift the second row and every other row right. Exclusions allow edge contact. Boxes are left, bottom, right, top in metres. Order includes spare rounded up. Limit 2000 positions.",
    params:{type:"object",additionalProperties:false,properties:Object.fromEntries(fields)},
    returns:{type:"object",required:Object.keys(properties),properties},
    capabilities:[],hosts:{archicad_min:28},timeout_ms:30000,idempotent:true,lib:{},
    main_csx:"int w = "+p.w+", h = "+p.h+";\nint[] blocked = new int[] { "+p.blocked.join(", ")+" };\n"+
      fields.map(([key,v])=>'int '+key+' = Read("'+key+'", '+v.default+', '+v.minimum+', '+v.maximum+');\n').join("")+script,
  };
}

const script=String.raw`int Read(string key, int fallback, int min, int max) {
    var value = Ctx.Args[key];
    if (value == null) return fallback;
    if (value.Type != JTokenType.Integer || (long)value < min || (long)value > max)
        throw new ArgumentException(key);
    return (int)value;
}
int dx=width_mm+gap_mm, dy=depth_mm+gap_mm;
int right=w-margin_mm-width_mm, top=h-margin_mm-depth_mm;
if (right<margin_mm || top<margin_mm || shift_mm>=dx)
    throw new ArgumentException("Check margin, piece dimensions and row shift.");
var boxes_m = new List<double[]>();
int skipped=0;
bool shifted=false;
for (int y=margin_mm; y<=top; y+=dy) {
    Ctx.Cancel.ThrowIfCancellationRequested();
    for (int x=margin_mm+(shifted?shift_mm:0); x<=right; x+=dx) {
        if (boxes_m.Count+skipped>=2000) throw new ArgumentException("Limit layout to 2000 positions.");
        int r=x+width_mm, t=y+depth_mm;
        bool omit=false;
        for (int i=0; i<blocked.Length; i+=4) {
            if (x<blocked[i+2] && r>blocked[i] && y<blocked[i+3] && t>blocked[i+1]) {
                omit=true;
                break;
            }
        }
        if (omit) skipped++;
        else boxes_m.Add(new double[] { x/1000d, y/1000d, r/1000d, t/1000d });
    }
    shifted=!shifted;
}
int pieces=boxes_m.Count;
double area_m2=(double)pieces*width_mm*depth_mm/1000000;
int order_quantity=pieces+(pieces*spare_percent+99)/100;
return new { pieces, skipped, area_m2, order_quantity, boxes_m };
`;
