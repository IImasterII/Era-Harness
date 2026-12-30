// Черновик живёт только до закрытия формы. Опрос состояния модели его не меняет.
window.EraModelApi = function ($, request) {
  "use strict";
  const panel = $("api-connection"), fields = $("api-fields"), status = $("api-status");
  const url = $("api-url"), key = $("api-key"), env = $("api-env"), auth = $("api-auth");
  const model = $("api-model"), list = $("api-list"), limit = $("api-max");
  let saved = {}, active = "", revision = 0;

  const configured = () => !panel.hidden && !!(saved.base_url && saved.model);
  const base = value => String(value || "").trim().replace(/\/+$/, "").replace(/\/(chat\/completions|models)$/, "");
  function feedback(message = "", tone = "") {
    status.textContent = message;
    status.dataset.tone = tone;
  }
  function hideList() {
    list.hidden = true;
    list.replaceChildren();
  }
  function credentials() {
    const fromEnv = auth.value === "env";
    const stored = !!saved.has_key && base(url.value) === base(saved.base_url);
    env.hidden = !fromEnv;
    key.hidden = fromEnv;
    $("api-key-label").htmlFor = fromEnv ? env.id : key.id;
    $("api-key-label").textContent = fromEnv ? "Переменная" : "Ключ API";
    $("api-key-note").textContent = fromEnv
      ? "Укажите имя переменной Windows. Значение ключа вводить сюда не нужно."
      : stored ? "Оставьте поле пустым, чтобы использовать сохранённый ключ."
      : "Windows шифрует ключ. Эра использует его только для этого адреса.";
    key.placeholder = stored ? "Ключ сохранён" : "Если сервер требует ключ";
    $("api-forget").hidden = !stored || fromEnv;
  }
  function reset() {
    ++revision;
    url.value = saved.base_url || "";
    model.value = saved.model || "";
    env.value = saved.key_env || "";
    auth.value = env.value ? "env" : "key";
    key.value = "";
    limit.value = saved.max_tokens || 4096;
    $("api-stream").checked = saved.stream !== false;
    $("api-vision").checked = !!saved.vision;
    panel.querySelector(".api-more").open = false;
    hideList();
    credentials();
    feedback();
  }
  function describe() {
    $("api-summary").textContent = configured()
      ? saved.model + (active === "api" ? " · Выбрано" : "")
      : "OpenAI-совместимый сервер";
  }
  function update(settings, switching) {
    active = settings.backend || "";
    saved = settings.api_config || {};
    panel.hidden = !settings.backends?.some(item => item.id === "api");
    fields.disabled = switching || !!settings.backend_busy;
    describe();
  }
  function reveal() {
    // scrollIntoView сдвигает всё окно вместе с шапкой в компактном режиме.
    const body = panel.parentElement;
    body.scrollTop += panel.getBoundingClientRect().top - body.getBoundingClientRect().top - 12;
  }
  function open() {
    if (panel.hidden) return;
    if (!panel.open) reset();
    panel.open = true;
    url.focus({preventScroll:true});
    reveal();
  }
  function close() {
    panel.open = false;
    reset();
  }
  panel.addEventListener("toggle", () => {
    if (!panel.open) reset();
    else reveal();
  });
  // Снимок настроек нужен при открытии, в том числе с клавиатуры.
  panel.querySelector("summary").addEventListener("click", () => {
    if (!panel.open) reset();
  });
  fields.oninput = () => feedback();
  url.oninput = auth.onchange = () => {
    // Нельзя переносить введённый ключ на другой сервер при исправлении адреса.
    key.value = env.value = "";
    hideList();
    credentials();
  };
  key.oninput = env.oninput = hideList;
  list.onchange = () => {
    if (list.value) model.value = list.value;
  };
  model.oninput = () => { list.value = model.value; };

  function payload(action) {
    if (action === "clear_key") return {base_url:saved.base_url};
    const fromEnv = auth.value === "env";
    const invalid = (field, message) => {
      field.focus();
      feedback(message, "error");
      return null;
    };
    if (!url.value.trim() || !url.validity.valid) return invalid(url, "Укажите адрес API с протоколом.");
    if (fromEnv && !/^[A-Za-z_][A-Za-z0-9_]{0,127}$/.test(env.value.trim()))
      return invalid(env, "Укажите имя переменной окружения латинскими буквами, цифрами и подчёркиваниями.");
    if (action !== "models" && !model.value.trim())
      return invalid(model, "Введите ID модели или выберите её из загруженного списка.");
    if (action !== "models" && !limit.validity.valid) {
      panel.querySelector(".api-more").open = true;
      return invalid(limit, "Укажите целое число токенов от 1 до 131072.");
    }
    return {
      base_url: url.value.trim(), model: model.value.trim(),
      api_key: fromEnv ? "" : key.value.trim(), key_env: fromEnv ? env.value.trim() : "",
      max_tokens: limit.validity.valid ? limit.valueAsNumber : 4096,
      stream: $("api-stream").checked, vision: $("api-vision").checked
    };
  }

  async function run(action) {
    if (!panel.open || fields.disabled) return;
    const data = payload(action);
    if (!data) return;
    if (action === "clear_key" && !window.confirm("Удалить сохранённый ключ API с этого компьютера?")) return;
    if (action === "models") hideList();
    feedback({models:"Загружаю список…", test:"Проверяю ответ модели…",
      save:"Сохраняю подключение…", clear_key:"Удаляю ключ…"}[action], "busy");
    const version = revision;
    try {
      const result = await request(action, data);
      if (version !== revision || !panel.open) return;
      if (!result?.ok) {
        feedback(result?.message || "Проверьте подключение и повторите попытку.", "error");
        return;
      }
      if (action === "models") {
        const ids = result.models || [];
        if (!ids.length) {
          feedback("Сервер не вернул список. Укажите ID модели вручную.");
          return;
        }
        list.replaceChildren(new Option("Выберите модель", ""), ...ids.map(id => new Option(id, id)));
        if (ids.includes(model.value)) list.value = model.value;
        list.hidden = false;
        list.focus();
      } else if (action === "save" || action === "clear_key") {
        saved = result.api_config || saved;
        if (action === "save") reset();
        else { key.value = ""; hideList(); credentials(); }
        describe();
      }
      feedback(result.message || "Готово", "ok");
    } catch {
      // Исключение моста может содержать переданные аргументы.
      if (version === revision) feedback("Нет ответа от Эры. Повторите попытку.", "error");
    }
  }
  $("api-models").onclick = () => run("models");
  $("api-test").onclick = () => run("test");
  $("api-save").onclick = () => run("save");
  $("api-forget").onclick = () => run("clear_key");
  return {
    update, open, close, configured,
    get active() { return active; },
    get host() {
      try { return new URL(saved.base_url).host; }
      catch { return "API"; }
    }
  };
};
