/* Shared work brief for professional modes. All project strings are plain text. */
window.EraProjectSpace=(()=>{
  const roles=["researcher","developer","engineer","designer","analyst","documents","audio","video","operator"];
  const fields={goal:"Цель",constraints:"Ограничения",decisions:"Принятые решения",questions:"Открытые вопросы",steps:"Этапы"};
  const limits={goal:2000,constraints:4000,decisions:6000,questions:3500};
  const recipes=[
    ["От данных к отчёту",[
      ["researcher","Собрать источники и отметить расхождения в определениях и датах."],
      ["analyst","Сопоставить показатели в одной таблице и указать ограничения выборки."],
      ["documents","Подготовить отчёт с выводами, таблицами и ссылками."]]],
    ["Инженерный проект",[
      ["engineer","Зафиксировать размеры, единицы и расчётную схему. Выпустить модель и спецификацию."],
      ["analyst","Сопоставить варианты по исходным данным и расчётным показателям."],
      ["designer","Подготовить иллюстрации для объяснения конструкции."],
      ["documents","Собрать техническую записку и презентацию."]]],
    ["Выпуск программы",[
      ["developer","Разобрать требования, реализовать основной сценарий, подготовить исходники."],
      ["operator","Пройти пользовательский сценарий на демонстрационных данных и записать наблюдения."],
      ["developer","Учесть замечания и собрать комплект передачи с инструкцией запуска."],
      ["documents","Подготовить руководство пользователя."]]]
  ];
  function el(tag,text="",cls=""){
    const node=document.createElement(tag);node.textContent=text;
    if(cls)node.className=cls;
    return node
  }
  const line=(...children)=>{const box=el("div","","ps-line");box.append(...children);return box};
  const area=(value,limit,rows=3)=>{
    const node=el("textarea");node.rows=rows;node.value=value||"";node.maxLength=limit;return node
  };
  const taskText=step=>step?.task+(step?.formats?.length?"\nОбязательные форматы — "+step.formats.join(", "):"");
  const label=(title,node)=>{const row=el("label",title);row.append(node);return row};
  const size=bytes=>bytes>=1048576?(bytes/1048576).toFixed(1)+" МиБ":Math.ceil(bytes/1024)+" КиБ";
  async function open(api,work,first,after,compose){
    const titles=Object.fromEntries(work.modes.filter(m=>roles.includes(m.id)).map(m=>[m.id,m.title]));
    const dialog=el("dialog","","ps-dialog"),nav=el("nav"),main=el("div","","ps-main");
    const status=el("div","","ps-status"),heading=el("strong",work.project.title);
    status.setAttribute("role","status");
    let data,tab=first,dirty=false,busy=false,confirmClose=false,carry=null;
    const edits=new Map(),formatEdits=new Map(),selectedSteps=new Set();
    const draft={};
    const actions=new Set(["save","adopt","discard","restore"]);
    const request=async(action,detail={})=>{
      const response=await api.project_space(action,{key:data?.key,rev:data?.rev,...detail});
      if(!response.ok)throw Error(response.error||"Нет данных");
      if(actions.has(action)){data=response;dirty=false;confirmClose=false}
      return response
    };
    function button(text,run,primary=false){
      const b=el("button",text,primary?"ps-primary":"");b.type="button";
      b.onclick=async()=>{
        if(busy)return;
        busy=true;b.disabled=true;status.textContent="";
        try{
          const answer=await run(b);
          if(typeof answer==="string")status.textContent=answer
        }catch(e){status.textContent=e.message||String(e)}
        finally{b.disabled=false;busy=false}
      };
      return b
    }
    function close(){
      if(dirty&&!confirmClose){
        confirmClose=true;
        return "Есть несохранённый текст. Сохрани изменения или нажми «Закрыть» ещё раз, чтобы их отбросить."
      }
      dialog.close()
    }
    dialog.oncancel=e=>{e.preventDefault();if(!busy)status.textContent=close()||""};
    dialog.onclose=()=>{dialog.remove();after();if(carry)compose(carry)};
    dialog.setAttribute("aria-label","План проекта и материалы");
    const head=line(heading,button("Закрыть",close));
    dialog.append(head,nav,main,status);document.body.append(dialog);dialog.showModal();
    function select(selected,ignore){
      const node=el("select");node.setAttribute("aria-label","Режим работы");
      for(const [key,value] of Object.entries(titles))if(key!==ignore)node.add(new Option(value,key));
      if(selected && titles[selected] && selected!==ignore)node.value=selected;
      return node
    }
    function navigate(id,requestedStep){
      if(dirty)return "Сначала сохрани правки или отмени их.";
      tab=id;draw(requestedStep)
    }
    function draw(requestedStep){
      nav.replaceChildren();main.replaceChildren();main.scrollTop=0;heading.textContent=data.title;
      for(const [id,title] of [["brief","План"],["runs","Запуски"],["series","Серия"],["notes",data.proposals.length?"Предложения · "+data.proposals.length:"Предложения"],
                        ["send","Передача"],["history","История"]]){
        const b=button(title,()=>tab===id?null:navigate(id));
        b.setAttribute("aria-pressed",String(tab===id));nav.append(b)
      }
      if(tab==="brief")brief();
      if(tab==="series")series().catch(error=>{if(tab==="series")status.textContent=error.message});
      if(tab==="runs"){
        const host=el("div");main.append(host);
        EraProjectRuns({api,host,data,titles,status,button,el,line,area,label,size,
            reload:async()=>{data=await request("view");tab="brief";draw()}})
            .catch(error=>{status.textContent=error.message});
      }
      if(tab==="notes")notes();
      if(tab==="send")send(requestedStep).catch(e=>{status.textContent=e.message});
      if(tab==="history")history();
    }
    function setDirty(){dirty=true;confirmClose=false;status.textContent="Есть несохранённые изменения"}
    async function series(){
      const box=el("section","","ps-series");main.append(box);
      let record=await request("series");
      if(!box.isConnected)return;
      const {limits}=record;
      const names={hero:"Герой и его отличительные черты",palette:"Цвета и стиль",pronunciation:"Произношение имён и терминов",rules:"Что сохранять от выпуска к выпуску"};
      const texts={},refs=[],tiles=el("div","","ps-refs"),filter=el("input"),picker=el("select");
      const add=button("Посмотреть",async()=>{
        const file=record.images.find(f=>f.id===picker.value);
        if(!file)return "Выбери рисунок.";
        if(refs.some(f=>f.id===file.id))return "Этот образец уже есть.";
        const proof=await request("series_preview",{id:file.id});
        choice.replaceChildren(preview(file,proof),
          line(button("Закрепить в карточке",()=>{
            if(refs.length>=3)return "Все три места заняты.";
            if(refs.some(f=>f.sha256===proof.sha256))return "Такой рисунок уже есть.";
            pin({...file,sha256:proof.sha256},proof);
            choice.replaceChildren();setDirty()
          },true),button("Отмена",()=>choice.replaceChildren())))
      });
      const choice=el("div"),head=el("div","","ps-summary"),total=el("strong");
      head.append(el("strong","Серия"+(record.seriesRev?" · редакция "+record.seriesRev:"")),
        el("p","Только для локальной модели в этом проекте. Можно отключить при запуске."));
      if(!record.local)head.append(el("p","Сейчас выбрана модель по API. Карточка останется на ПК.","ps-warning"));
      box.append(head,total,tiles);
      const tools=el("div","","ps-ref-picker");
      filter.type="search";filter.placeholder="Найти рисунок";filter.setAttribute("aria-label","Поиск образца");
      picker.setAttribute("aria-label","Образец из материалов проекта");
      function options(){
        picker.replaceChildren();
        const q=filter.value.trim().toLowerCase();
        for(const f of record.images)if(f.file.toLowerCase().includes(q)&&!refs.some(v=>v.id===f.id))
          picker.add(new Option(f.file+(f.version?" · № "+f.version:"")+" · "+size(f.size),f.id));
        if(!picker.options.length)picker.add(new Option(record.images.length?"Нет других рисунков":"Пока нет рисунков",""));
        filter.hidden=record.images.length<6;add.disabled=!picker.value;
        total.textContent="Образцы · "+refs.length+" из 3";tools.hidden=refs.length>=3
      }
      filter.oninput=()=>{choice.replaceChildren();options()};
      picker.onchange=()=>choice.replaceChildren();
      const folder=line(button("Обновить список",async()=>{
        record.images=(await request("series")).images;choice.replaceChildren();options()
      }));
      if(record.folder)folder.prepend(button("Папка исходников",()=>api.open_path(record.folder)));
      tools.append(el("p","Выбери рисунок из результатов или положи его в папку исходников. До 16 Мп и 64 МиБ.","ps-muted"),
        folder,filter,line(picker,add),choice);
      box.append(tools);
      function preview(file,proof){
        const card=el("figure","","ps-ref"),img=el("img");
        if(proof){img.alt=file.file;img.src=proof.preview;card.append(img)}
        else card.append(el("p","Файл изменён или недоступен. Убери его из карточки и выбери заново.","ps-warning"));
        card.append(el("figcaption",file.file+(proof?" · "+proof.width+" × "+proof.height:"")));
        return card
      }
      function pin(ref,proof){
        const tile=preview(ref,proof),note=area(ref.label,160,2);
        note.oninput=setDirty;
        const item={id:ref.id,sha256:ref.sha256,note};
        refs.push(item);
        tile.append(label("Какие детали сохранить",note),button("Открепить",()=>{
          refs.splice(refs.indexOf(item),1);tile.remove();setDirty();options()
        }));
        tiles.append(tile);options()
      }
      const pending=await Promise.all((record.series.refs||[]).map(async f=>{
        try{return [f,await request("series_preview",{id:f.id,sha256:f.sha256})]}
        catch{return [f,null]}
      }));
      if(!box.isConnected)return;
      for(const [f,p] of pending)pin(f,p);
      options();
      const fields=el("div","","ps-series-text");
      for(const [key,name] of Object.entries(names)){
        const node=area(record.series[key],limits[key],3);
        node.oninput=setDirty;texts[key]=node;fields.append(label(name,node))
      }
      box.append(fields);
      const save=async content=>{
        await request("series_save",{seriesRev:record.seriesRev,series:content});
        dirty=false;confirmClose=false;draw();
        return Object.keys(content).length?"Сохранено для новых выпусков.":"Серия очищена. Файлы сохранены."
      };
      const footer=el("div","","ps-footer"),clear=button("Сбросить",()=>{
        confirmReset.hidden=false;clear.hidden=true;confirmReset.scrollIntoView({block:"nearest"})
      });
      const confirmReset=el("div","","ps-warning");confirmReset.hidden=true;
      confirmReset.append(el("p","Очистить текст и открепить все рисунки? Исходные файлы и прошлые выпуски сохранятся."),
        line(button("Очистить карточку",()=>save({})),button("Назад",()=>{confirmReset.hidden=true;clear.hidden=false})));
      footer.append(line(button("Сохранить серию",()=>{
        const content=Object.fromEntries(Object.entries(texts).map(([k,v])=>[k,v.value]));
        content.refs=refs.map(r=>({id:r.id,sha256:r.sha256,label:r.note.value}));return save(content)
      },true),button("Отменить правки",()=>{dirty=false;confirmClose=false;draw()}),clear),confirmReset);
      box.append(footer)
    }
    function brief(){
      const content=JSON.parse(JSON.stringify(data.content));
      const count=el("div","","ps-muted"),meter=el("progress"),steps=el("div");
      const summary=el("div","","ps-summary");
      meter.setAttribute("aria-label","Выполненные этапы");
      summary.append(count,meter);
      function update(){
        const total=content.steps.length,done=content.steps.filter(s=>s.done).length;
        meter.max=total||1;meter.value=done;meter.hidden=!total;
        count.textContent="Редакция "+data.rev+" · проектов "+data.members.length+" · этапов выполнено "+done+" из "+total
      }
      main.append(summary);
      if(data.brief){
        const source=el("details");source.append(el("summary","Исходное задание"),el("p",data.brief));
        main.append(source)
      }
      for(const key of Object.keys(limits)){
        const box=area(content[key],limits[key],key==="goal"?2:3);
        box.oninput=()=>{content[key]=box.value;setDirty()};
        main.append(label(fields[key],box));
        if(key==="goal"&&data.brief&&!content.goal){
          main.append(button("Взять цель из задания",()=>{box.value=data.brief.slice(0,2000);box.oninput()}))
        }
      }
      function change(){setDirty();renderSteps()}
      function renderSteps(){
        steps.replaceChildren();update();
        content.steps.forEach((step,i)=>{
          const card=el("div","","ps-item");
          const check=el("input");check.type="checkbox";check.checked=step.done;
          check.setAttribute("aria-label","Выполнен этап "+(i+1));
          const role=select(step.mode);
          role.onchange=()=>{step.mode=role.value;setDirty()};
          const text=area(step.task,data.stepLimit||600,step.task.length>300?5:2);
          text.setAttribute("aria-label","Задание этапа "+(i+1));
          text.oninput=()=>{step.task=text.value;setDirty()};
          card.dataset.done=String(step.done);
          check.onchange=()=>{step.done=check.checked;card.dataset.done=String(step.done);update();setDirty()};
          const tools=line(check,el("b",String(i+1)),role);
          if(i)tools.append(button("Выше",()=>{
            content.steps.splice(i-1,0,...content.steps.splice(i,1));change()
          }));
          tools.append(button("Убрать",()=>{content.steps.splice(i,1);change()}));
          const formats=el("input");
          formats.type="text";formats.maxLength=136;formats.placeholder="Например, step, pdf";
          formats.className="ps-formats";
          formats.value=(step.formats||[]).join(", ");
          formats.oninput=()=>{
            step.formats=formats.value.split(/[,;\s]+/).filter(Boolean);
            setDirty()
          };
          card.append(tools,text,label("Обязательные форматы · можно оставить пустым",formats));
          if(!step.done)card.append(button(step.mode===data.mode?"Вставить в диалог":"Подготовить передачу",()=>{
            if(dirty)return "Сначала сохрани план.";
            if(step.mode===data.mode){carry=taskText(step);dialog.close();return}
            return navigate("send",step)
          }));
          steps.append(card)
        })
      }
      main.append(el("h3","Этапы"),el("p","Для работы по очереди сохрани план и открой «Запуски». Отдельный этап можно выполнить вручную.","ps-muted"));
      const sample=el("select");sample.setAttribute("aria-label","Готовая последовательность");
      recipes.forEach(([title],i)=>sample.add(new Option(title,String(i))));
      main.append(button("Поручить Эре распределение этапов",()=>{
        if(dirty)return "Сначала сохрани правки.";
        carry="Прочитай общий план текущего проекта через work_context. Предложи недостающие этапы для достижения цели. "+
          "Используй work_context action=propose_plan со списком steps в порядке выполнения. Для каждого этапа выбери mode, "+
          "сформулируй task с нужными входными файлами, конкретным выходом и критерием приёмки. "+
          'Если этап требует конкретные форматы файлов, добавь formats, например ["xlsx","pdf"]. Не добавляй лишних форматов. '+
          "Достаточно минимального числа полезных этапов. Следующий исполнитель получит исходные файлы и пакет "+
          "предыдущего шага. Файлы более ранних шагов можно запросить через stage_import. Действия в окнах Windows выдели в ручной шаг operator. Сейчас только предложи план, не выполняй его.";
        dialog.close()
      }));
      main.append(line(sample,button("Добавить этапы",()=>{
        const recipe=recipes[Number(sample.value)][1];
        if(content.steps.length+recipe.length>40)return "Предел — 40 этапов.";
        for(const [mode,task] of recipe)content.steps.push({mode,task,done:false});
        change()
      })),steps,button("Добавить шаг",()=>{
        if(content.steps.length>=40)return "Предел — 40 этапов.";
        content.steps.push({mode:data.mode,task:"",done:false});change();
        steps.lastChild.querySelector("textarea").focus()
      }));
      renderSteps();
      const bottom=line(button("Сохранить план",async()=>{
        await request("save",{content});draw();return "План сохранён · редакция "+data.rev
      },true),button("Отменить правки",()=>{dirty=false;confirmClose=false;draw()}),button("Выгрузить Markdown",async()=>{
        if(dirty)return "Сначала сохрани план.";
        const r=await request("export");
        const result=el("div","","ps-item");result.append(el("p",r.path),
          button("Открыть файл",()=>api.open_path(r.path)));
        main.insertBefore(result,bottom);result.scrollIntoView({block:"nearest"});
        return "Выгружен план с перечнем версий"
      }));
      bottom.classList.add("ps-footer");main.append(bottom)
    }
    function notes(){
      main.append(el("p","Модель оставляет здесь предложения. Прочитай и при необходимости отредактируй запись перед добавлением. Только принятые формулировки попадут в план."));
      if(!data.proposals.length)main.append(el("p","Новых предложений нет.","ps-muted"));
      const steps=data.proposals.filter(item=>item.field==="steps");
      const selection=()=>steps.filter(item=>selectedSteps.has(item.id));
      const edit=item=>({id:item.id,body:edits.get(item.id)??item.body,
        formats:formatEdits.get(item.id)??item.formats??[]});
      const boxes=[];
      const count=el("span","","ps-muted");
      let all;
      const showCount=()=>{
        count.textContent="Выбрано "+selection().length+" из "+steps.length;
        if(all)all.textContent=selection().length===steps.length?"Снять выбор":"Выбрать все этапы"
      };
      if(steps.length>1){
        all=button("Выбрать все этапы",b=>{
          const value=selection().length!==steps.length;
          for(const [item,box] of boxes){
            box.checked=value;
            if(value)selectedSteps.add(item.id);else selectedSteps.delete(item.id)
          }
          b.textContent=value?"Снять выбор":"Выбрать все этапы";showCount()
        });
        main.append(line(all,count,button("Добавить выбранные в план",async()=>{
          const items=selection().map(edit);
          if(!items.length)return "Сначала отметь нужные этапы.";
          await request("adopt",{items});selectedSteps.clear();draw();
          return "Добавлено этапов · "+items.length+". Запуск можно настроить отдельно."
        },true)),el("p","Этапы добавятся в порядке списка одной редакцией. Снять отметку можно у любого шага.","ps-muted"));
        showCount()
      }
      data.proposals.forEach(item=>{
        const row=el("div","","ps-item"),text=area(edits.get(item.id)??item.body,item.field==="steps"?(data.stepLimit||600):600);
        text.oninput=()=>edits.set(item.id,text.value);
        const author=data.members.find(m=>m.project===item.project);
        const head=el("b",fields[item.field]+(item.field==="steps"?" · "+titles[item.role]:""));
        if(item.field==="steps"&&steps.length>1){
          const check=el("input");check.type="checkbox";check.checked=selectedSteps.has(item.id);
          check.setAttribute("aria-label","Выбрать этап "+item.body);
          check.onchange=()=>{
            if(check.checked)selectedSteps.add(item.id);else selectedSteps.delete(item.id);
            showCount()
          };
          boxes.push([item,check]);row.append(line(check,head))
        }else row.append(head);
        row.append(el("p",author?.title||"Проект","ps-muted"),text);
        if(item.field==="steps"){
          const formats=el("input");formats.type="text";formats.maxLength=136;formats.className="ps-formats";
          formats.placeholder="Например, xlsx, pdf";
          const value=edit(item).formats;
          formats.value=Array.isArray(value)?value.join(", "):value;
          formats.oninput=()=>formatEdits.set(item.id,formats.value);
          row.append(label("Обязательные форматы · можно изменить или убрать",formats))
        }
        row.append(line(button("Добавить в план",async()=>{
            await request("adopt",edit(item));selectedSteps.delete(item.id);draw();return "Добавлено в план"
          },true),button("Отклонить",async()=>{
            await request("discard",{id:item.id});selectedSteps.delete(item.id);draw();return "Предложение отклонено"
          })));
        main.append(row)
      })
    }
    async function send(step){
      const host=el("div");main.append(host);
      const next=step||data.content.steps.find(s=>!s.done && s.mode!==data.mode);
      const destination=select(step?.mode||draft.mode||next?.mode,data.mode),task=area(step?taskText(step):(draft.task??(next?taskText(next):"")),1600,4);
      task.oninput=()=>{draft.task=task.value};
      destination.onchange=()=>{
        if(task.value===next?.task)task.value="";
        draft.mode=destination.value;draft.task=task.value;
        status.textContent="Уточни задание для выбранного режима"
      };
      const shared=el("input");shared.type="checkbox";shared.checked=draft.shared??true;shared.onchange=()=>{draft.shared=shared.checked};
      const group=line(shared,el("span","Продолжить с общим планом"));
      shared.setAttribute("aria-label","Общий план проекта");
      host.append(label("Режим назначения",destination),label("Следующее задание",task),group,
        el("p","С общим планом изменения и предложения видны во всех связанных проектах. Сними флажок для независимой копии. Внешняя отправка не выполняется.","ps-muted"));
      const chosen=draft.chosen??(draft.chosen=new Set()),total=el("p","","ps-muted");
      const {files}=await request("files");
      if(!host.isConnected)return;
      for(const id of chosen)if(!files.some(f=>f.id===id))chosen.delete(id);
      if(!files.length){host.append(el("p","Доступных файлов нет. Сначала выдай результат через work_deliver."));return}
      const count=()=>{total.textContent="Выбрано "+chosen.size+" из "+files.length+" · "+
        size(files.reduce((n,f)=>n+(chosen.has(f.id)?f.size:0),0))+" · предел 32 файла / 512 МиБ"};
      const list=el("div"),search=el("input");search.type="search";search.placeholder="Имя файла";
      search.setAttribute("aria-label","Поиск материалов");
      function show(){
        list.replaceChildren();
        for(const f of files.filter(x=>x.file.toLowerCase().includes(search.value.toLowerCase()))){
          const box=el("input");box.type="checkbox";box.checked=chosen.has(f.id);
          box.onchange=()=>{if(box.checked)chosen.add(f.id);else chosen.delete(f.id);count()};
          const title=({result:"Результат",companion:"Материал выпуска",input:"Получен ранее"})[f.kind];
          const row=el("label","","ps-file");
          row.append(box,el("span",f.file),el("small",title+(f.version?" · № "+f.version:"")+" · "+size(f.size)));
          list.append(row)
        }
      }
      search.oninput=show;show();count();host.append(search,list);
      const submit=button("Создать проект с копиями",async()=>{
        if(!chosen.size)return "Выбери материалы для передачи.";
        status.textContent="Копирую материалы…";
        const r=await request("transfer",{target:destination.value,task:task.value,shared:shared.checked,ids:[...chosen]});
        host.replaceChildren(el("h3","Передано файлов · "+r.files.length));
        for(const f of r.files)host.append(el("p","sources/"+f.file));
        if(r.task)host.append(button("Вставить задание в диалог",()=>{carry=r.task;dialog.close()},true));
        nav.hidden=true;status.textContent="";
        after();return "Новый проект готов. Задание пока не отправлено."
      },true);
      const bottom=line(total,submit);bottom.classList.add("ps-footer");host.append(bottom)
    }
    function history(){
      main.append(el("h3","Связанные проекты"));
      for(const m of data.members){
        const item=el("div","","ps-item");item.append(el("b",m.title),el("p",titles[m.mode],"ps-muted"));
        if(m.project===data.key)item.append(el("small","Открыт сейчас"));
        else item.append(button("Открыть",async()=>{await request("open",{member:m.project});dialog.close()}));
        main.append(item)
      }
      main.append(el("h3","Редакции плана"));
      if(!data.history.length)main.append(el("p","Пока нет сохранённых правок."));
      for(const row of data.history){
        const item=el("div","","ps-item");
        item.append(el("b","№ "+row.rev+" · "+row.label),el("p",new Date(row.stamp*1000).toLocaleString(),"ps-muted"));
        item.append(button("Просмотреть",async b=>{
          const {content}=await request("history",{version:row.rev});
          b.remove();
          for(const [k,v] of Object.entries(content)){
            if(k==="steps"){
              for(const s of v)item.append(el("p",(s.done?"✓ ":"○ ")+titles[s.mode]+" · "+taskText(s)))
            }else if(v)item.append(el("b",fields[k]),el("p",v))
          }
          if(row.rev!==data.rev)item.append(button("Восстановить новой редакцией",async()=>{
            await request("restore",{version:row.rev});tab="brief";draw();return "План восстановлен. Файлы не изменялись."
          }))
        }));
        main.append(item)
      }
    }
    try{
      data=await request("view");
      if(work.active.id!==data.mode || !data.members.some(m=>m.project===data.key&&m.slug===work.project.id))
        throw Error("Активный проект изменился. Открой актуальную карточку.");
      draw()
    }catch(e){status.textContent=e.message||String(e)}
  }
  async function catalog(api,refresh){
    const dialog=el("dialog","","ps-dialog"),main=el("div","","ps-main");
    const close=el("button","Закрыть"),search=el("input"),mode=el("select"),filter=el("select");
    const total=el("p","Читаю карточки проектов…","ps-muted"),list=el("div");
    dialog.setAttribute("aria-label","Поиск проектов");
    close.onclick=()=>dialog.close();dialog.onclose=()=>dialog.remove();
    dialog.append(line(el("strong","Проекты всех профилей"),close),main);
    search.type="search";search.placeholder="Название, цель, этап или имя файла";
    search.setAttribute("aria-label","Поиск проектов");
    mode.setAttribute("aria-label","Профиль");filter.setAttribute("aria-label","Статус");
    mode.add(new Option("Все профили",""));
    for(const [key,name] of [["","Все проекты"],["work","Есть незакрытые этапы"],["review","На приёмке"],
       ["pending","Есть предложения"],["accepted","Сданы"]])filter.add(new Option(name,key));
    main.append(search,line(mode,filter),total,list);document.body.append(dialog);dialog.showModal();search.focus();
    let data;
    try{
      data=await api.project_space("catalog",{});
      if(!data.ok)throw Error(data.error)
    }catch(e){total.textContent=e.message;return}
    const titles=new Map(data.items.map(item=>[item.mode,item.role]));
    for(const [id,title] of titles)mode.add(new Option(title,id));
    function draw(count=25){
      const terms=search.value.toLowerCase().trim().split(/\s+/);
      const hits=data.items.filter(item=>{
        if(mode.value&&mode.value!==item.mode)return false;
        const m=item.memory;
        if(filter.value==="pending"&&!m.pending)return false;
        if(filter.value==="work"&&!m.next)return false;
        if(["review","accepted"].includes(filter.value)&&filter.value!==item.status)return false;
        const text=[item.title,item.slug,item.role,item.stage,m.goal,m.next?.task,...item.files].join(" ").toLowerCase();
        return terms.every(t=>text.includes(t))
      });
      total.textContent="Найдено "+hits.length+" из "+data.items.length+(data.skipped?" · пропущено "+data.skipped:"");
      list.replaceChildren();
      for(const item of hits.slice(0,count)){
        const box=el("div","","ps-item"),m=item.memory;
        box.append(el("b",item.title),el("p",[item.role,item.updated,item.stage].filter(Boolean).join(" · "),"ps-muted"));
        if(m.goal)box.append(el("p",m.goal.slice(0,200)));
        if(m.next)box.append(el("p","Далее · "+m.next.task.slice(0,200)));
        const facts=[m.total?"Этапы "+m.done+"/"+m.total:"",m.pending?"Предложений "+m.pending:"",
          item.files.length?"Последний файл · "+item.files.at(-1):""].filter(Boolean);
        if(facts.length)box.append(el("small",facts.join(" · ")));
        const go=el("button","Открыть проект");go.onclick=async()=>{
          go.disabled=true;
          try{
            const r=await api.project_space("catalog_open",{key:item.key,slug:item.slug,mode:item.mode});
            if(!r.ok)throw Error(r.error);
            dialog.close();await refresh()
          }catch(e){go.disabled=false;box.append(el("p",e.message))}
        };
        box.append(line(go));list.append(box)
      }
      if(hits.length>count){
        const more=el("button","Ещё проекты");more.onclick=()=>draw(count+25);list.append(more)
      }
    }
    search.oninput=mode.onchange=filter.onchange=()=>draw();draw()
  }
  function create(api,role,refresh){
    const dialog=el("dialog","","ps-dialog"),main=el("div","","ps-main");
    const close=el("button","Отмена"),title=el("input"),goal=area("",2000,5),start=el("button","Создать","ps-primary");
    const status=el("div","","ps-status");
    dialog.style.height="auto";dialog.setAttribute("aria-label","Новый проект");
    close.onclick=()=>dialog.close();dialog.onclose=()=>dialog.remove();
    title.type="search";title.maxLength=120;title.placeholder="Название проекта";
    dialog.append(line(el("strong","Новый проект · "+role.title),close),main,status);
    main.append(label("Название",title),label("Цель и ожидаемый результат",goal),line(start));
    start.onclick=async()=>{
      if(!title.value.trim()){status.textContent="Введи название";title.focus();return}
      start.disabled=true;
      try{
        const r=await api.project_space("create",{mode:role.id,title:title.value,goal:goal.value});
        if(!r.ok)throw Error(r.error);
        dialog.close();await refresh()
      }catch(e){status.textContent=e.message;start.disabled=false}
    };
    document.body.append(dialog);dialog.showModal();title.focus()
  }
  return {open,roles,catalog,create}
})();
