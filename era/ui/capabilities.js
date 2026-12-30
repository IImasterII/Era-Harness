/* One report, shared by the desktop settings and the paired phone. */
(() => {
  const names = { checked:"Сверено", files:"Есть файлы", missing:"Не хватает",
    unknown:"Уточнить", configured:"Настроено", off:"Выключено" };
  function node(tag, cls, text) {
    const item=document.createElement(tag);
    if(cls)item.className=cls;
    if(text)item.textContent=text;
    return item;
  }
  function entry(item) {
    const row=node("li","cap-item");
    const header=node("div","cap-line");
    header.append(node("strong","",item.label),node("span","cap-state "+item.state,names[item.state]));
    row.append(header);
    if(item.note)row.append(node("div","cap-note",item.note));
    if(item.mib)row.append(node("div","cap-note",item.mib.toLocaleString("ru-RU")+" МиБ"));
    for(const problem of item.issues)row.append(node("div","cap-issue",problem));
    return row;
  }
  function group(title,rows,expanded=false){
    const part=node("details","cap-group");
    part.open=expanded;
    part.append(node("summary","",title+" · "+rows.length));
    const list=node("ul","");
    for(const item of rows)list.append(entry(item));
    part.append(list);
    return part;
  }
  function show(report) {
    const {model,rows,studio,video_memory_mib:ram}=report;
    const box=node("div","cap-report");
    const vision=model.vision?"с изображениями":"только текст";
    box.append(node("strong","cap-model",model.label+" · "+vision),
      node("div","cap-note",model.boundary+" "+model.note));
    for(const issue of model.issues)box.append(node("div","cap-issue",issue));
    if(ram)box.append(node("div","cap-note","Видеопамять · свободно "+
      (ram.free/1024).toFixed(1).replace(".",",")+" из "+(ram.total/1024).toFixed(1).replace(".",",")+" ГиБ"));
    box.append(node("div","cap-server",studio.message));
    const warning = item=>item.issues.length || item.state==="unknown";
    const attention=rows.filter(warning);
    if(attention.length)box.append(group("Что проверить",attention,true));
    const rest=rows.filter(item=>!warning(item));
    if(rest.length)box.append(group("Другие возможности",rest,!attention.length));
    box.append(node("div","cap-note",report.scope));
    return box;
  }
  window.eraCapabilities = function(target,request){
    const heading=node("div","cap-line");
    const start=node("button","cap-start","Проверить");
    start.type="button";
    start.setAttribute("aria-label","Проверить возможности ПК");
    heading.append(node("strong","","Возможности ПК"),start);
    const output=node("div","cap-output");
    const status=node("div","cap-note","Голос, монтаж, модели и узлы ComfyUI. Без запуска генерации.");
    status.setAttribute("role","status");
    target.classList.add("cap-check");
    target.replaceChildren(heading,status,output);
    start.onclick=async()=>{
      if(start.disabled)return;
      start.disabled=true;
      start.textContent="Проверяю…";
      status.textContent="Сверяю программы и файлы на ПК…";
      output.replaceChildren();
      try{
        const report=await request();
        if(!start.isConnected)return;
        if(report.error){status.textContent=report.error;return;}
        output.replaceChildren(show(report));
        const count=report.rows.filter(item=>item.issues.length || item.state==="unknown").length+
          Number(Boolean(report.model.issues.length));
        const when=new Date().toLocaleTimeString("ru-RU",{hour:"2-digit",minute:"2-digit"});
        status.textContent=when+" · "+(count?"Требуют внимания · "+count:"Явных проблем не найдено");
      }catch(error){
        status.textContent=error?.response?error.message:"Нет отчёта. Проверь подключение и настройки Эры.";
      }finally{
        start.disabled=false;
        start.textContent="Обновить";
      }
    };
    return target;
  };
})();
