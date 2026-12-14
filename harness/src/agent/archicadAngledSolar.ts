// Studio G07. Only bounded integers from the complete preview enter C#.
const prefix="Build an editable Archicad solar preview. Fixed even-odd inset rings in mm ";
const middle=". Panel width, depth, column gap, row gap in mm, watts and counterclockwise millidegrees ";
const end=". Fit whole panels from the rotated lower left. Read only.";
const keys=["panel_width_mm","panel_depth_mm","gap_x_mm","gap_y_mm","watts","angle_mdeg"];
const low=[1,1,0,0,1,-360000], high=[10000000,10000000,10000000,10000000,100000,360000];
type Point=[number,number];

function simple(rings:Point[][]) {
  const edges:[Point,Point][]=[];
  const side=([x,y]:Point,[u,v]:Point,[a,b]:Point)=>Math.sign((u-x)*(b-y)-(v-y)*(a-x));
  for(const ring of rings){
    const first=edges.length;
    let twiceArea=0;
    for(let i=0;i<ring.length;i++){
      const a=ring[i], b=ring[(i+1)%ring.length], c=ring[(i+2)%ring.length];
      if(!side(a,b,c) && (a[0]-b[0])*(c[0]-b[0])+(a[1]-b[1])*(c[1]-b[1])>=0) return false;
      twiceArea+=a[0]*b[1]-b[0]*a[1];
      for(let j=0;j<edges.length;j++){
        if(j>=first && (j===edges.length-1 || (j===first && i===ring.length-1))) continue;
        const [u,v]=edges[j];
        if([0,1].some(k=>Math.max(a[k],b[k])<Math.min(u[k],v[k])||Math.max(u[k],v[k])<Math.min(a[k],b[k]))) continue;
        if(side(a,b,u)*side(a,b,v)<=0 && side(u,v,a)*side(u,v,b)<=0) return false;
      }
      edges.push([a,b]);
    }
    if(!twiceArea) return false;
  }
  return true;
}

export function angledDefaults(text:string){
  if(!text.startsWith(prefix)||text.length>4096||!text.endsWith(end)) return;
  const parts=text.slice(prefix.length,-end.length).split(middle);
  if(parts.length!==2||parts.some(p=>!/^[-\d,\[\]]+$/.test(p))) return;
  try {
    const rings:Point[][]=JSON.parse(parts[0]), values:number[]=JSON.parse(parts[1]);
    if(!Array.isArray(values)||values.length!==keys.length||
      !values.every((n,i)=>Number.isInteger(n)&&n>=low[i]&&n<=high[i])||
      !Array.isArray(rings)||!rings.length||!rings.every(r=>Array.isArray(r)&&r.length>=3&&
        r.every(p=>Array.isArray(p)&&p.length===2&&p.every(v=>Number.isInteger(v)&&Math.abs(v)<=10000000)))||
      JSON.stringify(rings)!==parts[0]||JSON.stringify(values)!==parts[1]||!simple(rings)) return;
    const [w,h,gx,gy,,angle]=values;
    const rad=angle/1000*Math.PI/180, c=Math.cos(rad), s=Math.sin(rad);
    const [ox,oy]=rings[0][0];
    const pts=rings.flat();
    const xs=pts.map(([x,y])=>(x-ox)*c+(y-oy)*s), ys=pts.map(([x,y])=>(y-oy)*c-(x-ox)*s);
    const slots=(v:number[],n:number,g:number)=>Math.max(0,1+Math.floor((Math.max(...v)-Math.min(...v)+1e-6-n)/(n+g)));
    const positions=slots(xs,w,gx)*slots(ys,h,gy);
    if(!positions||positions>2000) return;
    return {rings,values};
  } catch {return;}
}

export function angledProposal(text:string,name?:string){
  const p=angledDefaults(text);
  if(!p) return;
  const fields=keys.map((key,i)=>[key,{type:"integer",default:p.values[i],minimum:low[i],maximum:high[i]}]);
  return {
    name:name??"angled-solar",version:"1.0.0",
    description:"Preview whole panels within fixed inset boundaries and holes. Edit sizes and gaps in mm, watts and grid angle in thousandths of a degree. Output XY corners in metres.",
    params:{type:"object",additionalProperties:false,properties:Object.fromEntries(fields)},
    returns:{type:"object",required:["panels","capacity_kw_dc","area_m2","footprints_m"],properties:{
      panels:{type:"integer"},capacity_kw_dc:{type:"number"},area_m2:{type:"number"},
      footprints_m:{type:"array",items:{type:"array",minItems:8,maxItems:8,items:{type:"number"}}},
    }},
    capabilities:[],hosts:{archicad_min:28},timeout_ms:30000,idempotent:true,lib:{},
    main_csx:"var xy = new int[] { "+p.rings.flat(2).join(", ")+" };\n"+
      "var sizes = new int[] { "+p.rings.map(r=>r.length).join(", ")+" };\n"+
      "var defaults = new int[] { "+p.values.join(", ")+" };\n"+source,
  };
}

const source=String.raw`int Read(string key,int index,int minimum,int maximum) {
    var token=Ctx.Args[key];
    if(token==null) return defaults[index];
    if(token.Type!=JTokenType.Integer || (long)token<minimum || (long)token>maximum)
        throw new ArgumentException(key);
    return (int)token;
}
int w=Read("panel_width_mm",0,1,10000000), h=Read("panel_depth_mm",1,1,10000000);
int dx=w+Read("gap_x_mm",2,0,10000000), dy=h+Read("gap_y_mm",3,0,10000000);
int watts=Read("watts",4,1,100000);
double rad=Read("angle_mdeg",5,-360000,360000)/1000d*Math.PI/180;
double c=Math.Cos(rad), s=Math.Sin(rad);
double[] xs=new double[xy.Length/2], ys=new double[xy.Length/2];
for(int i=0;i<xs.Length;i++){
    double x=xy[i*2]-xy[0], y=xy[i*2+1]-xy[1];
    xs[i]=x*c+y*s; ys[i]=y*c-x*s;
}
double left=xs.Min(), bottom=ys.Min(), eps=1e-6;
int cols=Math.Max(0,1+(int)Math.Floor((xs.Max()-left+eps-w)/dx));
int rows=Math.Max(0,1+(int)Math.Floor((ys.Max()-bottom+eps-h)/dy));
if((long)cols*rows>2000) throw new ArgumentException("Use at most 2000 grid positions.");
bool Fits(double x,double y) {
    double cx=x+w/2d, cy=y+h/2d;
    bool inside=false;
    int first=0;
    foreach(int size in sizes){
        int j=first+size-1;
        for(int i=first;i<first+size;i++){
            double a=xs[j],b=ys[j],u=xs[i],v=ys[i];
            if((b>cy)!=(v>cy) && cx<a+(cy-b)*(u-a)/(v-b)) inside=!inside;
            if(Math.Max(a,u)>x+eps && Math.Min(a,u)<x+w-eps &&
               Math.Max(b,v)>y+eps && Math.Min(b,v)<y+h-eps &&
               Math.Abs((u-a)*(cy-b)-(v-b)*(cx-a))<Math.Abs(u-a)*(h/2d-eps)+Math.Abs(v-b)*(w/2d-eps))
                return false;
            j=i;
        }
        first+=size;
    }
    return inside;
}
double X(double a,double b)=>(xy[0]+a*c-b*s)/1000d;
double Y(double a,double b)=>(xy[1]+a*s+b*c)/1000d;
var footprints_m=new List<double[]>();
for(int row=0;row<rows && cols>0;row++){
    Ctx.Cancel.ThrowIfCancellationRequested();
    for(int col=0;col<cols;col++){
        double a=left+col*dx,b=bottom+row*dy,r=a+w,t=b+h;
        if(Fits(a,b)) footprints_m.Add(new double[]{X(a,b),Y(a,b),X(r,b),Y(r,b),X(r,t),Y(r,t),X(a,t),Y(a,t)});
    }
}
int panels=footprints_m.Count;
return new {panels,capacity_kw_dc=panels*watts/1000d,area_m2=(double)panels*w*h/1000000,footprints_m};`;
