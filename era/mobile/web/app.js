(() => {
  "use strict";
  if (!Element.prototype.replaceChildren) {
    Element.prototype.replaceChildren=function(...items){ this.textContent="";this.append(...items); };
  }
  const $ = id => document.getElementById(id);
  const version = document.querySelector("meta[name=revision]").content;
  let logged = false, online = false, state = null, tab = "home", detailId = "";
  let gallery, albumTime = 0, lastCheck = 0, mode = "chat", chosen = false;
  let filter = "all", sending = false, syncing = false, refreshSoon = false;
  let previous = {}, pending = null, toastTimer, loginState = "", retry = null, stopping = "";
  let navigation=0, readingJob=false, wantedJob=false, sessionEpoch=0;
  const responses=new Map(), recovered=[];
  let stack=[], older=[], pastEnd=false, studioMode="results", results=null, fetching=false, loadingPast=false;
  const titles = { thread:"Диалог", detail:"Задача", photo:"Иллюстрация", record:"Запись", display:"Экран ПК" };
  const parents = { thread:"home", detail:"tasks", photo:"studio", record:"audio",display:"computer" };
  Object.assign(titles,{talk:"Разговор",tasks:"Задачи",studio:"Студия",audio:"Звук",computer:"Компьютер"});
  parents.talk="home";
  titles.project="Проект";
  parents.project="tasks";
  const modes = {
    chat:["Диалог", "Ответ придёт в общий диалог Эры на ПК.", "chat"],
    startNew:["В очередь", "Выполнить в фоне в порядке очереди ПК.", "play"],
    holdNew:["Отложить", "Сохранить задачу на паузе. Запуск вручную.", "clock"]
  };
  const ui = window.eraMotion || {layout(){},state(){},pulse(){}};
  const format = (stamp, opts) => new Date(stamp).toLocaleString("ru-RU", opts);
  const stamp = time => format(time*1000, {day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"});
  const uid = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,"0")).join("");
  function el(tag, cls, ...items) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    node.append(...items);
    return node;
  }
  const div = (cls, ...items) => el("div", cls, ...items);
  function icon(name) {
    const wrap = el("span","icon");
    wrap.setAttribute("aria-hidden","true");
    // Only the desktop's static, bundled path table. No model or user content.
    wrap.innerHTML = '<svg viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.65" fill="none" stroke-linecap="round" stroke-linejoin="round">' +
      window.eraIcons[name] + '</svg>';
    return wrap;
  }
  for (const node of document.querySelectorAll("[data-icon]")) node.append(icon(node.dataset.icon));
  function button(cls, action, ...items) {
    const b = el("button",cls,...items);
    b.onclick = action;
    return b;
  }
  function photo(src, text="", cls="") {
    const img = el("img", cls);
    img.alt = text;
    img.loading = src.endsWith("/preview") ? "eager" : "lazy";
    if (src.endsWith("/preview")) img.fetchPriority = "high";
    img.decoding = "async";
    img.src = src;
    return img;
  }
  const source = (id, kind="thumb") => "/api/photos/" + encodeURIComponent(id) + "/" + kind;
  function download(url, filename, text, folder=false) {
    return handoff.action(url,filename,text,folder);
  }
  function row(name, title, text, fn, img) {
    return button("item",fn,img || div("square",icon(name)),
      div("copy",el("strong","",title),el("small","",text)),icon("chevron"));
  }
  function empty(name, title, text) {
    return div("empty",div("square",icon(name)),el("h2","",title),el("p","",text));
  }
  function toast(text) {
    clearTimeout(toastTimer);
    $("toast").textContent = text;
    $("toast").hidden = false;
    toastTimer = setTimeout(()=>$("toast").hidden=true,4600);
  }
  function changed(key, val) {
    const now = JSON.stringify(val);
    if (previous[key] === now) return false;
    previous[key] = now;
    return true;
  }
  const sizeKey="era-reading-px";
  let textSize=16;
  try{
    const saved=Number(localStorage.getItem(sizeKey));
    if(Number.isInteger(saved) && saved>=15 && saved<=22)textSize=saved;
  }catch{}
  const setSize=()=>document.documentElement.style.setProperty("--reading-size",textSize+"px");
  setSize();
  function textOptions(){
    const size=el("output","typeValue");
    size.setAttribute("aria-live","polite");
    const slider=el("input","typeRange");
    slider.type="range";slider.min="15";slider.max="22";slider.step="1";
    slider.setAttribute("aria-label","Размер текста");
    const less=button("round",()=>change(textSize-1),icon("minus"));
    const more=button("round",()=>change(textSize+1),icon("plus"));
    less.setAttribute("aria-label","Уменьшить текст");
    more.setAttribute("aria-label","Увеличить текст");
    const reset=button("typeReset",()=>change(16),"По умолчанию");
    function show(){
      slider.value=String(textSize);
      size.textContent=textSize+" px";
      less.disabled=textSize<=15;more.disabled=textSize>=22;reset.disabled=textSize===16;
    }
    function change(next){
      textSize=Math.max(15,Math.min(22,next));
      setSize();show();
      try{localStorage.setItem(sizeKey,String(textSize));}catch{}
      if($("typeCurrent"))$("typeCurrent").textContent=size.textContent;
    }
    slider.oninput=()=>change(Number(slider.value));
    show();
    const box=div("typePanel",div("row between",size,reset),div("row",less,slider,more));
    box.append(div("typeSample",el("strong","",state?.profile.assistant || "Эра"),
      el("div","","Так будет выглядеть текст сообщений, ответов и записей.")));
    return box;
  }
  function textSetting(){
    const sample=div("square","Аа");
    sample.setAttribute("aria-hidden","true");
    const current=el("span","",textSize+" px");
    current.id="typeCurrent";
    const item=button("item",()=>{
      sheet("Размер текста",textOptions());
      const done=$("sheet").lastChild;
      done.className="primary";done.textContent="Готово";
    },sample,el("strong","", "Размер текста"),current,icon("chevron"));
    item.id="typeSize";
    item.setAttribute("aria-haspopup","dialog");
    return item;
  }
  function closeSheet() {
    work.closeZoom(false);
    for(const media of $("sheet").querySelectorAll("audio,video")) {
      media.pause();media.removeAttribute("src");media.load();
    }
    $("mask").hidden = true;
    $("sheet").classList.remove("documentSheet");
    $("sheet").replaceChildren();
  }
  function sheet(title,...nodes) {
    clearTimeout(toastTimer);
    $("toast").hidden=true;
    const heading = el("h2","",title);
    heading.id = "sheetTitle";
    closeSheet();
    const x=button("round",closeSheet,icon("close"));
    x.setAttribute("aria-label","Закрыть");
    const bar=div("row between sheetHead",heading,x);
    const reading=nodes.some(n=>n.classList?.contains("reading"));
    if(reading)$("sheet").classList.add("documentSheet");
    else nodes.push(button("action",closeSheet,nodes.some(n=>n.classList?.contains("preview") || n.jobEntry)?"Закрыть":"Отмена"));
    $("sheet").replaceChildren(bar,...nodes);
    $("sheet").scrollTop=0;
    guardBack();
    $("mask").hidden = false;
  }
  function confirmAction(title, text, name, fn) {
    sheet(title,el("p","",text),button("primary",()=>{closeSheet();fn();},name));
  }
  $("mask").onclick = e => { if(e.target === $("mask")) closeSheet(); };
  function guardBack() {
    // One sentinel for browser Back. Native/back-arrow actions never depend on WebView history.
    if(!history.state?.eraGuard) {
      try { history.pushState({eraGuard:true},"",location.pathname); } catch {}
    }
  }
  function back() {
    if(work.closeZoom())return true;
    if(!$("mask").hidden) {closeSheet();return true;}
    if(!logged || tab==="home")return false;
    const goBack=()=>{
      const old=stack.pop() || {name:parents[tab] || "home",ident:"",top:0};
      enter(old.name,old.ident,false,old.top);
    };
    if(tab==="talk" && call.active()){
      confirmAction("Завершить разговор?", "Микрофон отключится. Если хочешь только выключить микрофон, используй кнопку внизу.", "Завершить",goBack);
      $("sheet").querySelector(".primary").classList.add("leaveCall");
    }else goBack();
    return true;
  }
  window.eraBack=back;
  document.addEventListener("keydown",e=>{if(e.key==="Escape" && back())e.preventDefault();});
  function enter(name, ident="", remember=true, top=null) {
    navigation++;
    if(name!=="home" && (!logged || !Object.prototype.hasOwnProperty.call(titles,name)))name="home";
    if(remember && (tab!==name || detailId!==ident)){
      if(name==="home" || !parents[name])stack=[];
      else if(tab==="talk")stack=[{name:"home",ident:"",top:0}];
      else stack.push({name:tab,ident:detailId,top:$("feed").scrollTop});
    }
    if(name!=="home")guardBack();
    if(tab==="project" && (name!==tab || ident!==detailId))projects.leave();
    if(tab==="talk" && name!=="talk")call.leave();
    companion.leave(tab,name);
    closeSheet();
    const parent = parents[name];
    tab = name;
    detailId = ident;
    $("welcome").hidden = name !== "home" && name !== "talk";
    $("home").hidden = !logged || name!=="home";
    $("talk").hidden = !logged || name!=="talk";
    document.body.classList.toggle("talkPage",name==="talk");
    document.body.classList.toggle("taskPage",name==="detail" || name==="tasks");
    for (const section of document.querySelectorAll("main>section")) section.hidden = section.id!==name;
    $("back").hidden = name==="home";
    $("brand").hidden = name!=="home";
    $("pageTitle").textContent = titles[name] || "";
    $("sync").hidden = name==="studio";
    for (const b of document.querySelectorAll("nav button")) {
      if(b.dataset.tab===(parent || name)) b.setAttribute("aria-current","page");
      else b.removeAttribute("aria-current");
    }
    $("writer").hidden = !logged || !["home","thread"].includes(tab);
    $("feed").scrollTop=0;
    previous = {};
    if (name==="detail") $("detail").replaceChildren(el("p","","Загружаю задачу…"));
    if (name==="project") $("project").replaceChildren(el("p","","Открываю проект…"));
    if (name==="photo") $("photo").replaceChildren();
    if(logged && state) render();
    if(!$("writer").hidden)resizeMessage();
    ui.layout();
    if (top!==null || name==="thread") requestAnimationFrame(()=>{
      if(tab!==name)return;
      if(top!==null)$("feed").scrollTop=top; else scrollChat();
    });
    if(name==="studio" && studioMode==="results" && results!==null)loadResults();
    if (name==="detail") loadJob();
    if (name==="photo" || name==="studio" && studioMode==="forge") refreshGallery();
    if (name==="thread") requestAnimationFrame(showLatest);
  }
  function scrollChat() { if(tab==="thread")$("feed").scrollTop=$("feed").scrollHeight; }
  function showLatest(){
    const feed=$("feed");
    $("toLatest").hidden=tab!=="thread" || feed.scrollHeight-feed.scrollTop-feed.clientHeight<140;
  }
  $("feed").addEventListener("scroll",showLatest,{passive:true});
  $("toLatest").onclick=scrollChat;
  if(window.ResizeObserver)new ResizeObserver(showLatest).observe($("feed"));
  window.onpopstate = () => {
    if(back() && (tab!=="home" || !$("mask").hidden))guardBack();
  };
  $("back").onclick=back;
  for (const b of document.querySelectorAll("nav button")) b.onclick=()=>enter(b.dataset.tab);
  $("sync").onclick=()=>{if(tab==="studio" && studioMode==="results")loadResults();sync(true);};
  $("reconnect").onclick=()=>sync(true);
  $("status").onclick=()=>{
    if(!logged || !online || tab==="computer")return sync(true);
    if(tab==="talk")return toast(netName()+" · Связь с ПК установлена");
    enter("computer");
  };
  function hasDraft(){
    return !!($("message").value || work.count() || pending || retry || recovered.length || responses.size || projects.busy());
  }
  let network="wifi", canSwitch=false;
  const netName=()=>network==="tailscale" ? "Tailscale" : "Wi-Fi";
  function changeNet(){
    if(!canSwitch || call.active() || sending || companion.busy()) return toast("Сначала заверши передачу или разговор.");
    const to=network==="tailscale"?"wifi":"tailscale";
    const go=()=>{location.href="/native/network/"+to;};
    if(hasDraft()) {
      confirmAction("Сменить сеть?", "Черновики и выбранные файлы не перенесутся. Отправленные на ПК задачи продолжат выполняться.", "Сменить сеть",go);
    } else go();
  }
  const networkButtons=()=>canSwitch?[button("chip changeNet",changeNet,icon("link"),
    network==="tailscale"?"Перейти на Wi-Fi":"Перейти на Tailscale")]:[];
  window.addEventListener("era-background",({detail:d})=>{
    if(!d || !["tailscale","wifi"].includes(d.network))return;
    const both=d.tailscale===true && d.wifi===true;
    if(canSwitch===both && network===d.network)return;
    network=d.network;
    canSwitch=both;
    if(online)$("network").textContent=netName();
    if(logged && state && tab==="computer")computer();
    if(!logged && loginState.startsWith("guest"))login("guest","");
  });
  function status(ok) {
    online = ok;
    document.body.classList.toggle("offline",!ok);
    $("network").textContent = ok ? netName() : "Нет связи";
    $("lost").hidden = ok;
    writer();
  }
  async function api(path, data) {
    const epoch=sessionEpoch;
    const controller = new AbortController();
    const timeout = setTimeout(()=>controller.abort(),data instanceof FormData ? 70000 :
      path==="capabilities" ? 40000 : 14000);
    const opts = {signal:controller.signal,cache:"no-store",credentials:"same-origin",redirect:"error"};
    const saved=path==="state" && state?.historyVersion && Array.isArray(state.history) ? state : null;
    if(saved)opts.headers={"X-Era-History":saved.historyVersion};
    if(path==="state" && retry?.checking)opts.headers={...opts.headers,"X-Era-Check":retry.id};
    if (data) {
      opts.method="POST";
      opts.headers={"X-Era":"mobile"};
      if(data instanceof FormData) opts.body=data;
      else {
        opts.headers["Content-Type"]="application/json";
        opts.body=JSON.stringify(data);
      }
    }
    try {
      const response = await fetch("/api/"+path,opts);
      if(epoch!==sessionEpoch)throw new Error();
      if (response.status===401) {
        unpair();
        const denied = new Error("Доступ завершён.");
        denied.response = true;
        throw denied;
      }
      const body=await response.json();
      if(epoch!==sessionEpoch)throw new Error();
      if (!response.ok) {
        const issue=new Error(body.error || "Не удалось выполнить запрос.");
        issue.response=true;
        throw issue;
      }
      if(path==="state" && !Array.isArray(body.history)){
        if(!saved || saved.historyVersion!==body.historyVersion || saved.profile.target!==body.profile?.target)
          throw new Error("История изменилась. Обнови диалог.");
        body.history=saved.history;
      }
      return body;
    } finally { clearTimeout(timeout); }
  }
  function unpair() {
    logged=false;
    sessionEpoch++;
    handoff.clear();
    modelPicker.clear();
    call.leave();
    companion.clear();
    projects.clear();
    state=gallery=results=null;
    stopping="";
    stack=[];older=[];pastEnd=false;previous={};work.clear();
    albumTime=0;
    chosen=false;mode="chat";
    pending=retry=null;
    responses.clear();recovered.length=0;
    $("recover").replaceChildren();$("recover").hidden=true;
    $("message").style.height="";
    $("toast").hidden=true;$("toast").textContent="";
    $("message").value="";
    $("file").value="";
    $("attached").replaceChildren();
    $("attached").hidden=true;
    $("tabs").hidden=$("writer").hidden=$("home").hidden=true;
    $("login").hidden=false;
    sessionStorage.removeItem("transition");
    for(const id of ["shortcuts","thread","detail","queue","forge","results","photo","computer","talkOutput","greeting","subtitle"]) $(id).replaceChildren();
    enter("home");
    syncPalette({style:"era"});
    loginState="";
    login("guest");
  }
  async function signout() {
    try { await api("logout",{}); unpair(); }
    catch { toast("Проверь связь. Доступ также можно отозвать на ПК."); }
  }
  function login(stage, code) {
    const key=stage+(code || "")+network+canSwitch;
    if (loginState===key) return;
    loginState=key;
    if (stage==="pending") {
      $("login").replaceChildren(el("h1","","Сверь код"),
        el("p","","Если на компьютере тот же код, нажми там «Разрешить»."),
        div("pin",code.slice(0,3)+" "+code.slice(3)),button("chip",signout,"Отмена"));
    } else {
      $("login").replaceChildren(el("h1","","Эра на телефоне"),
        el("p","","На компьютере нажми «Добавить телефон». Затем подключись здесь и сверь код на обоих экранах."),
        button("primary",async e=>{
          e.currentTarget.disabled=true;
          try { const data=await api("pair",{}); if(data.code) login("pending",data.code); sync(true); }
          catch(err){ toast(err.response?err.message:"Проверь подключение к ПК."); }
          finally { const b=$("login").querySelector("button"); if(b)b.disabled=false; }
        },icon("link"),"Подключиться"),
        div("small",netName()+" · Доступ с разрешения ПК"),...networkButtons());
    }
  }
  function reloadWhenSafe(rev) {
    if (!rev || rev===version || sending || call.active() || companion.busy() || hasDraft() || !$("mask").hidden || document.activeElement===$("message")) return;
    if (logged) sessionStorage.setItem("transition",JSON.stringify({tab,detailId,mode,chosen,stack,top:$("feed").scrollTop,filter,studioMode}));
    location.reload();
  }
  function restore() {
    logged=true;
    $("tabs").hidden=$("home").hidden=false;
    $("login").hidden=true;
    let dest={};
    try {dest=JSON.parse(sessionStorage.getItem("transition") || "{}");} catch {}
    sessionStorage.removeItem("transition");
    if(dest.draft) $("message").value=dest.draft;
    if(dest.mode && modes[dest.mode]) { chosen=!!dest.chosen; mode=chosen?dest.mode:"chat"; retry=dest.retry; }
    if(Array.isArray(dest.stack))stack=dest.stack;
    if(["all","active","held","done"].includes(dest.filter))filter=dest.filter;
    if(dest.studioMode==="forge")studioMode="forge";
    enter(dest.tab==="talk"?"home":dest.tab || "home",dest.detailId || "",false);
    if(dest.draft)resizeMessage();
    if(dest.top>0){const here=navigation;restoreTop=()=>{if(here===navigation)$("feed").scrollTop=dest.top;};}
  }
  let restoreTop=null;
  async function sync(force=false) {
    if (syncing) { if(force) refreshSoon=true; return; }
    if(document.hidden && !force) return;
    syncing=true;
    let connected=false;
    if (force) $("sync").classList.add("spinning");
    try {
      if(!logged) {
        const session=await api("session");
        network=session.network || network;
        status(true);
        if(session.status!=="ok") {
          lastCheck=Date.now();
          login(session.status,session.code || "");
          reloadWhenSafe(session.revision);
          return;
        }
        restore();
      }
      const next=await api("state");
      if(!logged) return;
      connected=true;
      if(state && state.profile.target!==next.profile.target) {
        projects.clear();
        older=[];pastEnd=false;results=null;closeSheet();
        if(pending)recoverMessage(false);
        $("thread").replaceChildren();
        $("results").replaceChildren();
        if(tab==="studio" && studioMode==="results")setTimeout(loadResults,0);
      }
      // Keep the boundary between previously loaded pages and the latest sixteen turns intact.
      if(older.length && state && next.history[0]?.id!==state.history[0]?.id) {
        const pivot=state.history.findIndex(item=>item.id===next.history[0]?.id);
        if(pivot>0)older=older.concat(state.history.slice(0,pivot));
        else {older=[];pastEnd=false;}
      }
      state=next;
      handoff.pump();
      const stopReceipt=stopping && receiptFor(stopping);
      if(stopReceipt && !["","sending"].includes(stopReceipt.result)){
        if(stopReceipt.result!=="sent")toast("Запрос уже сменился или команда опоздала. Проверь диалог.");
        stopping="";
      }
      network=next.network || network;
      status(true);
      call.restore();
      checkSubmission(next.submission);
      updatePending();
      modelPicker.update();
      reloadWhenSafe(next.revision);
      render();
      if(restoreTop){requestAnimationFrame(restoreTop);restoreTop=null;}
      if ((tab==="studio" && studioMode==="forge" || tab==="photo") && (force || Date.now()-albumTime>10500)) refreshGallery();
      if (tab==="detail")loadJob();
      delete previous.uiError;
    } catch(err) {
      if(err.response)toast(err.message);
      else if(!connected)status(false);
      else if(force || changed("uiError",tab))toast("Не удалось показать данные. Обнови страницу кнопкой вверху.");
    } finally {
      lastCheck=Date.now();
      $("sync").classList.remove("spinning");
      syncing=false;
      if(refreshSoon) {refreshSoon=false;sync(true);}
    }
  }
  async function loadJob(){
    if(tab!=="detail" || !logged || !state)return;
    if(readingJob){wantedJob=true;return;}
    const id=detailId,here=navigation;
    readingJob=true;
    try{
      const job=await api("tasks/"+encodeURIComponent(id));
      if(logged && here===navigation)drawJob(job);
    }catch(err){
      if(logged && here===navigation && changed("job",["error",id,err.message])){
        $("detail").replaceChildren(empty("checklist","Задача недоступна",err.response?err.message:"Проверь связь с компьютером."),
          button("action",loadJob,icon("refresh"),"Загрузить ещё раз"));
      }
    }finally{
      readingJob=false;
      if(wantedJob){wantedJob=false;loadJob();}
    }
  }
  let albumBusy=false;
  async function refreshGallery(){
    if(albumBusy)return;
    albumBusy=true;
    try{
      const data=await api("studio");
      if(logged)gallery=data.forge;
    }catch{if(logged)gallery={error:true};}
    finally{
      albumBusy=false;albumTime=Date.now();
      if(logged && state) {
        if(tab==="studio")studio();
        if(tab==="photo")fullPhoto();
      }
    }
  }
  let lastPalette;
  function syncPalette({style, palette}) {
    const key=JSON.stringify([style,palette]);
    if (key===lastPalette) return;
    const {PALETTES, validAppearance, rgb, contrast}=window.eraIdentity;
    const body=document.body, root=document.documentElement;
    const classic=style==="quasar";
    body.dataset.style=classic?"quasar":"era";
    const colors = validAppearance(palette) ? palette.colors :
      PALETTES[palette?.preset] || PALETTES.ice;
    const {background: bg, surface: card, text: fg, accent}=colors;
    const dark=contrast(bg)==="#ffffff";
    function blend(base, paint, weight) {
      const c=rgb(paint);
      return "rgb("+rgb(base).map((v,i)=>Math.round(v+(c[i]-v)*weight)).join(",")+")";
    }
    const green=dark?"#7cceb5":"#12725a", error=dark?"#ff9c90":"#b13737";
    const vars={bg, fg, card, accent, green, error, "on-accent":contrast(accent),
      muted:blend(card,fg,.75),dim:blend(card,fg,.64),line:blend(card,fg,.18),
      field:blend(card,fg,.055),tint:blend(card,accent,.1),light:rgb(accent).join(","),
      "green-soft":blend(card,green,.12),"error-soft":blend(card,error,.12)};
    for(const [name,value] of Object.entries(vars)) {
      if(classic)body.style.setProperty("--"+name,value);
      else body.style.removeProperty("--"+name);
    }
    root.style.colorScheme=(!classic||dark)?"dark":"light";
    root.style.backgroundColor=classic?bg:"";
    document.querySelector("meta[name=theme-color]").content=classic ? bg :
      getComputedStyle(root).getPropertyValue("--era-background").trim();
    ui.palette?.(classic?accent:getComputedStyle(root).getPropertyValue("--era-accent").trim());
    lastPalette=key;
  }
  function render() {
    if(!state) return;
    const p=state.profile;
    syncPalette(p);
    if(changed("motion",p.motion) && $("set-motion").checked!==p.motion) {
      $("set-motion").checked=p.motion;
      if($("set-motion").onchange) $("set-motion").onchange();
    }
    if (tab!=="talk")ui.state(state.busy?"thinking":"idle");
    const count=state.jobs.filter(j=>!j.cancel && !j.held && ["running","queued","waiting_user"].includes(j.status)).length;
    $("count").hidden=!count;
    $("count").textContent=count;
    writer();
    if (tab==="home") home();
    if (tab==="thread") chat();
    if (tab==="tasks") queue();
    if (tab==="tasks" || tab==="project") projects.refresh(filter);
    if (tab==="studio") {
      studio();
      if(studioMode==="results" && results===null)loadResults();
    }
    if (tab==="photo") fullPhoto();
    if (tab==="computer") computer();
    if (tab==="talk") {call.render();call.results();}
    companion.render();
  }
  function home() {
    const p=state.profile, recent=state.history[state.history.length-1];
    const file=state.history.slice().reverse().map(item=>item.jobFiles?.[0] || item.files?.[0]).find(Boolean);
    const waiting=state.jobs.find(j=>j.status==="waiting_user" && !j.cancel);
    const task=waiting || state.jobs.find(j=>j.status==="running" && !j.cancel)
      || state.jobs.find(j=>j.status==="queued" && !j.cancel && !j.held);
    const taskLabel=waiting?"Нужен твой ответ":task?.status==="running"?"В работе на ПК":
      state.paused?"Очередь на паузе":"В очереди на ПК";
    const doing=state.activity?.tool;
    if(!changed("home",[p,recent,state.busy,doing,file,task?.id,task?.title,taskLabel,state.desktop,state.starting,state.live,pending?.id,
        state.models?.version,modelPicker.summary()]))return;
    $("greeting").replaceChildren("Чем займёмся", ...(p.owner ? [", ",el("em","",p.owner)] : []),"?");
    modelPicker.home();
    const cards=[];
    const preview=(recent?.reply || recent?.user || "").slice(0,240).replace(/\*\*|\x60|^#+ /gm,"").replace(/\s+/g," ").trim();
    const chat=row("chat",state.busy?"Идёт работа":"Общий диалог",
      state.busy?(doing || p.assistant+" отвечает…"):pending?"Передаю на ПК…":preview || "Сообщения и вложения с ПК",()=>enter("thread"));
    chat.id="openThread";
    cards.push(chat);
    if(task){
      const shortcut=row("checklist",taskLabel,task.title,
        ()=>task.run?enter("project",task.run):enter("detail",task.id));
      shortcut.id="openActiveTask";
      if(waiting)shortcut.classList.add("attention");
      cards.push(shortcut);
    }else{
      cards.push(row("folder","Результаты работы",file?.name?.split(/[\\/]/).pop() || "Файлы из диалогов",
        ()=>{studioMode="results";enter("studio");}));
    }
    if(state.live && !state.desktop && !state.starting)cards.unshift(startButton());
    $("shortcuts").replaceChildren(...cards);
  }
  // Rejected transfers never replace a second draft. Keep File objects in this page only.
  function restoreDraft(old){
    work.clear();
    $("message").value=old.text;
    if(old.files.length)work.add(old.files);
    mode=old.mode;chosen=true;retry=old.retry || null;
    resizeMessage();writer();
  }
  function recoveryPanel(){
    const head=recovered[0];
    $("recover").hidden=!head;
    if(!head){$("recover").replaceChildren();return;}
    const title=head.label || "Сохранённый черновик";
    const open=()=>{
      const old=recovered[0];
      if(sending || !old)return;
      const occupied=!!($("message").value || work.count());
      const take=button("primary",()=>{
        if(sending || recovered[0]!==old)return;
        recovered.shift();
        if($("message").value || work.count())recovered.push({text:$("message").value,files:work.draft(),mode,retry});
        closeSheet();restoreDraft(old);
      },occupied?"Поменять черновики местами":"Вернуть в поле ввода");
      sheet(title,el("p","prose clamp",old.text),...old.files.map(f=>el("small","",f.name)),
        ...(old.unknown?[el("small","","ПК мог выполнить команду. Проверь диалог, чтобы не запустить её повторно.")]:[]),take,
        button("action danger",()=>confirmAction("Убрать черновик?", "Копия на телефоне будет потеряна. Файлы на ПК останутся.", "Убрать",()=>{
          if(recovered[0]===old)recovered.shift();
          writer();
        }),"Убрать черновик"));
    };
    const b=button("choice",open,icon("pen"),title+(recovered.length>1?" · "+recovered.length:""),icon("chevron"));
    b.disabled=sending;
    $("recover").replaceChildren(b);
  }
  function receiptFor(id){
    return state.receipt?.id===id?state.receipt:state.recentCommands?.find(row=>row.id===id);
  }
  function recoverMessage(rejected, reason=""){
    const old=pending;
    pending=null;
    old.mode="chat";
    if(rejected && !sending && !$("message").value && !work.count()){
      restoreDraft(old);
      toast(reason || "ПК не принял сообщение. Вернул его в поле ввода.");
    }else{
      old.label=reason && !rejected ? "Нет ответа · Черновик" : rejected?"Не отправлено":"Нет подтверждения";
      old.unknown=!rejected;
      recovered.push(old);
      toast(reason || (rejected?"Не удалось отправить. Черновик сохранён.":"Проверь диалог перед повтором. Черновик сохранён."));
    }
    writer();
  }
  function updatePending(){
    if(!pending)return;
    const receipt=receiptFor(pending.id);
    const age=Date.now()-pending.time;
    if(receipt?.result==="removed" && pending.afterId){
      recoverMessage(true,"Уточнение возвращено в черновик.");
      return;
    }
    if(["control","removed","stopped","answered"].includes(receipt?.result) ||
       state.history.some(item=>item.requestId===pending.id)){
      pending=null;return;
    }
    if(receipt?.result==="failed"){recoverMessage(false,"Нет ответа с ПК. Проверь результат перед повтором.");return;}
    if(receipt?.result==="cancelled"){recoverMessage(true,(pending.afterId?"Уточнение":"Сообщение")+" не запущено. Черновик сохранён.");return;}
    if(["rejected","expired"].includes(receipt?.result)){recoverMessage(true);return;}
    if(state.busy || state.starting || receipt?.result==="queued" && state.desktop && age<16000)return;
    // Older desktop builds do not attach a request ID. Only consider new history.
    const pivot=pending.last?state.history.findIndex(item=>item.id===pending.last):-1;
    if((!pending.last || pivot>=0) && state.history.slice(pivot+1).some(item=>!item.requestId && item.user===pending.text)){
      pending=null;return;
    }
    if(age>14000)recoverMessage(false);
  }
  async function loadEarlier(){
    if(loadingPast)return;
    const first=older[0] || state.history[0];
    if(!first)return;
    loadingPast=true;
    try{
      const data=await api("history?before="+encodeURIComponent(first.cursor));
      if(!logged || tab!=="thread" || state.profile.target!==data.target)return;
      const feed=$("feed"),h=feed.scrollHeight,y=feed.scrollTop;
      pastEnd=data.history.length<16;
      older=data.history.concat(older);
      chat();
      feed.scrollTop=y+feed.scrollHeight-h;
    }catch(err){toast(err.response?err.message:"Не удалось загрузить историю.");}
    finally{loadingPast=false;}
  }
  function chat() {
    const p=state.profile;
    if(!state.history.length) {older=[];pastEnd=false;}
    const receipt=state.receipt, current=state.activity;
    const rebuild=changed("turns",[state.historyVersion || state.history,older.length,pastEnd,p.assistant]);
    const duration=current?.elapsed>=5 ? Math.floor(current.elapsed/5)*5 : 0;
    if(!changed("chat",[state.busy,current && {...current,elapsed:duration},pending?.id,receipt,state.waiting]) && !rebuild)return;
    const move=$("feed").scrollHeight-$("feed").clientHeight-$("feed").scrollTop < 75;
    // Preserve selection, horizontal table scroll and code blocks during live progress.
    if(rebuild || !$("threadTail")){
      const history=chatHistory(p);
      const tail=div("threadTail");
      tail.id="threadTail";
      $("thread").replaceChildren(...history,tail);
    }
    const nodes=[];
    chatProgress(nodes,current,receipt);
    if(!nodes.length && !state.history.length)nodes.push(empty("chat","Общий диалог","Здесь появятся сообщения с компьютера и телефона."));
    $("threadTail").replaceChildren(...nodes);
    if(move)requestAnimationFrame(scrollChat);
    requestAnimationFrame(showLatest);
  }
  function chatHistory(p){
    let day="";
    const nodes=[];
    if(!pastEnd && state.history.length>=16)nodes.push(button("chip earlier",loadEarlier,"Показать предыдущие сообщения"));
    for(const item of older.concat(state.history)) {
      if(item.day!==day) {
        day=item.day;
        nodes.push(div("day",format(day+"T12:00:00",{day:"numeric",month:"long"})));
      }
      const mine=item.completedJob?div("jobNotice",el("strong","","Задача завершена"),
        el("small","clamp",item.user)):div("bubble mine",item.user);
      if(item.inputs?.length)mine.append(...work.list(item.inputs,"inputs"));
      if(item.inputsUnavailable)mine.append(el("small","unavailable","Вложение доступно только на ПК."));
      nodes.push(mine);
      nodes.push(div("answer",div("message-label",p.assistant,el("small","",item.time),
        companion.speakButton(item.reply),work.copy(item.reply)),work.present(item.reply),...work.attachments(item)));
    }
    return nodes;
  }
  function chatProgress(nodes,current,receipt){
    const p=state.profile;
    const running=current && !state.history.some(item=>item.id===current.id);
    const queued=state.waiting || (pending?.afterId && pending.id!==current?.requestId ? pending : null);
    const active=pending && pending.id!==queued?.id && (!running || pending.id===current.requestId) ? pending : null;
    if(active || running) {
      const mine=div("bubble mine",active?.text || current.user);
      const names=active?.files?.length?active.files.map(f=>f.name):current?.inputNames || [];
      for(const name of names)mine.append(div("sendingFile",icon("file"),el("small","",name)));
      nodes.push(mine);
    }
    if(state.busy) {
      const label=div("message-label runningLabel",current?.tool || p.assistant+" отвечает…");
      const seconds=current?.elapsed || 0;
      if(seconds>=5 || current?.steps){
        const clock=Math.floor(seconds/60)+":"+String(seconds%60).padStart(2,"0");
        label.append(el("small","",clock+(current.steps?" · Шагов "+current.steps:"")));
      }
      nodes.push(label);
      if(running && current.reply)nodes.push(work.present(current.reply));
      if(running && current.files?.length)nodes.push(...work.attachments(current));
    } else if(active)nodes.push(div("small",receipt?.result==="sent"?"Передано в Эру на ПК":"Доставляю…"));
    if(queued){
      const wait=state.waiting?.id===queued.id;
      const files=queued.attachments || queued.files?.length || 0;
      const label=wait?"Следом за ответом":"Передаю уточнение…";
      const box=div("nextTurn",div("",el("small","",label+(files?" · Вложений "+files:"")),el("span","",queued.text)));
      if(wait)box.append(button("chip",()=>cancelWaiting(queued.id),pending?.id===queued.id?"В черновик":"Убрать"));
      nodes.push(box);
    }
  }
  function canSend() {return state && state.desktop && state.live;}
  function writer() {
    if(!logged || !state) return;
    const p=state.profile;
    const msg=$("message");
    // A missed heartbeat must never turn a chat message into a held task.
    if(!chosen && mode!=="chat" && !sending)mode="chat";
    const busy=(state.busy || !!pending) && mode==="chat";
    const loading=mode!=="holdNew" && modelPicker.loading();
    const unavailable=mode!=="holdNew" && (!canSend() || loading);
    const canStop=canSend() && !state.inCall && !!(state.stopId || pending?.id);
    const after=busy && state.afterId && !state.waiting && !state.inCall && !unavailable &&
      (!pending || pending.id===state.afterId) && msg.value.trim() ? state.afterId : "";
    $("follow").hidden=!after;
    $("follow").disabled=sending || !online || !!retry?.checking;
    $("follow").dataset.parent=after;
    const start=!!(online && state.live && !state.desktop && !state.starting && !pending && !sending && mode!=="holdNew");
    $("startHere").hidden=!start;
    $("writeStatus").classList.toggle("hasFollow",!!after || start);
    if($("mode").dataset.mode!==mode){
      $("mode").dataset.mode=mode;
      $("mode").replaceChildren(icon(modes[mode][2]),modes[mode][0],icon("chevron"));
      $("mode").setAttribute("aria-label","Как отправить · "+modes[mode][0]);
    }
    $("mode").disabled=sending;
    $("stop").hidden=!canStop;
    $("stop").disabled=sending || !online;
    $("send").hidden=!!(busy && canStop);
    $("send").disabled=!online || unavailable || busy || sending || !!retry?.checking || !msg.value.trim();
    $("send").setAttribute("aria-label", {chat:"Отправить",startNew:"Поставить в очередь",holdNew:"Отложить задачу"}[mode]);
    const note=sending?"Передаю на ПК…":
      retry?.checking?"Проверяю, принял ли ПК запрос…":
      loading?(tab==="home"?"":modelPicker.summary()):
      unavailable && !state.live?"На ПК выключены команды. Для черновика выбери «Отложить».":
      unavailable && state.starting?"Эра запускается на ПК. Сообщение остаётся здесь.":
      unavailable?"Жду связь с Эрой на ПК. Текст сохранён в поле ввода.":
      mode==="holdNew" && !canSend()?"Сохранится в «Задачах» без запуска":
      work.count() && !msg.value.trim()?"Напиши, что сделать с файлами":
      after?"Отправить после ответа?":
      busy && state.waiting?"При остановке уточнение не запустится.":
      busy?(state.busy?(tab==="thread"?"":p.assistant+" отвечает…"):"Жду подтверждения с ПК…"):
      mode==="holdNew"?"Запуск вручную из раздела «Задачи»":
      mode==="startNew" && state.paused?"Очередь на ПК приостановлена":
      p.remote?"На ПК выбрана внешняя модель API":mode==="startNew"?"Выполнится в фоне на ПК":"";
    if($("writerNote").textContent!==note)$("writerNote").textContent=note;
    $("writerNote").hidden=!note;
    if(changed("recovered",[recovered.length,recovered[0]?.label,sending]))recoveryPanel();
    msg.placeholder=mode!=="chat"?"Опиши задачу для ПК…":p.assistant==="Квазар"?"Напиши Квазару…":"Напиши Эре…";
    $("add").disabled=sending || work.count()>=6;
  }
  function select(m) {
    if(!canSend() && m==="startNew") return;
    if(m!==mode)retry=null;
    mode=m;
    chosen=true;
    closeSheet();
    writer();
    $("message").focus();
  }
  $("mode").onclick=()=>{
    const nodes=Object.keys(modes).map(m=>{
      const [name,desc,symbol]=modes[m];
      const b=row(symbol,name,desc,()=>select(m));
      b.disabled=!canSend() && m==="startNew";
      b.setAttribute("aria-pressed",String(m===mode));
      return b;
    });
    if(!canSend())nodes.unshift(el("small","","Для диалога и запуска задач открой Эру и разреши команды в окне телефона на ПК."));
    sheet("Как отправить",...nodes);
  };
  $("newTask").onclick=()=>{
    if(sending)return toast("Дождись завершения отправки.");
    const create=()=>{enter("home");select(canSend()?"startNew":"holdNew");};
    if($("message").value || work.count())confirmAction("Использовать черновик?",
      "В поле ввода уже есть текст или файлы. Можно продолжить с ними в режиме задачи.", "Продолжить",create);
    else create();
  };
  function resizeMessage(){
    const msg=$("message");
    if(!msg.value){msg.style.height="";return;}
    msg.style.height="auto";
    msg.style.height=Math.min(122,msg.scrollHeight+2)+"px";
  }
  $("message").oninput=()=>{
    retry=null;
    resizeMessage();writer();
  };
  $("add").onclick=()=>$("file").click();
  async function perform(action, values={}, files=[], id=uid()) {
    if(sending || !online) return null;
    const target=state.profile.target || "";
    const external=!!target && ["chat","startNew","release","answer","resume"].includes(action);
    if(external && !window.confirm("На ПК выбрана внешняя модель "+state.profile.model+
      ". Текст и материалы могут быть отправлены за пределы домашней сети. Продолжить?"))return null;
    const fields={id,action,target,confirmed:external,modelVersion:state.models?.version,...values};
    let body=fields;
    if(files.length) {
      body=new FormData();
      body.append("request",JSON.stringify(fields));
      for(const file of files)body.append("file",file);
    }
    sending=true;
    $("message").readOnly=true;
    writer();
    try {
      const result=await api("action",body);
      if(!logged) return null;
      // The task card itself shows these changes and remains readable on narrow displays.
      if(result.message && !["chat","model","hold","release","cancel","answer"].includes(action)) toast(result.message);
      return result;
    } catch(err) {
      if(err.response) toast(err.message);
      else if(retry?.id===id && logged){
        retry.checking=Date.now();
        status(false);
      }
      else {status(false);toast("Ответ потерян. Проверь историю перед повтором.");}
      return null;
    } finally {
      sending=false;
      $("message").readOnly=false;
      writer();
      sync(true);
    }
  }
  $("send").onclick=()=>sendMessage();
  $("follow").onclick=()=>{
    const parent=$("follow").dataset.parent;
    if(parent && parent===state.afterId && !$("follow").hidden)sendMessage(parent);
  };
  async function sendMessage(afterId){
    const text=$("message").value.trim();
    if(!text || sending || !online || retry?.checking || (!afterId && $("send").disabled))return;
    if (!retry || retry.mode!==mode) retry={mode,id:uid()};
    const op=retry;
    Object.assign(op,{here:navigation,last:state.history[state.history.length-1]?.id,
      target:state.profile.target,time:Date.now()});
    const result=await perform(mode,{text,afterId,stopId:mode==="chat" ? state.stopId : undefined},work.draft(),op.id);
    if(result && retry===op)acceptSubmission(result);
  }
  function checkSubmission(ack){
    if(!retry?.checking || sending)return;
    const elapsed=Date.now()-retry.checking;
    if(ack?.id===retry.id && ack.status==="accepted"){
      if(state.profile.target!==retry.target){
        retry=null;
        $("message").value="";
        work.clear();
        resizeMessage();writer();
        toast("ПК принял запрос в прежнем профиле. Чтобы увидеть ответ, вернись к нему.");
        return;
      }
      acceptSubmission(ack);
      toast("ПК подтвердил приём. Повторной отправки не было.");
    }else if(elapsed>=(ack?.status==="processing"?65000:4500)){
      // The unchanged draft keeps its original operation ID for a manual retry.
      retry.checking=0;
      writer();
      toast("Ответ ПК не получен. Проверь диалог или очередь. Текст остался в поле ввода.");
    }
  }
  function acceptSubmission(result){
    const {here,last,time,id:operation}=retry;
    const text=$("message").value.trim(), files=work.draft();
    retry=null;
    $("message").value="";
    work.clear();
    $("message").style.height="";
    $("message").blur();
    chosen=false;
    mode="chat";
    ui.pulse();
    const stay=here!==navigation || !$("mask").hidden;
    if(result.stopping){
      stopping=operation;
      if(result.message)toast(result.message);
    } else if(result.job && !stay) {
      filter="all";
      enter("tasks");
      enter("detail",result.job);
    } else if(!result.job) {
      pending={text,id:operation,last,time,files,afterId:result.afterId};
      if(!stay && tab!=="thread")enter("thread");
      else if(tab==="thread"){chat();if(!stay)scrollChat();}
      else toast("Сообщение передано в диалог");
    }
    writer();
  }
  async function cancelWaiting(stopId){
    if(state.waiting?.id!==stopId)return;
    const operation=uid();
    if(await perform("stop",{stopId,waitingOnly:true},[],operation))stopping=operation;
  }
  $("stop").onclick=async()=>{
    const stopId=state?.stopId || (pending?.afterId ? "" : pending?.id);
    const operation=uid();
    if(stopId && await perform("stop",{stopId},[],operation)){
      stopping=operation;
      if(pending?.id===stopId)pending=null;
      render();
    }
  };
  function queue() {
    if(!changed("queue",[state.jobs,filter,state.paused]))return;
    const filters={all:"Все",active:"В работе",held:"На паузе",done:"Готовые"};
    $("filters").replaceChildren(...Object.keys(filters).map(id=>{
      const b=button("",()=>{filter=id;queue();projects.refresh(filter,true);},filters[id]);
      b.setAttribute("aria-pressed",String(id===filter));
      return b;
    }));
    const cards=[];
    if(state.paused) cards.push(el("small","","Общая очередь приостановлена на ПК."));
    const waiting=j=>j.status==="waiting_user" && !j.cancel;
    const jobs=[...state.jobs.filter(waiting),...state.jobs.filter(j=>!waiting(j))];
    for(const j of jobs) {
      if(j.run)continue;
      if(filter==="held" && !j.held) continue;
      if(filter==="active" && (j.held || !["queued","running","waiting_user"].includes(j.status))) continue;
      if(filter==="done" && j.status!=="completed") continue;
      const b=button("card",()=>enter("detail",j.id),div("row between",
        el("span","pill "+j.status,j.label),el("small","",stamp(j.time))),el("h3","clamp",j.title));
      if(waiting(j))b.classList.add("attention");
      const line=waiting(j)?"Открыть вопрос":j.held?"Запуск вручную":
        j.queued && state.paused?"Ждёт возобновления очереди":j.progress;
      if(line)b.append(el("p","clamp",line));
      cards.push(b);
    }
    if(!cards.length && !jobs.some(j=>j.run)) cards.push(empty("checklist",filter==="all"?"Задач пока нет":"Здесь пока пусто",
      filter==="all"?"Нажми «Новая», чтобы передать поручение на компьютер.":"Выбери другой фильтр."));
    $("queue").replaceChildren(...cards);
  }
  function answerJob(j){
    if(!j.questionVersion)return toast("Обнови окно «Эра · Телефон» на ПК и открой задачу ещё раз.");
    const entry=responses.get(j.id) || {version:j.questionVersion,text:"",op:uid()};
    const answer=el("textarea");
    answer.placeholder="Твой ответ";
    answer.setAttribute("aria-label","Твой ответ");
    answer.rows=3;
    answer.maxLength=12000;
    answer.value=entry.text;
    const ok=button("primary",async()=>{
      if(!answer.value.trim() || sending || entry.locked || responses.get(j.id)!==entry)return;
      if(!online)return toast("Нет связи. Ответ пока сохранён на телефоне.");
      entry.locked=true;answer.readOnly=ok.disabled=true;
      const result=await perform("answer",{job:j.id,text:entry.text,questionVersion:entry.version},[],entry.op);
      entry.locked=false;
      if(responses.get(j.id)!==entry)return;
      if(result)responses.delete(j.id);
      const box=$("sheet").querySelector("textarea");
      if(!box || box.jobEntry!==entry)return;
      if(result)closeSheet();
      else{box.readOnly=false;box.submitAnswer.disabled=false;}
    },state.paused && j.scheduled?"Передать ответ в очередь":"Ответить и продолжить");
    answer.jobEntry=entry;
    answer.submitAnswer=ok;
    answer.readOnly=!!entry.locked;
    ok.disabled=!!entry.locked || !entry.text.trim();
    answer.oninput=()=>{
      entry.text=answer.value;
      entry.op=uid();
      ok.disabled=!entry.text.trim();
      if(entry.text)responses.set(j.id,entry);else responses.delete(j.id);
    };
    sheet("Ответ на вопрос",el("p","question",j.reply),answer,ok);
    answer.focus();
  }
  function drawJob(j) {
    if(!changed("job",[j,state.live,state.desktop,state.paused,state.models?.version]))return;
    const old=responses.get(j.id);
    if(old && (j.status!=="waiting_user" || j.questionVersion!==old.version || j.cancel)){
      responses.delete(j.id);
      const box=$("sheet").querySelector("textarea");
      if(box && box.jobEntry===old){
        box.readOnly=true;box.submitAnswer.disabled=true;
        box.submitAnswer.textContent="Вопрос уже закрыт";
        if(!old.locked)toast("Вопрос изменился. Текст можно скопировать.");
      }
    }
    const box=$("detail");
    const same=box.dataset.id===j.id;
    const showTitle=same && box.querySelector(".fullTitle");
    const showPlan=same && box.querySelector(".taskPlan[open]");
    const showFiles=same && box.querySelector(".moreOutputs[open]");
    const title=el("h2","prose",j.title);
    box.dataset.id=j.id;
    box.replaceChildren(div("row between",el("span","pill "+j.status,j.label),el("small","",stamp(j.time))),
      title);
    const meta=div("row between",el("small","",j.phone?"С телефона":"На компьютере"));
    if(j.title.length>110 || j.title.split("\n").length>3){
      const more=button("chip",()=>expand(!title.classList.contains("fullTitle")));
      function expand(open){
        title.classList.toggle("shortTitle",!open);
        title.classList.toggle("fullTitle",!!open);
        more.textContent=open?"Свернуть":"Вся задача";
        more.setAttribute("aria-expanded",String(!!open));
      }
      expand(showTitle);
      meta.append(more);
    }
    box.append(meta);
    for(const f of (j.inputs||[]))box.append(div("row taskInput",icon("file"),f.name));
    if(j.progress && j.status!=="waiting_user")box.append(div("card prose",j.progress));
    if(j.checkpoint)box.append(el("small","prose",j.checkpoint));
    if(j.queued && !j.held && state.paused)
      box.append(el("p","prose","Очередь на паузе. Задача запустится после её возобновления."));
    if(j.error)box.append(div("prose danger",j.error));
    if(j.filesError)box.append(el("p","","Не удалось получить список файлов."));
    if(j.files.length){
      box.append(div("caption","Файлы · "+j.files.length));
      const files=work.list(j.files,"files/"+j.id);
      box.append(...files.slice(0,3));
      if(files.length>3){
        const rest=el("details","moreOutputs",el("summary","","Остальные файлы · "+(files.length-3)),...files.slice(3));
        rest.open=!!showFiles;
        box.append(rest);
      }
    }
    if(j.plan?.length){
      const done=j.plan.filter(step=>step.done).length;
      const plan=el("details","taskPlan",el("summary","","План · "+done+" из "+j.plan.length));
      plan.open=!!showPlan;
      j.plan.forEach((step,i)=>plan.append(div(step.done?"step done":"step",
        el("span","",step.done?"✓":String(i+1)),el("p","prose",step.text))));
      box.append(plan);
    }
    if(j.reply)box.append(div("row between",div("caption",j.status==="waiting_user"?"Вопрос":"Результат"),companion.speakButton(j.reply),work.copy(j.reply)),work.present(j.reply,"prose"));
    const controls=div("controls");
    const act=action=>perform(action,{job:j.id});
    if(!j.project && state.live && !j.cancel) {
      if(j.status==="queued" && j.queued && j.held && canSend()) controls.append(button("primary",()=>act("release"),icon("play"),"В очередь на ПК"));
      if(j.status==="queued" && j.queued && !j.held) controls.append(button("action",()=>act("hold"),icon("pause"),"Отложить"));
      if(j.status==="waiting_user" && canSend() && (!state.paused || j.scheduled)){
        controls.append(button("primary",()=>answerJob(j),icon("chat"),"Ответить"));
      }
      if(j.resumeVersion && canSend()){
        const version=state.models?.version;
        controls.append(button("primary",()=>confirmAction("Продолжить задачу?",
          "Эра откроет ту же рабочую папку и сессию. Часть действий уже могла выполниться. Проверь файлы перед продолжением.",
          "В очередь",()=>perform("resume",{job:j.id,resumeVersion:j.resumeVersion,
            modelVersion:version,continueConfirmed:true})),icon("play"),"Продолжить задачу"));
      }
      if(["queued","running","waiting_user"].includes(j.status))
        controls.append(button("action danger",()=>confirmAction("Остановить задачу?",j.title.slice(0,120),
          "Остановить",()=>act("cancel")),"Остановить задачу"));
    }
    if(j.status==="waiting_user" && !j.project && !j.cancel && (state.paused || !canSend()))
      box.append(el("p","",!canSend()?"Чтобы ответить, открой Эру и разреши команды на ПК.":
        j.scheduled?"Очередь на паузе. Можно ответить сейчас. Эра продолжит после снятия паузы.":
        "Чтобы ответить, возобнови очередь на ПК."));
    if(j.held && !canSend()) box.append(el("p","","Задача на паузе. Для запуска открой Эру и разреши команды на ПК."));
    if(j.run)box.append(button("primary",()=>enter("project",j.run),icon("folder"),"Открыть проект"));
    box.append(controls);
  }
  async function loadResults() {
    if(fetching || !logged || !state)return;
    fetching=true;
    $("updateResults").classList.add("spinning");
    try {
      const data=await api("results");
      if(logged && state.profile.target===data.target)results=data.files;
    }catch{results=false;}
    finally{
      fetching=false;
      $("updateResults").classList.remove("spinning");
      if(logged && tab==="studio")studio();
    }
  }
  $("updateResults").onclick=()=>{if(studioMode==="results")loadResults();sync(true);};
  $("forgeTab").onclick=()=>{studioMode="forge";studio();refreshGallery();};
  $("resultsTab").onclick=()=>{studioMode="results";studio();loadResults();};
  function studio() {
    const isForge=studioMode==="forge";
    $("results").hidden=isForge;$("forge").hidden=!isForge;
    $("resultsTab").setAttribute("aria-pressed",String(!isForge));
    $("forgeTab").setAttribute("aria-pressed",String(isForge));
    if(!isForge){
      if(!changed("results",[results,state.history,state.jobs]))return;
      const box=$("results");
      const files=[],seen=new Set();
      for(const item of state.history.slice().reverse()){
        for(const f of item.files||[]){
          if(!seen.has(f.id)){files.push(...work.list([f]));seen.add(f.id);}
        }
        for(const f of item.jobFiles||[]){
          const key=item.job+"/"+f.id;
          if(!seen.has(key)){files.push(...work.list([f],"files/"+item.job));seen.add(key);}
        }
      }
      const saved=(results || []).filter(f=>!seen.has(f.id));
      const tasks=state.jobs.filter(j=>j.status==="completed").slice(0,6);
      box.replaceChildren();
      if(files.length)box.append(div("caption","Из диалога"),...files);
      if(saved.length)box.append(div("caption","Сданные работы"),...work.list(saved));
      if(results===null)box.append(el("p","","Загружаю работы…"));
      if(results===false)box.append(el("p","","Не удалось загрузить работы с ПК."),button("action",loadResults,icon("refresh"),"Повторить загрузку"));
      if(tasks.length)box.append(div("caption","Готовые задачи"),...tasks.map(j=>
        row("checklist",j.title,stamp(j.time),()=>enter("detail",j.id))));
      if(!box.childElementCount)box.append(empty("folder","Пока нет работ","Здесь появятся результаты из диалога и готовых задач."));
      return;
    }
    if(!changed("gallery",gallery))return;
    const box=$("forge");
    box.replaceChildren();
    if(!gallery || gallery.error || !gallery.images.length) {
      box.append(empty("image","Иллюстрации Forge",gallery && gallery.error?
        "Не удалось прочитать очередь. Обнови через несколько секунд.":"Готовые иллюстрации последней серии появятся здесь."));
      return;
    }
    const meter=el("progress");
    meter.max=Math.max(1,gallery.total);
    meter.value=gallery.images.length;
    const sum=el("strong","total",String(gallery.images.length),el("small",""," / "+gallery.total));
    box.append(div("card",div("row between",div("",el("h3","","Иллюстрации"),el("small","",gallery.active?
      "Forge · Идёт генерация":"Forge · Последняя серия")),sum),meter));
    const grid=div("grid");
    for(const img of gallery.images) {
      const b=button("tile",()=>enter("photo",img.id),photo(source(img.id),img.title),el("span","","№ "+img.number));
      b.setAttribute("aria-label","Иллюстрация "+img.number);
      grid.append(b);
    }
    box.append(div("caption","Сначала новые"),grid);
  }
  function fullPhoto() {
    const image=gallery && gallery.images && gallery.images.find(x=>x.id===detailId);
    if(!changed("photo",[detailId,image])) return;
    const box=$("photo");
    box.replaceChildren();
    if(!image) {box.append(el("p","","Иллюстрация недоступна."));return;}
    const cover=photo(source(image.id,"preview"),image.title);
    const frame=div("photoFrame",cover,div("small","Загружаю иллюстрацию…"));
    cover.onload=()=>frame.lastChild.hidden=true;
    cover.onerror=()=>frame.lastChild.textContent="Фотография недоступна. Обнови студию.";
    box.append(frame,el("h2","",image.title || "Иллюстрация "+image.number),
      el("p","","№ "+image.number+"  ·  "+image.w+" × "+image.h+"  ·  "+
        (image.w*image.h/1e6).toLocaleString("ru-RU",{maximumFractionDigits:1})+" Мп"),
      download(source(image.id,"original"),"Era-"+image.number+(image.ext || ".jpg"),"Сохранить оригинал"));
  }
  function askStartDesktop() {
    if(!online || !state?.live || state.desktop || state.starting)return;
    confirmAction("Открыть Эру на ПК?",
      "Запустится настольная Эра. Микрофон и голос на компьютере будут выключены. Могут загрузиться модель и очередь задач.",
      "Открыть",()=>perform("openDesktop",{confirmed:true}));
  }
  $("startHere").onclick=askStartDesktop;
  function startButton() {
    return button("primary startDesktop",askStartDesktop,icon("play"),"Открыть Эру на ПК");
  }
  const appCode=Number((navigator.userAgent.match(/EraAndroid\/(\d+)/)||[])[1] || 0);
  function updateCard(){
    if(appCode<4)return [];
    const box=div("card");
    box.id="androidBuild";
    const versionText="Эра "+appCode+".0";
    let request=0;
    async function check(){
      const own=++request;
      const again=button("chip",check,icon("refresh"),"Проверить");
      const header=div("row between",el("h3","",versionText),again);
      box.replaceChildren(header,el("small","","Проверяю версию на ПК…"));
      again.disabled=true;
      try{
        const {release:r}=await api("update");
        if(!logged || tab!=="computer" || !box.isConnected || own!==request)return;
        if(!r || !Number.isInteger(r.code) || !/^\d+\.\d+(\.\d+)?$/.test(r.name) ||
            !/^[a-f0-9]{63}$/.test(r.id) || r.sha256?.slice(0,63)!==r.id)
          throw Error();
        if(r.code<=appCode){
          box.replaceChildren(header,el("small","","Установлена актуальная версия"));
          return;
        }
        $("computer").insertBefore(box,$("metrics"));
        const link=el("a","download",icon("down"),"Обновить до "+r.name);
        link.href="/api/deliveries/"+r.id;
        link.onclick=event=>{
          if(companion.busy() || sending || call.active() || hasDraft()){
            event.preventDefault();
            return toast("Заверши запись, передачу и сохрани черновик перед обновлением.");
          }
          toast("После сохранения открой APK в приложении «Файлы».");
        };
        const size=(r.size/1024/1024).toLocaleString("ru-RU",{maximumFractionDigits:1});
        box.replaceChildren(header,el("small","","Личная сборка с твоего ПК · "+size+" МБ"),link,
          el("p","","Сохрани APK в «Загрузки», открой его и подтверди обновление. Удалять Эру не нужно."));
      }catch{
        if(own===request)box.replaceChildren(header,el("small","","Нет проверенной сборки на ПК или прервалась связь."));
      }finally{again.disabled=false;}
    }
    check();
    return [box];
  }
  function computer() {
    const p=state.profile;
    if(!changed("computer",[p,state.live,state.desktop,state.starting,state.paused,state.captures,state.handoff,network,canSwitch,online,
        state.models,modelPicker.summary(),!!pending])) return;
    const label=state.desktop?"Эра открыта на ПК":state.starting?"Эра запускается":"Эра закрыта на ПК";
    const note=state.live ? (state.desktop?"Доступны звук, диалог и запуск задач.":"Открой настольную Эру кнопкой ниже, чтобы начать диалог и запускать задачи."):
      "Для работы со звуком и запуска задач разреши команды в окне телефона на ПК.";
    const host=$("metrics") || div("");
    host.id="metrics";
    const checkKey=JSON.stringify([p.model,p.remote,sessionEpoch]);
    let check=$("installationReport");
    if(!check || check.dataset.key!==checkKey){
      check=window.eraCapabilities(div("card"),()=>api("capabilities",{}));
      check.id="installationReport";
      check.dataset.key=checkKey;
    }
    const access=div("card access",div("row between",el("h3","",label),
      el("span",online && state.live?"pill ok":"pill",!online?"Нет связи":state.live?"Подключено":"Просмотр")),
      el("p","",state.starting?"Жду связи с окном Эры. Экран обновится автоматически.":
        state.live && state.desktop?p.assistant+" · "+(state.paused?"Очередь на паузе":"Команды разрешены"):note),
      ...(state.live && !state.desktop && !state.starting?[startButton()]:[]),...networkButtons());
    $("computer").replaceChildren(div("row between",el("h1","","Настройки"),
      button("chip",()=>enter("display"),icon("eye"),"Экран ПК")),access,modelPicker.card(),textSetting(),handoff.card(),host,
      ...(state.live && online ? [check] : []),
      ...updateCard(),
      el("small","","Интерфейс с ПК · "+version.slice(0,8)),
      button("action danger",()=>confirmAction("Отключить телефон?","Для нового подключения через "+netName()+" понадобится подтверждение на ПК."+(hasDraft()?" Черновики на телефоне будут удалены.":""),"Отключить",signout),"Отключить телефон от Эры"));
  }
  document.addEventListener("visibilitychange",()=>{ if(!document.hidden)sync(true); });
  window.addEventListener("online",()=>sync(true));
  window.addEventListener("offline",()=>status(false));
  function tick() {
    const reconnecting=state?.starting || (tab==="thread" && state?.live && !state.desktop && mode!=="holdNew");
    const interval= !online ? 4200 : !logged || pending || modelPicker.loading() || reconnecting || state?.busy ? 800 : tab==="computer"?6500:3700;
    if(Date.now()-lastCheck>=interval) sync();
    setTimeout(tick,800);
  }
  const companion=window.setupCompanion({$,el,div,icon,button,api,toast,sheet,closeSheet,confirmAction,empty,
    download,enter,sync,stamp,uid,changed,row,current:()=>({state,logged,tab,id:detailId,online,talking:call.active()})});
  const handoff=window.setupHandoff({$,el,div,button,icon,api,sheet,closeSheet,toast,
    current:()=>({state,logged,online,tab,navigation}),
    refresh:()=>{delete previous.computer;if(logged && tab==="computer" && state)computer();},
    preview:file=>work.previewFile(file)});
  const work=window.setupWork({$,el,div,button,icon,photo,download,api,toast,sheet,closeSheet,enter,
    onDraft:()=>{retry=null;writer();},current:()=>({logged,sending,talking:call.active()})});
  const projects=window.setupProjects({$,el,div,icon,button,api,toast,work,sheet,closeSheet,uid,stamp,download,enter,sync,
    current:()=>({state,logged,tab,id:detailId,online,navigation})});
  const call=window.setupTalk({$,ui,icon,companion,sync,confirmAction,work,button,div,sheet,closeSheet,enter,current:()=>({state,logged,tab,online})});
  const modelPicker=window.setupModelPicker({$,el,div,icon,button,uid,sheet,closeSheet,toast,perform,render,
    current:()=>({state,online,waiting:!!(sending || pending)})});
  $("openTalk").onclick=()=>enter("talk");
  tick();
})();
