"use strict";
/* Global PC model selector. Never send an endpoint, path, secret or raw profile. */
window.setupModelPicker=({$,el,div,icon,button,uid,sheet,closeSheet,toast,perform,current,render})=>{
  let request=null;
  const loading=()=>!!request || !!current().state?.starting || current().state?.models?.phase==="loading";
  function blocked(){
    const {state,online,waiting}=current();
    if(!online)return "Дождись связи с ПК.";
    if(!state.live)return "Для выбора модели разреши команды на ПК.";
    if(state.starting)return "Жду связи с настольной Эрой.";
    if(!state.desktop)return "Сначала открой Эру на ПК.";
    if(!state.models?.choices?.length)return "Проверь установку моделей и перезапусти Эру на ПК.";
    if(loading())return "Подожди, пока загрузится модель.";
    if(waiting)return "Дождись передачи команды на ПК.";
    return state.models.blocked || "";
  }
  function summary(){
    const {profile:p,models:m}=current().state;
    const name=m?.restoring?p.model:request?.name || p.model;
    if(current().state.starting)return "Жду запуска Эры на ПК…";
    if(loading()){
      const seconds=m?.elapsed || 0;
      const duration=seconds<5?"…":" · "+(seconds>=60?Math.floor(seconds/60)+" мин ":"")+(seconds%60)+" с";
      return (m?.restoring?"Возвращаю ":request && !request.started?"Выбираю ":"Загружаю ")+name+duration;
    }
    if(m?.phase==="failed")return name+" · ошибка запуска";
    return name;
  }
  function notice(){
    const {models:m,profile:p}=current().state;
    if(m?.phase==="failed")return m.message || "Не удалось запустить модель. Попробуй ещё раз.";
    if(m?.restored){
      const failed=m.choices?.find(row=>row.id===m.restored.id);
      return (failed?.title || "Новая модель")+" не загрузилась. Снова выбрана "+p.model+". "+m.restored.message;
    }
    return "";
  }
  function update(){
    const {state}=current();
    const m=state.models;
    if(request){
      const receipt=state.receipt?.id===request.id ? state.receipt.result :
        state.recentCommands?.find(item=>item.id===request.id)?.result;
      if(receipt==="expired" || receipt==="rejected"){
        request=null;
        toast("ПК не принял смену модели. Проверь, свободна ли Эра.");
      }else if(m && m.version!==request.version){
        request.started=true;
        if(m.phase!=="loading"){
          const same=request.backend===m.id;
          request=null;
          toast(m.restored?"Вернулась предыдущая модель · "+state.profile.model:
            notice() || (same?"Выбрана ":"На ПК уже выбрана ")+state.profile.model);
        }
      }else if(!state.starting && Date.now()-request.time>14000){
        request=null;
        toast("Нет подтверждения смены. Проверь модель на ПК.");
      }
    }
    const options=$("modelOptions");
    if(options && !$("mask").hidden){
      const why=blocked();
      if(options.dataset.version!==(m?.version || "") || why!==options.dataset.blocked)open();
      else if(loading() && $("sheet").querySelector(".modelWait"))
        $("sheet").querySelector(".modelWait").textContent=summary();
    }
  }
  async function choose(option,version){
    if(loading())return;
    if(blocked() || current().state.models?.version!==version){open();return;}
    closeSheet();
    const op={id:uid(),backend:option.id,version,name:option.title,time:Date.now()};
    request=op;
    render();
    const result=await perform("model",{backend:option.id,modelVersion:version},[],op.id);
    // A connection failure can happen after the desktop accepted the change.
    // Resolve it via the existing receipt and version, never by resubmission.
    if(!result && request===op && current().online)request=null;
    if(current().state)render();
  }
  function open(){
    const {profile:p,models:m}=current().state;
    const warning=notice(), why=blocked();
    const options=div("stack");
    options.id="modelOptions";
    options.dataset.version=m?.version || "";
    options.dataset.blocked=why;
    for(const option of m?.choices || []){
      const selected=option.id===m.id;
      const again=selected && m.phase==="failed";
      const details=option.engine+" · "+(option.vision?"Текст и изображения":"Только текст");
      const note=again?"Повторить запуск":selected && !loading()?"Выбрана":option.note || "";
      const node=button("item modelOption",()=>selected && !again?closeSheet():choose(option,m.version),
        div("square",icon(again?"refresh":selected?"check":"cpu")),
        div("copy",el("strong","",option.title),el("small","",details),
          ...(note?[el("small","optionNote",note)]:[])));
      node.setAttribute("aria-pressed",String(selected && !again));
      node.disabled=!!why;
      options.append(node);
    }
    sheet("Модель Эры",el("p","modelIntro",p.remote?
      "Сейчас подключён внешний API. Выбор локальной модели откроет локальный диалог на обоих устройствах.":
      "На ПК работает одна модель. При смене текущая освободит память. Выбор сохранится на обоих устройствах, история локального диалога останется общей."),
      ...(warning?[el("small","modelWarning",warning)]:[]),options,
      ...(why?[el("small","modelWait",loading()?summary():why)]:[]));
    if(why)$("sheet").lastChild.textContent="Закрыть";
  }
  function home(){
    const {state}=current();
    const label=summary();
    const box=$("subtitle");
    if(!state.desktop || !state.models){
      box.textContent=state.profile.assistant+" · "+label;
      return;
    }
    const trigger=button("modelQuick",open,el("span","",state.profile.assistant+" · "+label),icon("chevron"));
    trigger.setAttribute("aria-haspopup","dialog");
    trigger.setAttribute("aria-label","Сменить модель. "+label);
    box.replaceChildren(trigger);
  }
  function card(){
    const {state}=current();
    const p=state.profile,m=state.models;
    const status=blocked() || (p.remote?"Внешний API · управление на ПК":"Локальная модель");
    const trigger=button("item modelSelector",open,div("square",icon(loading()?"clock":"cpu")),
      div("copy",el("strong","",summary()),el("small","",loading()?"Жду подтверждения от ПК":status)),icon("chevron"));
    trigger.setAttribute("aria-haspopup","dialog");
    trigger.setAttribute("aria-label","Сменить модель. "+summary()+". "+status);
    const group=div("modelGroup",el("h3","","Языковая модель"),trigger);
    if(m && notice() && !loading())group.append(el("small","modelWarning",notice()));
    return group;
  }
  return {update,card,home,loading,summary,clear(){request=null;}};
};
