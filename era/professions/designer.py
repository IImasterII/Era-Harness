"""Editable vector compositions and raster operations, no external assets required."""
import base64
import re
from html import escape
from . import tool,number,choice,S,N,I,obj,many,save
from era.studio.tools import tools_for as _studio


def color(value):
    if not re.fullmatch(r"#[a-fA-F0-9]{6}(?:[a-fA-F0-9]{2})?|none",value):
        raise ValueError("Цвет должен иметь вид #RRGGBB или none")
    return value


def compose(w,a):
    W,H=int(number(a.get("width",1920),64,6000)),int(number(a.get("height",1080),64,6000))
    if not 1<=len(a["layers"])<=300 or W*H>20000000:
        raise ValueError("Нужно 1–300 слоёв и до 20 мегапикселей")
    bg=color(a.get("background","#111826"))
    body=[f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">']
    if a.get("gradient"):
        end=color(a["gradient"])
        body.append(f'<defs><linearGradient id="bg" x2="95%" y2="100%"><stop stop-color="{bg}"/><stop offset="1" stop-color="{end}"/></linearGradient></defs>')
        bg="url(#bg)"
    body.append(f'<rect width="100%" height="100%" fill="{bg}"/>')
    for layer in a["layers"]:
        kind=layer["kind"]
        def n(k,default=0):
            return number(layer.get(k,default),-50000,50000)
        fill=color(layer.get("fill","#F2F4FF"))
        stroke=color(layer.get("stroke","none"))
        x,y=n("x"),n("y")
        body.append(f'<g transform="translate({x} {y}) rotate({n("rotate")})" opacity="{number(layer.get("opacity",1),0,1)}" fill="{fill}" stroke="{stroke}" stroke-width="{n("line",1)}">')
        if kind=="rect":
            body.append(f'<rect width="{n("w")}" height="{n("h")}" rx="{n("radius")}"/>')
        elif kind=="circle":
            body.append(f'<circle r="{n("radius")}"/>')
        elif kind=="path":
            d=layer["d"]
            if len(d)>30000 or not re.fullmatch(r"[MmLlHhVvCcSsQqTtAaZz0-9eE+.,\s-]+",d):
                raise ValueError("Недопустимая геометрия SVG")
            body.append(f'<path d="{d}" stroke-linecap="round" stroke-linejoin="round"/>')
        elif kind=="text":
            align=layer.get("align","start")
            if align not in ("start","middle","end"):
                raise ValueError("align: start, middle, end")
            size=n("size",48)
            body.append(f'<text font-family="Segoe UI, sans-serif" font-size="{size}" font-weight="{n("weight",600)}" text-anchor="{align}" letter-spacing="{n("tracking")}">')
            for i,line in enumerate(layer["text"].splitlines()):
                body.append(f'<tspan x="0" y="{i*size*1.17}">{escape(line)}</tspan>')
            body.append("</text>")
        elif kind=="photo":
            import io
            image=read_image(w.source(layer["path"]))
            image.thumbnail((W,H))
            buf=io.BytesIO()
            image.save(buf,format="PNG")
            src=base64.b64encode(buf.getvalue()).decode("ascii")
            body.append(f'<image width="{n("w",W)}" height="{n("h",H)}" preserveAspectRatio="xMidYMid meet" href="data:image/png;base64,{src}"/>')
        else:
            raise ValueError("Неизвестный тип слоя")
        body.append("</g>")
    svg="".join(body)+"</svg>"
    path=w.out("design.svg")
    path.write_text(svg,encoding="utf-8")
    save(w.out("layers.json"),a)
    try:
        from .documents import browser
        with browser() as page:
            page.set_viewport_size(dict(width=W,height=H))
            page.set_content('<style>body{margin:0}</style>'+svg)
            page.screenshot(path=str(w.out("design.png")),omit_background=True)
        return w.result(w.out("design.png"),editable=str(path))
    except Exception as exc:
        return w.result(path,warning="PNG недоступен. "+str(exc)[:240])


def read_image(path):
    from PIL import Image,ImageOps
    with Image.open(path) as src:
        if src.width*src.height>50000000:
            raise ValueError("Изображение больше 50 Мп")
        return ImageOps.exif_transpose(src).convert("RGBA")


def process(w,a):
    from PIL import Image,ImageOps,ImageEnhance
    im=read_image(w.source(a["path"]))
    if a.get("width") or a.get("height"):
        W=int(number(a.get("width",im.width),1,8000))
        H=int(number(a.get("height",im.height),1,8000))
        if W*H>32000000:
            raise ValueError("Результат больше 32 Мп")
        if a.get("fit")=="crop":
            im=ImageOps.fit(im,(W,H),Image.Resampling.LANCZOS)
        else:
            im=ImageOps.contain(im,(W,H),Image.Resampling.LANCZOS)
    for name,effect in (("contrast",ImageEnhance.Contrast),("saturation",ImageEnhance.Color),
                        ("sharpness",ImageEnhance.Sharpness),("brightness",ImageEnhance.Brightness)):
        if name in a:
            im=effect(im).enhance(number(a[name],0,4))
    thumb=im.convert("RGB")
    thumb.thumbnail((200,200))
    colors=thumb.quantize(colors=6).convert("RGB").getcolors()
    palette=["#%02x%02x%02x"%rgb for count,rgb in sorted(colors,reverse=True)]
    path=w.out("image.png")
    im.save(path)
    save(w.out("palette.json"),palette)
    return w.result(path,size=im.size,palette=palette)


def tools():
    layer=obj(kind=choice("rect","circle","path","text","photo"),x=N,y=N,w=N,h=N,fill=S,stroke=S,
              line=N,d=S,radius=N,text=S,size=N,weight=N,tracking=N,opacity=N,rotate=N,path=S,align=choice("start","middle","end"))
    return [tool("designer","design_compose","Создать SVG и PNG. Слои снизу вверх в пикселях. gradient — конечный цвет. path с d, text с переводами строк, photo с локальным path. Цвета #RRGGBB.",
                 dict(width=I,height=I,background=S,gradient=S,layers=many(layer)),"layers",compose),
            tool("designer","image_process","Обработка фото в копии, извлечение 6 цветов. crop заполняет размер с обрезкой. Коэффициенты по умолчанию 1.",
                 dict(path=S,width=I,height=I,fit=choice("crop","contain"),contrast=N,saturation=N,sharpness=N,brightness=N),"path",process)] + _studio("designer")
