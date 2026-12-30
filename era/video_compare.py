"""Local image evidence for sampled frames. A change of size is not a claim about a story."""
from __future__ import annotations

import re

import numpy as np
from PIL import Image
from scipy import ndimage as ndi


def _palette(image):
    """Find distinct chromatic regions without a predefined palette."""
    unit = 12
    h, w = image.shape[:2]
    chroma = image[:, :, 1:]
    buckets = (chroma // unit).astype(int)
    ids = buckets[:, :, 0]*24 + buckets[:, :, 1]
    hist = np.bincount(ids.ravel(), minlength=24**2).reshape(24, 24)
    score = ndi.gaussian_filter(hist.astype(float), .8)
    peaks = np.argwhere((score == ndi.maximum_filter(score, size=5)) & (score >= .001*h*w))
    peaks = sorted(peaks, key=lambda p:-score[tuple(p)])
    for point in peaks[:8]:
        center = point.astype("f")*unit + unit/2
        if np.linalg.norm(center - 128) > 25:
            yield center


def _parts(frame, center):
    mask = np.sum((frame[:,:,1:]-center)**2, axis=-1) <= 36**2
    mask = ndi.binary_closing(mask, iterations=2)
    labels, n = ndi.label(mask)
    counts = np.bincount(labels.ravel())
    parts = []
    h,w = mask.shape
    for i, (ys,xs) in enumerate(ndi.find_objects(labels), 1):
        a,b = xs.stop-xs.start,ys.stop-ys.start
        count = counts[i]
        if (count < .009*w*h or count > .6*w*h or min(a,b)<7
                or count < .21*a*b or min(xs.start,ys.start,w-xs.stop,h-ys.stop) <= 2):
            continue
        y,x = np.where(labels[ys,xs] == i)
        parts.append(dict(width=a/w, height=b/h, area=count/(h*w),
                          bounds=(xs.start/w,ys.start/h,xs.stop/w,ys.stop/h),
                          x=(x.mean()+xs.start)/w, y=(y.mean()+ys.start)/h,
                          color=np.median(frame[ys,xs][labels[ys,xs]==i],axis=0)))
    return sorted(parts,key=lambda p:-p["area"])[:8]


def _match(a, right):
    candidates = []
    for b in right:
        dx,dy = b["x"]-a["x"], b["y"]-a["y"]
        if abs(dx) > .28 or abs(dy) > .28 or np.linalg.norm(a["color"]-b["color"]) > 48:
            continue
        changes = np.log([b[k]/a[k] for k in ("width","height","area")])
        if np.abs(changes).max() > 1.32 or abs(changes[0]-changes[1]) > .43:
            continue
        dist = np.hypot(dx,dy)+.13*abs(changes[0]-changes[1])+.06*np.abs(changes).sum()
        candidates.append((dist,b))
    candidates.sort(key=lambda item:item[0])
    if candidates and (len(candidates)==1 or candidates[1][0]-candidates[0][0] > .035):
        return candidates[0][1]


def _region_data(a,b):
    color = Image.new("YCbCr",(1,1),tuple(int(c) for c in a["color"])).convert("RGB").getpixel((0,0))
    return dict(rgb="#%02X%02X%02X"%color,
                centers=[[int(round(item[k]*100)) for k in ("x","y")] for item in (a,b)],
                widths=[int(round(item["width"]*100)) for item in (a,b)],
                areas=[round(float(item["area"])*100,1) for item in (a,b)])


def _trace(groups, a, b):
    """Accept intermediate measurements only on a reciprocal, unbroken match."""
    chain = [a]
    for before, after in zip(groups, groups[1:]):
        item = _match(chain[-1], after)
        if item is None or _match(item,before) is not chain[-1]:
            return None
        chain.append(item)
    if chain[-1] is b and len(chain) >= 3:
        return [round(100*float(p["width"])) for p in chain]


def _overlaps(item, bounds):
    if not bounds:
        return True
    l,t,r,b = item["bounds"]
    width = min(r,bounds[2])-max(l,bounds[0])
    height = min(b,bounds[3])-max(t,bounds[1])
    return width > 0 and height > 0 and width*height >= .15*(r-l)*(b-t)


def regions(tiles, pair, *, bounds=None):
    """Match connected colour regions in both directions. Report large changes only."""
    if len(tiles)<2 or len({tile.size for tile in tiles})!=1:
        return []
    first = tiles[pair[0]-1]
    w,h = first.size
    size = tuple(max(16,round(240*n/max(w,h))) for n in (w,h))
    images = [np.asarray(t.resize(size, Image.Resampling.BOX).convert("YCbCr"),dtype="f")
              for t in tiles[pair[0]-1:pair[1]]]
    if len(images)<2:
        return []
    result = []
    for center in _palette(images[0]):
        left,right = [_parts(x,center) for x in (images[0],images[-1])]
        groups = None
        for a in left:
            b = _match(a,right)
            if not b or _match(b,left) is not a or not all(_overlaps(p,bounds) for p in (a,b)):
                continue
            shrink = b["width"]/a["width"]
            change = abs(b["width"]-a["width"])
            offset = np.hypot(a["x"]-b["x"],a["y"]-b["y"])
            consistent = (shrink-1)*(b["area"]/a["area"]-1) > .018
            if offset>.055 or (change>.045 and consistent):
                item = _region_data(a,b)
                if groups is None:
                    groups = [left, *(_parts(x,center) for x in images[1:-1]), right]
                if trace := _trace(groups,a,b):
                    item["widths_pct"] = trace
                if len(images) == 2 or item.get("widths_pct"):
                    result.append((change+offset,item))
    return [item for _,item in sorted(result,key=lambda x:-x[0])[:3]]


def summary(info):
    if not info:
        return ""
    a,b = info["pair"]
    scope = "выбранного фрагмента" if info.get("bounds") else "кадра"
    text = (f"В кадрах {a:02d} и {b:02d} заметно различаются {info['area']}% площади {scope} "
            "после поправки на общий свет. Это оценка по пикселям.")
    for item in info.get("regions", []):
        (x1,y1),(x2,y2) = item["centers"]
        w1,w2 = item["widths"]
        trace = item.get("widths_pct") or [w1,w2]
        widths = " → ".join(f"{v}%" for v in trace)
        direction = "сузилась" if w2<w1 else "расширилась" if w2>w1 else "сохранила ширину"
        text += (f" Цветовая область {item['rgb']} {direction}. Ширина относительно всего кадра {widths}. "
                 f"Центр от левого верхнего угла кадра ({x1}%, {y1}%) → ({x2}%, {y2}%).")
    return text


def caveat(info, answer):
    """Flag a contradiction for inspection. Colour changes alone never imply a failed shot."""
    if not info.get("regions"):
        return ""
    a, b = info["pair"]
    for item in info["regions"]:
        first,last = item["widths"]
        opposite = (r"увеличива|увеличил|раст[её]т|становится (?:крупнее|больше)" if first > last
                    else r"уменьша|уменьшил|сужается|становится (?:мельче|меньше)")
        if abs(first-last)>=8 and re.search(opposite,answer,re.I):
            return (f"Проверь направление изменения размера в кадрах {a:02d} и {b:02d}. "
                    f"Замер ширины цветовой области {item['rgb']} даёт {first}% → {last}% кадра. "
                    "Словесная оценка может относиться к другой детали.")
    if not re.search(r"(?i)статич|неподвиж|идентич|неразличим|не (?:измен|меня|двига)|"
                     r"(?:нет|без) (?:движ|измен)|(?:изменени\w*|движения) нет|на месте", answer):
        return ""
    return (f"Проверь кадры {a:02d} и {b:02d}. Описание неподвижности может расходиться с изменением "
            "цветовых областей. Замер не различает перемещение предмета, смену плана и работу камеры. "
            "Сверь кадры до решения о повторной генерации.")
