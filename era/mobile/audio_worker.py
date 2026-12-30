"""One private CPU job per process. No model imports in the web server."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def write(path, data):
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def main(folder):
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", CUDA_VISIBLE_DEVICES="-1",
                      OMP_NUM_THREADS="4", MKL_NUM_THREADS="4", OPENBLAS_NUM_THREADS="2")
    from . import audio_engine
    job = json.loads((folder / "request.json").read_text(encoding="utf-8"))

    def update(value):
        write(folder / "percent.json", min(99, max(0, int(value))))

    try:
        if job["kind"] == "tts":
            tmp = folder / "working.wav"
            result = audio_engine.synthesize(job["text"], tmp, progress=update)
            tmp.replace(folder / "voice.wav")
        else:
            result = audio_engine.transcribe(folder / job["file"], lecture=job["kind"] == "lecture",
                                             speakers=job["speakers"], progress=update)
        write(folder / "answer.json", result)
    except audio_engine.AudioError as exc:
        write(folder / "problem.json", str(exc)[:400])
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
