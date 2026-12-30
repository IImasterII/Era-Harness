"""Deterministic motion graphics. Scene data is declarative, never executed."""
from __future__ import annotations

import math
import re
import subprocess
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageColor, ImageOps

from . import videomake as vm

# ground, halo, paper, secondary, signal, contrast
PALETTES = {
    "quasar": "090A0D 25282F F5F5F3 A5A9B2 E16C65 E1D6BB",
    "blueprint": "07192B 103C59 F1F7FA 93BBD2 6CE5FF FFBD76",
    "lab": "E8EDEB FFFFFF 132523 49645E 007966 AA452E",
    "press": "EDE6D7 FFFAF2 201C1A 685C53 AC3428 175C74",
    "carbon": "101112 303234 F8F8F5 B6B8BB F5BE56 72CBC1",
    "polar": "09162A 253352 F0F4FF A7B1CD 93ADFF 74E0D0",
    "terminal": "06120F 122F27 E4F7F1 8DB9AA 6CEEAC EFB575",
    "ember": "1E1112 492525 FFF5E5 D5B6A1 FF905A FADAA2",
    "ink": "121116 272335 FCFAFF B1ADC3 C5ACFE FFAEAF",
    "mono": "070707 222222 F7F7F7 A5A5A5 FFFFFF BDBDBD",
    "marine": "06161A 11363E EAFBF9 91BCC1 53DDD4 FFBB85",
    "studio": "E7E8ED FFFFFF 101425 525B72 3652CC B34664",
}
KINDS = ("cinema", "tableau", "headline", "quote", "chapter", "number", "bars", "trend", "ring", "split",
         "flow", "steps", "timeline", "stack", "network", "orbit", "signal", "code",
         "lower", "pointer", "focus", "wipe", "gallery", "grid", "mechanism")
OVERLAYS = {"lower", "pointer", "focus"}


def clamp(t):
    return min(1., max(0., t))


def ease(t):
    return 1 - (1-clamp(t))**4


def smooth(t):
    u = clamp(t)
    return u*u*(3-2*u)


def mix(a, b, t):
    return tuple(round(x+(y-x)*clamp(t)) for x, y in zip(a, b))


@lru_cache(maxsize=160)
def font(px, face):
    if face == "mono":
        for path in (vm._FONT_DIR / "consola.ttf", Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")):
            if path.exists():
                return ImageFont.truetype(str(path), px)
    f = vm._font(face if face != "mono" else "sub", px)
    if f:
        return f
    try:
        return ImageFont.truetype("DejaVuSans.ttf", px)
    except OSError:
        return ImageFont.load_default(size=px)


def palette(style, accent=None):
    if style not in PALETTES:
        raise vm.VideoError("style: " + ", ".join(PALETTES))
    values = [ImageColor.getrgb("#"+v) for v in PALETTES[style].split()]
    if accent and re.fullmatch("#[0-9a-fA-F]{6}", str(accent)):
        values[4] = ImageColor.getrgb(accent)
    return values


def background(size, colors, technical):
    w, h = size
    y, x = np.mgrid[0:1:180j, 0:1:320j]
    f = np.exp(-((x-.75)**2*4.5+(y-.34)**2*3.4))
    a, b = np.array(colors[:2], dtype=np.float32)
    field = Image.fromarray((a + (b-a)*f[..., None]).astype("uint8")).resize(size, Image.Resampling.BICUBIC)
    if technical:
        d = ImageDraw.Draw(field, "RGBA")
        gap = max(20, round(min(w, h)/14))
        for i in range(w//gap + 1):
            d.line((i*gap, 0, i*gap, h), (*colors[2], 12 if i%4==0 else 6))
        for j in range(h//gap + 1):
            d.line((0, j*gap, w, j*gap), (*colors[2], 12 if j%4==0 else 6))
    noise = np.random.default_rng(42).integers(-2, 3, (h, w, 1), dtype=np.int16)
    return Image.fromarray(np.clip(np.asarray(field)+noise, 0, 255).astype("uint8")).convert("RGBA")


class Canvas:
    """Normalized safe rect. Keep dots round and type proportional on portrait frames."""
    def __init__(self, scene, spec, plan, roots):
        self.s = scene
        self.g = g = scene["graphic"]
        self.kind = g["kind"]
        self.w, self.h = size = spec["w"], spec["h"]
        l, r, top, bottom = spec["safe"]
        self.x, self.y = l, top
        self.W, self.H = self.w-l-r, self.h-top-bottom
        if plan["subtitles"]:
            self.H -= min(self.H*.32, spec["sub"]*2.85)
        pad = min(self.W, self.H)*.045
        self.x += pad
        self.y += pad
        self.W -= pad*2
        self.H -= pad*2
        self.U = min(self.H, self.W)
        self.wide = self.W/self.H > 1.48
        self.overlay = scene["type"] != "graphic"
        style = g.get("style", plan["style"])
        self.colors = palette(style, g.get("accent", plan.get("accent")))
        if self.overlay and sum(self.colors[0]) > 450:
            self.colors = palette("quasar", g.get("accent", plan.get("accent")))
        self.bg, self.shade, self.ink, self.dim, self.a, self.b = self.colors
        self.rule = mix(self.shade, self.dim, .32)
        self.base = Image.new("RGBA", size) if self.overlay else background(
            size, self.colors, style in ("blueprint", "terminal") or self.kind in ("stack", "network", "mechanism"))
        if self.overlay and self.kind not in OVERLAYS:
            self.base.paste((*self.bg, 215), (0, 0, self.w, self.h))
        self.images = []
        for src in g.get("images", [])[:4]:
            p = vm.resolve(src, roots)
            if p.suffix.lower() not in vm.IMAGE_EXT:
                raise vm.VideoError("images: нужны фотографии или скриншоты")
            with Image.open(p) as im:
                self.images.append(ImageOps.exif_transpose(im).convert("RGB"))
        self.labels = [str(x) for x in g.get("labels", [])][:12]
        self.vals = [float(x) for x in g.get("values", [])][:120]
        self.title = str(g.get("title", ""))
        self.detail = str(g.get("detail", ""))
        self.cache = {}
        self.samples = scene.get("_samples", [])
        self.fps = spec["fps"]

    def xy(self, x, y):
        return round(self.x+self.W*x), round(self.y+self.H*y)

    def line(self, pts, c, weight=.003):
        self.d.line([self.xy(*p) for p in pts], fill=c, width=max(1, round(weight*self.U)), joint="curve")

    def box(self, x, y, w, h, c, rad=.01, border=None):
        if w <= 0 or h <= 0:
            return
        self.d.rounded_rectangle((*self.xy(x,y), *self.xy(x+w,y+h)), round(rad*self.U),
                                 fill=c, outline=border, width=max(1, round(self.U*.002)))

    def dot(self, x, y, r, c, outline=None):
        u, v = self.xy(x,y)
        z = round(r*self.U)
        self.d.ellipse((u-z,v-z,u+z,v+z), fill=c, outline=outline, width=max(1,round(self.U*.004)))

    def layout(self, text, width, height, size, face, lines):
        key = (text, width, height, size, face, lines)
        if key in self.cache:
            return self.cache[key]
        limit = width*self.W
        px = max(8, round(size*self.U))
        while True:
            f = font(px, face)
            rows = []
            for p in text.splitlines():
                line = ""
                for word in p.split():
                    test = (line+" "+word).strip()
                    if line and f.getlength(test) > limit:
                        rows.append(line)
                        line = word
                    else:
                        line = test
                if line:
                    rows.append(line)
            if (len(rows) <= lines and len(rows)*px*1.24 <= height*self.H and
                    all(f.getlength(x)<=limit for x in rows)) or px <= 8:
                break
            px = max(8, int(px*.93))
        if len(rows) > lines:
            rows = rows[:lines]
            rows[-1] += "…"
        output = []
        for row in rows:
            if f.getlength(row) > limit:
                while row and f.getlength(row+"…") > limit:
                    row = row[:-1]
                row += "…"
            output.append(row)
        self.cache[key] = (f, output)
        return f, output

    def text(self, text, x, y, width, height, size, color=None, face="title", lines=1, align="l"):
        if text is None or text == "":
            return
        f, rows = self.layout(str(text)[:600], width, height, size, face, lines)
        u, v = self.xy(x,y)
        for i, row in enumerate(rows):
            bounds = f.getbbox(row)
            shift = {"l":0, "m":.5, "r":1}[align]*(bounds[2]-bounds[0])
            self.d.text((round(u-shift-bounds[0]), round(v+(i-(len(rows)-1)/2)*f.size*1.24
                         -(bounds[1]+bounds[3])/2)), row, font=f, fill=color or self.ink)

    def picture(self, image, rect):
        x,y,w,h = rect
        width, height = round(self.W*w), round(self.H*h)
        frame = ImageOps.contain(image, (width,height), Image.Resampling.LANCZOS)
        u,v = self.xy(x+w/2,y+h/2)
        self.im.paste(frame,(u-frame.width//2, v-frame.height//2))

    def frame(self, t):
        g, k = self.g, self.kind
        self.im = self.base.copy()
        self.d = ImageDraw.Draw(self.im)
        self.t = t
        self.p = t/self.s["duration"]
        self.e = ease(t/min(.64, self.s["duration"]*.32))
        self.progress = smooth((self.p-.04)/.67)
        if k in OVERLAYS:
            self.annotation()
        else:
            if g.get("tag"):
                self.line([(0,.045),(.032*self.e,.045)], self.a,.008)
                self.text(str(g["tag"]).upper(),.048,.045,.89,.08,.043,self.a,"sub")
            if k in ("headline","quote","chapter","number"):
                self.type_scene()
            else:
                self.text(self.title,0,.165+.04*(1-self.e),1,.155,.104,lines=2)
                if k in ("bars","trend","ring","grid"):
                    self.chart()
                elif k in ("steps","flow","timeline","split"):
                    self.sequence()
                elif k in ("gallery","wipe"):
                    self.photos()
                elif k == "code":
                    self.code()
                else:
                    self.illustrate()
            self.text(self.detail,0,.94,1,.115,.045,self.dim,"sub",2)
        if self.overlay:
            fade = min(smooth(t/.18),smooth((self.s["duration"]-t)/.16))
            if fade < 1:
                self.im.putalpha(self.im.getchannel("A").point([round(i*fade) for i in range(256)]))
        return self.im

    def type_scene(self):
        k, g = self.kind, self.g
        rise = .075*(1-self.e)
        if k == "number":
            value = g.get("value", "")
            if isinstance(value, (int,float)):
                precision = int(max(0,min(4,g.get("decimals", len(str(value).partition(".")[2])))))
                value = f"{value*ease(self.p/.58):,.{precision}f}".replace(","," ").replace(".",",")
            self.text(str(value)+str(g.get("unit","")), 0,.44+rise,1,.43,.365,self.a)
            self.line([(0,.686),(self.e,.686)],self.rule)
            self.text(self.title,0,.79,1,.18,.072,lines=2)
        elif k == "chapter":
            self.text(g.get("value",f"{self.s['index']:02}"),0,.28,.8,.33,.31,self.a,"mono")
            self.line([(0,.49),(self.e,.49)],self.a,.005)
            self.text(self.title,0,.69+rise,1,.36,.15,lines=3)
        elif k == "quote":
            self.text("“",0,.215,.3,.22,.21,self.a)
            self.text(self.title,0,.56+rise,1,.58,.106,lines=5)
        else:
            self.text(self.title,0,.453+rise,1,.61,.189,lines=4)
            self.line([(0,.83),(.2*self.e,.83)],self.a,.013)

    def chart(self):
        vals, labels = self.vals, self.labels
        unit = str(self.g.get("unit",""))
        fmt = lambda x: f"{x:g}".replace(".",",")+unit
        if self.kind in ("ring","grid"):
            v = float(self.g.get("value", 0))
            base = float(self.g.get("max",100))
            if not 0 <= v <= base or base <= 0:
                raise vm.VideoError("Для доли нужно 0 ≤ value ≤ max и max > 0")
            part = v/base*ease(self.p/.62)
            x = .24 if self.wide else .5
            y = .564
            if self.kind == "ring":
                u,w = self.xy(x,y)
                r = self.U*.252
                rect = (u-r,w-r,u+r,w+r)
                for end, c in ((360,self.rule),(360*part,self.a)):
                    if end:
                        self.d.arc(rect,-90,-90+end,fill=c,width=max(2,round(self.U*.034)))
                self.text(fmt(v),x,y,.38,.2,.125,self.ink,align="m")
            else:
                for i in range(100):
                    self.dot(x+(i%10-4.5)*.044*self.U/self.W,y+(i//10-4.5)*.044*self.U/self.H,
                             .014,self.a if i<round(part*100) else self.rule)
            if self.wide:
                self.text(fmt(v) if self.kind=="grid" else self.g.get("label",""),.49,.55,.5,.5,.108,lines=3)
            elif self.kind=="grid":
                self.text(fmt(v),.5,.83,.8,.09,.07,self.a,align="m")
            return
        if len(vals)<2:
            raise vm.VideoError("Нужны минимум две точки values")
        low, high = min(0.,min(vals)),max(0.,max(vals))
        delta = high-low or 1
        if self.kind == "bars":
            if len(vals)>6:
                raise vm.VideoError("Раздели столбцы на группы до шести")
            step = .58/len(vals)
            zero = .245-low/delta*.55
            self.line([(zero,.28),(zero,.86)],self.dim)
            for i,v in enumerate(vals):
                y = .28+(i+.5)*step
                q = ease((self.p-.045*i)/.43)
                end = zero+.55*v/delta*q
                col = self.a if i==self.g.get("highlight",len(vals)-1) else self.dim
                self.text(labels[i] if i<len(labels) else i+1,0,y,.225,step*.94,.055,face="sub",lines=2)
                self.box(min(zero,end),y-step*.19,abs(end-zero),step*.38,col,.004)
                self.text(fmt(v),1,y,.19,step*.86,.062,col,align="r")
        else:
            for j in range(4):
                y = .32+j*.145
                self.line([(.12,y),(.98,y)],self.rule,.002)
                self.text(fmt(high-delta*j/3),.105,y,.103,.08,.035,self.dim,"mono",align="r")
            pts = [(.12+.86*i/(len(vals)-1),.32+.435*(high-v)/delta) for i,v in enumerate(vals)]
            f = self.progress*(len(pts)-1)
            i = min(len(pts)-2,int(f))
            tip = tuple(a+(b-a)*(f-i) for a,b in zip(pts[i],pts[i+1]))
            self.line(pts[:i+1]+[tip],self.a,.008)
            self.dot(*tip,.013,self.a)
            if labels:
                for x,label,align in ((.12,labels[0],"l"),(.98,labels[-1],"r")):
                    self.text(label,x,.82,.39,.09,.043,self.dim,"sub",align=align)

    def sequence(self):
        labels = self.labels
        if not 2 <= len(labels) <= 6:
            raise vm.VideoError("Для последовательности нужны 2–6 подписей labels")
        count = len(labels)
        horizontal = self.wide and count <= 4 and self.kind != "steps"
        notes = self.g.get("notes",[])
        beats = self.g.get("beats",[])
        for i,label in enumerate(labels):
            start = float(beats[i]) if i<len(beats) else i*self.s["duration"]*.58/count
            q = ease((self.t-start)/min(.46,self.s["duration"]*.22))
            if not q:
                continue
            c = self.b if self.kind=="split" and i else self.a
            note = notes[i] if i<len(notes) else ""
            if horizontal:
                x = i/count
                ww = 1/count-.023
                self.line([(x,.395),(x+q*ww,.395)],c,.005)
                self.text(f"{i+1:02}",x,.32,ww,.09,.05,c,"mono")
                self.text(label,x,.535+.045*(1-q),ww,.23,.083,lines=3)
                self.text(note,x,.746,ww,.18,.045,self.dim,"sub",3)
            else:
                step = .60/count
                y = .273+step*(i+.5)
                self.line([(0,y-step*.47),(q,y-step*.47)],self.rule)
                self.text(f"{i+1:02}",0,y,.11,step*.7,.05,c,"mono")
                self.text(label,.14+.03*(1-q),y,.46 if note else .82,step*.87,.071,lines=2)
                self.text(note,1,y,.36,step*.87,.045,self.dim,"sub",2,"r")


    def photos(self):
        if not self.images:
            raise vm.VideoError("Нужны images с именами файлов")
        if self.kind == "wipe":
            if len(self.images) != 2:
                raise vm.VideoError("wipe: нужны два изображения в одинаковом ракурсе")
            rect = (0,.267,1,.52)
            if "ab" not in self.cache:
                frames = []
                for im in self.images:
                    self.box(*rect,self.bg,0)
                    self.picture(im,rect)
                    frames.append(self.im.crop((*self.xy(0,.267),*self.xy(1,.787))))
                self.cache["ab"] = frames
            a,b = self.cache["ab"]
            u,v = self.xy(0,.267)
            self.im.paste(a,(u,v))
            pos = round(a.width*smooth((self.p-.16)/.65))
            if pos:
                self.im.paste(b.crop((0,0,pos,a.height)),(u,v))
            self.d.line((u+pos,v,u+pos,v+a.height),self.a,max(2,round(self.U*.005)))
            for x,label,align in zip((0,1),self.labels,("l","r")):
                self.text(label,x,.831,.46,.085,.043,self.ink,"sub",align=align)
        else:
            n = len(self.images)
            cols = 2 if n>2 or (n==2 and self.wide) else 1
            rows = math.ceil(n/cols)
            for i,image in enumerate(self.images):
                q = ease((self.p-i*.07)/.27)
                if q <= 0:
                    continue
                x,y = (i%cols)/cols,.262+(i//cols)*.61/rows+.035*(1-q)
                w,h = 1/cols-.018,.61/rows-.075
                self.picture(image,(x,y,w,h))
                if i < len(self.labels):
                    self.text(self.labels[i],x+w/2,y+h+.034,w,.06,.04,self.dim,"sub",align="m")

    def code(self):
        lines = str(self.g.get("code","")).expandtabs(4).splitlines()
        if not 1<=len(lines)<=10:
            raise vm.VideoError("code: дай фрагмент на 1–10 строк")
        self.box(0,.263,1,.60,self.bg,.025,self.rule)
        step = .51/len(lines)
        px = max(8,int(min(self.U*.049,step*self.H*.74,self.W*.83/(max(map(len,lines)) or 1)/.61)))
        f = font(px,"mono")
        active = self.g.get("highlight",len(lines)-1)
        for i,row in enumerate(lines):
            y = .307+(i+.5)*step
            if i==active:
                self.box(.008,y-step*.47,.984,step*.94,mix(self.bg,self.a,.145),.004)
            self.text(f"{i+1:02}",.024,y,.055,step*.68,.035,self.dim,"mono")
            u,v = self.xy(.105,y)
            n = int(clamp((self.p*1.6*len(lines)-i)*.87)*len(row))
            for tok in re.findall(r'#.*|".*?"|\w+|\s+|.',row[:n]):
                c = self.dim if tok.startswith("#") else self.b if tok.startswith('"') or tok.isdigit() else (
                    self.a if tok in ("for","in","if","else","def","from","return","import","class","while") else self.ink)
                if u+f.getlength(tok) > self.x+self.W*.98:
                    break
                self.d.text((round(u),v),tok,font=f,anchor="lm",fill=c)
                u += f.getlength(tok)

    def illustrate(self):
        k, t = self.kind, self.t
        cx = .36 if self.wide and self.labels else .5
        cy = .56
        def at(x,y):
            return cx+x*self.U/self.W,cy+y*self.U/self.H
        def polar(r, theta):
            return at(r*math.cos(theta),r*math.sin(theta))
        if k == "signal":
            n = 92
            for i in range(n):
                if len(self.samples):
                    j = round(t*50)+i-n//2
                    amp = self.samples[j] if 0<=j<len(self.samples) else 0
                else:
                    amp = (.47+.4*math.cos(i*.125-t*2))*abs(math.sin(i*.27+t))
                h = .008+min(1,amp)*.23
                self.box(i/n,cy-h,.006,h*2,self.a if i<=n//2 else self.rule,.003)
            return
        if k == "stack":
            count = len(self.labels) or 4
            if count > 6:
                raise vm.VideoError("stack: до шести слоёв")
            for j in reversed(range(count)):
                q = ease((self.p-.06*(count-j-1))/.29)
                if not q:
                    continue
                y = (j-(count-1)/2)*.31/max(1,count-1)-.10*(1-q)
                corners = [at(x,y+dy) for x,dy in ((-.28,0),(0,-.106),(.28,0),(0,.106))]
                col = self.a if j==self.g.get("highlight",0) else self.dim
                for a,b in zip(corners[2:],corners[3:]+corners[:1]):
                    self.d.polygon([self.xy(*pt) for pt in (a,b,(b[0],b[1]+.021),(a[0],a[1]+.021))],
                                   fill=mix(self.bg,col,.31))
                self.d.polygon([self.xy(*pt) for pt in corners],fill=mix(self.bg,col,.21),outline=col)
                for r in range(-3,4):
                    self.line([at(-.13+r*.035,y-.049+r*.013),
                               at(.13+r*.035,y+.049+r*.013)],mix(self.bg,col,.58),.0015)
                if self.labels and self.wide:
                    self.line([corners[2],(.7,cy+y)],col)
                    self.text(self.labels[j],.72,cy+y,.28,.31/count,.043,col,"sub")
            if not self.wide and self.labels:
                i = min(count-1,int(self.p*count))
                self.box(.01,.784,.98,.088,self.bg)
                self.text(self.labels[i],.5,.828,.94,.074,.052,self.a,align="m")
            return
        if k == "network":
            levels = [3,5,5,2]
            prev = []
            for j,n in enumerate(levels):
                nodes = [at((j-1.5)*.177,(i-(n-1)/2)*.109) for i in range(n)]
                for a in prev:
                    for b in nodes:
                        self.line([a,b],self.rule,.002)
                    b = nodes[(prev.index(a)+j)%n]
                    u = clamp((t%2.1-.48*(j-1))/.58)
                    point = tuple(x+u*(y-x) for x,y in zip(a,b))
                    self.line([a,point],self.a)
                    self.dot(*point,.007,self.ink)
                for point in nodes:
                    self.dot(*point,.017,self.shade,self.a if j==3 else self.dim)
                prev = nodes
        elif k == "mechanism":
            for i in range(60):
                angle = math.tau*i/60
                self.line([polar(.266 if i%5 else .25,angle),polar(.28,angle)],self.dim,.002)
            for i in range(11):
                points = [polar(.063+u*.16,t*.56+math.tau*i/11+u*u*.82) for u in np.linspace(0,1,25)]
                self.line(points,self.a if i==0 else self.dim,.012)
            self.dot(cx,cy,.062,self.shade,self.a)
            self.dot(cx,cy,.02,self.bg,self.dim)
        else:
            for j in range(3):
                angle = j*math.pi/3+t*.08
                def orbit(u):
                    x,y = .28*math.cos(u),.105*math.sin(u)
                    return at(x*math.cos(angle)-y*math.sin(angle),x*math.sin(angle)+y*math.cos(angle))
                self.line([orbit(u) for u in np.linspace(0,math.tau,120)],self.rule)
                self.dot(*orbit(t*(j+1)*.52+j),.016,self.b if j else self.a)
            self.dot(cx,cy,.041,self.ink)
        if self.labels:
            i = min(len(self.labels)-1,int(self.p*len(self.labels)))
            if self.wide:
                self.text(self.labels[i],.64,.55,.35,.42,.09,lines=3)
            else:
                self.box(.02,.774,.96,.092,self.bg)
                self.text(self.labels[i],.5,.82,.94,.078,.052,self.a,align="m")

    def annotation(self):
        g = self.g
        if self.kind == "lower":
            w = .57 if self.wide else .96
            x = 1-w if g.get("side")=="right" else 0
            y = (.06 if g.get("side")=="top" else .705)+.04*(1-self.e)
            self.box(x,y,w,.25,(*self.bg,232),.017)
            self.box(x,y,.006,.25*self.e,self.a,.003)
            self.text(self.title,x+.025,y+.087,w-.05,.119,.076,lines=2)
            self.text(self.detail,x+.025,y+.186,w-.05,.078,.045,self.dim,"sub")
            return
        a,b = [clamp(float(i)) for i in g.get("point",[.5,.5])]
        if g.get("to"):
            a,b = [z+(clamp(float(v))-z)*self.progress for z,v in zip((a,b),g["to"])]
        u,v = round(a*self.w),round(b*self.h)
        r = max(8,round(self.U*min(.5,max(.025,float(g.get("radius",.115))))))
        if self.kind=="focus":
            self.im.paste((0,0,0,142),(0,0,self.w,self.h))
            self.d.ellipse((u-r,v-r,u+r,v+r),fill=(0,0,0,0),outline=self.a,width=max(2,r//30))
        else:
            radius = round(self.U*(.016+.022*((self.t*1.15)%1)))
            self.d.ellipse((u-radius,v-radius,u+radius,v+radius),outline=self.a,width=max(2,r//34))
        if self.title:
            x = .02 if a>.5 else .54
            y = .06 if b>.43 else .68
            q,p = self.xy(x+.22,y+.085)
            self.d.line((u,v,round(u+(q-u)*self.e),round(v+(p-v)*self.e)),fill=self.a,
                        width=max(2,round(self.U*.003)))
            self.box(x,y,.44,.17,(*self.bg,238),.015,self.a)
            self.text(self.title,x+.22,y+.085,.41,.154,.052,lines=2,align="m")


def render(scene, spec, plan, roots, target, colors):
    if "layers" in scene:
        from .video_layers import Canvas as LayerCanvas
        canvas = LayerCanvas(scene, spec)
    elif scene["graphic"].get("kind") == "tableau":
        from .video_tableau import Tableau
        canvas = Tableau(scene,spec,plan,roots)
    elif scene["graphic"].get("kind") == "cinema":
        from .video_cinema import Stage
        canvas = Stage(scene,spec,plan)
    else:
        canvas = Canvas(scene, spec, plan, roots)
    args = [vm.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo",
            "-pixel_format", "rgba", "-video_size", f"{canvas.w}x{canvas.h}",
            "-framerate", str(canvas.fps), "-i", "pipe:0"]
    if canvas.overlay:
        base = target.with_suffix(".base.mp4")
        vm._scene(scene,spec,colors,base)
        args += ["-i",base.name,"-filter_complex",
                 "[1:v][0:v]overlay=shortest=1:format=auto,format=yuv420p[out]","-map","[out]"]
    else:
        args += ["-vf","scale=in_range=full:out_range=tv,format=yuv420p"]
    count = max(1,round(scene["duration"]*canvas.fps))
    args += ["-frames:v",str(count),"-an",*vm.INTER,target.name]
    with (target.parent/"motion.log").open("wb") as error:
        with subprocess.Popen(args,cwd=target.parent,stdin=subprocess.PIPE,stderr=error) as proc:
            try:
                still = None
                for i in range(count):
                    t = i / canvas.fps
                    if still is None:
                        frame = canvas.frame(t).tobytes()
                        if t >= getattr(canvas, "settled", float("inf")):
                            still = frame
                    proc.stdin.write(still or frame)
                proc.stdin.close()
                proc.wait(timeout=vm.STEP)
            except BrokenPipeError:
                proc.wait(timeout=30)
            except BaseException:
                proc.kill()
                raise
    if proc.returncode:
        raise vm.VideoError((target.parent/"motion.log").read_text(errors="replace")[-650:])
    if canvas.overlay:
        base.unlink(missing_ok=True)



def camera(path, w, h, fps, frames):
    """Piecewise smoothstep on (time fraction, x, y, magnification)."""
    if not isinstance(path,list) or not 1<=len(path)<=8:
        raise vm.VideoError("camera: 1–8 ключей [доля времени,x,y,зум]")
    points = []
    for key in path:
        t,x,y,z = map(float,key)
        if points and t <= points[-1][0]:
            raise vm.VideoError("camera: ключи должны идти по времени")
        if not (0<=t<=1 and 0<=x<=1 and 0<=y<=1 and 1<=z<=4):
            raise vm.VideoError("camera: время и координаты 0–1, зум 1–4")
        points.append((t,x,y,z))
    def curve(col):
        expr = f"{points[0][col]:.6f}"
        for p,q in zip(points,points[1:]):
            if q[col] == p[col]:
                continue
            u = f"clip((on/{max(1,frames-1)}-{p[0]:.6f})/{q[0]-p[0]:.8f},0,1)"
            expr += f"+({q[col]-p[col]:.6f})*({u})*({u})*(3-2*({u}))"
        return expr
    return (f"zoompan=z='{curve(3)}':x='clip(iw*({curve(1)})-iw/zoom/2,0,iw-iw/zoom)':"
            f"y='clip(ih*({curve(2)})-ih/zoom/2,0,ih-ih/zoom)':d=1:s={w}x{h}:fps={fps}")
