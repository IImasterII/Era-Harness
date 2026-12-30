(() => {
  "use strict";
  const layouts = new WeakMap();
  const expanded = new Set();
  const known = Number.isFinite;
  const one = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 1});
  const clock = new Intl.DateTimeFormat("ru-RU", {hour:"2-digit", minute:"2-digit", second:"2-digit"});
  const quantity = (n, unit) => known(n) ? one.format(n) + "\u00a0" + unit : "—";
  const percent = n => !known(n) ? "—" : n>0 && n<.1 ? "<0,1\u00a0%" : quantity(n<1 ? n : Math.round(n),"%");
  function size(mib) {
    if (!known(mib)) return "—";
    if (mib >= 1024 ** 2) return quantity(mib / 1024 ** 2,"ТиБ");
    if (mib >= 1024) return quantity(mib / 1024,"ГиБ");
    return quantity(mib,"МиБ");
  }
  const speed = n => !known(n) ? "—" : n < 1024 ? quantity(Math.round(n),"Б/с")
    : n < 1024 ** 2 ? quantity(n/1024,"КиБ/с") : quantity(n/1024 ** 2,"МиБ/с");
  function duration(seconds) {
    if (!known(seconds)) return "—";
    const days = Math.floor(seconds / 86400), hours = Math.floor(seconds / 3600) % 24;
    return (days ? days + " д " : "") + hours + " ч " + (Math.floor(seconds / 60) % 60) + " мин";
  }
  function load(item) {
    // GPU percent measures execution, so derive memory pressure from its own counters.
    if (known(item.total)) return item.total>0 && known(item.used) ? item.used * 100 / item.total : null;
    return item.percent;
  }
  function node(tag, cls, ...items) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    el.append(...items);
    return el;
  }
  const block = (cls, ...items) => node("div", cls, ...items);
  function fold(key, caption, ...children) {
    const panel = node("details", "mon-fold", node("summary", "", caption), ...children);
    panel.open = expanded.has(key);
    panel.ontoggle = () => {
      if (panel.isConnected) panel.open ? expanded.add(key) : expanded.delete(key);
    };
    return panel;
  }

  // Update changed values without replacing the focused row or collapsing open details.
  function layout(box, first) {
    const updates = [];
    function value(cls, read) {
      const el = node("span", cls);
      updates.push(data => {
        const next = String(read(data));
        if (el.textContent !== next) el.textContent = next;
      });
      return el;
    }
    function ring(read) {
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("viewBox", "0 0 80 80");
      svg.setAttribute("aria-hidden","true");
      for (let i=0; i<2; i++) {
        const circle = document.createElementNS(svg.namespaceURI,"circle");
        for (const [attr, number] of Object.entries({cx:40, cy:40, r:35, pathLength:100}))
          circle.setAttribute(attr, String(number));
        svg.append(circle);
      }
      const arc = svg.lastChild;
      updates.push(data => {
        const n = read(data);
        const next = String(known(n) ? Math.max(0, 100-n) : 100);
        if (arc.getAttribute("stroke-dashoffset") !== next) arc.setAttribute("stroke-dashoffset", next);
      });
      return block("mon-ring", svg, value("mon-level", s=>percent(read(s))), node("small","","GPU"));
    }
    function meter(title, read, freeKey="free") {
      const bar = node("progress");
      bar.max = 100;
      bar.setAttribute("aria-label",title);
      updates.push(data => {
        const n = load(read(data));
        if (bar.hidden === known(n)) bar.hidden = !known(n);
        if (known(n) && bar.value !== n) bar.value = n;
      });
      const group = block("mon-meter",
        block("mon-line", node("span","", title), value("mon-number", s=>percent(load(read(s))))), bar);
      const info = read(first);
      if (known(info.total)) {
        const desc = block("mon-line mon-hint", value("", s=>size(read(s).used)+" из "+size(read(s).total)));
        if (known(info[freeKey])) {
          desc.append(value("", s=>(freeKey==="available"?"Доступно ":"Свободно ")+size(read(s)[freeKey])));
        }
        group.append(desc);
      }
      return group;
    }
    const sensor = (label, read) => block("mon-sensor", node("small","", label), value("", read));
    const parts = [];
    if (known(first.timestamp)) {
      parts.push(block("mon-line mon-time", "Показатели ПК",
        value("", s=>"Обновлено "+clock.format(new Date(s.timestamp*1000)))));
    }
    first.gpus.forEach((gpu,i) => {
      const get = s => s.gpus[i];
      const title = block("mon-gpu-name", node("small","",first.gpus.length>1 ? "Видеокарта "+(i+1) : "Видеокарта"),
                         node("h3","",gpu.name || "GPU"));
      const heading = block("mon-line", title);
      if (known(gpu.percent)) heading.append(ring(s=>get(s).percent));
      const card = block("mon-panel mon-gpu", heading);
      if (known(gpu.total)) card.append(meter("Видеопамять", get));
      const sensors = block("mon-sensors");
      if (known(gpu.temp)) sensors.append(sensor("Температура",s=>quantity(get(s).temp,"°C")));
      if (known(gpu.watts)) sensors.append(sensor("Мощность",s=>quantity(get(s).watts,"Вт")));
      if (known(gpu.fan)) sensors.append(sensor("Вентилятор",s=>percent(get(s).fan)));
      if (sensors.childElementCount) card.append(sensors);
      parts.push(card);
    });
    const main = block("mon-panel mon-hardware");
    if (first.cpu) {
      const cpu = meter("Процессор", s=>s.cpu);
      const spec = [first.cpu.name, first.cpu.threads ? "Потоков\u00a0"+first.cpu.threads : ""];
      cpu.append(node("small","mon-hint",spec.filter(Boolean).join(" · ")));
      main.append(cpu);
    }
    if (first.ram && known(first.ram.total)) main.append(meter("Оперативная память", s=>s.ram, "available"));
    first.disks.forEach((disk,i)=>main.append(meter("Диск "+disk.drive,s=>s.disks[i])));
    if (main.childElementCount) parts.push(main);

    const extra = [];
    for (const [key, title, a, b, labelA, labelB] of [
      ["network", "Сеть", "down", "up", "Приём", "Отправка"],
      ["io", "Диски", "read", "write", "Чтение", "Запись"]
    ]) {
      if (!first[key] || !(known(first[key][a]) || known(first[key][b]))) continue;
      extra.push(block("mon-speeds", node("span","",title),
        sensor(labelA,s=>speed(s[key][a])), sensor(labelB,s=>speed(s[key][b]))));
    }
    if (first.swap && first.swap.total>0) extra.push(meter("Файл подкачки", s=>s.swap));
    first.gpus.forEach((gpu,i)=>{
      if (known(gpu.limit)) extra.push(block("mon-line mon-extra-row",
        "Лимит мощности GPU"+(first.gpus.length>1?" "+(i+1):""),value("",s=>quantity(s.gpus[i].limit,"Вт"))));
    });
    if (known(first.uptime)) extra.push(block("mon-line mon-extra-row", "Время работы", value("",s=>duration(s.uptime))));
    const more = block("mon-panel mon-details");
    if (extra.length) more.append(fold("details", "Скорости и система", ...extra));
    if (first.processes.length) {
      const table = node("table","mon-apps");
      const head = table.createTHead().insertRow();
      for (const name of ["Программа","ЦП","Память"]) head.append(node("th","",name));
      const body = table.createTBody();
      first.processes.forEach((_,i)=>{
        const row = body.insertRow();
        row.insertCell().append(value("", s=>s.processes[i].name));
        row.insertCell().append(value("", s=>quantity(s.processes[i].cpu,"%")));
        row.insertCell().append(value("", s=>size(s.processes[i].ram)));
      });
      more.append(fold("apps", "Программы по памяти", table,
        node("small","mon-foot","Сумма рабочих наборов процессов. Общие страницы памяти могут учитываться несколько раз.")));
    }
    if (more.childElementCount) parts.push(more);
    box.replaceChildren(...parts);
    return data => {for (const update of updates) update(data);};
  }

  window.eraMonitor = (box, stats) => {
    if (!box) return;
    if (!stats || stats.error) {
      const text = stats ? "Показатели пока недоступны" : "Считываю показатели…";
      if (box.textContent !== text) box.replaceChildren(node("small","mon-loading",text));
      layouts.delete(box);
      return;
    }
    const data = {gpus:[], disks:[], processes:[], ...stats};
    const shape = JSON.stringify([
      data.gpus.map(g=>[g.name,...["percent","total","free","temp","watts","fan","limit"].map(k=>known(g[k]))]),
      data.cpu && [data.cpu.name,data.cpu.threads],data.disks.map(d=>d.drive),
      data.processes.length, !!(data.ram && known(data.ram.total)), !!(data.swap && data.swap.total>0),
      data.network && [known(data.network.down),known(data.network.up)],
      data.io && [known(data.io.read),known(data.io.write)],known(data.uptime),known(data.timestamp)
    ]);
    let view = layouts.get(box);
    if (!view || view.shape !== shape || !box.childElementCount) {
      view = {shape, update:layout(box,data)};
      layouts.set(box, view);
    }
    view.update(data);
  };
})();
