(() => {
  "use strict";
  window.setupWork = ({$,el,div,button,icon,photo,download,api,toast,sheet,closeSheet,enter,current,onDraft}) => {
    const input = /\.(png|jpe?g|webp|txt|md|csv|tsv|json|pdf|docx|xlsx|pptx)$/i;
    const image = /\.(png|jpe?g|webp|gif|bmp|avif)$/i;
    const audio = /\.(wav|ogg|m4a|aac|mp3|opus|flac)$/i;
    const video = /\.(mp4|webm|mov)$/i;
    const text = /\.(txt|md|json|csv|tsv|srt|vtt|html?|docx|xlsx|pptx)$/i;
    const mib = 1024 * 1024;
    const size = n => n >= mib ? (n/mib).toLocaleString("ru-RU",{maximumFractionDigits:1})+" МБ" :
      n >= 1024 ? Math.ceil(n/1024)+" КБ" : n+" Б";
    let files = [], epoch=0;
    function action(name,label,fn) {
      const b=button("round fileTool",fn,icon(name));
      b.setAttribute("aria-label",label);
      b.title=label;
      return b;
    }
    function copy(value) {
      return action("copy","Скопировать текст",async()=>{
        try {
          await navigator.clipboard.writeText(value);
          toast("Текст скопирован");
        } catch {
          const box=el("textarea","selectText");
          box.value=value;
          box.readOnly=true;
          sheet("Скопируй выделенный текст",box);
          box.focus();box.select();
        }
      });
    }
    function chips() {
      $("attached").hidden=!files.length;
      $("attached").replaceChildren(...files.map((file,index)=>{
        const b=button("fileChip",()=>{
          if(current().sending)return;
          files.splice(index,1);
          chips();onDraft();
        },el("span","",file.name),icon("close"));
        b.setAttribute("aria-label","Убрать "+file.name);
        return b;
      }));
    }
    function clear() { files=[];epoch++;$("file").value="";chips(); }
    function add(items) {
      if(!items.length)return false;
      if(current().sending){
        toast("Файлы не добавлены. Дождись отправки и выбери их ещё раз.");
        return false;
      }
      const next=files.concat(items);
      if(next.length>6 || next.reduce((n,f)=>n+f.size,0)>32*mib) {
        toast("Поместится до 6 файлов общим размером до 32 МБ.");
        return false;
      }
      if(next.some(f=>!input.test(f.name) || f.size>12*mib || !f.size)) {
        toast("Нужны непустые фото, текст, таблицы, презентации или PDF до 12 МБ каждый.");
        return false;
      }
      files=next;
      chips();onDraft();
      return true;
    }
    $("file").onchange=()=>{
      add(Array.from($("file").files));
      $("file").value="";
    };
    function list(items,route="deliveries",source=null) {
      return (items || []).map(f=>{
        const name=f.name.split(/[\\/]/).pop(),url="/api/"+route+"/"+f.id;
        const open=()=>preview(f,name,url,source);
        let tile=div("square",icon(image.test(name)?"image":video.test(name)?"movie":audio.test(name)?"audio":"file"));
        if(image.test(name)) {
          const img=photo(url+"?view=thumb",name,"thumb");
          img.onerror=()=>img.replaceWith(div("square",icon("image")));
          tile=img;
        }
        const meta=[name.includes(".")?name.split(".").pop().toUpperCase():"Файл",size(f.size)];
        if(f.expires)meta.push("до "+new Date(f.expires*1000).toLocaleString("ru-RU",{day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"}));
        if(f.version)meta.push("Версия "+f.version);
        if(f.at)meta.push(String(f.at).slice(0,10).split("-").reverse().join("."));
        const header=f.title || name;
        const b=button("openOutput",open,tile,div("copy",el("strong","",header),el("small","",meta.join("  ·  "))));
        const link=download(url,name,"");
        link.setAttribute("aria-label",(link.dataset.gallery?"В галерею · ":"Сохранить ")+name);
        link.className="round fileTool";
        return div("output",b,link);
      });
    }
    // Reuse the already authenticated preview. No second HTTP request or image bridge.
    let closeViewer=null;
    function closeZoom(restore=true) {
      if(!closeViewer)return false;
      closeViewer(restore);
      return true;
    }
    function enlarge(img,opener,name) {
      if(closeViewer || !img.naturalWidth || !img.naturalHeight)return;
      const sheet=$("sheet"), top=sheet.scrollTop;
      const points=new Map(), w=img.naturalWidth,h=img.naturalHeight;
      let W=0,H=0,x=0,y=0,z=1,fit=1,start=null,lastTap=null;
      const less=action("minus","Уменьшить",()=>zoom(z/1.55));
      const more=action("plus","Увеличить",()=>zoom(z*1.55));
      const leave=action("close","Вернуться к файлу",()=>closeZoom());
      const amount=el("output");
      const reset=button("chip viewFit",()=>zoom(atFit()?(fit<=.95?1:2):fit));
      const stage=div("viewStage",img);
      stage.tabIndex=0;
      stage.setAttribute("aria-label","Двойное касание меняет масштаб. Перетащи изображение или раздвинь двумя пальцами.");
      const tool=div("viewControls",less,amount,more,reset);
      const viewer=div("imageView",div("viewHead",el("strong","",name),leave),stage,tool);
      viewer.setAttribute("role","dialog");
      viewer.setAttribute("aria-label","Просмотр изображения");
      viewer.setAttribute("aria-modal","true");
      img.draggable=false;
      img.style.width=w+"px";
      img.style.height=h+"px";
      const limit=5;
      const atFit=()=>z<=fit+.0001;
      const clip=(size,rendered,n)=>rendered<=size?(size-rendered)/2:Math.max(size-rendered,Math.min(0,n));
      function paint() {
        x=clip(W,w*z,x);y=clip(H,h*z,y);
        img.style.transform="translate3d("+x+"px,"+y+"px,0) scale("+z+")";
        amount.textContent=Math.round(100*z)+"%";
        less.disabled=atFit();
        more.disabled=z>=limit-.0001;
        reset.textContent=atFit()?(fit<=.95?"100%":"Увеличить"):"Целиком";
        stage.classList.toggle("movable",!atFit());
      }
      function zoom(next,tx=W/2,ty=H/2,px=tx,py=ty) {
        const value=Math.min(limit,Math.max(fit,next));
        x=tx-(px-x)*value/z;y=ty-(py-y)*value/z;
        z=value;
        paint();
      }
      function layout() {
        const oldW=W,oldH=H,wasFit=atFit();
        W=stage.clientWidth;H=stage.clientHeight;
        if(!W || !H)return;
        fit=Math.min(1,W/w,H/h);
        zoom(wasFit?fit:z,W/2,H/2,oldW/2,oldH/2);
      }
      function point(e) {
        const rect=stage.getBoundingClientRect();
        return [e.clientX-rect.left,e.clientY-rect.top];
      }
      function gesture() {
        const [a,b]=points.values();
        return b?[(a[0]+b[0])/2,(a[1]+b[1])/2,Math.max(2,Math.hypot(a[0]-b[0],a[1]-b[1]))]:[...a,0];
      }
      stage.onpointerdown=e=>{
        if(points.size>=2 || e.button!==0)return;
        e.preventDefault();
        stage.setPointerCapture(e.pointerId);
        const p=point(e);
        points.set(e.pointerId,p);
        start=points.size===1?[...p,performance.now()]:null;
        if(!start)lastTap=null;
      };
      stage.onpointermove=e=>{
        if(!points.has(e.pointerId))return;
        const [a,b,d]=gesture();
        points.set(e.pointerId,point(e));
        const [cx,cy,r]=gesture();
        if(start && Math.hypot(cx-start[0],cy-start[1])>8)start=null;
        zoom(d?z*r/d:z,cx,cy,a,b);
      };
      stage.onlostpointercapture=stage.onpointercancel=stage.onpointerup=e=>{
        if(!points.delete(e.pointerId))return;
        const t=performance.now();
        if(start && t-start[2]<350 && e.type==="pointerup") {
          const [a,b]=point(e);
          if(lastTap && t-lastTap[2]<380 && Math.hypot(lastTap[0]-a,lastTap[1]-b)<40){
            zoom(atFit()?(fit<=.95?1:2):fit,a,b);
            lastTap=null;
          } else lastTap=[a,b,t];
        } else lastTap=null;
        start=null;
      };
      stage.addEventListener("wheel",e=>{
        e.preventDefault();zoom(z*Math.exp(-Math.sign(e.deltaY)*.2),...point(e));
      },{passive:false});
      stage.onkeydown=e=>{
        if(e.key==="+"||e.key==="=")zoom(z*1.55);
        else if(e.key==="-")zoom(z/1.55);
        else if(e.key==="0")zoom(fit);
        else if(e.key==="ArrowLeft")zoom(z,80,0,0,0);
        else if(e.key==="ArrowRight")zoom(z,-80,0,0,0);
        else if(e.key==="ArrowUp")zoom(z,0,80,0,0);
        else if(e.key==="ArrowDown")zoom(z,0,-80,0,0);
        else return;
        e.preventDefault();
      };
      sheet.hidden=true;
      $("mask").append(viewer);
      const resize=window.ResizeObserver ? new ResizeObserver(layout):null;
      resize?.observe(stage);
      window.addEventListener("resize",layout);
      closeViewer=restore=>{
        closeViewer=null;
        window.removeEventListener("resize",layout);
        resize?.disconnect();
        viewer.remove();
        sheet.hidden=false;
        img.style.removeProperty("transform");
        img.style.removeProperty("width");
        img.style.removeProperty("height");
        opener.prepend(img);
        if(restore){
          sheet.scrollTop=top;
          opener.focus({preventScroll:true});
        }
      };
      layout();
      stage.focus({preventScroll:true});
    }

    async function preview(f,name,url,source) {
      const reading=text.test(name);
      const box=div(reading?"preview reading":"preview");
      const meta=size(f.size)+(f.version?"  ·  Версия "+f.version:"");
      const summary=f.summary?[el("p","prose",f.summary)]:[];
      const save=download(url,name,reading?"Сохранить":"Сохранить на телефон");
      save.setAttribute("aria-label",save.dataset.gallery?"Сохранить в галерею":"Сохранить на телефон");
      const actions=div("row docActions");
      const nodes=reading?[box,actions]:[el("small","",meta),box,...summary];
      const addAction=node=>reading?actions.append(node):nodes.push(node);
      addAction(save);
      if(save.dataset.gallery){
        const folder=download(url,name,"Выбрать папку",true);
        folder.className="action chooseFolder";addAction(folder);
      }
      const id=epoch;
      if(input.test(name) && f.size<=12*mib && !current().sending && !current().talking) {
        const b=button("action",async()=>{
          b.disabled=true;
          const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),45000);
          try {
            const res=await fetch(url,{cache:"no-store",redirect:"error",signal:controller.signal});
            if(!res.ok || Number(res.headers.get("Content-Length"))!==f.size)throw Error();
            const file=new File([await res.blob()],name);
            if(epoch!==id || !box.isConnected || !current().logged || file.size!==f.size)return;
            if(add([file])) {
              closeSheet();enter("thread");
              $("message").focus();
            }
          } catch { if(box.isConnected)toast("Не удалось приложить файл. Проверь доступ к ПК."); }
          finally {clearTimeout(timer);b.disabled=false;}
        },icon("plus"),reading?"Приложить":"Приложить к сообщению");
        b.setAttribute("aria-label","Приложить к сообщению");
        addAction(b);
      }
      sheet(name,...nodes);
      const fail=()=>box.replaceChildren(el("p","","Предпросмотр недоступен. Проверь, сохранился ли файл на ПК."));
      if(image.test(name)){
        const img=photo(url+"?view=image",name);
        img.loading="eager";
        img.onerror=fail;
        const open=button("photoOpen",()=>enlarge(img,open,name),img,
          el("span","photoHint",icon("plus"),"Увеличить"));
        open.setAttribute("aria-label","Увеличить изображение");
        open.setAttribute("aria-haspopup","dialog");
        box.append(open);
      } else if(video.test(name) || audio.test(name)) {
        const media=el(video.test(name)?"video":"audio");
        media.controls=true;
        media.playsInline=true;
        media.preload="metadata";
        media.onerror=fail;
        media.src=url+"?view=media";
        box.append(media);
      } else if(reading) {
        box.append(el("p","","Загружаю текст…"));
        try {
          const item=await api(url.slice(5)+"?view=text");
          if(!box.isConnected)return;
          const markdown=/\.md$/i.test(name);
          const tables=Array.isArray(item.blocks) && item.blocks.length;
          const label=item.truncated?"Показано начало файла":markdown?"Markdown":tables?name.split(".").pop().toUpperCase():
            /\.html?$/i.test(name)?"Исходный код":"Текст файла";
          const tools=div("row between",el("small","",label+" · "+meta),copy(item.text));
          const raw=div("prose document",item.text);
          const pane=div("readingPane");
          pane.tabIndex=0;
          pane.setAttribute("role","region");
          pane.setAttribute("aria-label",name);
          box.replaceChildren(tools,pane);
          const show=node=>pane.replaceChildren(node,...summary);
          if(markdown || tables){
            const formatted=tables?tabular(item.blocks):present(item.text,"prose document");
            const plain=markdown?"Исходник":"Текст";
            let lastPosition=0;
            const toggle=button("chip mdSource",()=>{
              const showSource=formatted.isConnected;
              toggle.textContent=showSource?(tables?"Таблица":"С оформлением"):plain;
              const previous=pane.scrollTop;
              show(showSource?raw:formatted);
              pane.scrollTop=lastPosition;
              lastPosition=previous;
            },plain);
            tools.insertBefore(toggle,tools.lastChild);
            show(formatted);
          } else show(raw);
          if(source && !item.truncated)compareControl(tools,pane,item.text,source,meta);
        } catch(err) {if(err.response)box.replaceChildren(el("p","",err.message));else fail();}
      } else {
        box.append(div("square",icon("file")),el("p","","Сохрани файл и открой его в приложении на телефоне."));
      }
    }
    function compareControl(tools,pane,text,source,meta){
      const label=tools.firstElementChild, copyAction=tools.lastElementChild;
      const mode=tools.querySelector(".mdSource"), heading=label.textContent;
      const short=mode?meta:heading;
      label.textContent=short;
      let changes=null;
      const compare=button("chip compareInput",async()=>{
        if(changes && !changes.hidden){
          changes.hidden=true;pane.hidden=false;
          if(mode)mode.hidden=false;
          copyAction.hidden=false;
          label.textContent=short;
          compare.textContent="Сравнить";
          compare.setAttribute("aria-pressed","false");
          return;
        }
        if(!changes){
          compare.disabled=true;
          compare.textContent="Сверяю…";
          try{
            const original=await api("inputs/"+source.id+"?view=text");
            if(!pane.isConnected || !current().logged)return;
            if(original.truncated || typeof original.text!=="string")throw Error();
            changes=compareText(original.text,text);
            pane.after(changes);
          }catch{
            if(pane.isConnected)toast("Не удалось сверить исходное вложение. Проверь доступ к файлу на ПК.");
            return;
          }finally{
            compare.textContent="Сравнить";
            compare.disabled=false;
          }
        }
        pane.hidden=true;changes.hidden=false;
        if(mode)mode.hidden=true;
        copyAction.hidden=true;
        label.textContent="Сравнение с вложением";
        compare.textContent="К файлу";
        compare.setAttribute("aria-pressed","true");
      },"Сравнить");
      compare.setAttribute("aria-pressed","false");
      tools.classList.add("canCompare");
      tools.insertBefore(compare,copyAction);
    }

    // Compare only the two verified text previews. Bound both scans and DOM size on mobile.
    function compareText(before,after){
      const box=div("readingPane changes");
      box.setAttribute("role","region");
      box.setAttribute("aria-label","Изменения в тексте");
      box.tabIndex=0;
      const normal=s=>s.replace(/\r\n?/g,"\n");
      const a=normal(before),b=normal(after);
      if(a===b){
        box.append(div("document",before===after?"Текст совпадает.":"Отличаются только переносы строк."));
        return box;
      }
      function lines(s){
        // A large text with many short lines must not produce an unbounded array.
        const rows=s.split("\n",20001);
        return rows.length>20000?null:rows;
      }
      const left=lines(a),right=lines(b);
      if(!left || !right){
        box.append(div("document","Текст изменён. Для построчного просмотра доступно до 20 000 строк."));
        return box;
      }
      let first=0,last=0;
      const limit=Math.min(left.length,right.length);
      while(first<limit && left[first]===right[first])first++;
      while(last<limit-first && left[left.length-last-1]===right[right.length-last-1])last++;
      const prev=left.length-first-last, next=right.length-first-last;
      const describe=n=>n===1?"Строка "+(first+1):"Строки "+(first+1)+"–"+(first+n);
      function insideWord(s,i){
        const word=/[\wа-яё]/i;
        return word.test(s[i-1] || "") && word.test(s[i] || "") ||
          /\d[:.,]\d/.test(s.slice(Math.max(0,i-2),i+2));
      }
      function add(which,line,start,end){
        const caption=which==="before"?"Было":"Стало";
        const body=div("changedText");
        if(!line)body.append(el("i","","Пустая строка"));
        else{
          const from=Math.max(0,start-85),to=Math.min(line.length,end+85);
          const changed=line.slice(start,Math.min(end,start+300));
          body.append((from?"…":"")+line.slice(from,start),
            el("mark","",changed+(end-start>300?"…":"")),
            line.slice(end,to)+(to<line.length?"…":""));
        }
        box.append(div("changeLine "+which,el("small","",caption),body));
      }
      if(prev===next){
        let count=0;
        for(let n=first;n<left.length-last;n++){
          const old=left[n],now=right[n];
          if(old===now)continue;
          count++;
          if(count>16)continue;
          let start=0,end=0;
          const width=Math.min(old.length,now.length);
          while(start<width && old[start]===now[start])start++;
          while(end<width-start && old[old.length-end-1]===now[now.length-end-1])end++;
          // Highlight readable words, times and numbers instead of isolated changed digits.
          const minStart=Math.max(0,start-60),minEnd=Math.max(0,end-60);
          while(start>minStart && (insideWord(old,start) || insideWord(now,start)))start--;
          while(end>minEnd && (insideWord(old,old.length-end) || insideWord(now,now.length-end)))end--;
          // Keep surrogate pairs intact when two adjacent characters share the same high part.
          if(start && /[\uD800-\uDBFF]/.test(old[start-1]))start--;
          if(end && /[\uDC00-\uDFFF]/.test(old[old.length-end]))end--;
          box.append(el("strong","","Строка "+(n+1)));
          add("before",old,start,old.length-end);
          add("after",now,start,now.length-end);
        }
        if(count>16)box.append(el("small","","Показаны первые 16 отличающихся строк из "+count+"."));
      }else{
        // Line insertions or deletions shift later positions. Show the complete affected
        // span on each side instead of pairing unrelated lines.
        for(const [rows,num,which] of [[left,prev,"before"],[right,next,"after"]]){
          if(!num)continue;
          const change=prev && next?"":which==="before"?(num===1?"Удалена ":"Удалены "):(num===1?"Добавлена ":"Добавлены ");
          box.append(el("strong","",change?change+describe(num).toLowerCase():describe(num)));
          const chunk=rows.slice(first,first+Math.min(num,12)).join("\n");
          add(which,chunk,0,chunk.length);
          if(num>12)box.append(el("small","","Показаны первые 12 строк фрагмента."));
        }
      }
      return box;
    }
    // Office and delimited cells are literal text, including formulas, HTML and Markdown.
    function tabular(blocks) {
      const box=div("prose document mdText officeView");
      for(const block of blocks){
        if(typeof block.text==="string"){
          box.append(el("p","",block.text));
          continue;
        }
        const table=el("table"), body=el("tbody");
        const wrap=div("mdTable officeTable",table);
        wrap.tabIndex=0;
        wrap.setAttribute("role","region");
        wrap.setAttribute("aria-label","Таблица. Прокручивай вбок для просмотра остальных столбцов.");
        for(const [i,cells] of block.rows.entries()){
          const row=el("tr");
          for(const value of cells){
            const cell=el(i?"td":"th","",el("span","",String(value)));
            if(!i)cell.scope="col";
            row.append(cell);
          }
          if(i)body.append(row);
          else table.append(el("thead","",row));
        }
        table.append(body);
        box.append(wrap);
      }
      requestAnimationFrame(()=>{
        for(const wrap of box.querySelectorAll(".mdTable")){
          if(wrap.scrollWidth<=wrap.clientWidth+1)continue;
          const hint=el("small","tableHint","Проведи вбок, чтобы увидеть все столбцы");
          wrap.before(hint);
        }
      });
      return box;
    }
    // The model may supply HTML or arbitrary URLs. Tokens only create fixed elements
    // and text nodes. Link and image destinations are displayed, never followed.
    function present(value,classes="bubble") {
      const box=div(classes+" mdText");
      if(value.length>262144 || !/[\n\r\x60*_\\[~]|^(?:#{1,6}|>|[-+•]|\d+[.)])\s/.test(value)){
        box.textContent=value;
        return box;
      }
      // Keep adversarial or heavily formatted output cheap on older WebViews.
      // If the node budget runs out, preserve the entire answer in plain text.
      let budget=6000;
      const limit={};
      function node(parent,tag,cls="",...content) {
        if(--budget<0)throw limit;
        const child=el(tag,cls,...content);
        parent.append(child);
        return child;
      }
      function inline(parent,s) {
        const tokens=/\\([\\\x60*_~[\]()>#+.!|-])|(\x60{1,2})([^\x60\n]+)\2|!?\[([^\]\n]{0,256})\]\(([^()\n]{1,2048})\)|\*{1,3}|_{1,3}|~~/g;
        const stack=[];
        let out=parent,offset=0,m;
        while((m=tokens.exec(s))){
          if(--budget<0)throw limit;
          const mark=m[0], before=s[m.index-1] || "", after=s[tokens.lastIndex] || "";
          if(m.index>offset)out.append(s.slice(offset,m.index));
          offset=tokens.lastIndex;
          if(m[1])out.append(m[1]);
          else if(m[2])node(out,"code","",m[3]);
          else if(m[5]){
            if(m[4])out.append(m[4]+" ");
            node(out,"bdi","mdAddress",m[5]);
          } else if(mark.startsWith("_") && /[\p{L}\p{N}]/u.test(before) && /[\p{L}\p{N}]/u.test(after)){
            out.append(mark);
          } else if(stack.length && stack[stack.length-1].mark===mark && /\S/.test(before)){
            out=stack.pop().parent;
          } else if(/\S/.test(after) && stack.length<4){
            const tag=mark==="~~"?"del":mark.length===1?"em":"strong";
            const wrapper=node(out,tag);
            stack.push({parent:out,mark,wrapper});
            out=mark.length===3?node(wrapper,"em"):wrapper;
          } else out.append(mark);
        }
        if(offset<s.length)out.append(s.slice(offset));
        for(const {mark,wrapper} of stack.reverse()){
          const content=mark.length===3?wrapper.firstChild:wrapper;
          wrapper.before(mark);
          while(content.firstChild)wrapper.before(content.firstChild);
          wrapper.remove();
        }
      }
      function cells(line) {
        const text=line.trim();
        const parts=[];
        let start=text.startsWith("|")?1:0, code=false;
        for(let i=start;i<text.length;i++){
          if(text[i]==="\\"){i++;continue;}
          if(text[i]==="\x60")code=!code;
          if(!code && text[i]==="|"){
            parts.push(text.slice(start,i).trim());
            start=i+1;
          }
        }
        if(start<text.length)parts.push(text.slice(start).trim());
        return parts;
      }
      function blocks(parent,lines,depth=0) {
        let para=[];
        function flush(){
          if(!para.length)return;
          inline(node(parent,"p"),para.join("\n"));
          para=[];
        }
        const bullet=/^( {0,12})([-+*•]|(\d{1,9})[.)])[ \t]+(.*)$/;
        for(let i=0;i<lines.length;){
          const line=lines[i++];
          if(!line.trim()){flush();continue;}
          const fence=/^ {0,3}(\x60{3,}|~{3,})/.exec(line);
          if(fence){
            flush();
            const start=i;
            while(i<lines.length){
              const end=lines[i].trim();
              if(end.startsWith(fence[1]) && (/^\x60+$/.test(end) || /^~+$/.test(end)))break;
              i++;
            }
            node(parent,"pre","sourceCode",lines.slice(start,i).join("\n"));
            i++;
            continue;
          }
          const head=/^ {0,3}(#{1,6})[ \t]+(.+)$/.exec(line);
          if(head){
            flush();
            inline(node(parent,"h"+head[1].length,"heading"),head[2].trimEnd().replace(/ #+$/,""));
            continue;
          }
          if(/^ {0,3}(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)){
            flush();
            node(parent,"hr");
            continue;
          }
          if(depth<5 && /^ {0,3}>/.test(line)){
            flush();
            const quote=[line];
            while(i<lines.length && /^ {0,3}>/.test(lines[i]))quote.push(lines[i++]);
            blocks(node(parent,"blockquote"),quote.map(x=>x.replace(/^ {0,3}> ?/,"")),depth+1);
            continue;
          }
          const item=depth<5 && bullet.exec(line);
          if(item){
            flush();
            const list=node(parent,item[3]?"ol":"ul");
            const indent=item[1].length;
            if(item[3])list.start=Number(item[3]);
            let entry=item;
            while(entry){
              const content=[entry[4]];
              while(i<lines.length && lines[i].startsWith(" ".repeat(indent+1))){
                content.push(lines[i++].slice(indent+1).replace(/^ /,""));
              }
              blocks(node(list,"li"),content,depth+1);
              entry=i<lines.length && bullet.exec(lines[i]);
              if(!entry || !!entry[3]!==!!item[3] || entry[1].length!==indent)break;
              i++;
            }
            continue;
          }
          if(line.includes("|") && i<lines.length && lines[i].includes("|")){
            const sep=cells(lines[i]);
            if(sep.length && sep.every(t=>/^:?-{3,}:?$/.test(t))){
              const labels=cells(line);
              if(labels.length===sep.length){
                flush();i++;
                const wrap=node(parent,"div","mdTable");
                wrap.tabIndex=0;
                const table=node(wrap,"table");
                function row(section,tag,values){
                  const tr=node(section,"tr");
                  for(let c=0;c<sep.length;c++){
                    const align=sep[c].endsWith(":")?(sep[c].startsWith(":")?"mdCenter":"mdRight"):"";
                    inline(node(tr,tag,align),values[c] || "");
                  }
                }
                row(node(table,"thead"),"th",labels);
                const body=node(table,"tbody");
                while(i<lines.length && lines[i].includes("|")){
                  const data=cells(lines[i]);
                  if(data.length>sep.length)break;
                  row(body,"td",data);
                  i++;
                }
                continue;
              }
            }
          }
          para.push(line);
        }
        flush();
      }
      try {blocks(box,value.replace(/\r\n?/g,"\n").split("\n"));}
      catch(err){if(err!==limit)throw err;box.textContent=value;}
      return box;
    }
    function attachments(item,route="deliveries") {
      const pair=route==="deliveries" && !item.inputsUnavailable && !item.filesUnavailable &&
        item.files?.length===1 && item.inputs?.length===1 && item.files[0].name===item.inputs[0].name &&
        /\.(txt|md|csv|tsv|json)$/i.test(item.files[0].name) &&
        item.files[0].size<=mib && item.inputs[0].size<=mib;
      const nodes=list(item.files,route,pair?item.inputs[0]:null);
      if(item.unfinished && nodes.length)
        nodes.unshift(el("small","draftNotice","Промежуточные файлы · проверь перед использованием"));
      if(item.filesUnavailable)nodes.push(el("small","unavailable","Часть файлов изменена или доступна только на ПК."));
      const ids=item.jobs?.length?item.jobs:item.job?[item.job]:[];
      if(item.jobFiles?.length && item.job)nodes.push(...list(item.jobFiles,"files/"+item.job));
      ids.forEach((id,i)=>{
        const b=button("action jobLink",()=>enter("detail",id),icon("checklist"),
          el("span","",ids.length>1?"Открыть задачу "+(i+1):"Открыть задачу и файлы"));
        if(ids.length===1 && item.jobState)b.append(el("small","linkState",item.jobState));
        nodes.push(b);
      });
      return nodes;
    }
    function previewFile(file){
      if(file && /^[0-9a-f]{32}$/.test(file.id))
        return preview(file,file.name,"/api/deliveries/"+file.id,null);
    }
    return {add,clear,copy,attachments,list,present,previewFile,closeZoom,draft:()=>files.slice(),count:()=>files.length};
  };
})();
