"""Stage object-level actions from small, bounded decisions. No generated Python or shell."""
from __future__ import annotations

from .video_tableau import SHAPES

EVENTS={
    "carry":"предмет переходит от одного объекта к другому",
    "inspect":"деталь рассматривают через увеличительное стекло",
    "change":"прежнее состояние меняется на новое после действия",
    "reject":"предмет встречает препятствие и возвращается",
    "gather":"несколько частей собираются в одной точке",
    "reveal":"заслонка уходит и открывает предмет за собой",
    "multiply":"один предмет превращается в несколько одинаковых экземпляров",
    "separate":"из группы выделяют один экземпляр",
    "connect":"два объекта сближаются и находят связь через третий",
    "chase":"один объект опережает другой",
    "loss":"количество предметов постепенно уменьшается",
    "visit":"персонаж проходит от первой точки к следующей",
}
# Kinematics of an armature expressed as normalized keys [beat, x, y, scale].
def compose(event,left,object_,right,flip=False):
    if event not in EVENTS or any(k not in SHAPES for k in (left,object_,right)):
        raise ValueError("неизвестное действие или предмет")
    cast=[]
    def add(shape,size,tone,*keys):
        cast.append(dict(shape=shape,size=size,tone=tone,z=len(cast)/4,
                         keys=[[t,1-x if flip else x,y,s] for t,x,y,s in keys]))
    if event in ("carry","reject","visit"):
        add(left,.33,"dim",(0,.17,.51,1),(.4,.14,.51,.86))
        add(right,.34,"ink",(0,.83,.5,.89),(.5,.82,.5,1))
        if event=="reject":
            add(object_,.188,"accent",(0,.17,.56,.4),(.38,.57,.45,1),(.5,.65,.46,1),
                (.61,.55,.37,.9),(.93,.22,.59,.79))
            add("cross",.105,"second",(0,.65,.4,0),(.47,.65,.4,0),(.57,.65,.4,1.3),(.72,.65,.4,1))
        elif event=="carry":
            add(object_,.212,"accent",(0,.16,.52,.33),(.21,.32,.41,1),(.49,.5,.32,1.13),
                (.78,.71,.43,1),(.94,.82,.5,.43))
        else:
            add(object_,.27,"accent",(0,.2,.7,.92),(.42,.43,.65,1.22),(.64,.56,.66,1.2),(.94,.78,.7,.86))
    elif event=="inspect":
        add(object_,.64,"ink",(0,.41,.51,.84),(.63,.5,.5,1.03))
        add("lens",.27,"accent",(0,.15,.37,.78),(.32,.54,.39,.94),(.53,.43,.58,1.2),
            (.68,.53,.54,1.3),(.88,.53,.54,1.78))
        add(right,.2,"second",(0,.53,.54,0),(.64,.53,.54,0),(.89,.53,.54,1))
    elif event=="change":
        add(left,.5,"dim",(0,.46,.51,1),(.38,.51,.5,1),(.56,.51,.5,0))
        add(right,.48,"ink",(0,.5,.5,0),(.48,.5,.5,0),(.71,.5,.5,1.12),(.85,.5,.5,1))
        add(object_,.21,"accent",(0,.19,.28,.92),(.33,.31,.31,.98),(.49,.5,.51,1.32),(.73,.79,.64,.72))
    elif event=="gather":
        for i,(x,y) in enumerate(((.14,.28),(.84,.24),(.22,.77),(.82,.77))):
            add(object_ if i!=1 else left,.188,"dim",(0,x,y,1),(.13+i*.096,x,y,1),(.55+i*.076,.5,.5,.24))
        add(right,.43,"accent",(0,.5,.5,.06),(.4,.5,.5,.2),(.84,.5,.5,1.09),(.99,.5,.5,1))
    elif event=="reveal":
        add(right,.35,"accent",(0,.5,.52,.4),(.38,.5,.52,.5),(.88,.5,.51,1.15))
        add(object_,.69,"ink",(0,.5,.53,1),(.33,.5,.53,1),(.77,.15,.5,.31))
        add(left,.23,"dim",(0,.84,.57,.5),(.5,.84,.57,1))
    elif event=="multiply":
        for i in range(7):
            x=.5+.327*((i%3)-1)
            y=.5+.23*((i//3)-1)
            if i==6:
                x=.5
            add(object_,.18,"accent" if i==4 else "dim",(0,.5,.5,.22 if i!=4 else 1.6),
                (.22+i*.035,.5,.5,.62 if i!=4 else 1.46),(.57+i*.055,x,y,1))
    elif event in ("separate","loss"):
        for i in range(5):
            x=.14+i*.18
            if event=="loss":
                add(object_,.155,"ink",(0,x,.46,1),(.16+i*.147,x,.46,1),(.34+i*.147,x,.72,0))
            elif i==2:
                add(right,.16,"accent",(0,x,.5,1),(.29,x,.5,1),(.64,.5,.34,2.1))
            else:
                add(object_,.16,"dim",(0,x,.5,1),(.29,x,.5,1),(.66,x,.7,.74))
    elif event=="connect":
        for x,s in ((.05,left),(.95,right)):
            add(s,.32,"ink",(0,x,.5,.7),(.42,.5+(x-.5)*.51,.5,1))
        add(object_,.153,"accent",(0,.5,.77,.1),(.28,.5,.74,.72),(.61,.5,.5,1.25),(.74,.5,.5,1))
    else:
        for i,s in enumerate((left,right)):
            y=.38+.25*i
            add(s,.2,"accent" if i==1 else "dim",(0,.12,y,1),(.31,.28+.13*(1-i),y,1),
                (.56,.55,y,1),(.89,.66+i*.21,y,1))
    return cast


def assign(shots,rows,allowed):
    changes=0
    for shot in shots:
        if not isinstance(shot,dict):
            continue
        try:
            n=int(shot["n"])
            if n not in allowed:
                continue
            row=rows[n-1]
            cast=compose(shot["event"],shot["from"],shot["object"],shot["to"])
            row["graphic"]={"kind":"tableau","actors":cast,"camera":"push" if n%2 else "pull",
                "anchor":row.get("anchor") or "","title":""}
            row["staging"]=EVENTS[shot["event"]]
            row.pop("text",None)
            row.pop("world",None)
            changes+=1
        except (ValueError,TypeError,KeyError):
            continue
    return changes
