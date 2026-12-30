/* Owner-controlled project handover. Never interpret filenames or reports as HTML. */
window.EraDesk=(()=>{
  function el(tag,text="",cls=""){
    const node=document.createElement(tag);node.textContent=text;
    if(cls)node.className=cls;
    return node;
  }
  const flow=(...items)=>{const box=el("div","","desk-flow");box.append(...items);return box};
  const field=(title,value="",lines=3)=>{
    const label=el("label",title),input=el(lines===1?"input":"textarea");
    if(lines!==1)input.rows=lines;
    input.value=value; label.append(input);return [label,input]
  };
  function modal(title,done){
    const dialog=el("dialog","","era-desk"), content=el("div","","desk-content");
    const status=el("div","","desk-status");status.role="status";
    const close=el("button","Закрыть","job-button");close.type="button";close.onclick=()=>dialog.close();
    const header=el("header");header.append(el("strong",title),close);
    dialog.setAttribute("aria-label",title);
    dialog.append(header,content,status);document.body.append(dialog);
    dialog.onclose=()=>{dialog.remove();done?.()};
    dialog.showModal();
    let pending=false;
    function button(text,action,main=false){
      const b=el("button",text,"job-button"+(main?" primary":""));b.type="button";
      b.onclick=async()=>{
        if(pending)return;
        pending=true;b.disabled=true;status.textContent="Выполняю…";
        try{status.textContent=(await action(b))||""}
        catch(e){status.textContent=e.message||String(e)}
        finally{pending=false;b.disabled=false}
      };
      return b
    }
    return {dialog,content,status,button}
  }
  function size(bytes){
    if(bytes<1024)return bytes+" Б";
    return bytes<1048576?Math.ceil(bytes/1024)+" КБ":(bytes/1048576).toFixed(1)+" МБ"
  }
  async function results(api,jid,done){
    const {content,status,button}=modal("Результат задачи",done);
    const call=async(action,data={})=>{
      const r=await api.job_results(action,jid,data);
      if(!r.ok)throw Error(r.error);return r
    };
    status.textContent="Получаю опись…";
    try{
      const data=await call("view");
      status.textContent="";
      const active=["queued","running","waiting_user"].includes(data.status);
      const review=data.review||{};
      content.append(el("strong",data.title),el("p",[jid,data.source&&"Из "+data.source,
        new Date(data.time*1000).toLocaleString()].filter(Boolean).join(" · "),"job-meta"));
      content.append(el("h3",review.label||"Вердикт не записан"));
      for(const [name,items] of [["Замечания",review.issues],["Проверки",review.checks]]){
        if(!items?.length)continue;
        const list=el("ul");for(const line of items)list.append(el("li",line));
        content.append(el("b",name),list)
      }
      const details=el("details");
      details.append(el("summary","Задание, результат и план"),el("pre",data.text));
      content.append(details);
      const [noteLabel,note]=field("Заметка владельца для следующей задачи",data.note);note.maxLength=4000;
      const decision=el("select");decision.setAttribute("aria-label","Решение владельца");
      for(const [key,name] of [["","Без решения"],["accepted","Принимаю"],["revise","На доработку"]])
        decision.add(new Option(name,key));
      decision.value=active?"":data.decision;decision.disabled=active;
      const save=()=>call("note",{decision:decision.value,note:note.value});
      content.append(noteLabel,flow(decision,button("Сохранить",async()=>{await save();return "Заметка сохранена"}),
        button("Отчёт в Markdown",async()=>{
          await save();const r=await call("save");return "Сохранён файл "+r.path
        })));
      content.append(el("h3","Файлы · "+data.rows.length));
      if(data.shared)content.append(el("p","Общая папка. Файлы могли изменить другие процессы.","job-meta"));
      if(!data.baseline)content.append(el("p","Нет начальной описи. Авторство файлов неизвестно.","job-meta"));
      if(data.partial)content.append(el("p","Часть файлов пропущена при обходе папки.","job-meta"));
      const search=el("input");search.type="search";search.placeholder="Имя или путь файла";
      search.setAttribute("aria-label","Поиск файлов");
      const list=el("div"),preview=el("pre"),chosen=new Set(),total=el("div","","job-meta");
      const selection=()=>{
        const bytes=data.rows.reduce((n,r)=>n+(chosen.has(r.id)?r.size:0),0);
        total.textContent="Выбрано "+chosen.size+" · "+size(bytes)
      };
      preview.hidden=true;
      const clear=button("Снять выбор",()=>{chosen.clear();show();selection()});
      function show(limit=40){
        list.replaceChildren();
        const matches=data.rows.filter(r=>r.name.toLowerCase().includes(search.value.trim().toLowerCase()));
        for(const row of matches.slice(0,limit)){
          const item=el("div","","desk-row"),label=el("label"),check=el("input");
          check.type="checkbox";check.checked=chosen.has(row.id);check.disabled=active||row.state==="removed";
          check.onchange=()=>{if(check.checked)chosen.add(row.id);else chosen.delete(row.id);selection()};
          label.append(check,el("span",row.name));item.append(label,el("small",row.label+" · "+size(row.size)));
          if(row.state!=="removed"){
            item.append(flow(button("Текст",async()=>{
              const r=await call("preview",{id:row.id});
              preview.textContent=row.name+"\n\n"+r.text+(r.truncated?"\n… Показано начало файла":"");
              preview.hidden=false;preview.scrollIntoView({block:"nearest"})
            }),button("В папке",async()=>{await call("reveal",{id:row.id})})))
          }
          list.append(item)
        }
        if(!matches.length)list.append(el("p","Нет файлов для отображения","job-meta"));
        if(limit<matches.length)list.append(button("Показать ещё",()=>show(limit+40)))
      }
      search.oninput=()=>show();selection();show();
      content.append(search,list,preview);
      if(active)return;
      if(!data.shared)content.append(button("Создать копию папки проекта",async()=>{
        const result=await api.archive_action("create",{job:jid});
        if(!result.ok)throw Error(result.error);
        return "Архив проекта · "+result.count+" файлов · "+result.path
      }),el("p","Архив включает доступные файлы всей папки проекта, в том числе не отмеченные выше. Скрытые и служебные файлы пропускаются.","job-meta"));
      content.append(el("h3","Передать в новую задачу"),flow(total,clear),
        el("p","В новую папку попадут отчёт с заметкой и копии выбранных файлов. Запуск вручную из очереди.","job-meta"));
      const [taskLabel,task]=field("Что сделать дальше","",4);
      task.maxLength=12000;
      content.append(taskLabel,flow(button("Подготовить проверку",()=>{
        if(task.value.trim())return "В поле уже есть задание";
        task.value="Сопоставь переданные материалы с исходным заданием и критериями. Проверь воспроизводимость результата в копии. Запиши, что проверено, что осталось неизвестным и какие шаги нужны дальше, в ПРОВЕРКА.md. Исходники не исправляй.";
        task.focus()
      }),button("Создать и отложить",async b=>{
        if(!task.value.trim())throw Error("Введи задание");
        await save();
        const r=await call("handover",{task:task.value,note:note.value,ids:[...chosen]});
        b.remove();task.readOnly=true;
        return "Создана "+r.id+". Закрой окно и выбери «В очередь» на её карточке."
      },true)))
    }catch(e){status.textContent=e.message||String(e)}
  }

  const starters=[
    ["Исследование","Сформулируй вопрос и границы исследования. Раздели факты и оценки. Для существенных цифр приведи первоисточник, дату и единицы измерения. Сопоставь противоречия и явно укажи пробелы. Подготовь отчёт и краткую таблицу выводов."],
    ["Разработка","Изучи структуру проекта и ограничения. Опиши сценарий от запуска до результата. Реализуй его целиком, сохрани совместимость и чужие изменения. Зафиксируй изменённые файлы, способ запуска и ожидаемый результат. Укажи, какие проверки действительно выполнены."],
    ["Инженерный расчёт","Раздели исходные данные, допущения и неизвестные. Укажи размерности, формулы, расчётный случай и границы применимости. Приведи пример ручного расчёта, чувствительность к ключевому параметру и редактируемую таблицу."],
    ["Разбор данных","Сохрани исходные данные. Опиши структуру и правила очистки. Отдельно учти пропуски и дубликаты. Подготовь воспроизводимый расчёт, таблицу итогов и графики с единицами и подписями."],
    ["Аудит без правок","Не меняй исходные файлы. Проследи основные сценарии пользователя. Для каждого замечания укажи место, способ воспроизведения, влияние и приоритет. Отдели подтверждённое от предположений. Сохрани отдельный отчёт."],
    ["Передача проекта","Подготовь в корне проекта файл СТАРТ.md. Укажи точку входа, необходимые зависимости, карту модулей, изменённые файлы, незавершённые задачи, ограничения и точные шаги следующего исполнителя. Не включай ключи и пароли."]
  ];
  async function templates(api,input){
    const {dialog,content,status,button}=modal("Сценарии работы");
    const call=async(action,body={})=>{
      const r=await api.job_presets(action,body);if(!r.ok)throw Error(r.error);return r.items
    };
    const [titleLabel,title]=field("Название своего сценария","",1);
    const [bodyLabel,body]=field("Задание",input.value,6);
    title.maxLength=70;body.maxLength=12000;
    const shelf=el("div","","desk-flow");
    function load(name,text){
      title.value=name;body.value=text;body.focus()
    }
    const defaults=flow(...starters.map(([name,text])=>button(name,()=>load(name,text))));
    function draw(items){
      shelf.replaceChildren();
      for(const item of items){
        const remove=button("Убрать",async b=>{
          if(b.dataset.confirm!=="yes"){
            b.dataset.confirm="yes";b.textContent="Точно убрать?";
            setTimeout(()=>{b.dataset.confirm="";b.textContent="Убрать"},3500);
            return "Повтори нажатие, чтобы удалить этот сценарий"
          }
          draw(await call("remove",{id:item.id}))
        });
        shelf.append(flow(button(item.title,()=>load(item.title,item.text)),remove))
      }
    }
    content.append(el("b","Встроенные сценарии"),defaults,el("b","Мои сценарии"),shelf,titleLabel,bodyLabel,
      flow(button("Сохранить копию",async()=>{
        draw(await call("add",{title:title.value,text:body.value}));return "Добавлено в мои сценарии"
      }),button("Подставить в форму",()=>{
        if(!body.value.trim())return "Пустой сценарий";
        input.value=body.value;dialog.close();input.focus()
      }),button("Дополнить задание",()=>{
        input.value=[input.value.trim(),body.value.trim()].filter(Boolean).join("\n\n");dialog.close();input.focus()
      },true)));
    try{draw(await call("list"))}catch(e){status.textContent=e.message||String(e)}
  }
  async function backups(api){
    const {content,status,button}=modal("Резервные копии");
    const call=async(action,data={})=>{
      const r=await api.archive_action(action,data);
      if(!r.ok)throw Error(r.error);return r
    };
    const options={};
    function option(id,label){
      const node=el("label"),box=el("input");box.type="checkbox";
      node.append(box,document.createTextNode(" "+label));options[id]=box;return node
    }
    const list=el("div");
    async function refresh(){
      const r=await call("list");
      list.replaceChildren();
      if(!r.items.length){list.append(el("p","Копий пока нет."));return}
      list.append(button("Открыть папку копий",async()=>{await api.open_path(r.folder)}));
      for(const row of r.items){
        const line=el("div","","desk-row");
        line.append(el("b",(row.name.startsWith("era-project-")?"Проект":"Состояние")+" · "+
          new Date(row.at*1000).toLocaleString()),el("p",row.name+" · "+size(row.size),"job-meta"),
          button("Восстановить отдельно",async()=>{
            const out=await call("recover",{name:row.name});
            line.append(button("Показать файлы",async()=>{await api.open_path(out.path)}));
            return "Восстановлено "+out.count+" файлов в "+out.path
          }));
        list.append(line)
      }
    }
    content.append(el("p","Основная копия включает журнал Эры, задачи, сценарии, описи и состояние режима. Архивы локальные, без шифрования. В них могут быть личные сведения."),
      option("code","Добавить исходники приложения и ресурсы"),
      option("memory","Добавить память и диалоги"),
      el("p","Модели, config.yaml, внутренние сессии Harness и рабочие папки не включаются. Копия папки проекта доступна через «Результат и файлы».","job-meta"),
      button("Создать копию",async()=>{
        const r=await call("create",{code:options.code.checked,memory:options.memory.checked});
        await refresh();return "Создано · "+r.count+" файлов · "+size(r.size)
      },true),el("h3","Архивы"),el("p","При восстановлении Эра создаст новую папку. Текущие файлы и рабочая база останутся на месте.","job-meta"),list);
    try{await refresh()}catch(e){status.textContent=e.message||String(e)}
  }
  return {results,templates,backups}
})();
