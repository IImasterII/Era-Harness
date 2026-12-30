"""Parametric machine elements, calculations and dimensioned outline drawings."""
import csv
import json
import math
from html import escape
from . import S,N,B,I,obj,many,choice,tool,number,save


def calc(w,a):
    kind=a["model"]
    def pos(key):
        return number(a[key],1e-8,1e9)
    if kind in ("beam","cantilever"):
        b,h,L,F,E=map(pos,("width_mm","height_mm","length_mm","force_N","E_MPa"))
        k=4 if kind=="beam" else 1
        c=48 if kind=="beam" else 3
        inertia=b*h**3/12
        moment=F*L/k
        stress=moment*h/2/inertia
        deflection=F*L**3/(c*E*inertia)
        scheme=("Свободное опирание, сила в середине пролёта" if k==4 else
                "Консоль, сила на свободном конце")
        notes=["Линейная упругость, малые прогибы, прямоугольное сечение, статическая сила.",
               "Не учтены сдвиг, собственный вес, устойчивость, усталость и концентрация напряжений."]
        if L/h<10 or deflection>L/50:
            notes.append("Проверь применимость тонкой балки и гипотезы малых перемещений.")
        values=[("I, мм⁴","b·h³/12",inertia),("M, Н·мм",f"F·L/{k}",moment),
                ("σ, МПа","M·h/(2·I)",stress),("f, мм",f"F·L³/({c}·E·I)",deflection)]
        if a.get("allow_MPa"):
            values.append(("Отношение допуска к расчётному напряжению","[σ]/σ",pos("allow_MPa")/stress))
    elif kind=="belt":
        pitch,z1,z2,rpm=map(pos,("pitch_mm","teeth1","teeth2","rpm"))
        if not (z1.is_integer() and z2.is_integer() and min(z1,z2)>1):
            raise ValueError("Числа зубьев — целые от двух")
        scheme="Кинематика зубчатой ременной передачи"
        notes=["Первый шкив ведущий. Нет проскальзывания. Не проверены натяжение и ресурс."]
        values=[("d₁, мм","p·z₁/π",pitch*z1/math.pi),("d₂, мм","p·z₂/π",pitch*z2/math.pi),
                ("i","z₂/z₁",z2/z1),("n₂, об/мин","n₁/i",rpm*z1/z2),("v, м/с","p·z₁·n₁/60000",pitch*z1*rpm/60000)]
    else:
        raise ValueError("Неизвестная схема")
    report=["# "+scheme,"","## Исходные данные",""]+[f"- {k} = {v}" for k,v in a.items() if k!="model"]
    report+=["","| Величина | Выражение | Значение |","|---|---|---:|"]
    report+=[f"| {label} | {formula} | {v:.7g} |" for label,formula,v in values]
    report+=["","## Границы расчёта","",*notes]
    path=w.out("Расчёт.md")
    path.write_text("\n".join(report),encoding="utf-8")
    save(w.out("parameters.json"),a)
    return w.result(path,values=values,limits=notes)


def drawing(parts):
    svg=['<svg xmlns="http://www.w3.org/2000/svg" width="1180" height="%s" font-family="Segoe UI, sans-serif" font-size="17">'%(100+len(parts)*350),
         '<rect width="100%" height="100%" fill="white"/>',
         '<text x="35" y="46" font-size="25">Габаритные эскизы деталей · мм</text>']
    for i,p in enumerate(parts):
        b,d,h=p["dims"]
        r=p["bore"]/2
        k=min(410/b,195/max(d,h))
        svg.append(f'<g transform="translate(0 {90+i*350})"><text x="35" y="20">{i+1}. {escape(p["name"])} · {escape(p["material"])}</text>')
        for cx,v,top in ((285,d,True),(865,h,False)):
            x=b*k/2
            y=v*k/2
            svg.append(f'<g transform="translate({cx} 157)" stroke="#21344c" fill="none" stroke-width="2">')
            if p["kind"]=="cylinder" and top:
                svg.append(f'<circle r="{x}"/>')
            else:
                svg.append(f'<rect x="{-x}" y="{-y}" width="{2*x}" height="{2*y}"/>')
            if r:
                if top:
                    svg.append(f'<circle r="{r*k}"/>')
                else:
                    for side in (-1,1):
                        svg.append(f'<path d="M {side*r*k} {-y} v {2*y}" stroke-dasharray="6 4"/>')
            svg.append(f'<path d="M {-x-14} 0 H {x+14} M 0 {-y-14} V {y+14}" stroke="#768fa5" stroke-dasharray="14 5 2 5" stroke-width="1"/>')
            svg.append(f'<path d="M {-x} {y+6} V 124 M {x} {y+6} V 124 M {-x} 117 H {x}" stroke-width="1"/>')
            label=("Ø" if p["kind"]=="cylinder" else "")+f"{b:g}"
            label+=(" × "+f"{v:g}" if not top or p["kind"]=="box" else "")
            if top and r:
                label+=f" · отверстие Ø{2*r:g} сквозное"
            prefix="Сверху" if top else "Спереди"
            svg.append(f'<text text-anchor="middle" stroke="none" fill="#21344c" y="145">{prefix} · {label}</text></g>')
        svg.append('<path d="M 30 330 H 1140" stroke="#bcc8d2"/></g>')
    return "".join(svg)+"</svg>"


def build(w,a):
    parts=[]
    if not 1<=len(a["parts"])<=80:
        raise ValueError("Допустимо 1–80 деталей")
    for item in a["parts"]:
        kind=item["kind"]
        if kind not in ("cylinder","box"):
            raise ValueError("Формы box или cylinder")
        def dim(key):
            return number(item[key],.001,100000)
        b=dim("diameter") if kind=="cylinder" else dim("width")
        d=b if kind=="cylinder" else dim("depth")
        h=dim("height")
        bore=number(item.get("bore",0),0,min(b,d)*.99999)
        volume=(b*d*(math.pi/4 if kind=="cylinder" else 1)-math.pi*bore**2/4)*h
        offset=[number(item.get(axis,0),-1e6,1e6) for axis in "xyz"]
        density=number(item.get("density",0),0,100000)
        parts.append(dict(name=str(item["name"]),material=str(item.get("material","не задан")),
                          kind=kind,dims=[b,d,h],bore=bore,offset=offset,volume_mm3=volume,
                          mass_kg=volume*density*1e-9 if density else None))
    path=w.out("Эскизы.svg")
    path.write_text(drawing(parts),encoding="utf-8")
    save(w.out("assembly.json"),parts)
    with w.out("Спецификация.csv").open("w",encoding="utf-8-sig",newline="") as stream:
        writer=csv.writer(stream,delimiter=";")
        writer.writerow(["Поз.","Деталь","Материал","Объём, мм³","Масса, кг","X","Y","Z"])
        def safe(s):
            return "'"+s if s.lstrip().startswith(("=","+","-","@")) else s
        for i,p in enumerate(parts,1):
            writer.writerow([i,safe(p["name"]),safe(p["material"]),round(p["volume_mm3"],3),p["mass_kg"],*p["offset"]])
    if a.get("step",True):
        try:
            import cadquery as cq
            assembly=cq.Assembly(name="Era")
            for i,p in enumerate(parts,1):
                b,d,h=p["dims"]
                wp=cq.Workplane("XY")
                part=wp.circle(b/2).extrude(h) if p["kind"]=="cylinder" else wp.box(b,d,h,centered=(True,True,False))
                if p["bore"]:
                    part=part.faces(">Z").workplane().hole(p["bore"])
                assembly.add(part,name=f"Part_{i:03}",loc=cq.Location(cq.Vector(*p["offset"])))
            step=w.out("assembly.step")
            assembly.save(str(step))
            if not step.stat().st_size:
                raise ValueError("Пустой STEP")
            path=step
        except Exception as exc:
            return w.result(path,step=False,warning="STEP не создан. Нужен совместимый CadQuery. "+str(exc)[:280])
    return w.result(path,step=path.suffix==".step",parts=len(parts),limits="Схематические виды. Не проверены пересечения и допуски.")


def tools():
    props={key:N for key in "width_mm height_mm length_mm force_N E_MPa allow_MPa pitch_mm rpm".split()}
    part=obj(name=S,kind=choice("box","cylinder"),width=N,depth=N,height=N,diameter=N,bore=N,
             x=N,y=N,z=N,material=S,density=N)
    return [tool("engineer","engineering_calc","beam с силой в центре или cantilever на конце: width_mm, height_mm, length_mm, force_N, E_MPa. belt: pitch_mm, teeth1, teeth2, rpm.",
                 dict(props,model=choice("beam","cantilever","belt"),teeth1=I,teeth2=I),"model",calc),
            tool("engineer","cad_build","Сборка STEP, спецификация, SVG. У детали name, height, box(width,depth) или cylinder(diameter), bore — диаметр отверстия. xyz — центр нижнего торца в мм. density кг/м³. step=false для эскиза.",
                 dict(parts=many(part),step=B),"parts",build)]
