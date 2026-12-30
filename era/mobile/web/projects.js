(() => {
  "use strict";
  window.setupProjects = ({$,el,div,icon,button,api,toast,work,sheet,closeSheet,uid,stamp,download,enter,sync,current}) => {
    const list=$("projectList"), page=$("project");
    const movies=/\.(mp4|mov|webm)$/i, sound=/\.(mp3|m4a|aac|wav|ogg|flac|opus)$/i;
    const pendingKey="era-project-receipt";
    const labels={pause:"Пауза между этапами",resume:"Продолжить",stop:"Остановить проект",
      redo:"Запросить правку",accept:"Принять версию",answer:"Ответить",
      note:"Добавить заметку",recover:"Продолжить с места остановки",retry_acceptance:"Повторить проверку"};
    let signature="",busy=false,checking=false,filter="all",revision="",seen=0,serial=0,inflight=0;
    let draft=null,pending=null,view=null,selection=null,clock=0,player=null,listed=[],lastTarget=null;
    let lightweight=null;
    try {
      const saved=JSON.parse(sessionStorage.getItem(pendingKey)||"null");
      if(saved && /^[0-9a-f]{32}$/.test(saved.id) && /^run_[0-9a-f]{16}$/.test(saved.run))pending=saved;
    } catch {}
    function stopMedia(){
      if(!player)return;
      if(Number.isFinite(player.currentTime))clock=player.currentTime;
      player.pause();player.removeAttribute("src");player.load();player=null;
    }
    function leave(){
      stopMedia();clock=0;signature="";view=null;selection=null;draft=null;seen=0;serial++;
      page.replaceChildren();
    }
    function clear(){
      leave();listed=[];revision="";lastTarget=null;pending=null;busy=false;lightweight=null;
      try{sessionStorage.removeItem(pendingKey);}catch{}
      list.replaceChildren();list.hidden=true;
    }
    const at=n=>Math.max(0,n||0).toFixed(2);
    const time=n=>{
      const cs=Math.round(Math.max(0,n||0)*100);
      return Math.floor(cs/6000)+":"+String(Math.floor(cs/100)%60).padStart(2,"0")+"."+String(cs%100).padStart(2,"0");
    };
    const stageName=p=>"Этап "+Math.min(p.position+1,p.count)+" из "+p.count;
    const onPage=p=>current().logged && current().tab==="project" && p.id===current().id;
    function tag(p){
      const needs=p.state==="review" || p.status==="waiting_user";
      return el("span","pill "+(needs?"review":p.state==="done"?"completed":p.status),p.label);
    }
    function progress(p){
      const line=div("projectMeter");
      line.setAttribute("aria-label",stageName(p));
      for(let i=0;i<p.count;i++)line.append(el("span",i<p.position?"met":i===p.position?"now":""));
      return line;
    }
    function drawList(){
      const rows=listed.filter(p=>filter==="held"?p.paused:
        filter==="active"?!p.paused && !["done","stopped"].includes(p.state):
        filter==="done"?p.state==="done":true);
      if(!rows.length){
        list.replaceChildren();list.hidden=true;
        if(!$("queue").childElementCount){
          list.append(el("p","projectHint","Здесь пока нет проектов или задач."));list.hidden=false;
        }
        return;
      }
      list.hidden=false;
      list.replaceChildren(div("row between",el("h2","","Проекты"),el("small","",String(rows.length))));
      for(const p of rows){
        const card=button("card projectCard",()=>enter("project",p.id),
          div("row between",tag(p),el("small","",stamp(p.updated))),el("h3","clamp",p.title),
          el("p","clamp",p.task),progress(p),div("row between",el("small","",stageName(p)),icon("chevron")));
        if(p.progress && !p.paused)card.append(el("small","projectNow",p.progress));
        if(p.state==="review" || p.status==="waiting_user")card.classList.add("attention");
        list.append(card);
      }
      if($("queue").childElementCount)list.append(el("h2","jobsTitle","Отдельные задачи"));
    }
    function remember(op){
      pending=op;
      try{
        if(op)sessionStorage.setItem(pendingKey,JSON.stringify({id:op.id,run:op.run}));
        else sessionStorage.removeItem(pendingKey);
      }catch{}
    }
    function accepted(result){
      if(draft?.op===pending?.id && draft?.submit?.isConnected)closeSheet();
      remember(null);draft=null;signature="";revision="";busy=false;
      if(current().logged){
        toast(result.message);sync(true);
      }
    }
    async function recover(){
      if(!pending || checking || busy || !current().logged || !current().online)return;
      checking=true;
      const op=pending;
      try{
        const data=await api("project-receipts/"+op.id);
        if(pending===op && data.receipt){accepted(data.receipt);refresh(filter,true);}
      }catch{}finally{checking=false;}
    }
    async function send(fields){
      if(busy || !current().logged)return;
      if(!current().online)return toast("Нет связи с компьютером.");
      if(pending && pending.id!==fields.id)return toast("Сначала проверь статус предыдущего действия.");
      busy=true;remember(fields);
      page.querySelectorAll(".projectControls button").forEach(b=>b.disabled=true);
      try{
        const result=await api("project-action",fields);
        if(pending!==fields)return;
        accepted(result);
      }catch(e){
        if(pending!==fields)return;
        if(e.response){remember(null);toast(e.message);}
        else {
          if(draft?.op===fields.id && draft.submit.isConnected)closeSheet();
          toast("Проверяю, получил ли ПК команду. Повторно она не отправится.");
        }
        signature="";revision="";
      }finally{
        busy=false;
        if(current().logged){refresh(filter,true);recover();}
      }
    }
    function pendingPanel(){
      const op=pending;
      const panel=div("card stack",el("strong","","Жду подтверждения с ПК"),
        el("p","","Проверяю статус по номеру прежней команды. Повторного запуска нет."),
        button("action",recover,icon("refresh"),"Проверить статус"));
      if(op.command)panel.append(button("action",()=>send(op),"Повторить тот же запрос"));
      panel.append(button("chip",()=>{
        if(window.confirm("Перестать ждать ответа? Уже принятое действие продолжится на компьютере.")){
          remember(null);signature="";revision="";refresh(filter,true);
        }
      },"Перестать ждать"));
      return panel;
    }
    function action(p,command,file,when=0){
      if(!onPage(p) || busy)return;
      const {state}=current();
      if(!state?.live || !p.actions.includes(command))return toast("Обнови карточку проекта.");
      if(pending){recover();return toast("Дождись подтверждения предыдущего действия.");}
      const fields={id:uid(),run:p.id,job:p.job,epoch:p.epoch,command,publication:p.publication,
                    target:state.profile.target||""};
      const realTarget=fields.target && !["pause","stop","note"].includes(command);
      const nodes=[], hasText=["note","redo","answer"].includes(command);
      const version=p.versions.find(v=>v.id===p.publication);
      const explain={
        accept:"Принять материалы этого этапа? "+(p.position+1<p.count?"Эра перейдёт к следующему этапу.":"Это завершит проект."),
        pause:"Текущая работа завершится. Следующий этап будет ждать твоей команды.",
        resume:"Очередь продолжит работу с текущего этапа.",
        stop:"Остановить текущую работу и все следующие этапы этого запуска? Принятые версии останутся доступны.",
        recover:"Эра проверит исходники и вернётся в сохранённую сессию.",
        retry_acceptance:"ПК повторно проверит сданный комплект без нового монтажа.",
        redo:"Предыдущая версия останется доступна. Уточни, что нужно изменить.",
        answer:p.question,note:file?.name};
      nodes.push(work.present(explain[command] || p.title,"prose"));
      if(command==="accept" && version){
        nodes.push(el("small","","Файлов в комплекте — "+version.total));
        for(const f of version.files.slice(0,6))nodes.push(el("p","projectFile",f.name));
      }
      if(command==="answer")fields.questionVersion=p.questionVersion;
      let from,to,entry,usePrevious;
      const notes=[];
      if(command==="note"){
        fields.item=file.id;
        const field=(title)=>{
          const input=el("input");
          input.type="number";input.inputMode="decimal";input.min="0";input.step="0.01";input.value=at(when);
          input.setAttribute("aria-label",title);return input;
        };
        from=field("От, с");to=field("До, с");
        nodes.push(div("projectRange",el("label","","От, с",from),el("label","","До, с",to)));
        nodes.push(el("small","","Оставь одинаковое время для отметки в одной точке."));
      }
      if(hasText){
        entry=el("textarea","projectInput");
        entry.maxLength=command==="answer"?12000:command==="note"?600:1200;
        entry.placeholder=command==="answer"?"Твой ответ":command==="note"?"Что заметил в этом месте":"Что нужно изменить";
        entry.setAttribute("aria-label",entry.placeholder);entry.rows=4;
        nodes.push(entry);
      }
      if(command==="redo" && version){
        usePrevious=el("input");usePrevious.type="checkbox";usePrevious.checked=true;
        nodes.push(el("label","projectOption",usePrevious,"Передать прежнюю версию для правки"));
        if(version.notes.length){
          const group=el("details","projectPlan");
          group.append(el("summary","","Заметки в поручении · "+version.notes.length));
          for(const n of version.notes){
            const input=el("input");input.type="checkbox";input.checked=true;notes.push(input);
            const file=version.files.find(f=>f.id===n.item);
            group.append(el("label","projectOption",input,
              (file&&version.files.length>1?file.name+" · ":"")+time(n.start)+" · "+n.text));
          }
          group.onchange=()=>group.firstChild.textContent="Заметки в поручении · "+notes.filter(i=>i.checked).length;
          nodes.push(group);
        }
      }
      if(realTarget)nodes.push(el("p","projectWarn","На ПК выбрана внешняя модель "+state.profile.model+
        ". Текст и материалы могут уйти за пределы домашней сети."));
      const submit=button("primary",async()=>{
        if(!onPage(p)||!current().state.live || p.epoch!==view?.epoch || p.job!==view?.job ||
          p.publication!==view?.publication || p.questionVersion!==view?.questionVersion){
          submit.disabled=true;return toast("Версия изменилась. Закрой это окно и проверь новое состояние.");
        }
        if(hasText){
          fields.text=entry.value.trim();
          if(!fields.text&&!notes.some(i=>i.checked))return toast("Введи текст.");
        }
        if(from){
          fields.start=from.valueAsNumber;fields.end=to.valueAsNumber;
          if(!Number.isFinite(fields.start)||!Number.isFinite(fields.end)||fields.start<0||fields.end<fields.start)
            return toast("Проверь время начала и конца.");
        }
        if(usePrevious)fields.reuse=usePrevious.checked;
        if(notes.length){
          fields.notes=notes.flatMap((item,i)=>item.checked?[i]:[]);
          fields.includeNotes=!!fields.notes.length;
        }
        fields.confirmed=!!realTarget;
        submit.disabled=true;await send({...fields});submit.disabled=!!pending;
      },command==="answer"?"Отправить ответ":command==="note"?"Сохранить заметку":labels[command]);
      nodes.push(submit);
      if(player)player.pause();
      sheet(labels[command],...nodes);
      draft={op:fields.id,submit,entry};
      if(entry && command!=="note")entry.focus();
    }


    function inspect(p,version,file){
      const url="/api/deliveries/"+file.id;
      const video=movies.test(file.name);
      const small=video && (lightweight??(current().state.network==="tailscale" && file.size>4*1024*1024));
      const holder=div("projectPlayer");
      const media=el(video?"video":"audio");
      player=media;
      media.preload="metadata";media.playsInline=true;media.controls=true;
      const status=el("small","projectLoading",small?"На ПК готовится копия для просмотра…":"Загружаю запись…");
      status.setAttribute("role","status");
      const show=setTimeout(()=>{if(player===media && !media.readyState)holder.append(status);},650);
      const timer=el("span","projectTime",time(clock));
      const mark=button("action",()=>action(p,"note",file,media.currentTime||0),icon("plus"),"Заметка");
      mark.disabled=true;
      const shortcuts=[];
      const updateTime=()=>{
        if(player!==media || !Number.isFinite(media.currentTime))return;
        clock=media.currentTime;
        timer.textContent=time(clock);
      };
      const seek=moment=>{
        if(!Number.isFinite(media.duration))return;
        media.currentTime=Math.max(0,Math.min(moment,media.duration-.01));
        updateTime();
      };
      const inspectAt=moment=>{
        media.pause();seek(moment);
        holder.scrollIntoView({block:"nearest"});
      };
      media.onloadedmetadata=()=>{
        if(player!==media)return;
        clearTimeout(show);status.remove();
        if(clock>0)seek(clock);
        mark.disabled=false;
        for(const jump of shortcuts)jump.disabled=false;
      };
      media.ontimeupdate=media.onseeking=media.onseeked=updateTime;
      media.onerror=()=>{
        clearTimeout(show);
        if(player===media){
          mark.disabled=true;
          for(const jump of shortcuts)jump.disabled=true;
          holder.replaceChildren(el("p","projectHint",small?"Не удалось открыть копию. Попробуй оригинал.":"Запись недоступна. Проверь связь и версию на ПК."),
            button("action",()=>draw(p),"Повторить загрузку"));
        }
      };
      media.src=url+"?view=media"+(small?"&small=1":"");
      holder.append(media);
      const controls=div("projectSeek",button("chip",()=>seek(media.currentTime-1),"−1 с"),timer,
        button("chip",()=>seek(media.currentTime+1),"+1 с"));
      if(current().state.live && p.actions.includes("note") && version.id===p.publication)controls.append(mark);
      const body=div("projectClip",holder,controls);
      const save=download(url,file.name,"Сохранить оригинал");
      save.className="projectSave";
      body.append(div("row between projectMeta",el("small","projectFile",file.name),save));
      if(video){
        const quality=div("projectQuality");
        for(const [use,label] of [[true,"Лёгкая копия"],[false,"Оригинал"]]){
          const choice=button("",()=>{if(use!==small){lightweight=use;draw(p);}},label);
          choice.setAttribute("aria-pressed",String(use===small));quality.append(choice);
        }
        body.append(quality);
      }
      if(video && file.metrics){
        const m=file.metrics;
        const readout=el("details","projectPlan qualityCheck");
        readout.append(el("summary","","Оригинал · "+m.w+"×"+m.h+" · "+time(m.duration)));
        const info=[m.frames+" кадров",m.fps+" кадр/с"];
        if(Number.isFinite(m.loudness))info.push(m.loudness+" LUFS");
        if(Number.isFinite(m.peak))info.push(m.peak+" дБTP");
        readout.append(el("p","projectHint",info.join(" · ")));
        const jumps=(marks,label)=>{
          const row=div("projectJumps");
          marks.forEach((t,i)=>{
            const target=button("chip",()=>inspectAt(t),label(i)+time(t));
            target.disabled=!media.readyState;
            shortcuts.push(target);row.append(target);
          });
          return row;
        };
        if(m.cuts.length>1){
          readout.append(el("small","","Начало сцен"),jumps(m.cuts,i=>(i+1)+" · "));
        }
        body.append(readout);
        if(m.notices?.length){
          const terms=el("details","projectPlan");
          terms.append(el("summary","",m.origins.includes("h3")?"Ограничения показа H3":"Перед публикацией"));
          for(const note of m.notices)terms.append(el("p","projectHint",note));
          body.append(terms)
        }
        if(m.focus.length){
          body.append(div("projectFocus",el("small","","Проверь резкость · может быть эффектом движения или света"),
                          jumps(m.focus,()=>"")));
        }
      }
      for(const note of version.notes.filter(n=>n.item===file.id)){
        const where=time(note.start)+(note.end>note.start?" – "+time(note.end):"");
        body.append(button("projectNote",()=>inspectAt(note.start),
          el("b","",where),el("span","",note.text)));
      }
      return body;
    }
    function draw(p){
      const {state}=current();
      stopMedia();
      view=p;
      const header=div("projectHead",div("row between",tag(p),el("small","",stageName(p))),
        el("h1","",p.title),progress(p));
      const content=[header];
      if(!state.desktop && p.actions.length)content.push(el("p","projectHint","Настольная Эра закрыта. Очередь продолжится после запуска на ПК."));
      else if(state.paused)content.push(el("p","projectHint","Общая очередь приостановлена на ПК."));
      if(p.message)content.push(el("p","projectWarn",p.message));
      if(p.status==="waiting_user" && p.question)content.push(div("card",el("small","","Вопрос Эры"),work.present(p.question,"prose")));
      else {
        const status=el("p","projectHint projectNow",p.progress||"");
        status.setAttribute("role","status");
        status.hidden=!p.progress;
        content.push(status);
      }
      const plan=el("details","projectPlan");
      plan.append(el("summary","","План работы"));
      for(const [n,s] of p.steps.entries()){
        const phase=n<p.position?"met":n===p.position?"now":"";
        plan.append(div("projectStep "+phase,el("small","",n<p.position?"✓":String(n+1)),el("span","",s.task)));
      }
      if(!p.versions.length)content.push(work.present(p.task,"prose"));
      if(p.versions.length){
        const version=p.versions.find(v=>v.id===selection?.id)||p.versions[0];
        const list=p.versions;
        const immediate=version.id===p.publication;
        const same=list.filter(v=>v.step===version.step);
        const numbers=new Map(),counts=new Map();
        for(let i=list.length-1;i>=0;i--){
          const v=list[i],rank=(counts.get(v.step)||0)+1;
          counts.set(v.step,rank);numbers.set(v.id,rank);
        }
        const heading=v=>(v.state==="review"?"На проверке":v.state==="accepted"?"Принято":"До правок")+
          " · этап "+(v.step+1)+" · №"+numbers.get(v.id);
        if(list.length>1){
          const variants=el("select","projectSelect");
          variants.setAttribute("aria-label","Версия для просмотра");
          for(const v of list)variants.add(new Option(heading(v),v.id));
          variants.value=version.id;
          variants.onchange=()=>{selection={id:variants.value};draw(p);};
          content.push(variants);
        }
        const timed=version.files.filter(x=>movies.test(x.name)||sound.test(x.name));
        const file=timed.find(f=>f.id===selection?.file)||timed[0];
        selection={id:version.id,file:file?.id};
        if(timed.length>1){
          const pick=el("select","projectSelect");pick.setAttribute("aria-label","Запись для просмотра");
          for(const f of timed)pick.add(new Option(f.name,f.id));
          pick.value=file.id;pick.onchange=()=>{selection.file=pick.value;draw(p);};
          content.push(pick);
        }
        if(file)content.push(inspect(p,version,file));
        if(same.length>=2 && file){
          const other=same[(same.indexOf(version)+1)%same.length];
          if(other.files.some(f=>movies.test(f.name)||sound.test(f.name))){
            content.push(button("action",()=>{selection={id:other.id};draw(p);},
              "Сравнить на этой секунде · №"+(same.length-same.indexOf(other))));
          }
        }
        if(!immediate && p.publication){
          content.push(button("primary",()=>{selection={id:p.publication};draw(p);},"К версии на проверке"));
        }
        const rest=version.files.filter(x=>x!==file);
        if(rest.length)content.push(...work.list(rest));
        if(version.total>version.files.length)content.push(el("small","projectHint",
          "С телефона доступны "+version.files.length+" из "+version.total+" файлов. Остальные можно открыть на ПК."));
        if(version.summary||version.author){
          const info=el("details","projectPlan");info.append(el("summary","","Отчёт по версии"+(version.author?" · "+version.author:"")),work.present(version.summary,"prose"));
          if(!file)info.open=true;
          content.push(info);
        }
      }
      if(pending)content.push(pendingPanel());
      else if(p.actions.length && !state.live)content.push(el("p","projectHint","Режим просмотра. Команды отключены на ПК."));
      else if(p.actions.length){
        const tools=div("projectControls");
        for(const cmd of p.actions){
          if(cmd==="note" || (p.publication && selection?.id!==p.publication && ["accept","redo"].includes(cmd)))continue;
          const cls=cmd==="stop"?"chip stopProject":(["accept","answer","resume","recover"].includes(cmd)?"primary":"action");
          const b=button(cls,()=>action(p,cmd),labels[cmd]);b.disabled=busy;
          tools.append(b);
        }
        content.push(tools);
      }
      content.push(plan);
      page.replaceChildren(...content);
    }
    async function refresh(next=filter,force=false){
      const ctx=current();
      if(!ctx.logged || !ctx.state || !["tasks","project"].includes(ctx.tab))return;
      const target=ctx.state.profile.target||"";
      if(lastTarget!==null && target!==lastTarget)clear();
      lastTarget=target;
      recover();
      const now=Date.now();
      const changed=next!==filter;
      filter=next;
      if(!force && seen===ctx.navigation && inflight && inflight===serial){
        if(changed && ctx.tab==="tasks" && listed.length){revision="";drawList();}
        return;
      }
      if(!force && !changed && seen===ctx.navigation && now-refresh.last<2200)return;
      seen=ctx.navigation;
      refresh.last=now;
      const token=++serial,isPage=ctx.tab==="project";
      inflight=token;
      const valid=()=>current().logged && token===serial && ctx.navigation===current().navigation &&
        target===(current().state?.profile?.target||"");
      try{
        const data=await api(isPage?"projects/"+encodeURIComponent(ctx.id):"projects");
        if(!valid())return;
        if(isPage){
          const s=current().state;
          const sig=JSON.stringify([{...data,progress:undefined},s.live,s.desktop,s.paused,pending?.id]);
          if(sig!==signature){
            const newVersion=view && view.publication!==data.publication && data.publication;
            if(newVersion){stopMedia();clock=0;selection=null;}
            signature=sig;draw(data);
            if(newVersion)$("feed").scrollTop=0;
          }else if(view && view.progress!==data.progress){
            // Updating a progress string must not replace or seek an open player.
            view.progress=data.progress;
            const status=page.querySelector(".projectNow");
            if(status){status.textContent=data.progress||"";status.hidden=!data.progress;}
          }
        }else{
          const rev=JSON.stringify([data.projects,filter,ctx.navigation,pending?.id,$("queue").childElementCount]);
          if(revision!==rev){
            revision=rev;listed=data.projects||[];drawList();
            if(pending){list.hidden=false;list.prepend(pendingPanel());}
          }
        }
      }catch(e){
        if(!valid())return;
        if(isPage){
          if(!e.response && view)return;
          signature="";stopMedia();
          page.replaceChildren(el("p","projectHint",e.response?e.message:"Проверь подключение к ПК."),
            button("action",()=>refresh(filter,true),icon("refresh"),"Обновить"));
        }else if(ctx.state.jobs.some(j=>j.run)){
          revision="";list.hidden=false;
          list.replaceChildren(button("action",()=>refresh(filter,true),"Загрузить проекты ещё раз"));
        }
      }finally{if(inflight===token)inflight=0;}
    }
    return {clear,refresh,leave,busy:()=>busy||!!pending||!!draft?.entry?.isConnected};
  };
})();
