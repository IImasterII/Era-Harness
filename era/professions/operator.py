"""Persist checkpoints for the existing desktop tools. Never replay actions on resume."""
import hashlib
import json
import time
from . import S,I,choice,many,obj,save,tool


def clean(text):
    return " ".join(str(text or "").casefold().replace("ё","е").split())


def load(w):
    path=w.state("desktop-plan.json")
    if not path.is_file():
        raise ValueError("Создай desktop_plan")
    return json.loads(path.read_text(encoding="utf-8"))


def status(plan):
    n=len(plan["done"])
    return dict(goal=plan["goal"],confirmed=n,total=len(plan["steps"]),
                step=n+1 if n<len(plan["steps"]) else None,
                current=plan["steps"][n] if n<len(plan["steps"]) else None,
                next="Осмотри текущее окно. Не повторяй выполненное." if n<len(plan["steps"]) else "Покажи журнал")


def plan(w,a):
    if not a.get("steps"):
        return status(load(w))
    if not a.get("goal") or len(a["steps"])>40:
        raise ValueError("Нужны цель и от 1 до 40 этапов")
    steps=[]
    for step in a["steps"]:
        if not all(clean(step.get(k)) for k in ("action","window","expect")):
            raise ValueError("Каждый шаг требует action, window и expect")
        steps.append({k:str(step[k])[:300] for k in ("action","window","expect")})
    data=dict(goal=a["goal"][:600],steps=steps,done=[])
    if w.state("desktop-plan.json").is_file():
        old=load(w)
        if old["steps"]==steps and old["goal"]==data["goal"]:
            return status(old)
        if len(old["done"])<len(old["steps"]):
            raise ValueError("Уже есть незаконченная последовательность. Для другой создай отдельный проект.")
        save(w.out("previous-plan.json"),old)
    save(w.state("desktop-plan.json"),data)
    return status(data)


def journal(w,data):
    lines=["# "+data["goal"],"","Подтверждения основаны на видимом состоянии окна. Они не доказывают выполнение внешней операции.",""]
    for i,step in enumerate(data["steps"]):
        label=f"- [ ] {step['action']}"
        if i<len(data["done"]):
            label=f"- [x] {step['action']} · {data['done'][i]['time']} · {step['window']} · {step['expect']}"
        lines.append(label)
    path=w.out("Журнал.md")
    path.write_text("\n".join(lines),encoding="utf-8")
    return w.result(path,**{**status(data),"next":"work_deliver с журналом. Укажи, какие шаги подтверждены."})


def checkpoint(w,a):
    from era import screen,screen_flow
    data=load(w)
    index=len(data["done"])
    if a.get("action")=="report" or index==len(data["steps"]):
        return journal(w,data)
    if a.get("step", index+1)!=index+1:
        return dict(status(data),observed=False,reason="Номер этапа не совпадает с текущим. Сверь step.")
    step=data["steps"][index]
    window=screen._active_window_id()
    if not window:
        raise ValueError("Нет активного окна. Осмотри интерфейс заново")
    state=screen_flow.observe(publish=False)
    if not state.get("ок") or window!=screen._active_window_id():
        raise ValueError("Окно изменилось или недоступно. Сначала ui_read")
    title=state.get("окно","")
    if clean(step["window"]) not in clean(title):
        return dict(status(data),observed=False,reason="Активно другое окно. Перечитай ui_read, не повторяй действие.")
    if not screen_flow.visible_text_matches(state, step["expect"]):
        return dict(status(data),observed=False,
                    reason="Нет дословного совпадения. Сверь фактический текст окна. Не повторяй действие или проверку без изменений.",
                    visible=state.get("текст","")[:1600])
    data["done"].append(dict(time=time.strftime("%Y-%m-%d %H:%M:%S"),
                             fingerprint=hashlib.sha256(screen_flow.signature(state).encode()).hexdigest()))
    save(w.state("desktop-plan.json"),data)
    if len(data["steps"])==len(data["done"]):
        return journal(w,data)
    return dict(status(data),observed=True)


def tools():
    step=obj(action=S,window=S,expect=S)
    tools=[tool("operator","desktop_plan","Сохранить последовательность или получить текущий этап без параметров. window — часть заголовка окна ПОСЛЕ действия, expect — уникальный видимый результат. Действия выполняй отдельно через ui_*.",
             dict(goal=S,steps=many(step)),"",plan),
           tool("operator","desktop_checkpoint","Для сохранённого плана сверить окно и точный текст текущего этапа. step отсчитывается от 1. Сам ничего не нажимает. action=report даёт журнал текущего состояния.",
             dict(step=I,action=choice("observe","report")),"",checkpoint)]
    for item in tools:
        item.exclusive=True
    return tools
