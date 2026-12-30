"""Библиотека навыков Эры: выученные рецепты задач в data/skills/*.md.

После успешной сложной задачи Эра сохраняет «рецепт» — что за задача и какое
решение сработало. Перед похожей задачей она подглядывает в библиотеку и идёт
проверенным путём. Файлы человекочитаемы: их можно смотреть, править, удалять.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from era import config

_MAX_SKILLS = 200  # старые автоматически вытесняются


def _dir() -> Path:
    return Path(config.path_in_data("skills"))


def _slug(name: str) -> str:
    slug = re.sub(r"[^\w-]+", "_", (name or "").strip().lower())[:40].strip("_")
    return slug or f"skill_{int(time.time())}"


def save(name: str, task: str, recipe: str) -> str:
    name = (name or "").strip() or "навык без имени"
    recipe = (recipe or "").strip()
    if not recipe:
        return "ошибка: пустой рецепт — не сохраняю"
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    body = (f"# {name}\n\n"
            f"- выучен: {time.strftime('%Y-%m-%d %H:%M')}\n"
            f"- задача: {task.strip()[:400]}\n\n"
            f"## Рецепт\n\n{recipe[:3000]}\n")
    (_dir() / f"{_slug(name)}.md").write_text(body, encoding="utf-8")
    _prune()
    return f"навык сохранён: {name}"


def _prune() -> None:
    files = sorted(_dir().glob("*.md"), key=lambda p: p.stat().st_mtime)
    for old in files[:max(0, len(files) - _MAX_SKILLS)]:
        try:
            old.unlink()
        except OSError:
            pass


def read(slug_or_name: str) -> str:
    p = _dir() / f"{_slug(slug_or_name)}.md"
    if not p.exists():
        return f"навык «{slug_or_name}» не найден — посмотри список через action: search"
    text = p.read_text(encoding="utf-8", errors="replace")
    return text[:3000] + (" …(сокращено)" if len(text) > 3000 else "")


def search(query: str, limit: int = 3) -> str:
    def _mtime(p) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0  # файл удалён между glob и stat — не роняем поиск

    files = sorted(_dir().glob("*.md"), key=_mtime, reverse=True)
    if not files:
        return "библиотека навыков пуста — здесь появятся рецепты выученных задач"
    q = (query or "").lower().strip()
    terms = re.findall(r"\w{4,}", q)
    qwords = set(terms)
    texts = {}
    for p in files:
        try:
            texts[p] = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            texts[p] = ""
    scored: list[tuple[int, Path]] = []
    for p in files:
        tl = texts[p].lower()
        # вхождение термина весит больше простого пересечения корней: разные
        # формы слова («заполнить/заполни/заполненный») пересекаются корнем ≥4 симв.
        score = sum(tl.count(t) for t in terms) * 2 + len(qwords & set(re.findall(r"\w{4,}", tl)))
        if q and q in tl:
            score += 10
        scored.append((score, p))
    if q:
        scored.sort(key=lambda x: -x[0])
        if scored[0][0] <= 0:
            return "похожих навыков нет — сохрани этот рецепт после успеха (action: save)"
        # семантика (если включены эмбеддинги): переупорядочить топ-10 по смыслу
        from era import embeddings

        top10 = scored[:10]
        idx = embeddings.rank(query, [texts[p].lower()[:1500] for _s, p in top10],
                              top=limit)
        if idx:
            picked = [top10[i] for i in idx if i < len(top10)]
            scored = picked + [s for s in scored if s not in picked]
    out = []
    for _score, p in scored[:limit]:
        head = " | ".join(
            line.strip() for line in texts[p].splitlines()
            if line.strip() and not line.startswith("#") and "выучен:" not in line)
        out.append(f"[{p.stem}] {head[:220]}")
    return ("Похожие навыки (полный рецепт — action: read, name=<имя в скобках>):\n"
            + "\n".join(out))


def skill_tool():
    from era.brain import Tool

    def fn(args: dict) -> str:
        action = str(args.get("action") or "search").strip().lower()
        if action in ("save", "сохрани"):
            return save(str(args.get("name", "")), str(args.get("task", "")),
                        str(args.get("recipe", "")))
        if action in ("read", "прочитай"):
            return read(str(args.get("name", "")))
        return search(str(args.get("query", "")),
                      max(1, min(int(args.get("limit", 3) or 3), 10)))

    return Tool(
        name="skills",
        description=(
            "Твоя библиотека выученных навыков. action: search — найти похожие рецепты "
            "по теме (вызывай ПЕРЕД сложной задачей: чужой проверенный рецепт надёжнее "
            "самостоятельных проб); read — полный рецепт по имени; save — выучить навык "
            "после успешной задачи: name — короткое имя, task — что просил пользователь, "
            "recipe — что именно сработало (шаги, пути, приёмы). Не сохраняй тривиальщину."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["search", "read", "save"]},
                "query": {"type": "string", "description": "search: тема задачи"},
                "name": {"type": "string", "description": "read/save: имя навыка"},
                "task": {"type": "string", "description": "save: исходная просьба пользователя"},
                "recipe": {"type": "string", "description": "save: рецепт — что сработало"},
                "limit": {"type": "integer"},
            },
        },
        fn=fn,
    )
