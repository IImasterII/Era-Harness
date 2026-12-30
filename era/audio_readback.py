"""Compare short Russian lines before and after mixing, with one local CPU recognizer."""
from __future__ import annotations

import difflib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from . import audio_probe, config, runtime, videomake as vm

LIMIT = 12
MAX_SECONDS = 25


def _words(line):
    from .spoken import prepare
    return re.findall("[а-я]+", prepare(line).casefold().replace("ё", "е"))


def compare(expected, heard):
    """Differences of spoken words, ignoring case, punctuation and spelled-out numbers."""
    actual = _words(heard)
    matcher = difflib.SequenceMatcher(a=expected, b=actual, autojunk=False)
    differences = []
    for op, i, j, a, b in matcher.get_opcodes():
        if op != "equal":
            differences.append(dict(word=i+1, expected=" ".join(expected[i:j]), heard=" ".join(actual[a:b])))
    return dict(heard=heard[:620], match=not differences, differences=differences[:8],
                difference_count=len(differences))


def _decode(path, start, duration, root, n):
    vm._ff(["-xerror", *audio_probe.INPUT, "-ss", str(start), "-i", str(path.resolve()),
            "-map", "0:a:0", "-t", str(duration), "-vn", "-sn", "-dn",
            "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", f"{n}.wav"], root, timeout=60)
    size = (root/f"{n}.wav").stat().st_size
    if not 3200 <= size <= MAX_SECONDS*32000+4096:
        raise ValueError("Нет достаточно длинной записи на выбранном отрезке.")


def _listen(root, count):
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        exe = exe.with_name("python.exe")
    env = {**os.environ, "PYTHONUTF8":"1", "HF_HUB_OFFLINE":"1",
           "TRANSFORMERS_OFFLINE":"1", "CUDA_VISIBLE_DEVICES":"-1"}
    cmd = [str(exe), "-B", "-m", "era.audio_readback", str(root), str(count)]
    try:
        with subprocess.Popen(cmd, cwd=config.BASE, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)) as proc:
            runtime.communicate(proc, 90+count*20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Локальная сверка речи не запустилась или превысила время ожидания.") from exc
    answer = root/"answer.json"
    if proc.returncode or not answer.is_file():
        raise ValueError("Нет результата распознавания. Проверь локальную модель STT в возможностях ПК.")
    data = json.loads(answer.read_text(encoding="utf-8"))
    if len(data["texts"]) != count:
        raise ValueError("Распознаны не все выбранные реплики.")
    return data


def check(target, duration, lines, resolve):
    if not isinstance(lines,list) or not 1 <= len(lines) <= LIMIT:
        raise ValueError("Для проверки речи передай от 1 до 12 реплик.")
    reads, plan = {}, []
    for n,line in enumerate(lines,1):
        if not isinstance(line,dict) or set(line) - {"text","start","end","dry"}:
            raise ValueError(f"Проверь поля реплики {n}. Можно передать text, start, end, dry.")
        start,end,text = (line.get(k) for k in ("start","end","text"))
        if not (all(type(x) in (int,float) and math.isfinite(x) for x in (start,end))
                and 0 <= start < end <= duration+.025 and .25 <= end-start <= MAX_SECONDS):
            raise ValueError(f"Реплика {n} должна длиться 0,25–25 с внутри проверяемой записи.")
        if not isinstance(text,str) or not 1 <= len(text) <= 550 or not (expected := _words(text)):
            raise ValueError(f"Для реплики {n} нужен ожидаемый русский текст до 550 знаков.")
        mix = reads.setdefault((target,start,end-start),len(reads))
        clean = None
        if "dry" in line:
            if not isinstance(line["dry"],str) or not line["dry"].strip():
                raise ValueError(f"Для dry нужен файл отдельной реплики {n}.")
            source = resolve(line["dry"])
            length = audio_probe.stream(source)["duration_s"]
            if not .25 <= length <= MAX_SECONDS:
                raise ValueError(f"В dry для реплики {n} укажи чистую запись длиной 0,25–25 с.")
            clean = reads.setdefault((source,0.,length),len(reads))
        plan.append((start,end,expected,mix,clean))
    if sum(d for _,_,d in reads) > 180:
        raise ValueError("За раз можно сверить до трёх минут вместе с исходными репликами.")
    with tempfile.TemporaryDirectory(prefix="era-listen-") as folder:
        root = Path(folder)
        for (path,start,seconds),idx in reads.items():
            runtime.checkpoint()
            _decode(path,start,seconds,root,idx)
        result = _listen(root,len(reads))
    rows = []
    for start,end,expected,mix,clean in plan:
        row = dict(start=start,end=end,output=compare(expected,result["texts"][mix]))
        if clean is not None:
            row["dry"] = compare(expected,result["texts"][clean])
        if not row["output"]["match"]:
            if row.get("dry",{}).get("match"):
                row["review"] = "Чистая реплика совпала. Сверь границы, уровень фона и голос после сведения."
            else:
                row["review"] = "Сверь слова и границы на слух, начни с исходной реплики."
        elif clean is not None and not row["dry"]["match"]:
            row["review"] = "В исходнике распознан другой текст. Осмотри обе записи."
        rows.append(row)
    return dict(engine=result["engine"], lines=rows, review_at=[r["start"] for r in rows if "review" in r],
                note="Сверка по распознаванию. Ударения, тембр и выразительность требуют прослушивания.")


def _worker(root, count):
    from .mobile import audio_engine

    audio_engine._cpu_only()
    import soundfile as sf
    reader = audio_engine._load_stt(root/"recognition.wav")
    texts = []
    for i in range(count):
        samples,rate = sf.read(root/f"{i}.wav", dtype="float32", frames=MAX_SECONDS*16000)
        texts.append(reader.transcribe(samples,rate).strip())
    data = dict(engine=type(reader).__name__,texts=texts)
    (root/"answer.json").write_text(json.dumps(data,ensure_ascii=False),encoding="utf-8")


if __name__ == "__main__":
    _worker(Path(sys.argv[1]),int(sys.argv[2]))
