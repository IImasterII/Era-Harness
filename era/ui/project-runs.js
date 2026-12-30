/* Optional worker pipeline. Nothing is enqueued until the owner presses Start. */
window.EraProjectRuns=async({api,host,data,titles,status,button,el,line,area,label,size,reload})=>{
  const request=async(action,detail={})=>{
    const response=await api.project_run(action,{key:data.key,...detail});
    if(!response.ok)throw Error(response.error||"Нет данных о запуске");
    return response
  };
  const top=el("div"),live=el("div"),creator=el("div"),past=el("div");
  let updating=false,started=false,latest="",stamp="";
  host.append(top,live,creator,past);
  const old=el("details");old.append(el("summary","Завершённые и остановленные запуски"),past);
  host.append(old);
  const get=async(action,run,detail={})=>{
    await request(action,{id:run.id,epoch:run.epoch,...detail});
    await refresh(true);
  };
  const folder=(run,id)=>button("Папка этапа",async()=>{
    const r=await request("folder",{id:run.id,job:id});
    await api.open_path(r.path)
  });
  const comments=(run,version,entry=null)=>{
    const notes=(run.notes||[]).filter(n=>n.publication===version);
    const list=el("details","","ps-item");
    list.hidden=!notes.length;
    if(!notes.length)return list;
    list.append(el("summary","Заметки к версии · "+notes.length));
    for(const n of notes){
      const where=n.start===n.end?n.start+" с":n.start+"–"+n.end+" с";
      const text=n.name+" · "+where+" — "+n.text;
      list.append(el("p",text));
      if(entry)list.append(button("Вставить в поручение",async()=>{
        const value=(entry.value.trim()+"\n"+text).trim();
        if(value.length>1200)return "Место в поручении закончилось. Сократи текст.";
        entry.value=value;entry.focus();
        return "Отметка добавлена в текст правки."
      }))
    }
    return list
  };
  const fileLine=(packet,f,index)=>{
    const m=packet.metrics?.[index], facts=[f.file,size(f.size)];
    if(m){
      facts.push(m.w+"×"+m.h,m.duration.toFixed(2)+" с",m.fps+" кадр/с");
      if(Number.isFinite(m.loudness))facts.push(m.loudness+" LUFS");
      if(m.focus.length)facts.push("Проверь резкость на "+m.focus.map(t=>t.toFixed(2)).join(", ")+" с");
    }
    const info=el("p",facts.join(" · "),"ps-muted");
    if(!m?.notices?.length)return info;
    const group=el("div"),terms=el("details","","ps-item");
    terms.append(el("summary",m.origins.includes("h3")?"Ограничения показа H3":"Перед публикацией"));
    for(const note of m.notices)terms.append(el("p",note,"ps-muted"));
    group.append(info,terms);
    return group
  };
  const resultLine=(run,item,i)=>{
    const row=el("details","", "ps-item");
    row.append(el("summary","✓ "+(i+1)+" · "+titles[item.role]+" · "+item.files.length+" файл(ов)"),
      el("p",item.summary),el("small",item.owner?"Принято владельцем":"Автоматическая приёмка"));
    item.files.forEach((f,j)=>row.append(fileLine(item,f,j)));
    if(item.author)row.append(el("small","Модель · "+item.author));
    row.append(comments(run,item.publication_id));
    for(const check of item.checks||[])row.append(el("p",check,"ps-muted"));
    row.append(item.snapshot?button("Принятая копия",async()=>{
      const f=await request("accepted_folder",{id:run.id,job:item.job});
      await api.open_path(f.path)
    }):el("small","Ранний запуск · файлы остались в папке исполнителя"),folder(run,item.job));
    return row
  };
  // Polling replaces the DOM. Keep an owner's selection separate from transient cards.
  const deliveries=new Map();
  function delivery(run){
    const state=deliveries.get(run.id)||{chosen:new Set(),primary:"",open:false,saved:null};
    deliveries.set(run.id,state);
    const card=el("details","","ps-item ps-delivery");
    card.open=state.open;
    card.ontoggle=()=>{if(card.isConnected)state.open=card.open};
    card.append(el("summary","Сохранить выбранные файлы в проект"),
      el("p","Выбери материалы из одного или нескольких принятых этапов. Основной файл появится в карточке версии, файлы каждого этапа сохранятся со своими подпапками. Предыдущая версия на проверке перейдёт в доработку.","ps-muted"));
    const items=[],checks=[];
    run.accepted.forEach((packet,i)=>{
      const group=el("div","","ps-file-group");
      const start=items.length;
      group.append(line(el("b",(i+1)+" · "+titles[packet.role]),button("Выбрать весь этап",()=>{
        for(let k=start;k<start+packet.files.length;k++){
          state.chosen.add(items[k].id);checks[k].checked=true
        }
        update()
      })));
      packet.files.forEach((f,j)=>{
        const id=(i+1)+"."+(j+1),name=id+" · "+f.file;
        items.push({id,name,bytes:f.size,media:!!f.media});
        const row=el("label","","ps-file"),input=el("input");
        input.type="checkbox";input.checked=state.chosen.has(id);
        input.onchange=()=>{
          if(input.checked)state.chosen.add(id);else state.chosen.delete(id);
          update()
        };
        checks.push(input);
        row.append(input,el("span",name),el("small",size(f.size)));
        group.append(row)
      });
      card.append(group)
    });
    const main=el("select"),total=el("p"),saved=el("div");
    main.onchange=()=>{state.primary=main.value};
    function showSaved(){
      if(!state.saved)return;
      const r=state.saved;
      saved.replaceChildren(el("p","Версия № "+r.version+" · "+r.path,"ps-muted"),
        button("Открыть папку версии",()=>api.open_path(r.folder)))
    }
    const save=button("Создать версию",async()=>{
      const ids=items.filter(f=>state.chosen.has(f.id)).map(f=>f.id);
      status.textContent="Переношу выбранные файлы…";
      state.saved=await request("deliver",{id:run.id,ids,primary:state.primary});
      showSaved();
      return "Версия № "+state.saved.version+" добавлена в текущий проект и ждёт приёмки."
    },true);
    function update(){
      const selected=items.filter(f=>state.chosen.has(f.id)),bytes=selected.reduce((sum,f)=>sum+f.bytes,0);
      if(!state.chosen.has(state.primary))state.primary=selected[0]?.id||"";
      main.replaceChildren(...selected.map(f=>new Option(f.name,f.id)));
      main.value=state.primary;main.disabled=!selected.length;
      const over=selected.length>32||selected.reduce((n,f)=>n+(f.media?0:f.bytes),0)>256*1024*1024;
      save.disabled=!selected.length||over;
      total.className=over?"ps-warning":"ps-muted";
      total.textContent="Выбрано "+selected.length+" · "+size(bytes)+" · до 32 файлов за раз. Для обычных вложений суммарно до 256 МиБ."
    }
    card.append(line(button("Снять выбор",()=>{
      state.chosen.clear();checks.forEach(c=>c.checked=false);update()
    }),total),label("Основной файл",main),save,saved);
    showSaved();update();
    return card
  }
  function formats(step){
    return el("p","Обязательные форматы · "+step.formats.join(", ").toUpperCase(),"ps-muted")
  }
  function render(run){
    const box=el("section","","ps-run");
    const done=run.state==="done",stopped=run.state==="stopped",stopping=run.state==="stopping";
    const n=run.steps.length,stage=run.steps[run.position];
    box.append(el("h3",run.title+" · "+(run.paused?"Пауза":run.label)),
      el("p",run.id+" · "+new Date(run.created*1000).toLocaleString()+" · план № "+run.rev+
        (run.seriesRev?" · серия № "+run.seriesRev:""),"ps-muted"));
    const progress=el("progress");
    progress.max=n;progress.value=run.accepted.length;
    progress.setAttribute("aria-label","Принято этапов "+run.accepted.length+" из "+n);
    box.append(progress,el("p","Принято "+run.accepted.length+" из "+n+" · "+
      (run.policy==="manual"?"приёмка владельцем":"автопереход после проверки")));
    if(run.rev!==latest)box.append(el("p","План уже менялся. Запуск продолжает работу по зафиксированной редакции.","ps-warning"));
    if(stage&&!stopped){
      box.append(el("b",(run.position+1)+". "+titles[stage.mode]),el("p",stage.task));
      if(stage.formats?.length)box.append(formats(stage));
    }
    if(run.jid){
      box.append(el("p",run.jid+" · "+run.job_label+" · "+(run.progress||""),"ps-muted"));
      if(run.author)box.append(el("small","Модель · "+run.author));
      if(run.job_status==="waiting_user"){
        box.append(el("p",run.result),el("p","Ответь на вопрос в разделе «Задачи».","ps-warning"))
      }
      if(run.state==="review"||run.state==="blocked"){
        if(run.summary||run.result)box.append(el("p",run.summary||run.result));
        (run.files||[]).forEach((f,j)=>box.append(fileLine(run,f,j)))
      }
      box.append(folder(run,run.jid))
    }
    if(run.recoveries?.length)box.append(el("p","Продолжений после прерывания · "+run.recoveries.length,"ps-muted"));
    if(run.message)box.append(el("p",run.message,"ps-warning"));
    if(stopping)box.append(el("p","Новые этапы заблокированы. Жду подтверждения остановки исполнителя.","ps-muted"));
    if(!done&&!stopped&&!stopping){
      const controls=line(button(run.paused?"Продолжить":"Пауза",()=>get(run.paused?"resume":"pause",run)));
      if(!run.paused&&run.state==="review"){
        controls.append(button("Принять этап",()=>get("accept",run),true))
      }
      if(!run.paused&&run.state==="blocked"){
        if(run.job_status==="interrupted"){
          box.append(el("p","Продолжение сохранит рабочую папку, черновики и сессию. Для работы с нуля выбери новую попытку.","ps-muted"));
          controls.append(button("Продолжить прерванный этап",()=>get("recover",run),true))
        }else if(run.job_status==="completed"){
          controls.append(button("Повторить приёмку без запуска модели",()=>get("retry_acceptance",run)))
        }
      }
      controls.append(button("Остановить цепочку",async b=>{
        if(!b.dataset.again){
          b.dataset.again="yes";b.textContent="Подтвердить остановку";
          setTimeout(()=>{b.dataset.again="";b.textContent="Остановить цепочку"},4500);
          return "Текущая задача получит команду остановиться. Принятые результаты сохранятся."
        }
        await get("stop",run)
      }));
      box.append(controls,el("p","На паузе текущая задача может закончить работу. Остановка прерывает и её.","ps-muted"));
      if(!run.paused&&["review","blocked"].includes(run.state)){
        const note=area("",1200,3),reuse=el("input");
        reuse.type="checkbox";reuse.checked=run.state==="review";reuse.disabled=!run.files?.length;
        reuse.setAttribute("aria-label","Передать файлы на доработку");
        box.append(comments(run,run.publication,note),label("Поручение для новой попытки",note),line(reuse,el("span","Приложить зарегистрированные файлы этой попытки для правки")),button("Повторить с уточнением",async()=>{
          if(!note.value.trim())return "Опиши, что изменить.";
          await get("redo",run,{feedback:note.value.trim(),reuse:reuse.checked})
        }),el("p","Новая попытка получает исходники и последний принятый пакет. Папка предыдущей попытки сохраняется.","ps-muted"))
      }
    }
    if(run.attempts.length){
      const attempts=el("details");attempts.append(el("summary","Предыдущие попытки · "+run.attempts.length));
      for(const row of run.attempts){
        attempts.append(el("p","Этап "+(row.step+1)+" · "+row.reason));
        attempts.append(comments(run,row.publication_id));
        if(row.job)attempts.append(folder(run,row.job))
      }
      box.append(attempts)
    }
    run.accepted.forEach((item,i)=>box.append(resultLine(run,item,i)));
    if(run.accepted.length){
      const actions=line(button("Собрать ZIP принятых файлов",async()=>{
        status.textContent="Собираю архив…";
        const r=await request("package",{id:run.id});
        box.append(el("p",r.path,"ps-muted"),button("Открыть папку комплекта",()=>api.open_path(r.path.replace(/[\\/][^\\/]+$/,""))));
        return "Архив готов. Он содержит только принятые результаты."
      }));
      if(done&&run.rev===latest)actions.append(button("Отметить этапы в плане",async()=>{
        const r=await request("mark",{id:run.id});await reload();return r.message
      },true));
      box.append(delivery(run),actions)
    }
    return box
  }

  function form(info){
    creator.replaceChildren();
    if(info.rev!==data.rev){
      creator.append(el("p","Открой обновлённый план перед запуском.","ps-warning"),
        button("Обновить план",reload));return
    }
    if(info.manual)creator.append(el("p","Шаг "+info.manual+" требует активного окна Windows. Цепочка остановится перед ним. Выполни его в режиме оператора и отметь в плане вручную.","ps-warning"));
    if(!info.steps.length){
      creator.append(el("p","Нет доступных фоновых этапов. Добавь и сохрани этапы во вкладке «План»."));
      return
    }
    const choose=el("select");choose.setAttribute("aria-label","Количество этапов");
    info.steps.forEach((s,i)=>choose.add(new Option("Первые "+(i+1)+" · до «"+titles[s.mode]+"»",String(i+1))));
    choose.value=String(info.steps.length);
    const sequence=el("ol");
    function refreshSteps(){
      sequence.replaceChildren();
      for(const s of info.steps.slice(0,Number(choose.value))){
        const row=el("li");row.append(el("b",titles[s.mode]+" · "),document.createTextNode(s.task));
        if(s.formats?.length)row.append(formats(s));
        sequence.append(row)
      }
    }
    choose.onchange=refreshSteps;refreshSteps();
    creator.append(el("h3","Запустить незавершённые этапы"),label("Сколько этапов выполнить подряд",choose),sequence,
      el("p","Исполнители получат утверждённые поля текущего плана. Каждый работает в отдельной папке и получает выбранные исходники и файлы предыдущего принятого этапа. Остальные принятые материалы доступны по запросу внутри запуска.","ps-muted"));
    const selected=new Set(),total=el("p","","ps-muted");
    let over=false,submit;
    const series=info.series,useSeries=el("input"),boxes=[];
    useSeries.type="checkbox";
    if(series){
      const options=el("div","","ps-summary"),switcher=el("label","","ps-file");
      useSeries.disabled=!series.local||series.missing;
      useSeries.checked=!useSeries.disabled&&info.steps.some(s=>["designer","audio","video"].includes(s.mode));
      switcher.append(useSeries,el("span","Применить серию · редакция "+series.rev));
      options.append(switcher);
      if(!series.local)options.append(el("p","Карточка доступна только локальной модели.","ps-muted"));
      else if(series.missing)options.append(el("p","Образец не найден. Проверь вкладку «Серия» или запусти без карточки.","ps-warning"));
      else options.append(el("p","Все выбранные этапы получат решения серии"+
        (series.refs.length?" и рисунки "+series.refs.map(f=>f.file).join(", "):"")+".","ps-muted"));
      creator.append(options)
    }
    const count=()=>{
      const pins=new Set(useSeries.checked?series.refs.map(f=>f.id):[]);
      for(const {file,input} of boxes){
        input.disabled=pins.has(file.id);input.checked=input.disabled||selected.has(file.id)
      }
      const picked=info.files.filter(f=>selected.has(f.id)||pins.has(f.id)),ordinary=picked.filter(f=>!f.media);
      over=ordinary.length>32||ordinary.reduce((n,f)=>n+f.size,0)>256*1024*1024;
      total.className=over?"ps-warning":"ps-muted";
      total.textContent="Выбрано "+picked.length+" из "+info.files.length+" · "+
        size(picked.reduce((n,f)=>n+f.size,0))+" · в медиатеке "+(picked.length-ordinary.length)+
        (over?" · Оставь до 32 обычных вложений, вместе до 256 МиБ.":"");
      if(submit)submit.disabled=over||started;
    };
    useSeries.onchange=count;
    if(info.files.length){
      const files=el("details");files.append(el("summary","Выбрать исходные материалы"));
      const filter=el("input");
      filter.type="search";filter.placeholder="Поиск по имени или расширению";
      filter.setAttribute("aria-label","Фильтр материалов");
      const show=()=>{
        const q=filter.value.trim().toLowerCase();
        for(const {file,row} of boxes)row.hidden=!file.file.toLowerCase().includes(q)
      };
      filter.oninput=show;
      files.append(el("p","В медиатеке помещается до 750 материалов с учётом обычных вложений. Для вложений отдельно действует лимит 32 файла и 256 МиБ. Для запуска потребуется место для одной копии выбранных медиа.","ps-muted"),
        line(filter,button("Выбрать видимые медиа",()=>{
          for(const {file,input,row} of boxes)if(!row.hidden&&file.media&&!input.disabled){selected.add(file.id);input.checked=true}
          count()
        }),button("Снять выбор",()=>{
          selected.clear();for(const {input} of boxes)input.checked=false;count()
        })));
      for(const file of info.files){
        const row=el("label","","ps-file"),input=el("input");input.type="checkbox";
        input.onchange=()=>{if(input.checked)selected.add(file.id);else selected.delete(file.id);count()};
        row.append(input,el("span",file.file),el("small",(file.media?"Медиа · ":"")+(file.version?"№ "+file.version+" · ":"")+size(file.size)));
        boxes.push({file,input,row});
        files.append(row)
      }
      creator.append(files,total);count()
    }
    const policy=el("select");
    policy.add(new Option("Ждать моей приёмки на каждом этапе","manual"));
    policy.add(new Option("Автопереход после успешной проверки","auto"));
    creator.append(label("Решение о переходе",policy),
      el("p","Эра должна оставаться открытой. Используются фоновые задачи и их обычная проверка. Старт фиксирует редакцию плана, правки в неё задним числом не попадают.","ps-muted"));
    submit=button("Поставить в очередь",async()=>{
      if(started||over)return;
      started=true;
      try{
        status.textContent="Подготавливаю запуск…";
        const r=await request("start",{rev:info.rev,count:Number(choose.value),policy:policy.value,
          seriesRev:useSeries.checked?series.rev:null,files:[...selected]});
        creator.replaceChildren();await refresh(true);return "Создан "+r.id
      }finally{started=false}
    },true);
    creator.append(submit);count()
  }
  async function refresh(force=false){
    if(updating||!host.isConnected)return;
    updating=true;
    try{
      const info=await request("view",{materials:force||!stamp});
      if(!host.isConnected)return;
      const active=info.runs.find(r=>!["done","stopped"].includes(r.state));
      const signature=JSON.stringify([info.rev,info.queuePaused,info.runs.map(r=>[r.id,r.epoch,r.job_status,r.progress])]);
      if(!force&&signature===stamp)return;
      const first=!stamp,wasLive=!!live.children.length;
      stamp=signature;latest=info.rev;
      top.replaceChildren(line(button("Обновить состояние",async()=>{stamp="";await refresh(true)})));
      if(info.queuePaused)top.append(el("p","Общая очередь приостановлена в разделе «Задачи».","ps-warning"));
      if(active){
        creator.replaceChildren();
        if(force||!live.querySelector("textarea")?.value)live.replaceChildren(render(active))
      }else{
        live.replaceChildren();
        if(first||wasLive||force){
          if(!force&&!first){
            const latestView=await request("view",{materials:true});form(latestView)
          }else form(info)
        }
      }
      past.replaceChildren(...info.runs.filter(r=>r!==active).map(render));
      old.hidden=!past.children.length;
      if(!active&&past.children.length){
        old.open=true;
        host.insertBefore(old,creator)
      }
    }finally{updating=false}
  }
  await refresh(true);
  const timer=setInterval(()=>{
    if(!host.isConnected){clearInterval(timer);return}
    if(!document.hidden&&!host.contains(document.activeElement)&&!started){
      refresh().catch(e=>{status.textContent=e.message})
    }
  },4500)
};
