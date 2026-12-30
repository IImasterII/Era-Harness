"""Reopen the tracks of an authorised project mix and remux audio-only revisions."""
from __future__ import annotations

import copy
import math
import time

from . import audio_probe, jobs, run_media, runtime, stage_edits, videomake as vm
from .studio.assets import digest

TRACK_FIELDS = {"path", "start", "offset", "length", "db", "voice", "denoise", "loop",
                "fade_in", "fade_out", "pan", "gain_points", "role"}
SETTINGS = {"lufs", "seconds", "duck_music"}


def capture(w, args):
    """Record only typed, actually used fields. Never open a path from a freeform note."""
    if not w.job or w.mode_id != "video":
        return None
    raw = dict(scenes=[dict(audio=t["path"]) for t in args["tracks"]])
    edit = stage_edits.capture(w, raw, [w.state("sources"),w.project], resolve=w.source)
    tracks = []
    for track, row in zip(args["tracks"], edit["timeline"]["scenes"]):
        current = {k:v for k,v in track.items() if k in TRACK_FIELDS}
        current["path"] = row["audio"]
        tracks.append(current)
    mix = {k:v for k,v in args.items() if k in SETTINGS}
    return dict(mix=dict(mix, tracks=tracks), sources=edit["sources"])


def register(w, wav, mix):
    if mix is None:
        return
    from . import stage_video
    stage_edits.check_sources(w.job, mix)
    stage_video.register(w, wav, mix, group="audio_edits")


def attach(w, edit, previous):
    """Retain only dependencies of the selected mix. Never trust a loose mix.json."""
    from . import stage_video
    key = edit["timeline"].get("soundtrack")
    if not key:
        return
    item = edit["sources"][run_media.reference(key)]
    if previous and previous["timeline"].get("soundtrack") == key and previous.get("mix"):
        mix = previous["mix"]
        refs = [run_media.reference(track["path"]) for track in mix["tracks"]]
        sources = {ref:previous["sources"][ref] for ref in refs}
    else:
        path = w.project.parent/item["file"]
        if not path.is_relative_to(w.project):
            return
        job = jobs.store().get(w.job["id"])
        relative = path.relative_to(w.project).as_posix()
        data = stage_video.receipt(job, relative, item["sha256"], group="audio_edits")
        if not data:
            return
        mix, sources = data["mix"], data["sources"]
    for ident, source in sources.items():
        if ident in edit["sources"] and edit["sources"][ident] != source:
            raise ValueError("Описание дорожки изменилось после сведения.")
        edit["sources"][ident] = source
    edit["mix"] = mix
    if previous and previous.get("mix") and previous["mix"] != mix:
        edit["mix_changes"] = _diff(previous["mix"], mix)


def _diff(old, new):
    result = []
    for i, (a, b) in enumerate(zip(old["tracks"], new["tracks"]), 1):
        row = {}
        for k in sorted(a.keys() | b.keys()):
            if a.get(k) != b.get(k):
                row[k] = "замена" if k in ("path","gain_points") else [a.get(k), b.get(k)]
        if row:
            result.append(dict(n=i, fields=row))
    return dict(tracks=result, counts=[len(old["tracks"]), len(new["tracks"])],
                settings={k:[old.get(k),new.get(k)] for k in sorted(SETTINGS) if old.get(k) != new.get(k)})


def replace_tracks(w, data, args):
    from .professions import audio

    if not data.get("mix"):
        raise ValueError("Состав дорожек этого монтажа не сохранён. Для замены укажи готовый soundtrack.")
    if "soundtrack" in args.get("settings", {}):
        raise ValueError("Замени soundtrack или измени его дорожки за один вызов.")
    recipe = copy.deepcopy(data["mix"])
    stage_edits._update(recipe, args.get("mix_settings",{}), SETTINGS)
    changes = args.get("mix_changes", [])
    if not isinstance(changes,list):
        raise ValueError("mix_changes должен быть списком.")
    seen = set()
    for patch in changes:
        if not isinstance(patch, dict) or set(patch) != {"n","set"}:
            raise ValueError("Для каждой правки дорожки укажи n и set.")
        n = patch["n"]
        if type(n) is not int or n in seen or not 1 <= n <= len(recipe["tracks"]):
            raise ValueError("Номера дорожек с единицы, без повторов.")
        seen.add(n)
        stage_edits._update(recipe["tracks"][n-1], patch["set"], TRACK_FIELDS)
    if data["mix"] == recipe:
        return data["timeline"]["soundtrack"]
    return audio.mix(w,recipe)["path"]


def _entire_clip(edit, tl, spec, roots):
    """Recognise an unmodified, compatible MP4 even if it came from another project."""
    if (not tl.get("soundtrack") or len(tl["scenes"]) != 1
            or tl.keys() - {"preset","transition","music","direction","scenes","length","soundtrack",
                            "silent","original_volume","subtitles"}
            or tl.get("subtitles") or tl.get("transition") != "cut"):
        return None
    scene = tl["scenes"][0]
    if not scene.get("src") or scene.keys()-{"src","duration","take"}:
        return None
    path = vm.resolve(scene["src"],roots)
    if path.suffix.casefold() != ".mp4":
        return None
    streams = vm._probe_json(path).get("streams",[])
    videos = [s for s in streams if s.get("codec_type")=="video"]
    if len(videos) != 1:
        return None
    stream = videos[0]
    total = vm._num(stream.get("duration"))
    fps = spec["fps"]
    if (not 0 < total <= 3600 or stream.get("codec_name")!="h264" or stream.get("pix_fmt")!="yuv420p"
            or stream.get("width")!=spec["w"] or stream.get("height")!=spec["h"]
            or stream.get("sample_aspect_ratio") not in (None,"1:1")
            or any(d.get("rotation") for d in stream.get("side_data_list",[]))
            or vm._num(stream.get("tags",{}).get("rotate")) or vm._num(stream.get("start_time")) != 0
            or any(vm._fps(stream.get(key)) != fps for key in ("avg_frame_rate","r_frame_rate"))
            or abs(vm._num(stream.get("nb_frames"))-total*fps) > .001):
        return None
    lengths = [scene.get("duration",total), tl.get("length",total)]
    if ("take" in scene and scene["take"] != [0,total]) or any(
            type(x) not in (float,int) or not math.isclose(x,total,abs_tol=.00001) for x in lengths):
        return None
    entry = edit["sources"][run_media.reference(edit["timeline"]["scenes"][0]["src"])]
    return path,dict(sha256=entry["sha256"], timing=[dict(n=1,start=0.,duration=total)],
                     output=dict(duration=total,w=spec["w"],h=spec["h"],fps=fps))


def remux(w, edit, previous, source, movie, tl, spec, roots):
    """Reuse the encoded video only when the sole timeline change is the soundtrack."""
    revision = edit.get("revision",{}).get("changes")
    if previous is None:
        if not (clip := _entire_clip(edit, tl, spec, roots)):
            return
        earlier,previous = clip
        chapters = "-1"
    else:
        if (not revision or revision["positions"] or set(revision["settings"]) != {"soundtrack"}
                or not tl.get("soundtrack") or not source or not previous.get("output")):
            return
        earlier = w.source(source)
        chapters = "0"
    old = previous["output"]
    if any(old.get(k) != spec[k] for k in ("w","h","fps")):
        return
    start = time.monotonic()
    if digest(earlier) != previous["sha256"]:
        raise ValueError("Предыдущая версия изменилась. Открой её снова.")
    audio, length = vm._soundtrack(tl, roots)
    if abs(length-old["duration"]) > 1/spec["fps"]+.0005:
        raise ValueError(f"Длина микса {length:.3f} с, нужна {old['duration']:.3f} с.")
    runtime.checkpoint()
    vm._ff([*audio_probe.INPUT, "-i", str(earlier), *audio_probe.INPUT, "-i", str(audio),
            "-map","0:v:0","-map","1:a:0","-map_metadata","-1","-map_metadata:s","-1","-map_chapters",chapters,
            "-c:v","copy","-af","aresample=48000,apad", "-c:a","aac","-b:a","256k","-ar","48000",
            "-ac","2","-t",str(old["duration"]), "-movflags","+faststart",movie.name], movie.parent)
    if digest(earlier) != previous["sha256"]:
        raise ValueError("Предыдущая версия изменилась во время замены звука.")
    vm.poster_frame(movie, movie.with_suffix(".jpg"),min(1.4, old["duration"]/2))
    edit["copied_video"] = True
    return dict(duration=old["duration"],w=old["w"],h=old["h"],fps=old["fps"],
                warnings=previous.get("warnings",[]),music="готовый микс · "+audio.name,
                original_audio=[],seconds=round(time.monotonic()-start,2),
                scenes=previous["timing"],lettering=previous.get("lettering"))
