// One local drawing surface follows the live turn. No audio capture or network.
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const canvas = document.createElement("canvas");
  canvas.className = "q-canvas";
  canvas.setAttribute("aria-hidden", "true");
  const g = canvas.getContext("2d");
  if (!g) return;

  const tau = Math.PI * 2, sin = Math.sin, cos = Math.cos;
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  const toggle = $("set-motion");
  let enabled = true, bridge, host, visible = true, still = false;
  let mode = "idle", working = false, energy = 0, mic = 0, lastSound = 0;
  let flash = 0, phase = 0, last = 0, timer = 0, raf = 0;
  let width = 0, height = 0, tilt = 0, targetTilt = 0, ink = "#2f476a";
  const tone = ["#4edbfb", "#3175ff", "#5542d6", "#9d70ff"];
  const eraTone = ["#ffdeb7", "#f6bd8b", "#de885a", "#fa9e67"];
  const gradients = new Map();
  function gradient(name, create, stops) {
    if (!gradients.has(name)) {
      const grad = create();
      for (const [at, color] of stops) grad.addColorStop(at, color);
      gradients.set(name, grad);
    }
    return gradients.get(name);
  }
  function halo(size, color) {
    g.fillStyle = gradient(color + size, () => g.createRadialGradient(0,0,0,0,0,size),
      [[0,color+"60"],[.5,color+"23"],[1,color+"00"]]);
    g.fillRect(-size,-size,2*size,2*size);
  }
  function dot(x,y,r,color) {
    g.fillStyle = color;
    g.beginPath(); g.arc(x,y,r,0,tau); g.fill();
  }
  function star(x,y,r,color) {
    g.fillStyle = color;
    g.beginPath();
    g.moveTo(x,y-r);
    for (let i=0; i<4; i++) {
      const a=i*tau/4;
      g.quadraticCurveTo(x,y,x+sin(a+tau/4)*r,y-cos(a+tau/4)*r);
    }
    g.fill();
  }

  // Pre-sample the circular sections of a twisted torus. The near and far
  // surfaces are drawn separately, so the nucleus obscures the rear strands.
  const samples = Array.from({length:121},(_,i) => {
    const a = i*tau/120;
    return [cos(a),sin(a),cos(2*a),sin(2*a),cos(3*a),sin(3*a)];
  });
  const dust = Array.from({length:92},(_,i) => {
    const rnd = n => (Math.sin(n*12.9898+9)*43758.54 % 1 + 1) % 1;
    return [rnd(i)*tau, 90 + rnd(i+102)*92, .4 + rnd(i+210)*1.12, rnd(i+340)];
  });
  const sky = Array.from({length:90},(_,j) =>
    [sin(j*372.41), cos(j*54.737)*86, j%4 ? .65 : 1.3]);
  function orbits(t, near, wide) {
    g.save();
    g.rotate(-.30 + tilt*.24 + .075*sin(t*.4));
    for (let i=0;i<3;i++) {
      const rx = 153 + i*19, ry = 37+i*7 + 7*cos(t*.64+i);
      g.strokeStyle = i===1 ? tone[1] : ink;
      g.globalAlpha = i===1 ? .35 : .20;
      g.lineWidth = i===1 ? .85 : .65;
      if (i===2) g.setLineDash([1,6]);
      g.beginPath();
      g.ellipse(0,0,rx,ry,0,near?0:Math.PI,near?Math.PI:tau);
      g.stroke();
      g.setLineDash([]);
      for (let j=0;j<2;j++) {
        const a=t*(.72-i*.115)+i*2.15+j*3.1;
        if ((sin(a)>0)!==near) continue;
        const x=rx*cos(a), y=ry*sin(a);
        g.globalAlpha = .96;
        const color = j===1 ? tone[i] : ink;
        dot(x,y,wide?3.5:3,color);
        dot(x-.7,y-.8,1.3,"#ffffff");
        g.beginPath(); g.ellipse(0,0,rx,ry,0,a-.33,a);
        g.strokeStyle=color; g.lineWidth=1.25; g.globalAlpha=.55; g.stroke();
      }
    }
    g.restore();
  }
  function ribbons(t, near, wide, power) {
    const layers = wide ? 60 : 46;
    const twist = t*.8 + tilt*.42;
    const ca = cos(twist), sa = sin(twist);
    const cb = cos(t*.52), sb = sin(t*.52);
    const spin = -.38 + tilt*.33 + .15*cos(t*.43);
    const tube = 24 + power*7 + flash*6;
    const radius = 70 + 2.8*sin(t*.8) + power*5;
    const lift = .36 + .10*sin(t*.48) + (working ? .12 : 0);
    const depth = Math.sqrt(1-lift*lift);
    const silk = gradient("silk",()=>g.createLinearGradient(-95,25,90,-20),
      [[0,ink],[.14,tone[1]],[.33,tone[0]],[.55,tone[1]],[.76,tone[2]],[1,tone[3]]]);
    g.save();
    g.rotate(spin);
    for (let j=0;j<layers;j++) {
      const b=j*tau/layers, u=cos(b), v=sin(b);
      const cc = cos(b + t*.25), ss = sin(b + t*.25);
      g.beginPath();
      let joined=false;
      for (let i=0; i<samples.length; i++) {
        const p = samples[i], c=p[0], s=p[1];
        const a = p[2]*ca-p[3]*sa, h = p[3]*ca+p[2]*sa;
        const r = radius + tube*(a*u-h*v) + 10*(p[4]*cb-p[5]*sb);
        const z = tube*(h*u+a*v) + 14*(p[5]*cb+p[4]*sb) + 7*(c*ss+s*cc);
        if ((s*r*lift+z*depth>0)!==near) {joined=false;continue;}
        const x = c*r, y=s*r*depth - z*lift;
        if (joined) g.lineTo(x,y);
        else { g.moveTo(x,y); joined=true; }
      }
      g.globalAlpha=(near?.37:.25)+.12*sin(2*b+t);
      g.strokeStyle=j%11===0 ? ink : silk;
      g.lineWidth=wide ? .85 : 1.45;
      g.stroke();
    }
    g.restore();
  }
  function nucleus(t, power) {
    g.save();
    const swell = 1+.055*sin(t*1.6)+.16*power+.11*flash;
    g.scale(swell,swell);
    halo(65,tone[1]);
    dot(0,0,32,gradient("pearl",()=>g.createRadialGradient(-10,-13,1,1,1,36),
      [[0,"#ffffff"],[.18,"#b8f5ff"],[.42,tone[0]],[.63,tone[1]],
       [.82,tone[2]],[.94,ink],[1,"#e3cbff"]]));
    g.rotate(.25*sin(t));
    g.globalAlpha=.85;
    g.strokeStyle="#ffffff";g.lineWidth=1.1;
    g.beginPath();g.arc(0,0,29.8,t*.8,t*.8+2.25);g.stroke();
    g.globalAlpha=.96;
    star(0,0,19+flash*6,"#ffffff");
    g.restore();
  }
  function drawStarfield(t,wide) {
    for (let i=0; i<dust.length;i++) {
      const [a,r,size,seed]=dust[i];
      const angle = a + t*(.04+seed*.07);
      const x=cos(angle)*r*1.3, y=sin(angle)*r*.63;
      const pulse=.5+.5*sin(t*(1+seed)+a*4);
      g.globalAlpha=.16+pulse*.54;
      if (i%13===0) star(x,y,4+3*pulse,tone[i%4]);
      else dot(x,y,size*(wide?1:1.55),i%3?ink:tone[1]);
    }
    g.globalAlpha=1;
  }
  // Era's star shares the same canvas, clock and motion controls as Quasar.
  function drawEraStar(t, power) {
    // Keep the orbits legible on narrow panels by bringing the dust closer.
    const scale = Math.min(height/230, width/440, Math.max(1, width/680));
    const spread = Math.min(320, width/scale*.47);
    g.save();
    g.scale(scale,scale);
    g.globalCompositeOperation = "lighter";
    function light(radius, color) {
      g.fillStyle = gradient("era"+radius, () => g.createRadialGradient(0,0,0,0,0,radius),
        [[0,color],[1,"rgba(167,89,34,0)"]]);
      g.fillRect(-radius,-radius,2*radius,2*radius);
    }
    light(112,"rgba(242,133,62,.18)");
    for (let j=0;j<sky.length;j++) {
      const [u,y,r] = sky[j];
      const pulse = .5+.5*cos(t*4+j);
      const x = u*spread + tilt*r*4;
      if (j%15===0 && Math.abs(x)>100) {
        g.globalAlpha = .17+.45*pulse;
        star(x,y,2+pulse*2,"#ffcf9e");
      } else {
        g.globalAlpha = .03+.24*pulse;
        dot(x,y,r,"#fecc95");
      }
    }
    g.globalAlpha = 1;
    g.lineWidth = .8;
    for (let i=0;i<52;i++) {
      const k=i/51, angle=k*3.18-1.59+.18*cos(t*2+k*4)+tilt*.06;
      const rx=81+12*sin(t+k*5), ry=23+16*sin(k*5+t*.8);
      g.save();
      g.rotate(angle);
      g.strokeStyle = "#faa661";
      g.globalAlpha = .14+.12*cos(t*3+k*10);
      g.beginPath(); g.ellipse(0,0,rx,ry,0,0,tau); g.stroke();
      if (i%4===0) {
        const a=i*37+t*2;
        g.globalAlpha = 1;
        dot(rx*cos(a),ry*sin(a),1.2,"#fac18f");
      }
      g.restore();
    }
    g.save();
    g.rotate(-.2+tilt*.12);
    for (let i=0;i<7;i++) {
      const r = 148+i*3+sin(t+i)*4;
      g.save();
      g.scale(1,.184);
      g.lineWidth = 1.4;
      g.strokeStyle = "#faba7f";
      g.globalAlpha = .13+i*.02;
      g.beginPath(); g.arc(0,0,r,0,tau); g.stroke();
      g.restore();
      // The two glints follow the same tilted ellipses as their trails.
      if (i===1 || i===5) {
        const a = i===1 ? t*1.6+.42 : Math.PI+t*1.25+.24;
        const x=r*cos(a), y=r*.184*sin(a);
        g.globalAlpha = .48;
        g.strokeStyle = "#ffb775";
        g.lineWidth = .8;
        g.beginPath(); g.ellipse(0,0,r,r*.184,0,a-.25,a); g.stroke();
        g.globalAlpha = .13;
        dot(x,y,4,"#ffae62");
        g.globalAlpha = .94;
        dot(x,y,1.55,"#ffdeb7");
      }
    }
    g.restore();
    light(36,"rgba(255,131,51,.32)");
    star(0,0,23+sin(t*4)*1.25+power*5+flash*6,"#ffdeb7");
    g.restore();
  }
  function wave(t, power, compact, colors) {
    const span = Math.min(width/2,compact?216:300), amp = compact ? 14 : height*.14;
    const color=gradient("wave",()=>g.createLinearGradient(-span,0,span,0),
      [[0,colors[1]+"00"],[.17,colors[1]],[.38,colors[0]],[.58,colors[1]],[.83,colors[3]],[1,colors[2]+"00"]]);
    g.strokeStyle=color;
    const n=compact?9:15;
    for(let i=0;i<n;i++) {
      g.beginPath();
      const k=i/(n-1), offset=t*(compact?3:1.7)+k*3.5;
      for(let j=0;j<=148;j++) {
        const u=(j-74)/74;
        const envelope = (1-u*u)*(.48+.52*cos(7*u+cos(t)));
        const freq = compact?17:10;
        const y=amp*(.3+power*.78+flash*.26)*
          (sin(u*freq+offset)*(.24+.76*envelope) + .36*cos(u*8-offset*.8+k));
        if (!j) g.moveTo(u*span,y); else g.lineTo(u*span,y);
      }
      g.globalAlpha=compact ? .5 : .25;
      g.lineWidth = i===0 ? 1.2 : .65;
      g.stroke();
    }
    g.globalAlpha=1;
  }
  function draw(t) {
    g.setTransform(canvas.width/width,0,0,canvas.height/height,0,0);
    g.clearRect(0,0,width,height);
    g.translate(width/2,height/2);
    const power=still?0:mode==="speaking"?.54+.35*sin(t*5)*sin(t*3.2):energy;
    const era = document.body.dataset.style === "era";
    const colors = era ? eraTone : tone;
    if (host.id==="q-voice") {
      if (mode!=="paused" && mode!=="idle") wave(t,power,true,colors);
      return;
    }
    const wide = host.id==="q-hero";
    if (!wide || power>.05) wave(t,power,false,colors);
    if (era) {
      drawEraStar(t*.41,power);
      return;
    }
    const scale=Math.min(height/272,width/418);
    g.scale(scale,scale);
    g.save();g.scale(1.65,1);
    g.globalAlpha=.45;halo(132,tone[1]);g.restore();
    if (mode==="paused") g.globalAlpha=.62;
    drawStarfield(t,wide);
    orbits(t,false,wide);
    ribbons(t,false,wide,power);
    nucleus(t,power);
    ribbons(t,true,wide,power);
    orbits(t,true,wide);
  }

  function stop() {
    clearTimeout(timer);
    cancelAnimationFrame(raf);
    timer=raf=last=0;
  }
  function frame(now) {
    timer=raf=0;
    if (!host || !width || !height || !visible || document.hidden) return;
    const dt = last ? Math.min(.12,(now-last)/1000) : .03;
    last=now;
    const active=working || mode==="thinking" || mode==="speaking";
    const input=mode==="listening" && now-lastSound<280 ? mic : 0;
    energy += (input-energy)*Math.min(1,dt*(input>energy?18:6));
    tilt += (targetTilt-tilt)*Math.min(1,dt*5);
    flash *= Math.exp(-dt*3.5);
    if (!still) phase += dt*(working?2.45:active?1.7:.68+energy*.8);
    draw(phase);
    if (still || mode==="paused" || (host.id==="q-voice" && mode==="idle")) return;
    const fps = active || energy>.04 || flash>.04 || Math.abs(targetTilt-tilt)>.02 ? 30
      : document.body.dataset.style==="era" ? 24 : 15;
    timer=setTimeout(()=>{timer=0;raf=requestAnimationFrame(frame);},Math.max(0,1000/fps-9));
  }
  function refresh() {
    stop();
    if (!host || document.hidden) return;
    const w=host.clientWidth,h=host.clientHeight;
    const ratio=Math.min(devicePixelRatio||1,2);
    if (width!==w || height!==h || canvas.width!==Math.round(w*ratio) || canvas.height!==Math.round(h*ratio)) {
      width=w;height=h;
      canvas.width=Math.round(width*ratio);canvas.height=Math.round(height*ratio);
      gradients.clear();
    }
    if (width && height && visible) raf=requestAnimationFrame(frame);
  }
  const resize = new ResizeObserver(refresh);
  const view = new IntersectionObserver(entries=>{
    for (const e of entries) if(e.target===host) visible=e.isIntersecting;
    refresh();
  });
  function updateCaption() {
    const label = document.querySelector(".q-caption");
    if (label) label.textContent = working ? "Работаю с инструментами" : "Формирую ответ";
  }
  function layout() {
    const blocked=document.body.classList.contains("collapsed") || $("feed").inert;
    const target=blocked?null:!$("feed").classList.contains("has-content")
      ? $("q-hero") : $("q-work") || $("q-voice");
    if (host!==target) {
      resize.disconnect();view.disconnect();canvas.remove();
      host=target;visible=true;targetTilt=0;
      if (host) {
        host.append(canvas);
        resize.observe(host);view.observe(host);
        if (host.id==="q-work") updateCaption();
      }
    }
    refresh();
  }
  function preference(value) {
    enabled=value;
    still=!enabled || reduced.matches;
    toggle.checked=enabled;
    document.body.classList.toggle("q-still",still);
    $("motion-note").textContent=reduced.matches ? "Движение отключено в Windows"
      : "Орбиты, голосовая волна и эффекты действий";
    if(still) flash=energy=tilt=targetTilt=0;
    layout();
  }
  toggle.onchange=async()=>{
    const old=enabled;
    preference(toggle.checked);
    toggle.disabled=true;
    try {
      if (bridge?.set_motion) await bridge.set_motion(enabled);
      try {localStorage.setItem("era-motion",String(enabled));} catch {}
    } catch {
      preference(old);
      $("motion-note").textContent="Не удалось сохранить настройку";
    } finally {toggle.disabled=false;}
  };
  window.eraMotion={
    connect(api){
      bridge=api;
      if(api.get_motion) api.get_motion().then(v=>{if (!toggle.disabled) preference(v!==false);}).catch(()=>{});
    },
    layout,
    palette(value){ink=value;gradients.clear();refresh();},
    state(value){
      if (value===mode) return;
      mode=value;
      if(value!=="thinking") working=false;
      if(value!=="listening") mic=energy=0;
      refresh();
    },
    level(value){mic=Math.max(0,Math.min(1,+value||0));lastSound=performance.now();},
    pulse(){if(!still) flash=1;},
    tools(status){
      working=!!document.querySelector("#feed .tool:not(.done)");
      updateCaption();
      if(!still && status==="ok") flash=1;
      refresh();
    }
  };
  $("feed").addEventListener("pointermove",e=>{
    if (still || !host || e.target!==host) return;
    targetTilt=2*e.offsetX/width-1;
  });
  $("feed").addEventListener("pointerout",e=>{if(e.target===host) targetTilt=0;});
  $("feed").addEventListener("pointerdown",e=>{if(e.target===host) window.eraMotion.pulse();});
  document.addEventListener("visibilitychange",refresh);
  reduced.addEventListener("change",()=>preference(enabled));
  try {enabled=localStorage.getItem("era-motion")!=="false";} catch {}
  preference(enabled);
})();
