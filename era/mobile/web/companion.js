(() => {
  "use strict";
  window.setupCompanion=function({$,el,div,icon,button,api,toast,sheet,closeSheet,confirmAction,empty,
                                download,enter,sync,stamp,uid,changed,row,current}) {
    const native = Number((navigator.userAgent.match(/EraAndroid\/(\d+)/)||[])[1]||0)>=2;
    const route=op=>{location.href="/native/"+op;};
    const label=(s=0)=> {
      const n=Math.max(0,Math.floor(s||0));
      return (n>=3600? Math.floor(n/3600)+":":"")+[Math.floor(n/60)%60,n%60].map(x=>("0"+x).slice(-2)).join(":");
    };
    const path=(id,part)=>"/api/audio/"+id+"/"+part;
    const status={saved:"На ПК",running:"Обработка",ready:"Готово",failed:"Ошибка",stopped:"Остановлено"};
    const kind=item=>item.kind==="lecture"?"Лекция":"Диктовка";
    const title=item=>item.title || kind(item)+" · "+stamp(item.created);
    const audio=el("audio","a-player");
    audio.setAttribute("aria-label","Озвучка ответа");
    audio.controls=true;
    audio.preload="metadata";
    let rec={state:"idle"}, lastNative="", wasLogged=false, transfer=false, pollBusy=false;
    let fetchTime=0, loading=false, saving=false, selected=null, dictId="", readyDraft=null, startingDict="";
    let recordState={};
    const library="Записи и конспекты на ПК видны всем привязанным телефонам.";
    let talk=[], soundId="", reading=false, epoch=0, lastReply=null, lastProfile=null, auto=false;
    let screenUrl="", frameId="", screenBusy=false, point=null, zoom=1, screenState="", liveTimer=0;
    let lastStats=0, querying=false, frameTime=0;
    let validUntil=0, expiryTimer=0, screenSending=false;
    const err=e=>toast(e && e.response?e.message:"Проверь подключение к компьютеру.");
    const command=(type,params)=>api("audio/action",{action:type,...params});
    const active=()=>["preparing","recording","uploading"].includes(rec.state);
    const canRun=()=>!!current().state?.live && current().online!==false;
    const permission=()=>current().online===false?"Нет связи с ПК. Проверь подключение.":
      "Для распознавания и озвучки нажми «Разрешить команды» в окне «Эра · Телефон» на ПК.";
    const occupied=()=>active() || transfer || !!dictId || !!startingDict || !!current().talking;
    const playingRecord=()=>$("recordPlayer") && !$("recordPlayer").paused;
    function guardPlay(player) {
      if(active() || current().talking){
        player.pause();
        toast("Сначала заверши запись или разговор.");
      }else if(player===audio) $("recordPlayer")?.pause();
      else if(reading || !audio.paused) mute();
    }
    audio.onplay=()=>guardPlay(audio);
    audio.onerror=()=>{if(soundId && audio.error)toast("Телефон не смог воспроизвести ответ. Проверь связь и повтори озвучку.");};
    function mute(cancel=true) {
      ++epoch;
      if(cancel && soundId && reading) command("cancel",{id:soundId}).catch(()=>{});
      talk=[];soundId="";reading=false;
      audio.pause();audio.removeAttribute("src");audio.load();
      $("audioDock").hidden=true;
      $("audioDock").replaceChildren();
    }
    function dock(...nodes) {
      $("audioDock").replaceChildren(...nodes,button("round",()=>mute(),icon("close")));
      $("audioDock").lastChild.setAttribute("aria-label","Закрыть плеер");
      $("audioDock").hidden=false;
    }
    function speakButton(text) {
      const b=button("readVoice",()=>speak(text),icon("volume"),"Озвучить");
      b.hidden=!text;
      return b;
    }
    async function speak(text) {
      if(!canRun())return toast(permission());
      if(occupied())return toast("Дождись завершения записи, разговора или обработки звука.");
      if(reading)return toast("Уже готовлю озвучку. Для смены текста закрой плеер.");
      $("recordPlayer")?.pause();
      mute();
      let rest=String(text).trim();
      while(rest.length>8000) {
        const cut=rest.slice(0,7950);
        const split=Math.max(cut.lastIndexOf(". "),cut.lastIndexOf("\n"),cut.lastIndexOf("! "),cut.lastIndexOf("? "));
        const n=split>2000?split+1:Math.max(4000,cut.lastIndexOf(" "));
        talk.push(rest.slice(0,n));
        rest=rest.slice(n).trim();
      }
      if(rest) talk.push(rest);
      if(talk.length) await nextVoice();
    }
    async function nextVoice() {
      const run=epoch;
      soundId="";
      reading=true;
      dock(div("audioMessage","Синтез речи на ПК…"));
      try {
        const res=await command("tts",{text:talk.shift()});
        if(run!==epoch){command("cancel",{id:res.id}).catch(()=>{});return;}
        soundId=res.id;
        watch();
      } catch(e){if(run===epoch){mute(false);err(e);}}
    }
    audio.onended=()=>{if(soundId && talk.length)nextVoice();};
    async function watch() {
      if (pollBusy || !current().logged || (!reading && !dictId))return;
      pollBusy=true;
      try {
        if(reading && soundId) {
          const id=soundId;
          const info=await api("audio/"+id+"/info");
          if(id!==soundId)return;
          if(info.status==="ready"){
            reading=false;
            dock(audio);
            audio.src=path(id,"voice");
            audio.play().catch(()=>{if(id===soundId)toast("Нажми воспроизведение, чтобы слушать.");});
          } else if(info.status!=="running") {
            mute(false);toast(info.error||"Озвучка остановлена.");
          } else if($("audioDock").firstChild) {
            $("audioDock").firstChild.textContent="Синтез на ПК · "+info.progress+" %";
          }
        }
        if(dictId) {
          const id=dictId;
          const info=await api("audio/"+id+"/info");
          if(id!==dictId || !current().logged)return;
          if(info.status==="ready"){
            dictId="";
            readyDraft=info.result && info.result.text;
            if(!readyDraft){drawDock();toast("Не удалось разобрать речь. Запись сохранена в разделе «Звук».");}
            else if(["home","thread"].includes(current().tab)) insertWords();
            else drawDock();
          } else if(info.status!=="running"){
            dictId="";drawDock();toast(info.error||"Обработка остановлена.");
          }
        }
      } catch(e){if(e.response && current().logged){dictId="";mute(false);drawDock();err(e);}}
      finally {pollBusy=false;}
    }
    function insertWords(words=readyDraft){
      if(!words)return;
      const msg=$("message");
      const next=msg.value+(/\S$/.test(msg.value)?" ":"")+words;
      if(msg.readOnly || next.length>msg.maxLength){
        drawDock();
        toast(msg.readOnly?"Идёт отправка. Вставь текст после её завершения.":
          "В поле не хватает места. Сократи черновик или скопируй часть текста из раздела «Звук».");
        return;
      }
      if(!["home","thread"].includes(current().tab))enter("home");
      msg.value=next;
      if(words===readyDraft)readyDraft=null;
      msg.oninput();drawDock();
      msg.scrollTop=msg.scrollHeight;
      toast("Текст готов. Проверь перед отправкой.");
    }
    function drawDock() {
      const box=$("recDock");
      box.hidden=false;
      let nodes=[];
      if(rec.state==="recording"){
        nodes=[div("audioMessage","●  "+kind(rec)+"   "+label(rec.seconds)+(rec.kind==="dictate"?" / 03:00":"")),
          button("stop",()=>route("stop"),"Остановить")];
      } else if(rec.state==="preparing" || rec.state==="uploading" || transfer) {
        nodes=[div("audioMessage",rec.state==="preparing"?"Сохраняю на телефоне…":"Передаю на компьютер…")];
      } else if(rec.state==="saved") {
        nodes=[div("audioMessage","На телефоне · "+label(rec.seconds)),current().logged
          ?button("chip",manageRecording,"Сохранить")
          :button("chip",()=>route("export"),"Сохранить копию")];
      } else if(startingDict){
        nodes=[div("audioMessage","Запускаю распознавание…")];
      } else if(dictId) {
        nodes=[div("audioMessage","Распознаю речь на ПК…"),button("stop",()=>command("cancel",{id:dictId}).catch(err),"Стоп")];
      } else if(readyDraft) {
        const hide=button("round",()=>{readyDraft=null;drawDock();toast("Запись и текст остались в разделе «Звук».");},icon("close"));
        hide.setAttribute("aria-label","Скрыть диктовку и оставить её в разделе «Звук»");
        nodes=[div("audioMessage","Диктовка готова"),button("chip",()=>insertWords(),"Вставить"),hide];
      }
      // Android sends the elapsed time repeatedly. Keep the stop button under the finger.
      if(rec.state==="recording" && box.dataset.recording===rec.id && box.firstChild)
        box.firstChild.textContent=nodes[0].textContent;
      else box.replaceChildren(...nodes);
      box.dataset.recording=rec.state==="recording"?rec.id:"";
      if(!nodes.length)box.hidden=true;
      $("mic").disabled=active() || transfer || !!dictId || !!startingDict;
      $("mic").setAttribute("aria-label",rec.state==="saved"?"Открыть запись на телефоне":"Диктовка до трёх минут");
      if(current().logged && current().tab==="audio")recordingPanel();
    }
    function manageRecording(){
      const actions=[];
      if(rec.canUpload)actions.push(button("primary",()=>{closeSheet();route("upload");},icon("launch"),"Передать на ПК"));
      actions.push(button("action",()=>{closeSheet();route("export");},"Сохранить копию на телефоне"));
      actions.push(button("action danger",()=>{closeSheet();route("discard");},"Удалить с телефона"));
      sheet("Запись на телефоне",el("small","",rec.message || "После подтверждения приёма на ПК временная копия телефона очищается. Сохрани отдельный файл, если он нужен."),
        el("small","",library),...actions);
    }
    async function uploaded(id,k) {
      if(!current().logged || !/^[a-f0-9]{32}$/.test(id))return;
      fetchTime=0;
      if(k==="dictate" && canRun()) {
        startingDict=id;drawDock();
        try {
          await command("transcribe",{id});
          if(startingDict===id && current().logged)dictId=id;
        }catch(e){
          if(startingDict===id && current().logged){err(e);enter("record",id);}
        }finally{
          if(startingDict===id){startingDict="";drawDock();watch();}
        }
      } else {
        enter("record",id);
        toast("Оригинал сохранён на компьютере.");
      }
    }
    window.addEventListener("era-audio",e=>{
      if(!native || !e.detail)return;
      rec=e.detail;drawDock();
      if(!current().logged)return;
      if(rec.state==="uploaded" && lastNative!==rec.id){
        lastNative=rec.id;
        if(sessionStorage.getItem("era-delivered")!==lastNative) {
          sessionStorage.setItem("era-delivered",lastNative);
          uploaded(lastNative,rec.kind);
        }
      } else if(rec.state==="error" && rec.message)toast(rec.message);
    });
    function recordNow(k) {
      if(rec.state==="saved") return manageRecording();
      if(occupied())return toast("Сначала заверши текущую запись или разговор.");
      if(k==="dictate" && readyDraft)return toast("Сначала вставь или скрой готовую диктовку.");
      if(!native) return sheet("Диктовка из файла",
          el("p","","Микрофон доступен в актуальном приложении Эры для Android. Можно выбрать аудиофайл с диктовкой до 3 минут и 24 МБ."),
          el("small","",library),
          button("primary",()=>{closeSheet();pick(k);},"Выбрать запись"));
      const start=()=>{mute();$("recordPlayer")?.pause();closeSheet();$("toast").hidden=true;route("record/"+k);};
      if(k==="lecture")sheet("Запись лекции",
        el("p","","Предупреди участников и получи согласие на запись. Микрофон продолжит работать при выключенном экране до трёх часов. Остановить запись можно из уведомления."),
        el("small","",library),
        button("primary",start,"Начать запись"));
      else if(!canRun())sheet("Диктовка без распознавания",el("p","",permission()+" Пока можно записать голос и расшифровать его позже в разделе «Звук»."),
        button("primary",start,"Записать голос"));
      else start();
    }
    $("mic").onclick=()=>recordNow("dictate");
    function pick(k="lecture") {
      const input=el("input");
      input.type="file";
      input.accept="audio/*,.m4a,.wav,.mp3,.flac,.ogg,.webm";
      input.onchange=async()=>{
        const f=input.files[0];
        if(!f || occupied() || !current().logged)return;
        const ext=f.name.split(".").pop().toLowerCase();
        const mime={mp3:"mpeg",m4a:"mp4",wav:"wav",flac:"flac",ogg:"ogg",webm:"webm"}[ext];
        if(f.size<64)return toast("Файл пуст или слишком короткий. Выбери другую запись.");
        if(!mime || f.size>(k==="dictate"?24:160)*1024*1024)return toast("Подходит M4A, MP3, WAV, FLAC, OGG или WebM до "+(k==="dictate"?24:160)+" МБ.");
        const id=uid();
        transfer=true;drawDock();
        try {
          const res=await fetch("/api/audio/upload/"+k+"/"+id,{method:"POST",body:f,credentials:"same-origin",
            headers:{"Content-Type":"audio/"+mime,"X-Era":"mobile"},redirect:"error"});
          const result=await res.json();
          if(!res.ok || result.id!==id) toast(result.error||"Не удалось загрузить файл.");
          else await uploaded(id,k);
        } catch {toast("Файл не передан. Проверь соединение.");}
        finally {transfer=false;drawDock();}
      };
      input.click();
    }
    function recordingPanel(){
      const box=$("audio");
      if(!changed("mic",[rec.state,auto,canRun(),native,occupied(),current().online]))return;
      const list=$("recordList") || div("stack");
      if(!list.id){list.id="recordList";list.append(el("small","","Загружаю записи…"));}
      const wave=div("wave");
      wave.setAttribute("aria-hidden","true");
      for(let i=0;i<42;i++) wave.append(el("i"));
      const main=button("primary",()=>recordNow("lecture"),icon("audio"),
        rec.state==="saved"?"Открыть запись на телефоне":rec.state==="recording"?"Идёт запись":"Записать лекцию");
      const choose=button(native?"action":"primary",()=>pick(),icon("folder"),"Выбрать аудиофайл");
      main.disabled=!!occupied();
      choose.disabled=!!occupied() || current().online===false;
      const toggle=button("item",()=>{
        auto=!auto;sessionStorage.setItem("era-autovoice",auto?"1":"0");recordingPanel();
        $("autoVoice").focus({preventScroll:true});
      },div("square",icon(auto?"volume":"mute")),div("copy",el("strong","","Читать новые ответы"),
        el("small","",auto?(canRun()?"До выхода из Эры":"Приостановлено"):"Озвучка по кнопке")),
        el("span","pill "+(auto?"ok":""),auto?"Вкл":"Выкл"));
      toggle.id="autoVoice";toggle.setAttribute("role","switch");
      toggle.setAttribute("aria-checked",String(auto));toggle.disabled=!canRun() && !auto;
      box.replaceChildren(el("h1","","Записи и голос"),
        div("soundHero",wave,el("h2","",native?"Лекции и встречи":"Расшифровка аудио"),
          el("p","",native?"До трёх часов записи, даже без связи. Компьютер распознает речь и разделит голоса.":"Выбери запись до 3 часов и 160 МБ. Микрофон доступен в приложении Эры для Android."),
          ...(native?[main]:[]),choose,el("small","archiveWarning",library)),
        ...(!canRun()?[el("small","audioNotice",permission())]:[]),toggle,
        div("caption","Сохранено на ПК"),list);
    }
    async function runRecord(id,action,data={}) {
      if(saving)return;
      saving=true;
      const field=document.querySelector(".audioName");
      try {
        await command(action,{id,...data});
        if(field?.isConnected)closeSheet();
        if(!current().logged)return;
        if(action==="transcribe")toast("Распознавание началось на ПК.");
        if(action==="notes")toast("Конспект готовится на ПК.");
        if(action==="rename")toast("Изменения сохранены.");
        fetchTime=0;refreshSound();
      } catch(e){err(e);}
      finally{saving=false;}
    }
    function rename(item,n) {
      const field=el("input","audioName");
      field.type="text";field.maxLength=n?48:120;
      field.value=n?item.labels[n]||"":item.title||"";
      field.placeholder=n?"Имя участника":"Название записи";
      field.setAttribute("aria-label",field.placeholder);
      const save=button("primary",()=>runRecord(item.id,"rename",
        n?{speaker:n,name:field.value}:{title:field.value}),"Сохранить");
      field.onkeydown=e=>{if(e.key==="Enter" && !e.isComposing)save.click();};
      sheet(n?"Голос "+n:"Название записи",field,save);
      field.focus();
    }
    function recordDetail(item){
      const box=$("record"),id=item.id;
      const old=$("recordPlayer"),player=old && old.dataset.id===id?old:el("audio","a-player");
      if(!player.id) {
        player.id="recordPlayer";player.dataset.id=id;player.controls=true;player.preload="metadata";
        player.setAttribute("aria-label","Оригинал записи");
        player.onplay=()=>guardPlay(player);
        player.onerror=()=>{if(player.isConnected)toast("Запись не открылась в плеере. Сохрани оригинал и открой его на телефоне.");};
        player.src=path(id,"play");
      }
      const editable=canRun() && item.status!=="running";
      const top=div("row between",el("small","",kind(item)+" · "+label(item.seconds)));
      if(editable)top.append(button("chip",()=>rename(item),icon("pen"),"Название"));
      const head=div("noteBody",top,el("h2","",title(item)));
      const list=[],options=[];
      const original=download(path(id,"original"),"Era-"+id.slice(0,8)+"."+item.file.split(".").pop(),"Оригинал");
      if(!item.ready)list.push(original);
      if(item.status==="running"){
        const meter=el("progress");meter.max=100;meter.value=item.progress||0;
        meter.setAttribute("aria-label","Ход распознавания");
        list.push(div("card",el("h3","","Распознавание · "+meter.value+" %"),meter,
          el("p","small","Можно свернуть приложение. Оставь окно телефона открытым на ПК."),
          ...(item.canCancel?[button("action",()=>runRecord(id,"cancel"),"Остановить")]:[])));
      } else {
        if(item.error)list.push(el("small","danger",item.error));
        if(canRun() && item.notes?.status!=="running"){
          const go=speakers=>{
            const execute=()=>runRecord(id,"transcribe",{speakers});
            if(item.ready)confirmAction("Обработать повторно?","Новая расшифровка заменит текст, подписи голосов и конспект. Сохрани важное перед повтором.","Продолжить",execute);
            else execute();
          };
          const controls=item.ready?options:list;
          if(item.kind==="lecture")controls.push(button("primary",()=>go(true),icon("audio"),item.ready?"Разделить голоса заново":"Расшифровать по голосам"));
          controls.push(button("action",()=>go(false),item.ready?"Повторить без разделения":"Только текст"));
        }else if(!canRun())list.push(el("small","audioNotice",permission()));
      }
      const result=item.result;
      if(Array.isArray(result?.segments)) {
        const files=div("row exportLinks",original,download(path(id,"text"),"Era-"+id.slice(0,8)+".txt","Текст"),download(path(id,"srt"),"Era-"+id.slice(0,8)+".srt","Субтитры"));
        const extras=[files];
        if(item.warning)extras.push(el("small","",item.warning));
        const speakers=Array.from(new Set(result.segments.map(s=>s.speaker).filter(Boolean)));
        if(speakers.length){
          extras.push(div("caption",editable?"Нажми, чтобы назвать голос":"Участники"),div("cast",...speakers.map(n=>editable?
            button("chip",()=>rename(item,n),item.labels[n]||"Голос "+n):el("span","chip",item.labels[n]||"Голос "+n))));
        }
        if(item.kind==="lecture"){
          const fold=el("details","recordTools",el("summary","","Файлы и голоса"),div("noteBody",...extras));
          fold.open=!!recordState.tools;
          fold.ontoggle=()=>{if(fold.isConnected)recordState.tools=fold.open;};
          list.push(fold);
        }else list.push(...extras);
        if(item.kind==="dictate" && result.text)list.push(button("chip",()=>insertWords(result.text),"Вставить в черновик"));
        const seek=offset=>{
          audio.pause();
          player.currentTime=offset;
          player.play().catch(e=>{
            if(player.isConnected && e.name!=="AbortError")toast("Нажми на плеер записи.");
          });
        };
        list.push(window.eraLecture(item,{el,div,button,icon,label,download,seek,runRecord,speakButton,
          editable,state:recordState}));
        if(options.length)list.push(el("details","repeatAudio",el("summary","","Повторить распознавание"),div("noteBody",...options)));
      }
      const body=div("recordBody",...list);
      if(old===player){
        old.previousElementSibling.replaceWith(head);
        old.nextElementSibling.replaceWith(body);
      }else box.replaceChildren(head,player,body);
    }
    async function refreshSound(){
      const {logged,tab,id}=current();
      if(!logged || loading || !["record","audio"].includes(tab))return;
      loading=true;fetchTime=Date.now();
      try{
        if(tab==="audio") {
          recordingPanel();
          const data=await api("audio");
          if(!current().logged || current().tab!==tab)return;
          const box=$("recordList");
          if(!changed("recordList",data.items) && !box.querySelector(".action"))return;
          box.replaceChildren();
          for(const item of data.items) {
            const note=[kind(item),label(item.seconds),item.notes?.status==="running"?"Готовлю конспект":status[item.status]||"",item.speakers?item.speakers+" гол.":""].filter(Boolean).join(" · ");
            box.append(row(item.kind==="lecture"?"book":"audio",title(item),note,()=>enter("record",item.id)));
          }
          if(!box.childElementCount)box.append(el("p","small","Здесь появятся лекции и диктовки после передачи на ПК."));
        } else {
          if(!$("record").firstChild)$("record").append(el("small","","Загружаю запись…"));
          const prior=selected?.id===id?selected:null;
          const query=prior?.revision && prior?.result?"?known="+prior.revision+"&textVersion="+prior.textVersion:"";
          const item=await api("audio/"+id+"/info"+query);
          if(!current().logged || current().tab!==tab || current().id!==id)return;
          if(item.unchanged)return;
          if(!item.result && prior?.textVersion===item.textVersion && prior?.result)item.result=prior.result;
          selected=item;
          if(changed("selectedAudio",[item.id,item.revision,canRun()]) || !$("recordPlayer"))recordDetail(item);
        }
      }catch(e){
        if(current().logged && current().tab===tab && current().id===id){
          const target=tab==="audio"?$("recordList"):$("record");
          if(target && !target.querySelector(".item,audio,.action")){
            target.replaceChildren(el("small","",e.response?e.message:"Не удалось получить записи с ПК."),
              button("action",refreshSound,icon("refresh"),"Попробовать снова"));
          }
        }
      }finally{
        loading=false;
        if(!fetchTime && current().logged)refreshSound();
      }
    }
    function screenDrop(){
      clearTimeout(liveTimer);
      clearTimeout(expiryTimer);
      validUntil=0;
      if(screenUrl)URL.revokeObjectURL(screenUrl);
      point=screenUrl=frameId=screenState=null;
      $("display").replaceChildren();
    }
    function updateMouse(){
      clearTimeout(expiryTimer);
      if(screenState!=="mouse" || !$("shotTime"))return;
      const left=Math.ceil((validUntil-performance.now())/1000);
      if(left<=0 || !frameId){
        point=null;frameId="";
        $("target").hidden=true;
        $("shotTime").textContent=screenBusy?"Получаю снимок…":screenSending?"Выполняю…":"Снимок устарел. Нажми «Обновить».";
      }else{
        $("shotTime").textContent=(point?"Выбери действие":"Коснись снимка")+" · "+left+" с";
        expiryTimer=setTimeout(updateMouse,Math.min(1000,Math.max(1,validUntil-performance.now())));
      }
      for(const b of document.querySelectorAll(".mouseKeys button"))b.disabled=!point || !frameId;
    }
    async function screenAction(action){
      if(screenSending || !current().logged || current().tab!=="display")return;
      const command={action};
      if(!["end","ask"].includes(action)){
        updateMouse();
        if(!point || !frameId || screenBusy)return;
        Object.assign(command,point,{frame:frameId});
        frameId="";
      }
      screenSending=true;updateMouse();
      const control=$("screenControl");
      control.disabled=true;
      try {
        const response=await api("display",command);
        if(!current().logged)return;
        if(action==="end" || action==="ask") {
          if(current().state)current().state.display=response;
          if(current().tab==="display")screenPanel();
          sync(true);
        } else {
          point=null;
          clearTimeout(liveTimer);
          liveTimer=setTimeout(frame,500);
        }
      } catch(e){
        err(e);
        if(action!=="ask")sync(true);
        if(command.frame)liveTimer=setTimeout(frame,500);
      } finally{
        screenSending=false;
        control.disabled=false;
      }
    }
    async function frame() {
      const shot=$("shot");
      if(document.hidden || screenBusy || current().tab!=="display" || !shot)return;
      if(screenSending){liveTimer=setTimeout(frame,550);return;}
      clearTimeout(liveTimer);
      const delay=frameTime+530-Date.now();
      if(delay>0){liveTimer=setTimeout(frame,Math.min(delay,530));return;}
      screenBusy=true;
      const start=performance.now(),controller=new AbortController();
      const timeout=setTimeout(()=>controller.abort(),10000);
      frameId="";updateMouse();
      $("refreshShot").disabled=true;
      try{
        const resp=await fetch("/api/display",{credentials:"same-origin",cache:"no-store",redirect:"error",signal:controller.signal});
        frameTime=Date.now();
        if(shot!==$("shot"))return;
        if(!resp.ok){const issue=await resp.json();if(shot===$("shot"))$("shotTime").textContent=issue.error;sync(true);return;}
        const blob=await resp.blob();
        if(document.hidden || !current().logged || current().tab!=="display" || shot!==$("shot"))return;
        if(screenUrl)URL.revokeObjectURL(screenUrl);
        screenUrl=URL.createObjectURL(blob);
        shot.src=screenUrl;
        if(shot.decode)await shot.decode();
        if(shot!==$("shot"))return;
        frameId=resp.headers.get("X-Frame");
        $("target").hidden=true;point=null;
        if(screenState==="mouse"){
          // The PC's five-second limit starts before capture, not when the image arrives.
          validUntil=start+5000;
          if(validUntil<=performance.now())frameId="";
        }else $("shotTime").textContent="Снимок · "+new Date().toLocaleTimeString("ru-RU");
      }catch{
        if(shot===$("shot"))$("shotTime").textContent="Нет снимка. Повтори обновление.";
      }finally{
        clearTimeout(timeout);
        screenBusy=false;
        if(shot===$("shot")){
          $("refreshShot").disabled=false;
          if(frameId || $("shotTime").textContent==="Получаю снимок…")updateMouse();
        }
        if(!document.hidden && $("shot") && current().tab==="display"){
          if(shot!==$("shot"))liveTimer=setTimeout(frame,550);
          else if(screenState==="view")liveTimer=setTimeout(frame,1750);
        }
      }
    }
    function screenPanel(){
      const {state}=current(),grant=state.display||{},mode=grant.mode||"";
      const update=changed("screen",[mode,grant.code,state.live]);
      if(document.hidden || (screenState===mode && !update))return;
      screenDrop();screenState=mode;
      const box=$("display");
      const control=button(mode && mode!=="pending"?"action danger":mode?"action":"primary",
        ()=>screenAction(mode?"end":"ask"),mode==="pending"?"Отмена":mode?"Завершить показ":"Запросить доступ");
      control.id="screenControl";
      if(!mode || mode==="pending"){
        box.append(empty("eye",mode?"Сверь код на ПК":"Экран компьютера",mode?
          "Подтверди просмотр или управление мышью в окне «Эра · Телефон».":"Для показа основного монитора нужно отдельное подтверждение на компьютере. Сеанс длится до 10 минут."));
        if(mode)box.append(div("pin",grant.code),el("small","screenHint","Запрос действует 90 секунд."),control);
        else if(state.live)box.append(control);
        else box.append(el("small","","Сначала разреши команды в окне телефона на ПК."));
        return;
      }
      const img=el("img");img.id="shot";img.alt="Основной монитор";
      const dot=el("i");dot.id="target";dot.hidden=true;
      const view=div("shotFrame",img,dot);
      const pane=div("shotPane",view);
      const info=el("small","","Получаю снимок…");info.id="shotTime";
      zoom=1;
      const toggle=button("chip",()=>{
        zoom=zoom===1?2:zoom===2?3:1;
        view.style.width=zoom*100+"%";toggle.textContent="×"+zoom;
        toggle.setAttribute("aria-label","Масштаб "+zoom+"×. Изменить");
      },"×1");
      toggle.setAttribute("aria-label","Масштаб 1×. Изменить");
      const refresh=button("chip",frame,icon("refresh"),"Обновить");
      refresh.id="refreshShot";
      box.append(div("row between screenTools",info,toggle,refresh),pane);
      if(mode==="mouse"){
        img.onclick=e=>{
          updateMouse();
          if(!frameId || screenBusy || screenSending)return toast("Обнови снимок и снова выбери точку.");
          const r=img.getBoundingClientRect();
          if(!r.width || !r.height)return;
          point={x:(e.clientX-r.left)/r.width,y:(e.clientY-r.top)/r.height};
          dot.style.left=point.x*100+"%";dot.style.top=point.y*100+"%";dot.hidden=false;
          updateMouse();
        };
        box.append(el("small","","Коснись нужной точки и выбери действие. На это есть 5 секунд с момента снимка."),
          div("mouseKeys",...["click","double","up","down"].map((a,i)=>button("action",()=>screenAction(a),["Клик","Двойной клик","Прокрутить ↑","Прокрутить ↓"][i]))));
        updateMouse();
      }else box.append(el("small","","Просмотр без управления. Снимок обновляется примерно каждые две секунды."));
      box.append(control);
      frame();
    }
    async function stats(){
      if(querying || !$("metrics"))return;
      querying=true;lastStats=Date.now();
      const box=$("metrics");
      if(!box.firstChild)window.eraMonitor(box,null);
      try {
        const info=await api("metrics");
        if(current().logged && current().tab==="computer" && box===$("metrics"))window.eraMonitor(box,info);
      }catch {if(box.isConnected)window.eraMonitor(box,{error:true});}
      finally {querying=false;}
    }
    function leave(oldPage,newPage) {
      if(oldPage==="record"){
        const player=$("recordPlayer");
        if(player)player.pause();
        selected=null;recordState={};$("record").replaceChildren();
      }
      if(oldPage==="display")screenDrop();
      if(newPage==="computer")lastStats=0;
      fetchTime=0;
    }
    function clear(){
      mute(false);screenDrop();
      wasLogged=auto=false;
      sessionStorage.removeItem("era-autovoice");
      lastProfile=lastReply=readyDraft=selected=null;dictId=startingDict="";
      recordState={};
      for(const id of ["audio","record"])$(id).replaceChildren();
      drawDock();
    }
    function render(){
      const {logged,tab,state}=current();
      if(!logged || !state)return;
      if(!wasLogged){
        wasLogged=true;
        auto=sessionStorage.getItem("era-autovoice")==="1";
        if(native)route("status");
      }
      const last=state.history[state.history.length-1];
      const key=last?(last.id || JSON.stringify(last)):"";
      const profile=JSON.stringify([state.profile.target,state.profile.model]);
      if(tab!=="talk" && auto && profile===lastProfile && lastReply!==null && last && key!==lastReply && canRun() && !occupied() && !playingRecord() && !document.hidden && !reading && audio.paused) {
        speak(last.reply);
      }
      lastReply=key;lastProfile=profile;
      if(tab==="audio")recordingPanel();
      if(tab==="record" && selected && changed("selectedAudio",[selected.id,selected.revision,canRun()]))recordDetail(selected);
      if(tab==="display")screenPanel();
      if(tab==="computer" && Date.now()-lastStats>=4500)stats();
      if(["audio","record"].includes(tab) && Date.now()-fetchTime>=3000)refreshSound();
    }
    if(native)window.addEventListener("pageshow",()=>{if(wasLogged)route("status");});
    document.addEventListener("visibilitychange",()=>{
      if(document.hidden && current().tab==="display")screenDrop();
      if(!document.hidden){lastStats=fetchTime=0;watch();if(current().tab==="display")sync(true);}
    });
    setInterval(()=>{
      const {logged,tab}=current();
      if(!logged || document.hidden)return;
      watch();
      if(tab==="computer" && Date.now()-lastStats>=5000)stats();
      if(tab==="display" && screenState==="pending")sync();
      if(tab==="audio" || (tab==="record" && (!selected || selected.status==="running" || selected.notes?.status==="running"))) {
        if(Date.now()-fetchTime>=(tab==="record"?1200:6200))refreshSound();
      }
    },950);
    return {render,clear,leave,speakButton,busy:()=>active()||transfer||!!startingDict||!!dictId||reading||!audio.paused||!!playingRecord()};
  };
})();
