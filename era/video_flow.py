"""Measure tracked features in a short shot with forward/backward flow checks."""
from __future__ import annotations

import math
import subprocess
from pathlib import Path

import numpy as np

from . import runtime, videomake as vm

LIMIT = 16.0
RATE = 8
GRID = 8

SCHEMA = dict(
    type="object",
    description="Замер движения в одном плане от 0,3 до 16 с. Время от начала видео.",
    properties=dict(
        start_s=dict(type="number", minimum=0),
        end_s=dict(type="number", minimum=0),
        box=dict(type="array", minItems=4, maxItems=4,
                 items=dict(type="number", minimum=0, maximum=1),
                 description="Лево, верх, право, низ в долях кадра. По умолчанию весь кадр."),
    ),
    additionalProperties=False,
)


def _window(box):
    if box is None:
        return 0., 0., 1., 1.
    if (not isinstance(box, (list, tuple)) or len(box) != 4
            or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in box)
            or min(box[2]-box[0], box[3]-box[1]) < .03):
        raise ValueError("Укажи левую, верхнюю, правую и нижнюю границы области от 0 до 1.")
    return tuple(box)


def sample(path, start, end, facts):
    w, h = facts["w"], facts["h"]
    if not (0 < w*h <= 48_000_000 and 1/12 <= w/h <= 12):
        raise ValueError("Для измерения нужен обычный кадр до 48 Мп.")
    s = min(1, 448 / max(w, h))
    w, h = int(w*s), int(h*s)
    if min(w, h) < 32:
        raise ValueError("Для измерения движения нужна короткая сторона от 32 пикселей.")
    count = math.ceil((end-start)*RATE)
    filters = f"fps={RATE}:start_time=0,scale={w}:{h}:flags=area,format=gray"
    cmd = [vm.FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error",
           "-protocol_whitelist", "file", "-ss", f"{start:.6f}", "-threads", "3",
           "-i", str(path.resolve()), "-map", "0:v:0", "-t", f"{end-start:.6f}",
           "-vf", filters, "-frames:v", str(count), "-an", "-f", "rawvideo", "pipe:1"]
    runtime.checkpoint()
    try:
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            data, _ = runtime.communicate(proc, 65)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Не удалось получить кадры через FFmpeg.") from exc
    if proc.returncode or not w*h*2 <= len(data) <= w*h*count or len(data) % (w*h):
        raise ValueError("Недостаточно кадров для измерения движения.")
    return np.frombuffer(data, dtype=np.uint8).reshape((-1, h, w))


def _tracks(cv, a, b):
    """Reject untrackable features by comparing both directions."""
    features = cv.goodFeaturesToTrack(a, maxCorners=480, qualityLevel=.005, minDistance=6, blockSize=5)
    if features is None:
        return np.empty((0, 2)), np.empty((0, 2))
    options = dict(winSize=(17,17), maxLevel=3, criteria=(cv.TERM_CRITERIA_COUNT|cv.TERM_CRITERIA_EPS, 18, .03))
    gone, found, error = cv.calcOpticalFlowPyrLK(a, b, features, None, **options)
    back, visible, _ = cv.calcOpticalFlowPyrLK(b, a, gone, None, **options)
    h, w = a.shape
    before, after = features[:, 0], gone[:, 0]
    keep = ((found[:,0] > 0) & (visible[:,0] > 0) & (error[:,0] < 23)
            & (np.linalg.norm(back[:,0]-before, axis=1) < 1.2)
            & np.all((after >= 1) & (after < [w-1,h-1]), axis=1))
    return before[keep], after[keep]


def _common(cv, before, after, dims):
    """Require support on several sides of the picture, not just on a single prop."""
    if len(before) < 12:
        return None
    fit, keep = cv.estimateAffinePartial2D(before, after, method=cv.RANSAC,
                                         ransacReprojThreshold=1.35, maxIters=150)
    if fit is None or not np.isfinite(fit).all():
        return None
    pts = before[keep[:,0] > 0] / dims
    if len(pts) < max(10, .4*len(before)):
        return None
    spread = np.ptp(pts, axis=0)
    cells = np.unique((pts * 4).astype(int), axis=0)
    if min(spread) < .42 or len(cells) < 5:
        return None
    return fit


def pair(cv, a, b, box):
    h, w = a.shape
    dims = np.array([w,h])
    diagonal = np.linalg.norm(dims)
    tracks, targets = _tracks(cv, a, b)
    fit = _common(cv, tracks, targets, dims)
    mx, my, zoom = 0., 0., 1.
    if fit is not None:
        residual = targets - (tracks @ fit[:,:2].T + fit[:,2])
        mx, my = (fit[:,:2] @ (dims/2) + fit[:,2]) - dims/2
        zoom = math.hypot(fit[0,0], fit[1,0])
    else:
        residual = targets - tracks
    xy = tracks / dims
    inside = ((xy >= box[:2]) & (xy < box[2:])).all(axis=1)
    dist = np.linalg.norm(residual, axis=1)
    cutoff = max(1.4, .0035 * diagonal)
    moved = inside & (dist > cutoff)
    cells = (xy * GRID).astype(int)
    index = cells[:,1]*GRID + cells[:,0]
    grid = np.bincount(index[moved], minlength=GRID*GRID)
    seen = np.bincount(index[inside], minlength=GRID*GRID)
    diff = cv.absdiff(a,b)
    diff_fraction = np.count_nonzero(diff > 25) / diff.size
    # Fast cuts, exposure jumps and untrackable occlusions are not ordinary movement.
    broken = fit is None and len(tracks) < 12 and diff_fraction > .38
    strong = int(moved.sum())
    level = np.percentile(dist[moved], 70) if strong >= 3 else 0.
    return dict(count=int(inside.sum()), moved=strong, level=float(level), hot=grid, seen=seen,
                dx=float(mx/w), dy=float(my/h), zoom=zoom, reliable=fit is not None,
                broken=broken)


def _attention(grid, seen, box):
    mass = np.where(grid >= 4, grid * np.minimum(1., grid*2/np.maximum(1,seen)), 0.)
    if mass.sum() < 12:
        return None, None
    matrix = mass.reshape(GRID, GRID)

    def bounds(line):
        c = line.cumsum() / line.sum()
        lo, hi = int(np.searchsorted(c,.10)), int(np.searchsorted(c,.90))
        return max(0., (lo-.15)/GRID), min(1., (hi+1.15)/GRID)
    x, y = bounds(matrix.sum(axis=0)), bounds(matrix.sum(axis=1))
    area = [round(max(x[0],box[0]),3), round(max(y[0],box[1]),3),
            round(min(x[1],box[2]),3), round(min(y[1],box[3]),3)]
    if box != (0.,0.,1.,1.):
        return area, None
    # A local maximum surrounded by context. Avoid picking an arbitrary
    # corner when changes are spread uniformly over the picture.
    sums = np.lib.stride_tricks.sliding_window_view(matrix,(3,3)).sum(axis=(2,3))
    if sums.max() < mass.sum()*.32:
        return area, None
    j,i = np.unravel_index(sums.argmax(),sums.shape)
    yy,xx = np.mgrid[0:GRID,0:GRID]
    weights = matrix / (1 + ((xx-i-1)**2 + (yy-j-1)**2)/6)
    def axis(values):
        mid = (float(np.average(values,weights=weights))+.5)/GRID
        return min(.75,max(.25,mid))
    x,y = axis(xx),axis(yy)
    return area, [round(v,3) for v in (x-.25,y-.25,x+.25,y+.25)]


def _bands(rows):
    """Report only bands with enough features to evaluate most adjacent samples."""
    hot, seen = [np.stack([r[key] for r in rows]).reshape(len(rows),4,-1).sum(axis=2)
                 for key in ("hot","seen")]
    result = []
    for n in range(4):
        valid = seen[:,n] >= 10
        if np.mean(valid) < .7:
            result.append(None)
            continue
        active = hot[valid,n] >= np.maximum(3, seen[valid,n]*.07)
        result.append(round(100*float(active.mean())))
    return result


def _ranges(rows):
    # Missing fits and cuts split the path. Concatenating unrelated offsets
    # can create a completely fictitious camera move.
    spans, changes = [], []
    for row in rows:
        if row["reliable"]:
            changes.append([row["dx"], row["dy"], math.log(max(.1,row["zoom"]))])
        elif changes:
            spans.append(changes)
            changes = []
    if changes:
        spans.append(changes)
    return np.max([np.ptp(np.cumsum([[0.,0.,0.]]+span, axis=0),axis=0) for span in spans],axis=0)


def analyze(frames, start=0., *, box=None):
    try:
        import cv2 as cv
    except (ImportError, OSError) as exc:
        raise ValueError("Для замера движения проверь установку opencv-python-headless в среде Эры.") from exc
    box = _window(box)
    rows = []
    for a,b in zip(frames, frames[1:]):
        runtime.checkpoint()
        try:
            rows.append(pair(cv,a,b,box))
        except cv.error as exc:
            raise ValueError("OpenCV не смог сопоставить точки на этих кадрах.") from exc
    if not rows:
        raise ValueError("Нужно хотя бы два разных момента.")
    selected = [i for i,r in enumerate(rows) if not r["broken"]]
    known = [i for i in selected if rows[i]["reliable"]]
    result = dict(frames=len(frames), sample_fps=RATE, box=list(box),
                  measured_s=[round(start,3), round(start+len(rows)/RATE,3)],
                  global_fit_pct=round(100*len(known)/len(rows)),
                  hard_changes_s=[round(start+(i+1)/RATE,3) for i,r in enumerate(rows) if r["broken"]][:8])
    if result["hard_changes_s"]:
        return result
    if known and len(known) >= .65 * len(rows):
        ranges = _ranges(rows)
        result["common_range_pct"] = [round(100*float(v),1) for v in ranges[:2]]
        result["common_scale_range_pct"] = round(100*math.expm1(min(3.,ranges[2])),1)
        selected = known
    if selected:
        result["typical_points"] = int(np.median([rows[i]["count"] for i in selected]))
        selected = [i for i in selected if rows[i]["count"] >= 6]
        if len(selected) < .6 * len(rows):
            return result
        active = [i for i in selected if rows[i]["moved"] >= max(3, rows[i]["count"]*.025)]
        result["active_pct"] = round(100*len(active)/len(selected))
        if box == (0.,0.,1.,1.) and "common_range_pct" in result:
            result["active_by_height_pct"] = _bands([rows[i] for i in selected])
        if active:
            heat = sum(rows[i]["hot"] for i in active)
            seen = sum(rows[i]["seen"] for i in active)
            area, focus = _attention(heat,seen,box)
            if area:
                result["area"] = area
            if focus and "common_range_pct" in result and len(active) >= 3:
                result["focus"] = focus
            center = max(active, key=lambda i: rows[i]["level"] * math.sqrt(rows[i]["moved"]))
            result["peak_s"] = [round(start+(center+k)/RATE,3) for k in (0,1)]
    return result


def inspect(path, *, start=0., end=None, box=None, facts=None):
    path = Path(path)
    facts = facts or vm.probe(path)
    if facts["kind"] != "video" or not math.isfinite(facts["dur"]):
        raise ValueError("Нужен видеоклип с известной длительностью.")
    if end is None:
        end = facts["dur"]
    if (not all(type(k) in (float, int) for k in (start, end))
            or not 0 <= start < end <= facts["dur"]+.001 or not .3 <= end-start <= LIMIT):
        raise ValueError("Укажи один план внутри видео длительностью от 0,3 до 16 секунд.")
    _window(box)
    return analyze(sample(path,start,end,facts), start, box=box)


def summary(data):
    if not data:
        return ""
    if "unavailable" in data:
        return "Замер движения недоступен. " + data["unavailable"]
    a,b = data["measured_s"]
    text = f"По {data['frames']} кадрам за {a}–{b} с. "
    if marks := data["hard_changes_s"]:
        return text + ("Резкая смена изображения около " + ", ".join(map(str, marks))
                       + " с. Измеряй планы по отдельности.")
    if "common_range_pct" in data:
        dx,dy = data["common_range_pct"]
        text += (f"Размах общего смещения {dx}% ширины и {dy}% высоты, "
                 f"изменения масштаба до {data['common_scale_range_pct']}%. ")
        kind = "после вычета общего сдвига, поворота и масштаба"
    else:
        kind = "включая возможное движение камеры"
    if "active_pct" not in data:
        return text + "Слишком мало устойчивых точек для оценки движения внутри области."
    where = "в области " + str(data["box"]) if data["box"] != [0.,0.,1.,1.] else "в кадре"
    text += (f"Заметное перемещение точек {where} есть в {data['active_pct']}% "
             f"измеренных интервалов, {kind}.")
    if parts := data.get("active_by_height_pct"):
        values = ["нет данных" if v is None else str(v)+"%" for v in parts]
        text += " По четырём полосам сверху вниз — " + ", ".join(values) + "."
    if peak := data.get("peak_s"):
        text += f" Проверь {peak[0]}–{peak[1]} с."
    return text
