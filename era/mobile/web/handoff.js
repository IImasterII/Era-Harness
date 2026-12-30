(() => {
  "use strict";
  window.setupHandoff = ({$,el,div,button,icon,api,sheet,closeSheet,toast,current,refresh,preview}) => {
    const gallery = /\bEraGallery\/1\b/.test(navigator.userAgent);
    const mobile = /\bEraAndroid\/\d+\b/.test(navigator.userAgent);
    const image = /\.(?:jpe?g|png|webp|gif|bmp|heic|heif|avif)$/i;
    let since=0, pending="", timer=0, watchdog=0, failedAt=0, capturing=false;
    const handled = new Set(), next = new Map();

    function pump(){
      clearTimeout(timer);
      const {logged,state,online}=current();
      if(!gallery || !logged || !online || !state?.live || !since || document.hidden)return;
      if(pending)return;
      const now=Date.now();
      for(const turn of state.history||[]) {
        if(turn.unfinished)continue;
        for(const f of turn.files||[]) {
          if(!/^[a-f0-9]{32}$/.test(f.id) || !image.test(f.name) || !(f.galleryAt>=since)
             || handled.has(f.id) || next.get(f.id)>now || f.size>32*1024*1024 ||
             f.kind==="screen" || f.kind==="browser") continue;
          pending=f.id;
          // Regular state polling must not cancel the timeout of an active
          // native request. A missing callback must not block all later images.
          const id=f.id;
          watchdog=setTimeout(()=>{
            if(pending!==id)return;
            next.set(id,Date.now()+60000);
            pending="";
            pump();
          },95000);
          location.href="/native/gallery/auto/"+f.id;
          return;
        }
      }
    }

    if(gallery)window.addEventListener("era-gallery",event=>{
      const info=event.detail || {};
      if(!Number.isSafeInteger(info.since) || info.since<0)return;
      since=info.since;
      if(!since)clear();
      if(info.status==="ready" || info.status==="setting") {
        refresh();
        if(info.status==="setting")toast(since?"Новые картинки будут в альбоме «Эра».":"Автосохранение выключено.");
      }
      if(info.id && info.status==="saved") {
        handled.add(info.id);
        next.delete(info.id);
      }
      if(info.id && pending===info.id) {
        pending="";
        clearTimeout(watchdog);
        if(info.status==="busy")next.set(info.id,Date.now()+3000);
        if(info.status==="failed") {
          next.set(info.id,Date.now()+180000);
          if(Date.now()-failedAt>60000)toast("Автосохранение не удалось. Оригинал доступен в сообщении.");
          failedAt=Date.now();
        }
      }
      if(!pending)timer=setTimeout(pump,400);
    });

    async function snapshot(){
      const before=current();
      if(capturing || !before.state?.captures?.allowed || !before.online)return;
      capturing=true;
      const b=$("takeDesktopShot");
      if(b){b.disabled=true;b.textContent="Получаю снимок…";}
      try {
        const data=await api("display",{action:"snapshot"});
        if(!data.file?.id)throw new Error("Нет снимка.");
        if(current().logged && current().tab===before.tab && current().navigation===before.navigation)
          preview(data.file);
      } catch(err) {toast(err.response?err.message:"Не удалось получить снимок. Проверь связь с ПК.");}
      finally {
        capturing=false;
        if(b?.isConnected){b.disabled=false;b.replaceChildren(icon("camera"),"Снимок ПК");}
      }
    }

    function setting(title,help,value,fn,disabled=false) {
      const control=button("handoffSetting",fn,
        div("copy",el("strong","",title),el("small","",help)),div("handoffSwitch"));
      control.setAttribute("role","switch");
      control.setAttribute("aria-checked",String(value));
      control.setAttribute("aria-label",title);
      control.disabled=disabled;
      return control;
    }

    function card() {
      const {state,online}=current();
      const enabled=!!(state.live && !state.profile.remote && state.captures?.allowed);
      const on=enabled && !!state.captures?.automatic;
      const shot=button("chip",snapshot,icon("camera"),"Снимок ПК");
      shot.id="takeDesktopShot";
      shot.disabled=!online || capturing;
      const box=div("card handoff",div("row between",el("h3","","Снимки и файлы"),...(enabled?[shot]:[])));
      if(state.handoff?.label)box.append(el("small","captureHelp",
        "Метка "+state.handoff.label+(state.handoff.recipient?" · Получатель с ПК":"")));
      if(enabled){
        const change=async()=>{
          toggle.disabled=true;
          try{
            await api("display",{action:"automatic",enabled:!on});
            if(current().state?.captures)current().state.captures.automatic=!on;
            refresh();
            toast(on?"Только по запросу.":"При ошибке или подтверждении снимок появится в диалоге.");
          }catch(err){toast(err.response?err.message:"Проверь соединение с ПК.");}
          finally{toggle.disabled=false;}
        };
        const toggle=setting("Важные моменты","Снимок окна при подтверждении или ошибке. Может содержать личные данные.",
          on, change, !online);
        box.append(toggle);
      } else {
        box.append(el("small","captureHelp",state.profile.remote ?
          "Для снимков ПК выбери локальную модель." : state.live ?
          "В окне «Эра · Телефон» на компьютере открой «Получатель» и отметь «Снимки ПК» рядом с этой меткой." :
          "Для снимков сначала разреши команды в окне «Эра · Телефон» на компьютере."));
      }
      if(gallery)box.append(setting("Картинки в галерею",
        "Новые изображения из ответов этому телефону до 32 МБ. Снимки экрана сохраняются вручную.",
        !!since,()=>{location.href="/native/gallery/"+(since?"off":"on");}));
      else if(mobile)box.append(el("small","captureHelp",
        "Для сохранения в галерею нужны приложение Эра 10 и Android 10 или новее. Файлы можно сохранить через выбор папки."));
      return box;
    }

    function action(url,name,text,folder=false) {
      const save=gallery && !folder && image.test(name) && /^\/api\/(?:deliveries|inputs|photos|files)\//.test(url);
      const a=el("a","download",icon(save?"image":folder?"folder":"down"),save && text?"Сохранить в галерею":text);
      a.href=save?"/native/gallery/save"+url:url+"#"+encodeURIComponent(name);
      if(save){a.dataset.gallery="1";a.title="Сохранить в галерею";}
      return a;
    }

    function clear(){
      clearTimeout(timer);
      clearTimeout(watchdog);
      pending="";next.clear();handled.clear();
    }
    return {action,card,clear,pump,snapshot};
  };
})();
