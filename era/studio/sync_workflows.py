"""Сверка копий воркфлоу Эры с папкой студии: python -m era.studio.sync_workflows [--check].

Воркфлоу правят в студии (C:\\hyperai\\workflows), Эра хранит снимки в
era/studio/workflows — их читают генераторы и статические тесты. Без аргументов
скрипт переписывает копии из студии; --check — только сверка: код выхода 1,
если хоть одна копия разошлась (удобно в проверки перед сборкой).
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

import era.studio as _studio

# Снимки (пути относительно «workflows»): шесть картинок, две музыки, один звук.
WORKFLOWS = [
    "images/ideogram46_t2i_api.json",
    "images/flux3_klein_t2i_api.json",
    "images/flux3_klein_edit_api.json",
    "images/flux3_klein_edit_multi_api.json",
    "images/qwen_edit_2511_api.json",
    "images/qwen_edit_2511_noref_api.json",
    "music/ace_step_15_api.json",
    "music/ace_music_flash_api.json",
    "audio/stable_audio_3_api.json",
]


def dst_root() -> Path:
    """Папка снимков рядом с этим модулем (отдельная функция — точка подмены в тестах)."""
    return Path(__file__).resolve().parent / "workflows"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Сверить копии воркфлоу Эры с папкой студии и переписать из неё")
    parser.add_argument("--check", action="store_true",
                        help="только сверка, без перезаписи (код выхода 1 при расхождении)")
    args = parser.parse_args(argv)
    src_root = _studio.root() / "workflows"
    dst = dst_root()
    diverged: list[str] = []
    for rel in WORKFLOWS:
        src, target = src_root / rel, dst / rel
        if not src.is_file():
            print(f"[нет в студии] {rel}: {src}")
            diverged.append(rel)
            continue
        if target.is_file() and target.read_bytes() == src.read_bytes():
            print(f"[совпадает] {rel}")
        elif args.check:
            print(f"[разошёлся] {rel}: {target if target.is_file() else 'копии нет'}")
            diverged.append(rel)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
            print(f"[переписан] {rel}")
    if diverged and args.check:
        print(f"Расхождений: {len(diverged)}. Обновить копии: python -m era.studio.sync_workflows")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
