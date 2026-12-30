"""Исполнитель озвучки Эры: Qwen3-TTS без лишних прогонов и замеров.

Запускается средой студии, Эру не импортирует (только torch, qwen_tts,
numpy, soundfile):

    C:\\hyperai-runtime\\venvs\\voice\\Scripts\\python.exe -I ^
        <Эра>\\era\\studio\\voice_job.py <файл-задание.json>

Файл задания — json-массив пунктов:
    [{"model": "C:\\hyperai\\models\\voice\\Qwen3-TTS-1.7B-Base",
      "text": "текст озвучки", "ref_audio": "образец.wav",
      "ref_text": "точная расшифровка образца", "lang": "russian",
      "out": "C:\\...\\озвучка.wav", "sample_rate": 24000}]

Модель грузится один раз на все пункты. Длинный текст режется по предложениям
на части до ~700 знаков (у модели потолок max_new_tokens — длиннее она
обрывает), части генерируются по очереди и склеиваются с паузой 0,25 с;
родная частота меняется только если не совпала с запрошенной; пик
нормализуется до 0,95, как в скриптах студии. В конце печатается ОДНОЙ
последней строкой json-сводка: [{"out", "audio_s", "gen_s",
"native_sample_rate"}]. Ошибка — текстом в stderr, код выхода 1.

Отличие от tts_generate.py / tts_batch.py студии: нет повторной генерации
первого предложения («время до первой фразы») и замеров nvidia-smi —
озвучке Эры это не нужно.
"""
import json
import re
import sys
import time
from pathlib import Path

CHUNK_LIMIT = 700  # знаков на часть: дальше модель обрывает текст по max_new_tokens
PAUSE_S = 0.25     # пауза между частями, секунды
PEAK = 0.95        # нормализация пика — как в tts_generate.py студии


def split_text(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Текст в части по предложениям, не длиннее limit знаков.

    Предложение длиннее лимита режется по словам: без этого часть с одним
    «предложением» на 2000 знаков всё равно ушла бы в обрыв модели."""
    sentences = re.split(r"(?<=[.!?…])\s+", text.strip())
    chunks: list[str] = []
    buf = ""
    for sentence in sentences:
        while len(sentence) > limit:
            cut = sentence.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            head, sentence = sentence[:cut].strip(), sentence[cut:].strip()
            if buf:
                chunks.append(buf)
                buf = ""
            if head:
                chunks.append(head)
        candidate = f"{buf} {sentence}" if buf else sentence
        if len(candidate) > limit and buf:
            chunks.append(buf)
            buf = sentence
        else:
            buf = candidate
    if buf:
        chunks.append(buf)
    return chunks


def _synth_item(model, item: dict, prompts: dict) -> dict:
    """Озвучить один пункт задания; возврат — строка сводки."""
    import numpy as np
    import soundfile as sf
    import torch
    import torchaudio

    chunks = split_text(str(item["text"]))
    t0 = time.perf_counter()
    ref = (item["ref_audio"], item["ref_text"])
    if ref not in prompts:
        prompts[ref] = model.create_voice_clone_prompt(ref_audio=ref[0], ref_text=ref[1])
    sr_native = None
    parts = []
    for chunk in chunks:
        wavs, sr = model.generate_voice_clone(
            text=chunk, language=str(item.get("lang") or "russian"),
            voice_clone_prompt=prompts[ref],
            max_new_tokens=2048)
        sr_native = int(sr)
        parts.append(np.asarray(wavs[0], dtype=np.float32))
    gen_s = time.perf_counter() - t0

    pause = np.zeros(int(PAUSE_S * sr_native), dtype=np.float32)
    glued = []
    for i, part in enumerate(parts):
        if i:
            glued.append(pause)
        glued.append(part)
    audio = np.concatenate(glued) if len(glued) > 1 else glued[0]

    sr_out = int(item["sample_rate"])
    if sr_native != sr_out:
        t = torch.from_numpy(audio).float().unsqueeze(0)
        audio = torchaudio.functional.resample(t, sr_native, sr_out).squeeze(0).numpy()

    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    if peak > 1e-6:
        audio = (audio / peak * PEAK).astype(np.float32)
    out = Path(item["out"])
    out.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out), audio, sr_out, subtype="PCM_16")
    return {"out": str(out), "audio_s": round(len(audio) / sr_out, 3),
            "gen_s": round(gen_s, 2), "native_sample_rate": sr_native}


def main(argv: list[str] | None = None) -> int:
    # сводку с кириллицей Эра читает как UTF-8 — при канале иначе взялась бы кодовая
    # страница консоли и печать могла бы упасть на непредставимом знаке
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print("Нет файла задания: python voice_job.py <задание.json>", file=sys.stderr)
        return 1
    try:
        items = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"Задание не читается ({argv[0]}): {e}", file=sys.stderr)
        return 1
    if not isinstance(items, list) or not items:
        print("Задание должно быть непустым json-массивом пунктов", file=sys.stderr)
        return 1
    model_dir = str(items[0].get("model") or "")
    if not model_dir or any(str(i.get("model") or "") != model_dir for i in items):
        print("Все пункты задания должны указывать одну модель в поле model",
              file=sys.stderr)
        return 1

    try:
        import torch
        from qwen_tts import Qwen3TTSModel

        model = Qwen3TTSModel.from_pretrained(
            model_dir, device_map="cuda:0", dtype=torch.bfloat16,
            attn_implementation="sdpa")
    except Exception as e:  # noqa: BLE001 — наружу идёт текст, не стек
        print(f"Модель не поднялась ({model_dir}): {e}", file=sys.stderr)
        return 1

    summary, prompts = [], {}
    for item in items:
        try:
            summary.append(_synth_item(model, item, prompts))
        except Exception as e:  # noqa: BLE001 — наружу идёт текст, не стек
            print(f"Озвучка не удалась ({item.get('out')}): {e}", file=sys.stderr)
            return 1
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
