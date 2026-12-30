(() => {
  "use strict";
  window.setupTalk = function({$,ui,icon,companion,sync,confirmAction,current,work,button,div,sheet,closeSheet,enter}) {
    const app = Number((navigator.userAgent.match(/EraAndroid\/(\d+)/)||[])[1] || 0);
    const phases = {
      permission:"Доступ к микрофону",connect:"Соединяюсь",warming:"Готовлю голос",
      ready:"Слушаю",hearing:"Слышу тебя",recognizing:"Распознаю",thinking:"Думаю",
      answer:"Готовлю озвучку",speaking:"Говорю",interrupt:"Останавливаю"
    };
    let session=null, issue="", pending=null, endedId="", background=false, continued=false;
    // Keep the call bar outside the scrolling transcript, even while a file is open.
    $("feed").after($("callControls"));
    const nativeCapable=app>=5;
    if(nativeCapable){
      try {background=localStorage.getItem("era-locked")==="1";} catch {}
      $("lockCall").onclick=()=>{
        if(session)return;
        background=!background;
        try {localStorage.setItem("era-locked",background?"1":"0");} catch {}
        render();
      };
    }
    const still=call=>session===call;
    const active=()=>!!session;
    const route=name=>{location.href="/native/"+name;};
    function send(call,action) {
      if(still(call) && call.ws?.readyState===WebSocket.OPEN)
        call.ws.send(JSON.stringify({action,turn:call.turn}));
    }
    function reason() {
      const {logged,state,online}=current();
      if(!logged || !state || !online)return "Проверь соединение с компьютером.";
      if(app && app<3)return "Обнови Эру в разделе «ПК», чтобы говорить с телефона.";
      if(!state.desktop)return state.live?"Открой Эру кнопкой на главном экране.":"Открой обычную Эру на компьютере.";
      if(state.models?.phase==="loading")return "Дождись загрузки модели на ПК.";
      if(!state.talk)return "Перезапусти настольную Эру, чтобы подключить голос.";
      if(!state.live)return "В окне «Эра · Телефон» на ПК нажми «Разрешить команды».";
      if(state.busy)return continued?"ПК продолжает работу. Для отмены нажми «Стоп» в диалоге.":
        "Эра ещё отвечает. Начать можно после завершения.";
      if(companion.busy())return "Сначала заверши запись или закрой плеер.";
      return "";
    }
    function signal(c,level,zeroMs=0){
      if(!still(c) || c.muted || !c.started)return;
      const db=20*Math.log10(Math.max(1e-6,level/5));
      $("micMeter").value=Math.round(100*Math.max(0,Math.min(1,(db+76)/58)));
      const missing=zeroMs>=2000;
      const label=missing?"Нет звука с микрофона":"Микрофон";
      if($("micLabel").textContent!==label){
        $("micLabel").textContent=label;
        $("micSignal").dataset.issue=String(missing);
      }
      ui.level?.(level);
    }
    function guidance(c) {
      // Android keeps the last hint across ready events, including after a mute.
      if(c.phase==="interrupt")return "Останавливаю ответ. Разговор останется открыт.";
      if(c.note && !(c.muted && c.note==="Остановлено. Можешь говорить."))return c.note;
      if(c.phase==="permission")return "Разреши Эре использовать микрофон.";
      if(c.phase==="warming")return "При первом запуске это займёт несколько секунд.";
      if(!c.started)return "Подключаюсь к Эре на компьютере…";
      if(c.phase==="thinking"){
        const mic=c.muted?"Микрофон выключен. Ответ прозвучит вслух. ":"";
        return mic+(c.background?"«Прервать» отменит запрос. После отбоя ПК продолжит работу.":
          "«Прервать» отменит запрос. «Завершить» также отключит звонок.");
      }
      if(c.muted)return c.phase==="ready"?"Включи микрофон, чтобы задать следующий вопрос.":
        "Микрофон выключен. Озвучка включена.";
      if(c.phase==="hearing")return "После фразы сделай короткую паузу.";
      if(c.phase==="recognizing")return "Дождись текста вопроса, прежде чем выключить микрофон.";
      if(c.phase==="ready")return c.background?"Можно заблокировать экран. Микрофон включён.":"Можно говорить без нажатий.";
      return "Скажи «стоп» или нажми «Прервать».";
    }
    function render() {
      const {state,tab}=current();
      if(tab!=="talk" || !state)return;
      const c=session;
      if(c && (!state.live || !state.desktop || c.target!==state.profile.target))
        return end("Изменилось подключение к Эре. Начни разговор заново.");
      $("talkName").textContent=state.profile.assistant+"  ·  "+state.profile.model;
      $("lockCall").hidden=!nativeCapable || !!c;
      if(!c && nativeCapable){
        $("lockCall").setAttribute("aria-checked",String(background));
        $("lockHint").textContent=background?
          "Микрофон останется включён. Управление в уведомлении.":
          "Если свернуть Эру или заблокировать экран, разговор завершится.";
      }
      $("callBegin").hidden=!!c;
      $("callControls").hidden=!c;
      $("micSignal").hidden=!c?.started || c.muted || !["ready","hearing"].includes(c.phase);
      if($("micSignal").hidden){
        $("micMeter").value=0;
        $("micLabel").textContent="Микрофон";
        $("micSignal").dataset.issue="false";
      }
      if(!c){
        const why=reason();
        const title=issue?"Разговор завершён":"Голосовой режим";
        if($("talkPhase").textContent!==title)$("talkPhase").textContent=title;
        const note=continued && why?why:[issue,why].filter(Boolean).join(" ");
        $("talkNote").textContent=note || (state.profile.remote?
          "Распознанные фразы будут отправляться выбранному API. Звук обрабатывается на ПК.":
          background?"Начни разговор и дождись «Слушаю». После этого экран можно заблокировать.":
          "Дождись «Слушаю» и задай вопрос. После паузы Эра отправит фразу в диалог и ответит вслух.");
        $("callBegin").disabled=!!why;
        ui.state("idle");
        return;
      }
      const muted=c.muted && ["ready","hearing"].includes(c.phase);
      const canStop=c.started && !["ready","interrupt"].includes(c.phase);
      const phase=muted?"Микрофон выключен":phases[c.phase];
      if($("talkPhase").textContent!==phase)$("talkPhase").textContent=phase;
      $("talkNote").textContent=guidance(c);
      $("callMute").disabled=!c.started;
      $("callBreak").disabled=!canStop;
      $("callBreak").setAttribute("aria-label",c.phase==="thinking"?"Прервать запрос":"Прервать ответ или фразу");
      const mic=$("callMute");
      if(!mic.firstChild || mic.getAttribute("aria-pressed")!==String(!!c.muted)){
        const glyph=$("mic").querySelector("svg").cloneNode(true);
        if(c.muted){
          const slash=document.createElementNS(glyph.namespaceURI,"path");
          slash.setAttribute("d","M3 3L21 21");
          glyph.append(slash);
        }
        mic.setAttribute("aria-pressed",String(!!c.muted));
        mic.setAttribute("aria-label",c.muted?"Включить микрофон":"Выключить микрофон");
        mic.replaceChildren(glyph,c.muted?"Включить":"Микрофон");
      }
      ui.state(muted?"idle":["ready","hearing"].includes(c.phase)?"listening":c.phase==="speaking"?"speaking":"thinking");
    }
    function end(message="",notify=true,keepWorking=false) {
      const c=session;
      if(!c)return;
      session=null;
      if($("sheet")?.querySelector(".leaveCall"))closeSheet();
      issue=message;
      continued=keepWorking;
      clearTimeout(c.deadline);
      c.audio?.close();
      c.ws?.close();
      if(c.native){
        pending=null;
        endedId=c.id || endedId;
        if(notify)route("background/end");
        ui.level?.(0);
      } else if(app>=3 && notify)route("talk/end");
      $("feed").scrollTop=0;
      render();results();
      sync(true);
    }
    let delivery="", last="", full="", preview="";
    const exchange=$("exchange");
    function showContinuation(){
      const more=exchange.scrollHeight-exchange.scrollTop-exchange.clientHeight>2;
      exchange.classList.toggle("moreText",more);
    }
    exchange.addEventListener("scroll",showContinuation,{passive:true});
    const textSize=new ResizeObserver(showContinuation);
    for(const node of [exchange,$("talkUser"),$("talkReply")])textSize.observe(node);
    function transcript(visible) {
      $("welcome").classList.toggle("withExchange",visible);
      $("exchange").hidden=!visible;
      if(visible){
        $("feed").scrollTop=0;
        $("exchange").scrollTop=0;
      }
    }
    function resetOutput(){
      delivery=last=full=preview="";
      exchange.classList.remove("hasAnswer");
      $("talkOutput").hidden=true;
      $("talkOutput").replaceChildren();
    }
    function results(){
      if(!work || $("exchange").hidden)return;
      const {state}=current();
      if(!state)return;
      const item=delivery && state.history.find(t=>t.id===delivery);
      const activity=state.activity;
      if(!full && session?.phase==="thinking" && !activity?.requestId && activity?.user===$("talkUser").textContent){
        const value=activity.reply || activity.tool || "";
        if(preview!==value){
          preview=value;
          $("talkReply").replaceChildren(activity.reply?work.present(value):value);
        }
      }
      if(!full && !item && active())return;
      const key=JSON.stringify([delivery,item?.id,item?.files,item?.filesUnavailable,active(),state.live]);
      if(last===key)return;
      last=key;
      const reply=item?.reply || full;
      const box=$("talkOutput");
      const chat=()=>button("chip",()=>enter("thread"),icon("chat"),"Диалог");
      if(!reply && !item){
        $("talkReply").textContent="";
        box.replaceChildren(chat());
        box.hidden=false;
        return;
      }
      exchange.classList.add("hasAnswer");
      $("talkReply").replaceChildren(work.present(reply));
      const pane=$("exchange");
      if($("talkUser").offsetHeight>pane.clientHeight*.55 && pane.scrollTop===0){
        pane.scrollTop=Math.max(0,$("talkReply").getBoundingClientRect().top-pane.getBoundingClientRect().top-15);
      }
      const show=()=>sheet("Ответ",work.present(reply,"prose document talkDocument"),work.copy(reply));
      const tools=div("row between",button("chip",show,icon("book"),"Весь ответ"),work.copy(reply));
      if(!active())tools.append(chat());
      else if(item?.files?.length){
        const jump=()=>box.querySelector(".output")?.scrollIntoView({block:"start"});
        tools.insertBefore(button("chip",jump,icon("file"),"Файлы · "+item.files.length),tools.lastChild);
      }
      const replay=!active() && reply && state.live ? [companion.speakButton(reply)] : [];
      box.replaceChildren(tools,...replay,...(item?work.attachments(item):[]));
      box.hidden=false;
    }
    function restore(){
      const d=pending, {state,logged,tab}=current();
      if(!d || !logged || !state)return;
      pending=null;
      if(session && !session.native)return;
      if(!d.active){
        if(!session)return;
        if(!session.id && d.state!=="error")return;
        if(d.id && session.id && session.id!==d.id)return;
        return end(d.message || "Разговор завершён. Ответы останутся в диалоге.",false);
      }
      if(!d.id || d.id===endedId || (session?.id && session.id!==d.id))return;
      if(!session){
        background=d.background!==false;
        session={native:true,background,id:d.id,target:d.target,turn:0,phase:"connect"};
        issue="";
        if(tab!=="talk")enter("talk");
      }
      const c=session;
      if(!c || d.turn<c.turn || d.target!==c.target)return;
      if(c.deadline){clearTimeout(c.deadline);c.deadline=null;}
      c.id=d.id;
      const phase=d.state==="connecting"?"connect":d.state;
      if(!phases[phase])return;
      const changed=c.turn!==d.turn || c.phase!==phase || c.muted!==d.muted ||
        c.note!==d.message || c.started!==d.started;
      if(c.phase!==phase && phase==="hearing")ui.pulse();
      Object.assign(c,{turn:d.turn,phase,muted:d.muted,note:d.message,started:d.started});
      if(d.user && (d.user!==c.user || (c.exchangeTurn!==d.turn && phase==="thinking") ||
                    d.reply!==full || d.delivery!==delivery)){
        c.user=d.user;
        c.exchangeTurn=d.turn;
        resetOutput();
        transcript(true);
        $("talkUser").textContent=d.user;
        full=d.reply || "";
        delivery=d.delivery || "";
        $("talkReply").textContent=full;
        if(full){results();sync(true);}
      }
      if(changed)render();
      signal(c,d.level || 0,d.micZeroMs || 0);
    }
    if(nativeCapable)window.addEventListener("era-background",e=>{
      if(!e.detail)return;
      pending=e.detail;
      restore();
    });
    function leave(){
      pending=null;
      if(work)resetOutput();
      end();
      continued=false;
      issue="";
      transcript(false);
      $("talkUser").textContent=$("talkReply").textContent="";
    }
    function handle(c,payload){
      if(!still(c))return;
      if(typeof payload!=="string"){
        if(c.phase!=="speaking" || payload.byteLength<=8)return;
        const head=new DataView(payload);
        if(head.getUint32(0,true)===c.turn)c.audio.play(payload.slice(8),head.getUint32(4,true));
        return;
      }
      const {event,turn,message,text,delivery:outputId}=JSON.parse(payload);
      if(event==="error")return end(message);
      if(c.phase==="interrupt" && event!=="stopped")return;
      if(turn<c.turn)return;
      c.turn=turn;
      if(event==="finish"){c.audio.finish();return;}
      if(event==="stopped" || event==="hint"){
        c.audio.flush();
        c.note=message || "Остановлено. Можешь говорить.";
        c.phase="ready";
      } else if(phases[event]){
        if(event!=="ready")c.note="";
        if(event==="ready"){
          c.started=true;
          clearTimeout(c.deadline);
        }
        if(event==="hearing")ui.pulse();
        if(event==="thinking"){
          if(work)resetOutput();
          transcript(true);
          $("talkUser").textContent=text;
          $("talkReply").textContent="";
        }
        if(event==="answer"){
          delivery=outputId || "";
          full=text;
          $("talkReply").textContent=text;
          $("exchange").scrollTop=0;
          if(work){results();sync(true);}
        }
        c.phase=event;
      }
      render();
    }
    async function connect(c) {
      if(!still(c) || c.phase!=="permission")return;
      c.phase="connect";
      render();
      try{
        await c.audio.open();
        if(!still(c))return;
        if(document.hidden)return end();
        const ws=c.ws=new WebSocket("wss://"+location.host+"/api/talk");
        ws.binaryType="arraybuffer";
        ws.onopen=()=>{
          if(still(c))ws.send(JSON.stringify({action:"start",target:c.target,confirmed:c.confirmed}));
        };
        ws.onmessage=e=>{
          try{handle(c,e.data);}
          catch{if(still(c))end("Ошибка звукового потока. Начни снова.");}
        };
        ws.onerror=ws.onclose=()=>{if(still(c))end("Связь прервалась. Проверь сеть и разрешение команд на ПК.");};
      }catch(e){if(still(c))end(e.message);}
    }
    function begin(target,confirmed){
      if(active() || reason() || current().state.profile.target!==target)return render();
      const c=session={native:app>=6 || (nativeCapable && background),background,phase:"permission",turn:0,muted:false,started:false,target,confirmed};
      issue="";
      continued=false;
      if(work)resetOutput();
      transcript(false);
      $("feed").scrollTop=0;
      $("toast").hidden=true;
      render();
      try{
        if(c.native){
          c.deadline=setTimeout(()=>{if(still(c))end("Проверь разрешения микрофона и уведомлений Эры.");},120000);
          route((background?"background/start":"foreground/start")+(confirmed && target?"/"+target:""));
          return;
        }
        c.audio=window.createLiveAudio({
          send:buf=>{
            if(still(c) && c.started && !c.muted && !document.hidden && c.ws.readyState===WebSocket.OPEN){
              if(c.ws.bufferedAmount>64000)return end("Слабая связь с ПК. Попробуй снова.");
              c.ws.send(buf);
            }
          },
          level:(value,zeroMs)=>signal(c,value,zeroMs),
          error:msg=>{if(still(c))end(msg);},
          drained:()=>send(c,"drained")
        });
        c.deadline=setTimeout(()=>{if(still(c))end("Голос долго не отвечает. Проверь Эру на ПК.");},130000);
        if(app>=3)route("talk");
        else connect(c);
      }catch(e){end(e.message);}
    }
    $("callBegin").onclick=()=>{
      const {target,remote,model}=current().state.profile;
      if(remote)confirmAction("Начать разговор через API?", "До завершения разговора распознанный текст каждой фразы будет автоматически отправляться провайдеру модели "+model+".", "Начать",()=>begin(target,true));
      else begin(target,false);
    };
    $("callEnd").onclick=()=>{
      const keepWorking=session?.background && session.phase==="thinking";
      end(keepWorking?"Микрофон отключён. Результат проверь в диалоге.":
        "Микрофон отключён. Переписка осталась в диалоге.",true,keepWorking);
    };
    $("callMute").onclick=()=>{
      const c=session;
      if(!c || !c.started)return;
      if(c.native)return route(c.muted?"background/resume":"background/mute");
      c.muted=!c.muted;
      c.audio.mute(c.muted);
      c.note="";
      if(c.phase==="hearing")c.phase="ready";
      send(c,c.muted?"mute":"resume");
      render();
    };
    $("callBreak").onclick=()=>{
      const c=session;
      if(!c || !c.started || $("callBreak").disabled)return;
      if(c.native)return route("background/stop");
      c.phase="interrupt";
      c.audio.flush();
      send(c,"stop");
      render();
    };
    window.addEventListener("era-talk",e=>{
      if(!session || session.native || app<3 || !e.detail)return;
      if(e.detail.state==="ready")connect(session);
      else end(e.detail.message || "Микрофон отключён.",false);
    });
    window.addEventListener("pagehide",()=>{if(!session?.native)end();});
    window.addEventListener("offline",()=>{if(!session?.native)end("Нет связи с ПК.");});
    document.addEventListener("visibilitychange",()=>{
      if(document.hidden && session && !session.native && !(app>=3 && session.phase==="permission"))end();
    });
    return {active,leave,render,results,restore};
  };
})();
