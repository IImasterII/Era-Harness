"""One bounded guide for both H3 conditioning and the actual MP4 soundtrack."""
from __future__ import annotations

from pathlib import Path
import shutil

from era import audio_probe, runtime, videomake as vm
from . import assets

RATE = 48000


def validate(value, total, *, ambient="", context_audio=False):
    if value is None:
        return
    if (not isinstance(value, dict) or value.keys() - {"path","at","offset","length"}
            or not isinstance(value.get("path"),(str,Path)) or not str(value["path"]).strip()):
        raise ValueError("В sync_audio укажи path. Можно задать at, offset и length в секундах.")
    if ambient.strip() or context_audio:
        raise ValueError("sync_audio задаёт весь звук. Убери soundscape и context_audio или сведи фон заранее.")
    at = value.get("at",0.)
    offset = value.get("offset",0.)
    if (type(at) not in (int,float) or not 0 <= at <= total-.1
            or type(offset) not in (int,float) or not 0 <= offset <= 86400):
        raise ValueError("Проверь начало звука at внутри клипа и смещение offset в исходной записи.")
    if "length" in value and (type(value["length"]) not in (int,float)
                              or not .1 <= value["length"] <= total-at+.0005):
        raise ValueError("Фрагмент sync_audio длиной от 0,1 с должен помещаться в клип.")


def info(value, total, *, duration=None):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise ValueError("Для sync_audio нужны FFmpeg и FFprobe.")
    validate(value,total)
    path = Path(value["path"])
    if duration is None:
        if not path.is_file() or path.suffix.lower() not in vm.AUDIO_EXT | vm.VIDEO_EXT:
            raise ValueError("Для sync_audio нужен доступный звуковой или видеофайл.")
        duration = audio_probe.stream(path)["duration_s"]
    at,offset = value.get("at",0.), value.get("offset",0.)
    remain = duration-offset
    if remain < .1 or value.get("length",0) > remain+.001:
        raise ValueError(f"Для sync_audio выбери отрезок внутри записи длиной {duration:.3f} с.")
    length = min(remain, total-at, value.get("length",remain))
    meta = dict(at_s=round(at,6), offset_s=round(offset,6), length_s=round(length,6),
                silence_after_s=round(total-at-length,6), samples=round(total*RATE))
    if "length" not in value and remain-length > .025:
        meta["unused_tail_s"] = round(remain-length,3)
        meta["warning"] = "Взята только часть исходной дорожки. Проверь окончание."
    return meta


def extract(path, meta, folder):
    """Export only the selected audio samples. Never upload the original recording."""
    import soundfile as sf
    path = Path(path)
    if assets.digest(path) != meta["sha256"]:
        raise ValueError("Запись для синхронизации изменилась.")
    runtime.checkpoint()
    target = folder/"guide.wav"
    start = round(meta["at_s"]*RATE)
    samples = meta["samples"]
    duration = min(samples-start,round(meta["length_s"]*RATE))
    chain = (f"aresample={RATE},atrim=end_sample={duration},asetpts=PTS-STARTPTS,"
             f"adelay={start}S:all=1,apad=whole_len={samples},atrim=end_sample={samples}")
    vm._ff(["-xerror", *audio_probe.INPUT, "-ss", str(meta["offset_s"]), "-i", str(path.resolve()),
            "-t",str(samples/RATE), "-map","0:a:0", "-vn","-sn","-dn","-map_metadata","-1",
            "-af",chain, "-ac","2", "-ar",str(RATE),"-c:a","pcm_s16le",target.name],folder,timeout=100)
    if assets.digest(path) != meta["sha256"]:
        raise ValueError("Запись изменилась при подготовке звука.")
    with sf.SoundFile(str(target)) as stream:
        if (stream.frames!=samples or stream.samplerate!=RATE or stream.channels!=2
                or not any(abs(b).max()>.0001 for b in stream.blocks(blocksize=65536))):
            raise ValueError("В указанном отрывке нет звука или длина дорожки не совпала с клипом.")
    return target
