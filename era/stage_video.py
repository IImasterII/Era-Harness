"""Montage tools bound to one worker. No UI, active project, script or story generator."""
from __future__ import annotations

from pathlib import Path
import json
import math
import tempfile
import uuid

from . import runtime, stage_edits, stage_look, stage_mix, video_framing, video_still, videomake as vm, videomode
from .professions import B, I, N, S, choice, filename, many, tool
from .studio import tools as studio_tools

SERIES = (
    "Собери заранее известные материалы одним studio_batch. Для нескольких видео используй clips, "
    "для разных инструментов вместе используй items. Каждый отдельный запуск "
    "может потребовать повторной загрузки языковой модели. "
)
INSTRUCTIONS = (
    "Сценарий, содержание и порядок кадров выбираешь сам в пределах поручения. "
    "Посмотри параметры исходников через video_sources. Полученные пути передавай без изменений. "
    "Для проверки единства персонажа и стиля сравни несколько кадров вместе через paths и question. "
    "Соблюдай предел генераций. Если владелец просит все исходные варианты без повторов, передай их "
    "и честно укажи видимые расхождения. "
    "Для ролика задай список сцен в video_make. Не добавляй лишний голос к готовой фонограмме. "
    "Замерь громкость и конец звучания через audio_check. Для точной расстановки и сведения звуков "
    "используй audio_mix. Полный готовый микс можно передать в soundtrack. "
    "Для нескольких реплик диктора передай lines одним вызовом voice_over. "
    "Слова готовой записи можно сверить через speech в audio_check. "
    "Проверь готовый файл через video_check, укажи длительность и ограничения. "
    "Следи за читаемостью на меняющемся фоне. Оцени контраст и распознанные буквы в lettering. "
    "Для точечной правки предыдущего монтажа сначала вызови video_edit с action=inspect. "
    "Если схема сохранилась, меняй только запрошенные сцены и настройки. "
    "Устрани явные проблемы и проверь новый дубль. Сетка кадров нужна только для осмотра. "
    "Передай через stage_publish только нужные результаты."
)
_FORMATS = ("wide", "shorts", "square", "reels", "tiktok")
_ALLOWED = ("preset", "length", "title", "end_title", "transition", "music", "music_volume", "soundtrack",
            "original_volume", "subtitles", "narration", "cues", "pip")
_SCENE = ("src", "protect", "text", "take", "duration", "caption", "motion", "fit", "camera",
          "at", "cue", "host", "focus", "chapter", "sfx", "pip", "background", "audio", "layers")
_FIELDS = {k: videomode._TIMELINE["properties"][k] for k in _ALLOWED}
_FIELDS.update(preset=choice(*_FORMATS), silent=B, scenes=dict(type="array", minItems=1,
        maxItems=vm.MAX_SCENES, items=dict(type="object", properties={
            k: videomode._SCENE["properties"][k] for k in _SCENE}, additionalProperties=False)))
_MASK = videomode._PROTECT
_BUILTINS = ("video_sources", "video_make", "video_edit", "video_score", "video_check", "video_lock",
             "audio_check", "audio_mix")


def names():
    # Used before the job exists to describe worker capabilities, without registering chat tools.
    from . import studio
    return _BUILTINS + (tuple(s[0] for s in studio_tools.SPECS if "video" in s[1])
                        if studio.settings().get("enabled", True) else ())


def _roots(w):
    return [w.state("sources"), w.project]


def register(w, out, payload, *, group):
    """Index the original edit and its measurements outside the owner delivery."""
    from . import jobs, project_runs
    from .professions import save
    from .studio.assets import digest
    root = w.state(".studio/edits")
    root.mkdir(exist_ok=True, parents=True)
    sha = digest(out)
    path = out.relative_to(w.project).as_posix()
    index = root / (uuid.uuid4().hex + ".json")
    save(index, dict(sha256=sha, **payload))
    record = dict(sha256=sha, path=index.relative_to(w.project).as_posix(), receipt_sha256=digest(index))
    if group == "video_edits" and payload.get("output"):
        record["metrics"] = _metrics(payload)
    store = jobs.store()
    with store._lock, jobs._db(store.path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT j.meta FROM jobs j JOIN project_runs r ON j.id=r.jid
            WHERE j.id=? AND r.state='working' AND j.status='running' AND j.cancel_requested=0""",
            (w.job["id"],)).fetchone()
        if not row:
            raise ValueError("Этап завершён до регистрации монтажа")
        meta = store._meta(row["meta"])
        meta.setdefault(group, {})[path] = record
        db.execute("UPDATE jobs SET meta=? WHERE id=?", (project_runs.dumps(meta), w.job["id"]))
    return record


def _metrics(edit):
    """Measurements and fixed provenance labels. Never export paths, prompts or sidecars."""
    from . import media_terms
    data = edit["output"]
    metrics = {k:data[k] for k in ("duration","frames","w","h","fps") if k in data}
    metrics["cuts"] = [round(s["start"], 6) for s in edit["timing"]]
    check = edit.get("inspection") or {}
    metrics["focus"] = sorted(p["at"] for p in check.get("focus_points",[]))
    if origins := media_terms.from_edit(edit):
        metrics["origins"] = origins
        metrics["notices"] = media_terms.messages(origins)
    for field in ("loudness","peak"):
        try:
            value = float(check.get(field,""))
            if math.isfinite(value):
                metrics[field] = value
        except (TypeError,ValueError):
            pass
    return metrics


def _receipt(w, out, edit, facts):
    payload = dict(**edit, lettering=facts.get("lettering"), output=facts["output"],
                   inspection=facts.get("inspection"),
                   warnings=facts["warnings"], timing=[
                       {k: s[k] for k in ("n", "start", "duration")} for s in facts["scenes"]])
    return register(w, out, payload, group="video_edits")


def receipt(job, path, sha256, *, group="video_edits"):
    from . import job_results, project_runs
    from .studio.assets import digest
    record = job["meta"].get(group, {}).get(path)
    if not record or record["sha256"] != sha256:
        return {}
    folder = project_runs.stage_folder(job) / ".studio" / "edits"
    if (job_results.linked(folder.parent) or job_results.linked(folder)
            or not folder.resolve().is_relative_to(project_runs.stage_folder(job))):
        raise ValueError("Недоступно описание монтажа")
    doc = job_results.file_inside(folder.resolve(), Path(record["path"]).name)
    if doc.stat().st_nlink != 1 or doc.stat().st_size > 16 << 20 or digest(doc) != record["receipt_sha256"]:
        raise ValueError("Описание изменилось после монтажа")
    data = json.loads(doc.read_text("utf-8"))
    return data if data["sha256"] == sha256 else {}


def _revision_info(revision):
    summary = {key: len(revision[key]) for key in ("retained", "added", "removed")}
    if change := revision.get("changes"):
        summary.update(change, scenes=change["scenes"][:10])
    return summary


def evidence(job, item, *, data=None):
    if data is None:
        data = receipt(job, item["file"], item["sha256"])
    if not data:
        return []
    proof = data.get("lettering") or {}
    detail = [f"Сцен в сохранённом монтаже {len(data['timing'])}. Контрольный кадр взят из готового MP4."
              if proof else f"Сцен в сохранённом монтаже {len(data['timing'])}."]
    if output := data.get("output"):
        detail.append(f"Видеодорожка MP4 · {output['frames']} кадров, {output['fps']} к/с, {output['duration']} с.")
    if data.get("copied_video"):
        detail.append("При замене звука видеопоток предыдущей версии перенесён без перекодирования.")
    if changes := data.get("mix_changes"):
        detail.append("Изменения микса по номерам дорожек · " + json.dumps(changes, ensure_ascii=False)[:1500])
    if revision := data.get("revision"):
        detail.append("Сравнение с предыдущей схемой по порядковым номерам. Пары значений до и после. "
                      "Число источников по SHA-256 и первые 10 изменённых позиций. " +
                      json.dumps(_revision_info(revision), ensure_ascii=False)[:2000])
    if proof:
        detail.append(proof["metric"])
    for sample in proof.get("samples", [])[:10]:
        detail.append(json.dumps(sample, ensure_ascii=False)[:680])
    detail.extend(data.get("warnings", [])[:6])
    return detail



def _sources(w, a):
    paths = [a["path"]] if a.get("path") else a.get("paths")
    if not isinstance(paths, list) or not 1 <= len(paths) <= 32:
        raise ValueError("Укажи path или до 32 точных путей в paths из stage_import и out/")
    files, frames = [], []
    for raw in paths:
        runtime.checkpoint()
        src = w.source(raw)
        row = dict(path=raw, **vm.probe(src))
        if a.get("question"):
            frames.append((src, a.get("at", 0)))
        if shot := video_still.shot_info(src):
            row.update(shot=shot["model"], sync_audio=bool(row["audio"] and shot.get("audio")))
        if a.get("formats"):
            formats = a["formats"]
            if (len(paths) != 1 or not isinstance(formats, list) or
                    not all(k in _FORMATS for k in formats) or len(formats) > len(_FORMATS)):
                raise ValueError("Для сравнения форматов нужен один материал")
            board = _preview(w, "framing.jpg")
            row["framing"] = video_framing.preview(src, row, board, {k: vm.PRESETS[k] for k in formats},
                                                   a.get("protect", [0, 0, 1, 1]), a.get("focus"))
            row["preview"] = board.relative_to(w.project).as_posix()
        files.append(row)
    result = dict(files=files)
    if frames:
        answer = stage_look.observe(frames, a["question"])
        if len(files) == 1:
            files[0]["observation"] = answer
        else:
            result.update(observation=answer, order=paths)
    return result


def _check_render(movie, facts):
    """Check actual video frames in the new MP4, independent of audio padding."""
    stream = next((s for s in vm._probe_json(movie)["streams"] if s["codec_type"] == "video"), {})
    count = int(stream.get("nb_frames") or 0)
    duration = float(stream.get("duration") or 0)
    fps = facts["fps"]
    required = round(fps * facts["duration"])
    if not count or count != required or abs(duration * fps - required) >= .5:
        raise ValueError(f"Кадры MP4 и плана расходятся. Файл {count} кадров, {duration:.3f} с. "
                         f"План {required} кадров, {facts['duration']:.3f} с при {fps} к/с.")
    return dict(frames=count, duration=round(duration,6), fps=fps, w=stream["width"], h=stream["height"])


def _make(w, a, *, previous=None, prior_path=None):
    raw = a.get("timeline", {k: v for k, v in a.items() if k not in ("name", "draft")})
    if not isinstance(raw, dict) or raw.keys() - _FIELDS.keys():
        raise ValueError("Передай готовую расстановку сцен в timeline без дополнительных команд")
    if not isinstance(raw.get("scenes"), list) or not 1 <= len(raw["scenes"]) <= vm.MAX_SCENES:
        raise ValueError(f"Нужно от 1 до {vm.MAX_SCENES} сцен")
    if any(not isinstance(row, dict) or set(row) - set(_SCENE) for row in raw["scenes"]):
        raise ValueError("Проверь поля сцен. Для озвучки сначала подготовь файл и укажи audio или narration.")
    tl = {"preset": "wide", "transition": "cut", "music": "none", "direction": "exact", **raw}
    if tl["preset"] not in _FORMATS:
        raise ValueError("Выбери геометрию из списка preset")
    for setting in ("original_volume", "music_volume"):
        if setting in tl and (type(tl[setting]) not in (int, float) or not 0 <= tl[setting] <= 1):
            raise ValueError(f"Укажи {setting} в диапазоне от 0 до 1.")
    if tl.get("silent") and (tl.get("narration") or tl.get("original_volume") or
            tl.get("music") not in ("none", None) or any(s.get("audio") or s.get("sfx") for s in tl["scenes"])):
        raise ValueError("Для silent убери дорожки и звуковые эффекты")
    if tl.get("music") and tl["music"] != "none":
        track = w.source(tl["music"])
        if track.suffix.lower() not in vm.AUDIO_EXT:
            raise ValueError("Для music нужен аудиофайл")
    edit = stage_edits.capture(w, tl, _roots(w))
    stage_mix.attach(w, edit, previous)
    if previous:
        old = {s["sha256"] for s in previous["sources"].values()}
        new = {s["sha256"] for s in edit["sources"].values()}
        edit["revision"] = dict(base=previous["sha256"], retained=sorted(new & old),
                                changes=stage_edits.changes(previous["timeline"], edit["timeline"]),
                                added=sorted(new - old), removed=sorted(old - new))
    spec = vm.PRESETS[tl["preset"]]
    if a.get("draft"):
        spec = videomode._draft(spec)
    name = filename(a.get("name") or "montage")
    out = w.out(Path(name).stem[:64] + ".mp4")
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".render-") as tmp:
        tmp = Path(tmp)
        movie = tmp / "edit.mp4"
        facts = stage_mix.remux(w, edit, previous, prior_path, movie, tl, spec, _roots(w))
        if facts is None:
            facts = vm.render(dict(tl, _frame_exact=True), spec, out=movie, build=tmp, roots=_roots(w),
                              on_stage=lambda label: w.progress("Монтаж · " + label.partition(":")[0]))
        runtime.checkpoint()
        facts["output"] = _check_render(movie, facts)
        if not a.get("draft"):
            w.progress("Монтаж · проверяю видео и звук")
            inspection = vm.check(movie, tmp, timing=facts["scenes"])
            inspection.pop("path", None)
            facts["inspection"] = inspection
        stage_edits.check_sources(w.job, edit)
        movie.with_suffix(".jpg").rename(out.with_suffix(".jpg"))
        movie.rename(out)
    record = _receipt(w, out, edit, facts)
    result = w.result(out, draft=bool(a.get("draft")), **{
        k: facts[k] for k in ("duration", "w", "h", "fps", "warnings", "music", "original_audio", "seconds")})
    result["timing"] = [{k: s[k] for k in ("n", "start", "duration")} for s in facts["scenes"]]
    result["base"] = record["sha256"]
    result["output"] = facts["output"]
    if notices := record.get("metrics", {}).get("notices"):
        result["before_publish"] = notices
    if inspection := facts.get("inspection"):
        result["warnings"] = list(dict.fromkeys(result["warnings"] + inspection["warnings"]))
        if inspection.get("focus_points"):
            result["focus_points"] = inspection["focus_points"]
    if "revision" in edit:
        result["revision"] = _revision_info(edit["revision"])
    if "revision" in edit or "copied_video" in edit:
        result["copied_video"] = edit.get("copied_video", False)
    if "mix_changes" in edit:
        result["mix_changes"] = edit["mix_changes"]
    if proof := facts.get("lettering"):
        result["lettering"] = {**proof, "samples": proof["samples"][:8]}
    return result


def _score(w, a):
    from . import config, video_score
    # The caller gets a portable subtitle map without absolute workspace paths.
    return video_score.score(a, _roots(w), w.project, config.load(), stage=True)


def _preview(w, name):
    root = w.state("previews")
    root.mkdir(exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="check-", dir=root)) / name


def _check(w, a):
    from . import jobs
    from .studio.assets import digest
    src = w.source(a["path"])
    data = {}
    if src.is_relative_to(w.project):
        job = jobs.store().get(w.job["id"])
        key = src.relative_to(w.project).as_posix()
        if key in job["meta"].get("video_edits", {}):
            data = receipt(job, key, digest(src))
    facts = data.get("inspection")
    if not facts:
        with tempfile.TemporaryDirectory(dir=w.project) as tmp:
            facts = vm.check(src, Path(tmp), timing=data.get("timing", ()))
    facts["path"] = a["path"]
    samples, motion = stage_look.select(src, a, dict(data, inspection=facts), preview=a.get("preview"))
    if motion:
        facts["motion"] = motion
    if proof := data.get("lettering"):
        facts["lettering"] = {**proof, "samples": proof["samples"][:8]}
        facts["warnings"].extend(proof["warnings"])
    if a.get("question") or a.get("preview"):
        sheet = _preview(w, "frames.jpg") if a.get("preview") else None
        if a.get("question"):
            comparison = {}
            facts["observation"] = stage_look.observe([(src,t) for t in samples], a["question"],
                                                      preview=sheet, variation_out=comparison, motion=motion)
            if comparison:
                facts["sample_changes"] = comparison
                if comparison.get("caution"):
                    points = [samples[i-1] for i in comparison["pair"]]
                    facts["warnings"].append(comparison["caution"])
                    facts["review_at"] = points
            facts["observed_at"] = samples
        elif sheet:
            vm.contact_sheet(src, sheet, facts["duration"], moments=samples)
    if a.get("preview"):
        facts["seconds"] = samples
        facts["preview"] = sheet.relative_to(w.project).as_posix()
    return facts


def _lock(w, a):
    out = w.out("locked.mp4")
    facts = video_still.lock_background(w.source(a["path"]), out, a["motion_box"],
        reference=w.source(a["reference"]) if a.get("reference") else None, feather=a.get("feather", .032))
    return w.result(out, **{k: facts[k] for k in ("duration_s", "width", "height", "fps", "audio")})


def tools():
    from .professions.audio import mix_tools
    make = lambda name, desc, props, required, fn, timeout: tool(
        "video", name, desc, props, required, fn, timeout)
    return [
        make("video_sources", "Длительность, геометрия, звук файлов по path или paths. Для одного файла "
             "formats даёт сравнение кадрирования. question передаёт локальной Qwen вопрос по кадру "
             "в момент at в секундах. Для сравнения до 9 изображений и клипов вместе передай paths и "
             "question. Путь из медиатеки передавай как есть.",
             dict(path=S, paths=many(S), formats=many(choice(*_FORMATS)), protect=_MASK, focus=many(N),
                  question=S, at=N),
             "", _sources, 150),
        make("video_make", "Монтаж по готовому timeline.scenes. Указывай реальные файлы или собственные "
             "тексты и слои. Выбор preset задаёт только размер и безопасные поля. Без музыки по умолчанию. "
             "По умолчанию видео идёт целиком. Для отрывка задай take с началом и концом в секундах. "
             "Учитывай длительность переходов. Камера остаётся на месте без motion или camera. "
             "Для звука обычного исходника задай original_volume, у H3 учитывается встроенный звук. "
             "Готовая речь в audio по сценам или цельной narration. Для смены звука у целого MP4 выбери "
             "одну сцену с src и полный soundtrack. При совпадении формата копируется видеопоток. "
             "draft для проверки в половинном размере.",
             dict(name=S, draft=B, timeline=dict(type="object", properties=_FIELDS, required=["scenes"],
                                                 additionalProperties=False)), "timeline", _make, 7200),
        make("video_edit", "Открыть монтаж MP4 этой задачи или переданной версии. inspect возвращает "
             "base, параметры и сцены с номерами от 1. offset для следующей страницы. Для render "
             "передай тот же path и base. В changes для номера n задай set с нужными полями сцены. "
             "Значение null убирает поле. settings меняет верхние поля timeline. order задаёт новый "
             "порядок по исходным номерам после правок. Если доступен mix, его дорожки меняй по n и set "
             "через mix_changes, общие параметры через mix_settings. При неизменном размере и замене "
             "только soundtrack видео копируется без перекодирования. Создаётся отдельный файл.",
             dict(path=S, action=choice("inspect","render"), offset=I, base=S, name=S, draft=B,
                  mix_changes=many(dict(type="object", properties={"n":I, "set":dict(type="object")},
                                        required=["n","set"])), mix_settings=dict(type="object"),
                  changes=many(dict(type="object", properties={"n":I, "set":dict(type="object")},
                                    required=["n","set"])), settings=dict(type="object"), order=many(I)),
             "path", stage_edits.revise, 7200),
        make("video_score", "Получить карту речи и пауз для монтажа по src. Допустимы файл cues, "
             "готовый transcript или recognize для распознавания. Продолжение через offset.",
             dict(src=S, transcript=S, cues=S, recognize=B, offset=I), "src", _score, 1800),
        make("video_check", "Проверить собранный файл. Длительность, звук, тишина, неподвижность, "
             "предупреждения. preview создаёт лист с кадрами. question показывает локальной Qwen до "
             "9 выбранных по монтажу кадров. Для одного кадра укажи at в секундах, для точной выборки "
             "передай moments до 9 секундных меток. motion измеряет общее движение и движение деталей "
             "внутри одного плана от 0,3 до 16 секунд. box ограничивает область деталей.",
             dict(path=S, preview=B, **stage_look.SELECTION), "path", _check, 1800),
        make("video_lock", "Для плана H3 с фиксированной камерой сохрани неподвижный фон за пределами "
             "прямоугольника движения motion_box. reference может указывать на оригинал первого кадра.",
             dict(path=S, reference=S, motion_box=_MASK, feather=N), "path motion_box", _lock, 900),
        *mix_tools(), *studio_tools.tools_for("video"),
    ]
