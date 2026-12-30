"""Запись голоса владельца: `uv run era --enroll-owner` или `uv run era --enroll-owner файл.wav ...`.

Без аргументов — 3 фразы с микрофона (тот же, что слушает Эра) + контрольная проверка.
С аргументами — отпечаток из готовых wav-файлов (можно добавить к существующему).
"""
from __future__ import annotations

import sys


def _recorder():
    from era import config
    from era.audio_io import Recorder

    a = config.load()["audio"]
    return Recorder(
        device=a.get("input_device"),
        **{k: v for k, v in a.items()
           if k in ("silence_ms", "max_ms", "timeout_ms", "pre_ms", "energy_threshold")},
    )


def enroll_owner_cli(files: list[str]) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    from era import config
    from era.speaker import OwnerVoice

    owner = OwnerVoice(threshold=float(config.load()["audio"].get(
        "owner_voice_threshold", 0.60)))
    if owner.load():
        print(f"Отпечаток уже есть ({owner.sample_count()} фраз) — новые добавятся к нему.")

    if files:
        for f in files:
            try:
                sim = owner.add_wav(f)
            except Exception as e:  # noqa: BLE001
                print(f"  {f}: не удалось прочитать ({e})")
                continue
            print(f"+ {f}: принято (сходство с отпечатком: {sim:.2f})")
    else:
        rec = _recorder()
        print("Говори обычным голосом, как разговариваешь с Эрой — по 3–10 секунд, "
              "любые фразы («Эра, который час», расскажи о своём дне...).")
        need, got = 3, 0
        while got < need:
            input(f"\nФраза {got + 1} из {need}: нажми Enter и говори... ")
            audio = rec.record(timeout_ms=None)
            if audio is None:
                print("  речи не услышала — подойди ближе к микрофону и говори громче")
                continue
            sim = owner.add_pcm(audio)
            got += 1
            extra = "" if got == 1 else f", сходство с отпечатком: {sim:.2f}"
            print(f"  принято: {len(audio) / 16000:.1f} с{extra}")
            if got > 1 and sim < 0.45:
                print("  сходство низкое — говори так же, как обычно: тот же тон, "
                      "та же гарнитура")

    if owner.sample_count() < 2:
        print("\nСлишком мало удачных фраз (нужно ≥2) — отпечаток не сохранён.")
        return 1
    owner.save()
    print(f"\nГолос владельца сохранён: {owner.path}")

    if not files:  # контрольная проверка — только при записи с микрофона
        print("\nКонтроль: скажи ещё одну короткую фразу — проверю узнавание.")
        input("Enter — начать запись... ")
        audio = _recorder().record(timeout_ms=None)
        if audio is None:
            print("Речи не услышала — проверка пропущена, отпечаток сохранён.")
        else:
            sim = owner.similarity(audio)
            verdict = ("узнала — готово" if sim >= owner.threshold else
                       f"НЕ узнала — понизь audio.owner_voice_threshold (сейчас "
                       f"{owner.threshold}) или перезапиши голос")
            print(f"Сходство {sim:.2f} при пороге {owner.threshold}: {verdict}")
            return 0 if sim >= owner.threshold else 1
    return 0
