"""Cheap, local decisions about the amount of work a turn needs."""
from __future__ import annotations

import re
from contextvars import ContextVar
from pathlib import PureWindowsPath

from era import backends
from era.sampling import is_qwen4, is_qwen_flash

# Scope to the calling thread, never overwrite the desktop/worker model configuration.
live_dialog = ContextVar("live_dialog", default=False)


def conversational(text: str) -> bool:
    return (len(text or "") < 220 and level(text) <= 2 and not task_routes(text)
            and not _CALC.search(text))


_SOCIAL = re.compile(
    r"(?:(?:эра|ера|квазар|qua[sz]ar)[ ,!]+)?(?:привет|приветствую|здравствуй(?:те)?|доброе утро|"
    r"добрый (?:день|вечер)|спасибо(?: большое)?|благодарю|до свидания|пока|ты тут)"
    r"(?:[ ,!]+(?:эра|ера|квазар|qua[sz]ar))?[ .!?]*", re.I)
_EDIT = re.compile(
    r"^(?:перефразируй|переведи|сократи|исправь (?:опечатки|ошибки|пунктуацию))"
    r"\b[^:\n]{0,80}:\s*\S", re.I)
_DOCUMENT = re.compile(r"\.(?:xlsx|xlsm|csv|tsv|json|docx|pptx|pdf|txt|md|jpe?g|png|webp)\b", re.I)
_CALC = re.compile(
    r"\b(?:посчитай|пересчитай|рассчитай|вычисли|сколько|процент\w*|округли|сумм\w*|"
    r"разниц\w*|средн\w*|остат\w*|итого|всего)\b|%", re.I)
_ANALYZE = re.compile(
    r"\b(?:сравни|сопоставь|проверь|оцени|проанализируй|выбери|разбери|"
    r"обоснуй|оптимизируй|спланируй|при условии|не более|не менее)\b", re.I)
_ATTACH = "\n[прикреплённые файлы:"
_REFERENCE = re.compile(
    r"\b(?:в (?:нём|нем|ней|них)|из (?:него|неё|нее|них)|(?:этом|том же) файле|"
    r"эт(?:ой|у|ой же) таблиц[еу]|по (?:этим|тем же) данным|на втором листе|"
    r"там же|а сколько там|сколько там|в этой же книге)\b", re.I)
_FILE_REF = re.compile(
    r"\b(?:(?:эт(?:от|ого|ому|ом|у|ой)|тот же|том же|ту же|предыдущ\w*|последн\w*)\s+"
    r"(?:файл\w*|документ\w*|копи\w*|таблиц\w*|отч[её]т\w*)|"
    r"(?:добавь|допиши|вставь|внеси|запиши|перенеси)\s+(?:ещ[её] )?туда|"
    r"(?:исправь|измени|дополни|обнови|скопируй|прочитай|покажи)\s+(?:его|е[её])|"
    r"(?:его|е[её]) копи\w*|в (?:этой )?копии|к (?:нему|ней))\b", re.I)
_CORRECTION = (
    r"добавь|допиши|дополни|замени|вставь|исправь|измени|поменяй|обнови|поправь|"
    r"скорректируй|внеси|заменить|исправить|поменять")
_EDIT_ATTACHED = re.compile(rf"(?<!не )\b(?:{_CORRECTION})\b", re.I)
_MODIFY = re.compile(
    rf"(?<!не )\b(?:{_CORRECTION}|скопируй|перенеси|запиши|сделай копию|создай копию|сохрани копию)\b", re.I)


_ADVICE = re.compile(
    r"^\s*(?:пожалуйста,?\s+)?(?:пока\s+)?(?:только\s+(?:объясни|подскажи|расскажи|опиши|"
    r"посоветуй|предложи|проанализируй)\b|(?:(?:подскажи|покажи|объясни|расскажи),?\s+)?"
    r"(?:как\s+|можно ли\s+|стоит ли\s+).{0,65}?\b(?:заменить|исправить|менять|изменить|"
    r"поменять|переписать|добавить|убрать|отредактировать|удалить|сохранить)\b)", re.I)
_NO_EDITS = re.compile(
    r"(?:^|[.!?;\n])\s*(?:пока\s+)?(?:ничего не (?:меняй|исправляй|правь|редактируй|записывай|"
    r"сохраняй|создавай|трогай)|(?:изменений|правок) не вноси|не вноси (?:изменений|правок)|"
    r"без (?:правок|изменений|записи файлов))\s*(?=$|[,;.!?\n])", re.I)
_SEPARATE_RESULT = re.compile(
    r"\b(?:сделай|создай|сохрани|верни|пришли|подготовь|запиши|выгрузи)\b[^.!?\n]{0,90}"
    r"(?:\b(?:копи[юия]|отдельн\w*|файл\w*|документ\w*|верси[юия])\b|\.\w{2,5}\b)", re.I)


def review_input(text: str) -> bool:
    """An explicit request for advice on an attachment is a read-only dialogue turn."""
    request, marker, _ = text.partition(_ATTACH)
    return bool(marker and (_ADVICE.search(request) or _NO_EDITS.search(request))
                and not _SEPARATE_RESULT.search(request))


def file_reference(text: str) -> bool:
    """Only an explicit continuation can refer to the last confirmed file."""
    if _ATTACH in text or simple_text(text):
        return False
    return bool(_FILE_REF.search(text) or _REFERENCE.search(text) and not _DOCUMENT.search(text))


def names_document(text: str) -> bool:
    return bool(_ATTACH not in text and _DOCUMENT.search(text) and not simple_text(text))


def file_change(text: str) -> bool:
    request, attached, _ = text.partition(_ATTACH)
    if review_input(text) or not _MODIFY.search(request) or re.search(
            r"\b(?:как (?:мне )?|можно ли |не надо |не нужно |не стоит |без )"
            r"(?:измени|добав|исправ|поправ|прав|запис|сохран|обнов|копир|меня|поменя|замен|скорректир)", request, re.I):
        return False
    return bool(attached or _DOCUMENT.search(request) or _FILE_REF.search(request)
                or re.search(r"\b(?:в |из |этот |этой |к )?(?:файл\w*|документ\w*|копи[юи])\b", request, re.I))


def direct_edit(request: str, attachments) -> bool:
    """A local correction to one attached text, without a separate product or destination."""
    if len(attachments) != 1 or not re.search(r"\.(?:txt|md|csv|tsv|json)$", str(attachments[0]), re.I):
        return False
    # Referring to the attached source by name does not specify another destination.
    name = PureWindowsPath(attachments[0]).name
    request = re.sub(r"(?<![\w./\\-])" + re.escape(name) + r"(?![\w/\\-]|\.\w)",
                     "файл", request, flags=re.I)
    if not file_change(request + _ATTACH) or not _EDIT_ATTACHED.search(request):
        return False
    return not re.search(
        r"\b(?:рабоч\w* стол\w*|desktop|экран\w*|папк\w*|каталог\w*|проект\w*|сайт\w*|"
        r"интернет\w*|в сети|скачай|новост\w*|в очередь|в фоне|фоновую задачу|"
        r"под именем|назови|переименуй|конвертируй|экспортируй|преобразуй|презентаци\w*|"
        r"pdf|docx|xlsx|word|excel|изображени\w*|сгенерируй)\b|"
        r"(?:[\\/]|[а-яёa-z0-9_-])\.(?:txt|md|csv|tsv|json)\b|[a-z]:[\\/]", request, re.I)


def editing_copy(text: str) -> bool:
    request, marker, tail = text.partition(_ATTACH)
    return bool(marker and re.search(r"(?:^|[\\/])phone-edits[\\/][a-f0-9]{16}[\\/]", tail, re.I)
                and direct_edit(request, tail.removesuffix("]").split("; ")))


def previous_attachment(text: str, history: list[dict]) -> str:
    """Only carry an attachment across an explicit reference, never a new file."""
    if _ATTACH in text or _DOCUMENT.search(text) or not _REFERENCE.search(text):
        return ""
    for msg in reversed(history):
        if msg.get("role") != "user":
            continue
        previous = str(msg.get("content") or "")
        if _ATTACH in previous:
            tail = previous[previous.rfind(_ATTACH):]
            # Mobile continuations need the live, verified receipt. A string
            # from an old history page cannot identify the current version.
            if re.search(r"(?:^|[\\/])phone-(?:edits|input)[\\/]", tail, re.I):
                return ""
            return tail
        if _DOCUMENT.search(previous) or not _REFERENCE.search(previous):
            break
    return ""


def simple_text(text: str) -> str:
    """Only self-contained, low-risk turns skip expensive classification."""
    text = text.strip()
    if _SOCIAL.fullmatch(text):
        return "greeting"
    if (len(text) <= 360 and _EDIT.match(text) and "\n" not in text
            and not _DOCUMENT.search(text) and not re.search(
                r"\b(?:отправь|сохрани|опубликуй|найди|открой|запиши|затем|после этого)\b",
                text, re.I)):
        return "edit"
    return ""


def level(text: str, *, worker=False, local=None, history=()) -> int:
    """Уровень задачи: задел под адаптивную глубину мышления.

    0 — выполняется программно (local_reply/команда задач; готовый результат
    передаётся параметром ``local``, чтобы не создавать циклических импортов);
    1 — быстрый ответ (simple_text); 2 — обычная рабочая задача; 3 — анализ
    (вложение, _ANALYZE, ≥2 домена, ≥300 знаков); 4 — автономное исполнение
    (worker). ``history`` пока не влияет на уровень — задел под контекстные
    уточнения.
    """
    if worker:
        return 4
    if local is not None:
        return 0
    if simple_text(text):
        return 1
    request, _, attached = (text or "").partition(_ATTACH)
    routes = task_routes(text)
    if (attached or _ANALYZE.search(request) or len(routes) >= 2
            or len(text or "") >= 300):
        return 3
    return 2


_CAREFUL = re.compile(
    r"\b(?:оплат\w*|плат[её]ж\w*|удал\w*|переведи|подписат\w*|парол\w*|купить|купи|"
    r"опублику\w*|продай|подтверди\w*|дозиров\w*|диагноз\w*|инвести\w*|акци[июй]|"
    r"pay|submit|purchase|buy|sell|delete|publish|password)\b", re.I)
_ANALYTIC_STEP = re.compile(
    r"\b(?:проанализируй|спланируй|обоснуй|оптимизируй|при условии|не более|не менее|"
    r"исследуй|объясни|докажи|подробн\w*|глубок\w*)\b", re.I)


def table_lookup(cfg, text):
    """A short comparison while reading actual tabular results, before calculation."""
    return (len(text) <= 850 and _ATTACH not in text and cfg.get("adaptive_reasoning", True)
            and not cfg.get("work_effort") and not _CAREFUL.search(text) and not _ANALYTIC_STEP.search(text)
            and bool(re.search(r"\b(?:сравни|рассчитай|сопоставь)\b", text, re.I)))


def effort(cfg: dict, model: str, text: str, *, worker=False, first=True,
           exact_copy=False, correcting=False, routine=False):
    if worker:
        return cfg.get("agent_reasoning_effort", "xhigh")
    if first and live_dialog.get() and cfg.get("backend") == "mistral" and conversational(text):
        return "low"
    normal = cfg.get("reasoning_effort", "xhigh")
    if is_qwen4(model) and cfg.get("backend") == "qwen4":
        if (cfg.get("adaptive_reasoning", True) and not cfg.get("work_effort")
                and normal in ("high", "xhigh") and not correcting):
            if (routine and len(text) <= 850 and not _CAREFUL.search(text)
                    and not _ANALYTIC_STEP.search(text)
                    and not re.search(r"\b(?:сравни|рассчитай|сопоставь)\b", text, re.I)):
                return "low"
            if exact_copy or (first and simple_text(text)):
                return "low"
    # brain.work_effort (необязателен): явный режим для обычных рабочих задач
    if cfg.get("work_effort") and level(text) == 2:
        return str(cfg["work_effort"])
    if (not first or not cfg.get("adaptive_reasoning", True)
            or not (is_qwen_flash(model) or backends.is_basalt(cfg))
            or normal not in ("low", "high", "xhigh")):
        return normal
    if level(text) == 1:
        return {"greeting": "none", "edit": "low"}.get(simple_text(text), normal)
    return normal


FILE_VERB = r"(?:сохрани|создай|сделай|запиши|напиши|выгрузи|экспортируй|выпиши|заполни|перенеси|внеси|перепиши|скопируй)"
TEXT_EXT = r"(?:txt|csv|tsv|md|json|ini|yaml|yml)"
_LOCAL_FILES = re.compile(
    r"\b(?:в|из|по|найди в)\s+(?:папк[еиу]|каталог[ае]|директори[ию])\b"
    r"|\b(?:файл|папк|директори|исходник|черновик|договор)\w*\b.*[/\\]", re.I | re.S)


def text_file_output(text: str) -> bool:
    """Явный запрос на запись текстового файла, без путей из списка вложений."""
    request = text.partition(_ATTACH)[0]
    return bool(re.search(rf"(?<!не )\b{FILE_VERB}\b"
                          rf".{{0,120}}?\.{TEXT_EXT}\b", request, re.I | re.S))


def task_routes(text: str) -> tuple[str, ...]:
    """Keep the input tools when the request also names a different output."""
    request, attached, _ = text.partition(_ATTACH)
    if review_input(text):
        return ("docs", "think")
    if simple_text(text):
        return ("chat",)
    explicit_table = re.search(
        r"\b(?:в (?:файле|таблице|книге)|из (?:файла|таблицы|книги)|"
        r"по (?:таблице|файлу)|excel|экселе?)\b", request, re.I)
    modify = file_change(text)
    write = text_file_output(request) or modify
    local = _LOCAL_FILES.search(request)
    if not attached and not explicit_table and not _DOCUMENT.search(request) and not write:
        if _CALC.search(request) and len(re.findall(r"\d+", request)) >= 2 and not re.search(
                r"\b(?:файл\w*|таблиц\w*|документ\w*|интернет\w*|курс\w*|цен\w*|"
                r"сайт\w*|запиши|сохрани|создай|найди|поищи|открой|сегодня|сейчас)\b",
                request, re.I):
            return ("think",)
        return ()
    new_output = not modify or (text_file_output(request) and not _EDIT_ATTACHED.search(request)
                                and not explicit_table and not _FILE_REF.search(request)
                                and not re.search(r"\b(?:скопируй|перенеси|копи[юи]|существующ\w*)\b", request, re.I))
    if not attached and not local and write and new_output and len(_DOCUMENT.findall(request)) == 1:
        if re.search(r"\b(?:в интернете|в сети|новости|на сайте|поищи|веб-поиск)\b", request, re.I):
            return ("web", "make")
        return ("make",)
    routes = ["docs"]
    # doc_read читает Excel, а doc_create создаёт только Word. Без «Аналитика»
    # для записи книги нужны файловые инструменты в том же ходе.
    workbook = re.search(
        r"\b(?:сохрани|создай|сделай|подготовь|запиши|выгрузи|экспортируй|собери)\b"
        r".{0,100}?(?:\.xlsx\b|\b(?:excel|эксел[ьея])\b)", request, re.I | re.S)
    if write or workbook or re.search(r"\b(?:построй|нарисуй|сгенерируй)\b", request, re.I):
        routes.append("make")
    if re.search(r"\b(?:в интернете|в сети|новости|на сайте|поищи|веб-поиск)\b", request, re.I):
        routes.append("web")
    if _CALC.search(request) or _ANALYZE.search(request):
        routes.append("think")
    return tuple(routes)


def guidance(text: str) -> str:
    """Short, task-specific checks shared by the SDK and the local engine."""
    request, attached, _ = text.partition(_ATTACH)
    if simple_text(text):
        return ""
    rules = []
    if attached:
        rules.append("Используй точные пути вложений. Прежде вывода прочитай нужные файлы. "
                     "Не переноси выводы по фрагменту на весь документ.")
        if review_input(text):
            rules.append("Нужен только разбор в чате. Изучай вложения без изменений. "
                         "Не создавай файлы и не запускай действия по описанной в вопросе инструкции.")
            return "\n".join(rules)
    if file_change(text):
        rules.append("Для точечной правки прочитай текущую версию. Меняй только запрошенное, "
                     "сохрани остальной текст и проверь результат. Не перезаписывай чужой оригинал.")
        if (re.search(r"\b(?:рабоч\w* стол\w*|desktop)\b", request, re.I)
                and re.search(r"\b(?:скопируй|копи[юия])\b", request, re.I)):
            rules.append("Текстовую копию с заменой сделай через desktop_files одним действием copy "
                         "с source, path, old и new. Не набирай файл заново. После успеха "
                         "файл с рабочего стола прикрепится к ответу без дублирования в рабочей папке.")
    if (text_file_output(request) or file_change(text)) and not re.search(
            r"\b(?:рабоч\w* стол\w*|desktop)\b", request, re.I):
        rules.append("Новые файлы без указанного места назначения сохрани в рабочей папке. "
                     "Эра сама прикрепит результат к ответу. Не создавай лишних копий.")
    from era.table_check import versioned_summary
    if versioned_summary(request):
        rules.append("При наличии data_reconcile вычисли сводку им с правилами отбора владельца. "
                     "Для проверенных сумм не повторяй ту же арифметику. Проверь исходные поля и итог.")
    elif _CALC.search(request) and (attached or re.search(r"\d", request)
                                  or _DOCUMENT.search(request)):
        rules.append("Сверь единицы, базу сравнения и исключения. Вычисляй через calc, "
                     "округляй только итог. Проверь порядок величины. Дай только запрошенные "
                     "показатели, не додумывай причины расхождений.")
    if rules or len(request) >= 300 or _ANALYZE.search(request):
        rules.append("Перед ответом сверь каждый пункт просьбы, ограничения и формат. "
                     "Отделяй данные от допущений. Если данных мало, укажи, чего не хватает.")
    if re.search(r"\b(?:ответь|ответ|выведи|назови|скажи)\b.{0,25}\b(?:числ(?:ом|ами|а|о)|"
                 r"цифр(?:ой|ами)|только номер(?:ом)?)\b",
                 request, re.I):
        rules.append("Если результат известен, выведи только запрошенные числа в заданном "
                     "порядке и сразу заверши ответ. Без пояснений и повторов.")
    return " ".join(rules)


def excerpt(text: str, limit: int) -> str:
    """Preserve both the identity and the final diagnostic of a long result."""
    if len(text) <= limit:
        return text
    marker = "\n[… пропущена середина …]\n"
    head = (limit - len(marker)) * 2 // 3
    return text[:head] + marker + text[-(limit - len(marker) - head):]
