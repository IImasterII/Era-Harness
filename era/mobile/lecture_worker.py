"""Read-only text analysis through a loaded Era model on this PC, without chat or tools."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

import httpx

from era import backends, config, lecture_notes, runtime, strata
from era.lecture_notes import NotesError
from .audio_worker import write


def local_profile():
    cfg=config.load()["brain"]
    backend=cfg.get("backend")
    if backend not in {"qwen4","mistral"}:
        raise NotesError("Для конспекта выбери на ПК локальную Qwen4 или Mistral. В API текст не отправляется.")
    url=f"http://127.0.0.1:{backends.PROFILES[backend]['port']}/v1"
    if cfg["base_url"].rstrip("/")!=url:
        raise NotesError("Для конспекта нужен штатный локальный сервер Эры.")
    return cfg


def request(client,cfg,messages):
    from era.studio import gpu
    if not gpu.wait_model(timeout_s=1800):
        raise NotesError("Видеокарта занята. Запусти конспект после окончания генерации.")
    with runtime.model_request_slot():
        if local_profile()["backend"]!=cfg["backend"]:
            raise NotesError("Выбор модели на ПК изменился. Запусти конспект заново.")
        model=strata.loaded_model(cfg,client)
        if not model or not backends.matches_model(cfg,model):
            raise NotesError("Открой Эру на ПК и дождись загрузки выбранной модели.")
        payload=dict(model=model,messages=messages,max_tokens=2000,temperature=.45,
                     response_format={"type":"json_object"})
        if backends.is_chonk(cfg):
            payload.update(reasoning_effort="low",max_tokens=7400)
        else:
            payload.update(reasoning_effort="none",reasoning_budget_tokens=256,
                           chat_template_kwargs={"enable_thinking":False})
        response=client.post(cfg["base_url"].rstrip("/")+"/chat/completions",json=payload)
        response.raise_for_status()
        msg=response.json()["choices"][0]["message"]
        if msg.get("tool_calls"):
            raise NotesError("Нужен конспект без действий. Повтори обработку.")
        return msg.get("content") or ""


def main(path,tag):
    def progress(value):
        write(path/"notes-progress.json",dict(id=tag,progress=value))

    try:
        cfg=local_profile()
        raw=(path/"transcript.json").read_bytes()
        with strata.client(cfg,follow_redirects=False,timeout=httpx.Timeout(150,connect=4)) as client:
            notes=lecture_notes.build(json.loads(raw),lambda messages: request(client,cfg,messages),progress)
        data=dict(id=tag,model=backends.PROFILES[cfg["backend"]]["title"],
                  transcript=hashlib.sha256(raw).hexdigest(),chapters=notes)
    except NotesError as exc:
        data=dict(id=tag,error=str(exc))
    except (httpx.HTTPError,RuntimeError):
        data=dict(id=tag,error="Локальная модель недоступна. Открой Эру на ПК и дождись её загрузки.")
    except (ValueError,KeyError,IndexError,TypeError,OSError):
        data=dict(id=tag,error="Не удалось прочитать расшифровку или ответ модели.")
    write(path/"notes-answer.json",data)


if __name__=="__main__":
    main(Path(sys.argv[1]),sys.argv[2])
