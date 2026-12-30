"""Offer small sets of native tools. Never expand a route's access rights."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import replace

# The names in each group are intersected with the current allowed pool every
# round, including after switching modes. The catalogue does not call tools.
_GROUPS = {
    "screen": "windows_action ui_read ui_type ui_click ui_batch ui_wait ui_key ui_scroll desktop_plan desktop_checkpoint",
    "vision": "screen",
    "pointer": "mouse ui_drag ui_files",
    "computer": "run_app list_apps open_url set_volume set_mute media_key now",
    "files": "fs_read fs_list fs_glob fs_grep fs_copy_lines fs_write fs_edit fs_append list_files desktop_files phone_send",
    "office": "doc_create doc_read doc_fill doc_fields office_publish data_report data_profile data_reconcile",
    "web": "web_search research read_page read_pages browser youtube_search youtube_play source_collect source_read source_report",
    "jobs": "job_start job_list job_cancel job_status job_resume job_answer",
    "project": "work_project work_context work_skill work_mode work_deliver remember recall forget skills",
    "images": "image_gen image_edit image_inspect image_process design_compose",
    "audio": "music_gen song_gen sfx_gen voice_over audio_transcribe audio_speech audio_music audio_check audio_mix",
    "video": "video_rushes video_story video_select video_queue video_score video_sources video_preset video_make video_lock video_check video_gen studio_batch",
    "compute": "calc bash code_map code_release engineering_calc cad_build",
}
_NAMES = {name: group for group, value in _GROUPS.items() for name in value.split()}
_ALWAYS = {"switch_route", "plan", "ask_user", "work_mode", "phone_send", "now"}
_SEEDS = {
    "screen": r"экран|окн[оеау]|нажми|кнопк|введи|форм[аыуе]|пол[ея]",
    "vision": r"скрин|снимок|снимк|цвет|значок|иконк|визуаль|что (?:видно|на экране)|весь экран|посмотри",
    "pointer": r"перетащ|координат(?:ы|а|ам|е|у|ах)?\b|мыш[ьи]|прикреп|вложени|буфер|выбор файла",
    "computer": r"запусти|приложен|громкост|открой|включи",
    "files": r"файл|папк|каталог|(?:запиши|сохрани).{0,80}\.\w+|\.(?:txt|md|csv|tsv|json)\b|рабоч\w* стол",
    "office": r"документ|таблиц|отч[её]т|бланк|word|excel|docx|xlsx|pdf",
    "web": r"поищи|сайт|https?://|поиск|интернет|источник|новост|браузер|в сети",
    "jobs": r"задач|поручи|фонов|в фоне|очеред",
    "project": r"проект|запомни|вспомни|контекст|прошл\w+ раз",
    "images": r"картинк|фото|изображен|иллюстрац|нарису|\.png|\.jpe?g",
    "audio": r"аудио|песн|музык|озвуч|голос|звук",
    "video": r"видео|ролик|монтаж|фильм|анимаци",
    "compute": r"код\b|рассчита|посчита|вычисл|скрипт|сумм[уа]|процент",
}


def screen_report(text):
    """A named text deliverable with findings is part of the screen task."""
    from era.reasoning import text_file_output, TEXT_EXT

    request = text.partition("\n[прикреплённые файлы:")[0]
    return (text_file_output(request) or bool(
        re.search(rf"\.{TEXT_EXT}\b", request, re.I)
        and re.search(r"\b(?:пришли|скинь|приложи|отправь|подготовь|составь|выдай|положи|оформи)\b", request, re.I)
        and re.search(r"\b(?:итог\w*|отч[её]т\w*|ответ\w*|сводк\w*|результат\w*|"
                      r"с данными|с фактами|с номером|с выводами|с названием|списк\w*|сверк\w*)\b|"
                      rf'\.{TEXT_EXT}[»"’\x27`)]?\s+со?\s+(?!(?:рабоч\w*|папк\w*|диска|компьютера|телефона)\b)\w+',
                      request, re.I)
        and not re.search(r"\b(?:существующ\w*|готовый|старый|из папки|не создавай|не записывай)\b",
                          request, re.I)))


def public_tools(pool, text):
    """Web content cannot opt into controlling the owner's GUI or shell."""
    request = text.partition("\n[прикреплённые файлы:")[0]
    allowed = {"web_search", "research", "read_page", "read_pages", "browser", "now", "calc"}
    if re.search(r"\b(?:напиш|подготов|созда|состав|скопиру|запиш|сохран|скача|выгруз|оформ|"
                 r"дополни|отредактир|исправ|полож|сдела|файл|документ|отч[её]т|из папк)\w*"
                 r"|\.(?:md|txt|csv|json|docx|xlsx|pdf)\b", request, re.I):
        allowed.update({"fs_write", "fs_read", "fs_edit", "fs_append", "fs_list",
                        "doc_create", "doc_read", "doc_fields", "doc_fill"})
        if re.search(r"рабоч\w+ стол|загрузк|документ\w*[/\\]|[a-z]:[/\\]", request, re.I):
            allowed.update({"desktop_files", "list_files"})
    return {name: tool for name, tool in pool.items() if name in allowed}


def _short(tool):
    """Keep parameter names, types and constraints; remove redundant prose."""
    def shrink(value):
        if isinstance(value, list):
            return [shrink(v) for v in value]
        if not isinstance(value, dict):
            return value
        return {k: shrink(v) for k, v in value.items() if k != "description" or len(str(v)) <= 46}

    return replace(tool, parameters=shrink(tool.parameters))


def _rare_matches(named, pool):
    """Only preselect a few external commands with distinctive owner terms.

    Descriptions are searched locally and never added to model context unless
    a tool is actually offered. The pool has already been permission-filtered.
    """
    tokens = {w for w in named if len(w) >= 4 and not w.isnumeric()}
    if not tokens:
        return set()
    hits = {}
    for name, tool in pool.items():
        if name in _NAMES or name in _ALWAYS:
            continue
        terms = re.findall(r"[\w.-]+", (name + " " + str(tool.description or "")[:500]).casefold())
        if matches := tokens.intersection(terms):
            hits[name] = matches
    frequency = Counter(w for matches in hits.values() for w in matches)
    scores = {name: sum(1/frequency[w] for w in values if frequency[w] <= 3)
              for name, values in hits.items()}
    return {name for name in sorted(scores, key=scores.get, reverse=True)[:3] if scores[name] >= 1}


class Catalogue:
    # Includes the discovery function. Keep space for the route's permanent
    # controls and the current selection, even with a large plugin catalogue.
    LIMIT = 28
    PAGE = 10

    def __init__(self, text):
        self.text = text.split("\n[прикреплённые файлы:", 1)[0][:5000]
        self.extra = set()
        self.pending = {}
        self._pinned = set()
        self.required = set()
        self._descriptions = {}
        self._groups = {}

    def offer(self, pool, routes):
        from era.brain import Tool

        self.pending = {}
        self._descriptions.clear()
        self._groups.clear()
        if not pool:
            return pool
        screen = bool({"mode:operator", "screen"}.intersection(routes))
        general = not routes or "general" in routes
        browse = "web" in routes and not screen and "browser" in pool and len(pool) > 10
        if len(pool) <= self.LIMIT and not browse and not screen and (not general or len(pool) < 24):
            return pool
        wanted = {key for key, pattern in _SEEDS.items() if re.search(pattern, self.text, re.I)}
        if screen:
            wanted.add("screen")
            if screen_report(self.text):
                wanted.add("files")
        if general and not wanted:
            wanted.update({"files", "web", "compute"})
        # Keep the extra route just requested by the model immediately usable.
        # A required verifier should be callable on the first pass. Keep it in
        # the current permission pool and do not open its whole tool group.
        requested = self.required.intersection(pool)
        if browse:
            requested.update({"browser", "web_search", "read_page", "read_pages", "calc"})
            if re.search(r"новост|источник|обзор|исслед|подборк|последн", self.text, re.I):
                requested.add("research")
            if "files" in wanted or "make" in routes:
                requested.update({"fs_write", "fs_read", "fs_edit", "fs_list"})
            if re.search(r"папк|стол", self.text, re.I):
                requested.update({"list_files", "desktop_files"})
            if "docs" in routes or re.search(r"docx|pdf|word|отч[её]т", self.text, re.I):
                requested.update({"doc_create", "doc_read"})
            wanted.difference_update({"files", "web", "office"})
        if screen:
            if "make" in routes:
                requested.update({"fs_read", "fs_write", "fs_edit", "fs_list"})
            if "docs" in routes:
                requested.update({"doc_read", "doc_create", "doc_fields", "doc_fill", "fs_read"})
            if "web" in routes:
                requested.update({"web_search", "read_page", "browser"})
        if not (browse or screen or general):
            requested.update(pool)
        named = {word.casefold() for word in re.findall(r"[\w.-]+", self.text)}
        relevant = _rare_matches(named, pool) if len(pool) > self.LIMIT else set()
        priority = _ALWAYS | self.required
        if screen:
            priority.update({"ui_read", "ui_click", "ui_type", "ui_key", "ui_scroll", "screen"})
            if screen_report(self.text):
                priority.update({"fs_write", "fs_read"})
        if browse:
            priority.update({"browser", "web_search", "read_page"})

        def rank(name):
            group = _NAMES.get(name, "other")
            if name in _ALWAYS:
                return 0
            if name in self._pinned:
                return 1
            if name in priority and (group in wanted or name in requested or group in self.extra):
                return 2
            if name.casefold() in named or name in relevant:
                return 3
            if group in self.extra:
                return 4
            if name in requested or group in wanted:
                return 5
            return 6

        chosen = [n for n in pool if rank(n) < 6]
        if len(chosen) > self.LIMIT - 1 and len(pool) > self.LIMIT:
            chosen = sorted(chosen, key=rank)[:self.LIMIT - 1]
        keep = set(chosen)
        active = {}
        for name, tool in pool.items():
            group = _NAMES.get(name, "other")
            self._groups.setdefault(group, []).append(name)
            self._descriptions[name] = str(tool.description or "")[:500].casefold()
            if name not in keep:
                self.pending.setdefault(group, []).append(name)
            else:
                active[name] = _short(tool) if group == "screen" else tool
        if len(pool) <= self.LIMIT and len(self.pending) == 1 and len(next(iter(self.pending.values()))) < 3:
            self.pending = {}
            return pool
        if self.pending:
            index = " · ".join(group + " " + (", ".join(names) if len(names) <= self.PAGE else
                              ", ".join(names[:4]) + f" … ({len(names)})")
                              for group, names in self.pending.items())
            params = {"group": {"type": "string", "enum": list(self.pending)}}
            desc = "Подключить группу команд к следующему шагу. "
            if any(len(self._groups[k]) > self.PAGE for k in self.pending):
                desc += ("Для большой группы уточни query по имени или назначению команды, "
                         "offset листает список. ")
                params.update(query={"type": "string"}, offset={"type": "integer", "minimum": 0})
            active["tool_search"] = Tool(
                "tool_search", desc + index[:1500],
                {"type": "object", "properties": params,
                 "required": ["group"], "additionalProperties": False}, self.select, exclusive=True)
        return active

    def select(self, args):
        group = str(args.get("group") or "").strip()
        query = str(args.get("query") or "").strip().casefold()[:160]
        if group not in self.pending:
            query = query or group.casefold()
            group = next((key for key, names in self._groups.items() if key in self.pending and group in names), "")
        if not group:
            return "ошибка: выбери группу из доступного списка"
        # Page the stable catalogue, including prior matches. Paging through
        # the shrinking set of deferred names would skip entire ranges.
        names = self._groups[group]
        if query:
            terms = re.findall(r"\w+", query)
            exact = [n for n in names if n.casefold() == query]
            if exact:
                names = exact
            else:
                scores = {}
                for name in names:
                    text = name.casefold() + " " + self._descriptions.get(name, "")
                    score = sum(w in text for w in terms)
                    if score and score*2 >= len(terms):
                        scores[name] = score
                names = sorted(scores, key=scores.get, reverse=True)
        offset = args.get("offset", 0)
        if type(offset) is not int or not 0 <= offset < len(names):
            return "ошибка: нет подходящих команд в доступной группе. Измени query или offset."
        page = names[offset:offset+self.PAGE]
        self._pinned = set(page)
        if not query and len(names) <= self.PAGE:
            self.extra.add(group)
        more = f" Найдено {len(names)}, уточни query для других команд." if len(names) > len(page) else ""
        return "Команды доступны для вызова " + ", ".join(page) + "." + more + " Продолжи с текущего шага."
