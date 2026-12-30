"use strict";

// A quote, a participant label and a seek target always come from the recording.
window.eraLecture = function(item, ui) {
  const {el, div, button, icon, label, download, seek, runRecord, speakButton, editable}=ui;
  const {segments}=item.result;
  const status=item.notes?.status;
  const canListen=seg=>button("offset",()=>seek(seg.start),icon("play"),label(seg.start),
    el("strong","",seg.speaker?(item.labels[seg.speaker]||"Голос "+seg.speaker):""));

  function cite(row,question) {
    const excerpts=el("details","noteSources",
      el("summary","",question?"Ответ в записи":"Сверить с записью"));
    const refs=row.refs.map(n=>segments[n-1]);
    if(question && row.answer)excerpts.append(div("prose quoteAnswer","«"+row.answer+"»"));
    for(const [i,seg] of refs.entries()) {
      if(question || i>0)excerpts.append(canListen(seg));
      excerpts.append(div("prose",seg.text));
    }
    const line=div("noteItem",div("prose",row.text));
    if(!question)line.append(div("lineTools",canListen(refs[0]),excerpts));
    else line.append(excerpts);
    return line;
  }

  function renderNotes() {
    const notes=item.notes;
    const box=div("noteBody");
    const one=notes.chapters.length===1;
    box.append(div("row between",el("small","",notes.model),
      download("/api/deliveries/"+notes.file,"Era-notes-"+item.id.slice(0,8)+".txt","Конспект TXT")));
    box.append(el("small","","Сверяй выводы с записью. Метка времени откроет исходную фразу."));
    notes.chapters.forEach((chapter,n)=>{
      function fill(node) {
        const spoken=chapter.points.map(r=>r.text).join("\n");
        node.append(div("row between",el("h3","","Главное"),...(editable?[speakButton(spoken)]:[])),
          ...chapter.points.map(row=>cite(row,false)),el("h3","","Проверь себя"),
          ...chapter.questions.map(row=>cite(row,true)));
      }
      if(one)return fill(box);
      const begin=segments[chapter.first-1].start,end=segments[chapter.last-1].end;
      const section=el("details","noteChapter",
        el("summary","","Часть "+(n+1)+" · "+label(begin)+" – "+label(end)));
      function open() {
        if(section.open && section.childElementCount===1)fill(section);
      }
      section.ontoggle=open;
      section.open=n===0;
      open();box.append(section);
    });
    return box;
  }

  function fullText() {
    const filter=el("input","audioName");
    filter.type="search";filter.placeholder="Найти в расшифровке";
    filter.setAttribute("aria-label",filter.placeholder);
    filter.value=ui.state.query||"";
    const lines=div("transcript"), stats=el("small","");
    stats.setAttribute("aria-live","polite");
    let matches=segments,shown=0;
    const more=button("action",append,"Ещё реплики");
    function append() {
      for(const seg of matches.slice(shown,shown+60)){
        lines.append(div("speechLine",canListen(seg),div("prose",seg.text)));
        ++shown;
      }
      more.hidden=shown>=matches.length;
      stats.textContent=matches.length?"Показано "+shown+" из "+matches.length:"Совпадений нет";
      stats.hidden=!filter.value && matches.length<=60;
    }
    const norm=s=>s.toLowerCase().replaceAll("ё","е");
    function find() {
      const query=norm(filter.value.trim());
      ui.state.query=filter.value;
      matches=query?segments.filter(seg=>norm(seg.text).includes(query)):segments;
      shown=0;lines.replaceChildren();append();
    }
    filter.oninput=find;
    find();
    return div("noteBody",div("row between",el("h3","","Расшифровка"),
      ...(editable?[speakButton(item.result.text)]:[])),filter,stats,lines,more);
  }

  const body=div("noteBody");
  if(status==="ready"){
    const tabs=div("lectureTabs");
    const content=div("");
    let transcript,notes;
    const select=showText=>{
      ui.state.view=showText?"text":"notes";
      read.setAttribute("aria-pressed",String(showText));
      overview.setAttribute("aria-pressed",String(!showText));
      content.replaceChildren(showText?(transcript||=fullText()):(notes||=renderNotes()));
    };
    const overview=button("",()=>select(false),"Конспект");
    const read=button("",()=>select(true),"Расшифровка");
    tabs.append(overview,read);select(ui.state.view==="text");
    body.append(tabs,content);
  } else {
    if(status==="running"){
      const meter=el("progress");meter.max=100;meter.value=item.notes.progress||0;
      meter.setAttribute("aria-label","Подготовка конспекта");
      const info=div("card",el("h3","","Готовлю конспект"),meter,
        el("small","","Модель работает на ПК. Можно закрыть страницу."));
      if(item.notes.stop)info.append(button("action",()=>runRecord(item.id,"cancel_notes",
        {token:item.notes.stop}),"Остановить конспект"));
      body.append(info);
    }else if(item.kind==="lecture" && editable){
      if(item.notes?.error)body.append(el("small","danger",item.notes.error));
      body.append(button("primary",()=>{
        ui.state.view="notes";
        runRecord(item.id,"notes",{textVersion:item.textVersion});
      },icon("book"),"Конспект и вопросы"),
      el("small","","Нужна открытая Эра с локальной Qwen4 или Mistral. Расшифровка остаётся на ПК."));
    }
    body.append(fullText());
  }
  return body;
};
