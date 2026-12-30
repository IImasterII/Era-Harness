"use strict";
// Runs on an isolated OffscreenCanvas. The host supplies the exact presentation time.
const limit=x=>Math.min(1,Math.max(0,x));
const smooth=x=>{x=limit(x);return x*x*(3-2*x)};
const mix=(from,to,p)=>from+(to-from)*p;
const ease=(t,start=0,duration=.55)=>1-(1-limit((t-start)/Math.max(.001,duration)))**4;
function tools(ctx) {
  function text(str,x,y,size,color="#ffffff",maxWidth=900,weight=700,align="left",font="Segoe UI"){
    ctx.save();
    size=Math.max(9,Math.min(360,Number(size)||48));
    str=String(str);
    ctx.font=weight+" "+size+'px "'+font+'",Arial,sans-serif';
    const width=ctx.measureText(str).width;
    if(width>maxWidth && maxWidth>0) ctx.font=weight+" "+size*maxWidth/width+'px "'+font+'",Arial,sans-serif';
    ctx.fillStyle=color;ctx.textBaseline="middle";ctx.textAlign=align;
    ctx.fillText(str,x,y);ctx.restore();
  }
  function box(x,y,w,h,fill,r=0,stroke=null,lw=1){
    if(w<=0||h<=0) return;
    ctx.save();ctx.beginPath();
    ctx.roundRect(x,y,w,h,Math.max(0,Math.min(r,w/2,h/2)));
    if(fill){ctx.fillStyle=fill;ctx.fill()}
    if(stroke){ctx.strokeStyle=stroke;ctx.lineWidth=lw;ctx.stroke()}
    ctx.restore();
  }
  function line(x1,y1,x2,y2,c,w=2){
    ctx.save();ctx.strokeStyle=c;ctx.lineWidth=w;ctx.lineCap="round";
    ctx.beginPath();ctx.moveTo(x1,y1);ctx.lineTo(x2,y2);ctx.stroke();ctx.restore();
  }
  function dot(x,y,r,c){
    if(r<=0)return;ctx.save();ctx.fillStyle=c;ctx.beginPath();ctx.arc(x,y,r,0,Math.PI*2);ctx.fill();ctx.restore()
  }
  function group(alpha,x,y,scale,fn){
    if(!(alpha>0))return;ctx.save();
    ctx.globalAlpha*=limit(alpha);ctx.translate(x,y);ctx.scale(scale,scale);
    try{fn()}finally{ctx.restore()}
  }
  return {text,box,line,dot,group};
}
let canvas,context,edits;
self.onmessage=async({data})=>{
  try {
    if(data.init){
      const {w,h,chapters}=data;
      edits=chapters;canvas=new OffscreenCanvas(w,h);
      context=canvas.getContext("2d",{alpha:false});
      postMessage({ready:true});return;
    }
    const {index,time,probe}=data;
    const c=edits[index],ctx=context;
    const W=c.W,H=c.H,t=Math.max(0,time-c.start),d=c.duration,p=limit(t/d);
    ctx.reset();
    ctx.setTransform(canvas.width/W,0,0,canvas.height/H,0,0);
    ctx.fillStyle=c.ground;ctx.fillRect(0,0,W,H);
    const accent=c.color;
    const glow=ctx.createRadialGradient(W*(.27+.11*Math.cos(time*.19)),H*.18,0,W*.31,H*.22,W*.88);
    glow.addColorStop(0,accent+"20");glow.addColorStop(1,accent+"00");
    ctx.fillStyle=glow;ctx.fillRect(0,0,W,H);
    ctx.save();
    const at=i=>c.starts[i]??Math.min(d-.1,i*d/Math.max(1,c.starts.length));
    const show=(i,delay=0,duration=.52)=>ease(t,at(i)+delay,duration);
    drawChapter({ctx,W,H,t,d,p,time,accent,at,show,lines:c.lines,...tools(ctx)});
    ctx.restore();
    // Only the background and border participate in the common chapter cut.
    const blend=Math.min(1,t/.12,(d-t)/.15);
    if(blend<1){ctx.fillStyle=c.ground;ctx.globalAlpha=(1-limit(blend))*.74;ctx.fillRect(0,0,W,H);ctx.globalAlpha=1}
    if(probe){
      const r=ctx.getImageData(0,0,canvas.width,canvas.height).data;
      let lit=0;
      for(let j=0;j<r.length;j+=28)if(Math.max(r[j],r[j+1],r[j+2])>112)lit++;
      postMessage({lit:lit*28/r.length});return;
    }
    const b=await canvas.convertToBlob({type:"image/jpeg",quality:.965});
    const arr=await b.arrayBuffer();
    postMessage({frame:arr},[arr]);
  }catch(e){postMessage({failure:String(e).slice(0,420)})}
};
