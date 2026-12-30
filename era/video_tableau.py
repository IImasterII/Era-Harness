"""Illustrated action scenes. Geometry only; actors can be restaged by data."""
from __future__ import annotations

import math
from PIL import Image, ImageDraw, ImageOps

from . import videomake as vm
from .video_cinema import Stage,phase,clamp,lerp,TAU
from .video_motion import mix

cos,sin = math.cos,math.sin
SHAPES=("person","house","tower","factory","tree","cloud","sun","box","coin","document",
        "screen","phone","clock","car","train","bulb","battery","book","gear","camera",
        "lens","mic","flag","pin","arrow","cross","check","heart","lock","key","image")
PLAYS={
    "dispatch":"посылка едет из цеха через город к дому",
    "commute":"путь через город, смена времени суток",
    "deadline":"стрелки ускоряются, очередь документов растёт",
    "search":"лупа ищет деталь в документе",
    "transfer":"данные переходят с телефона на компьютер",
    "saved":"электричество накапливается в батарее и зажигает лампу",
    "share":"идея расходится от одного человека к группе",
    "factory":"конвейер, заготовка и готовая деталь",
    "access":"ключ входит в замок, открывается доступ к содержимому",
    "cost":"покупка меняет деньги на предмет",
    "growth":"рост дерева и смена освещения",
    "capture":"камера захватывает фрагмент окружающей сцены",
}
# x/y relative to the safe rectangle; scale is a fraction of its short side.
def cast(play):
    result=[]
    def add(shape,x,y,size,keys=None,tone="ink",z=0,**kw):
        result.append(dict(shape=shape,x=x,y=y,size=size,keys=keys or [],tone=tone,z=z,**kw))
    if play in ("dispatch","commute","growth","capture"):
        add("sun",.12,.53,.15,[[0,.12,.53],[.5,.51,.16],[1,.93,.49]],"second",-5)
        for i in range(4):
            x=.32*i-.12
            add("cloud",x,.24+(i%2)*.09,.21,[[0,x,.2],[1,x-.24,.26]],"dim",-4)
        if play!="growth":
            for i in range(10):
                h=.21+.135*(.5+.5*cos(i*4.5))
                x=i*.135-.08
                add("tower",x,.735-h*.5,h,[[0,x,.735-h*.5],[1,x-.17,.735-h*.5]],"shadow",-3)
            for i in range(7):
                x=.23*i-.06
                add("tree",x,.66,.17,[[0,x,.66],[1,x-.28,.66]],"dim",-2)
        if play=="growth":
            for i in range(5):
                x=.12+i*.19
                h=.18+.38*(.5+.5*cos(i*3.1))
                add("tree",x,.77,h,[[0,x,.77,.03],[.12+.053*i,x,.755,.08],
                    [.72+.06*i,x,.78-h*.45,1]],"accent" if i==2 else "ink",1)
        elif play=="dispatch":
            add("factory",.14,.596,.28)
            add("house",.84,.62,.22)
            add("car",.19,.74,.195,[[0,.18,.74],[.21,.18,.74],[.78,.78,.74]],"accent",2)
            add("box",.15,.42,.09,[[0,.14,.42],[.18,.18,.64],[.21,.18,.64],[.78,.78,.64],
                  [.9,.82,.41],[1,.83,.57,.15]],"second",3)
        elif play=="commute":
            add("train",.1,.69,.38,[[0,-.17,.69],[.45,.43,.69],[.65,.55,.69],[1,1.21,.69]],"accent",2)
        else:
            add("camera",.25,.67,.23,[[0,.25,.67],[.42,.5,.5,1.5],[.58,.5,.5,1.5],[.8,.78,.66,.75]],"accent",2)
            add("image",.5,.49,.5,[[0,.5,.49,.001],[.56,.5,.49,.001],[.88,.5,.49,1]],"ink",1)
    elif play=="search":
        add("document",.45,.49,.72)
        add("lens",.22,.28,.32,[[0,.22,.28],[.28,.6,.35],[.55,.38,.53],[.76,.54,.67,1.25]],"accent",3)
        add("check",.54,.67,.125,[[0,.54,.67,.001],[.78,.54,.67,.001],[.91,.54,.67,1]],"second",2)
    elif play=="deadline":
        add("clock",.33,.46,.39,tone="accent")
        for i in range(8):
            add("document",.71,.15,.22,[[0,.71,-.25],[.1*i,.71,-.22],[.1*i+.18,.71,.72-i*.047]],"ink",i)
    elif play=="transfer":
        add("phone",.15,.52,.33)
        add("screen",.77,.5,.42)
        for i in range(6):
            add("document",.15,.52,.103,[[0,.15,.52,0],[.095*i,.15,.52,.1],
                [.095*i+.16,.32,.28,1],[.095*i+.32,.53,.28,1],[.095*i+.5,.77,.48,.42]],"accent",i+1)
    elif play=="saved":
        add("battery",.29,.5,.4,tone="accent")
        add("bulb",.73,.46,.38,[[0,.73,.46,.84],[.53,.73,.46,.84],[.67,.73,.46,1.12],[.8,.73,.46,1]],"second")
    elif play=="share":
        for i in range(7):
            x=.5+.38*cos(i*TAU/7)
            y=.5+.34*sin(i*TAU/7)
            add("person",x,y,.14,tone="dim")
            add("bulb",.5,.37,.094,[[0,.5,.37,0],[.11+.065*i,.5,.37,.55],
                [.46+.065*i,x,y-.122,1]],"second",1)
        add("person",.5,.51,.23,tone="accent",z=2)
    elif play=="factory":
        for i in range(9):
            add("gear",.1+i*.1,.69,.092,tone="dim")
        for i in range(3):
            add("box",0,.55,.143,[[0,-.12,.55],[.17*i,-.12,.55],[.17*i+.31,.5,.55],
                [.17*i+.33,.5,.55,0]],"ink",1)
            add("gear",.5,.55,.143,[[0,.5,.55,0],[.17*i+.31,.5,.55,0],[.17*i+.33,.5,.55],
                [.17*i+.65,1.13,.55]],"accent",1)
        add("factory",.5,.41,.42,tone="ink",z=3)
    elif play=="access":
        add("lock",.62,.49,.39,[[0,.62,.49],[.66,.62,.49],[.85,.62,.49,0]],"dim")
        add("key",.2,.53,.31,[[0,.2,.53],[.52,.47,.53],[.62,.47,.53],[.8,.47,.53,0]],"accent",1)
        add("document",.5,.5,.52,[[0,.5,.5,0],[.72,.5,.5,0],[.98,.5,.5,1]],"ink",2)
    elif play=="cost":
        add("person",.14,.49,.31)
        add("house",.84,.51,.32)
        for i in range(5):
            add("coin",.24,.58,.082,[[0,.24,.58-i*.034],[i*.075,.24,.58-i*.034],
                [.18+i*.075,.53,.25],[.37+i*.075,.78,.54,.2]],"second",1)
        add("box",.78,.55,.18,[[0,.78,.55,0],[.54,.78,.55,0],[.65,.73,.54,1],[.94,.26,.54]],"accent",2)
    return result


class Tableau(Stage):
    def __init__(self,scene,spec,plan,roots):
        super().__init__(scene,spec,plan)
        self.play=self.g.get("play")
        self.actors=self.g.get("actors") or cast(self.play)
        self.media={}
        for i,actor in enumerate(self.actors[:32]):
            if actor.get("src"):
                src=vm.resolve(actor["src"],roots)
                if src.suffix.lower() not in vm.IMAGE_EXT:
                    raise vm.VideoError("Актёр с изображением требует PNG, WEBP или JPG")
                with Image.open(src) as f:
                    self.media[i]=ImageOps.exif_transpose(f).convert("RGBA")
        if not self.actors:
            raise vm.VideoError("Пустая сцена tableau. Выбери play или укажи actors.")

    def actor(self,idx,a,q):
        shape=a.get("shape","box")
        keys=sorted(a.get("keys",[])[:16],key=lambda k:k[0])
        x,y,z=a.get("x",.5),a.get("y",.5),1.
        if keys:
            def at(k):
                return (float(k[1]),float(k[2]),float(k[3]) if len(k)>3 else 1.)
            prev=keys[0]
            x,y,z=at(prev)
            for k in keys[1:]:
                v=phase(q,float(prev[0]),float(k[0]))
                x,y,z=along(at(prev),at(k),v)
                prev=k
                if v<1:
                    break
        if z<.01:
            return
        c={"ink":self.ink,"dim":self.dim,"accent":self.a,"second":self.b,
           "shadow":self.wire}.get(a.get("tone"),self.ink)
        x0,y0,x1,y1=self.safe
        U=self.radius*self.ss
        h=U*max(0,min(1.7,float(a.get("size",.25))*z))
        if h<2:
            return
        cam=(.5-q)*.047*min(3,max(-4,float(a.get("z",0))))
        X=(x0+x*(x1-x0))*self.ss+cam*U
        Y=self.cy*self.ss+(y-.5)*U
        def pos(u,v):
            return round(X+u*h),round(Y+v*h)
        d=self.brush
        bg=self.bg
        def rect(x,y,w,b,col=c,r=.025):
            d.rounded_rectangle((*pos(x,y),*pos(x+w,y+b)),radius=round(r*h),fill=col)
        def ball(x,y,r,col=c):
            d.ellipse((*pos(x-r,y-r),*pos(x+r,y+r)),fill=col)
        def stroke(points,col=c,t=.045):
            d.line([pos(*p) for p in points],fill=col,width=max(1,round(t*h)),joint="curve")
        def poly(points,col=c):
            d.polygon([pos(*p) for p in points],fill=col)
        if idx in self.media:
            im=ImageOps.contain(self.media[idx],(round(h),round(h)),Image.Resampling.LANCZOS)
            self.canvas.alpha_composite(im,(round(X-im.width/2),round(Y-im.height/2)))
        elif shape=="person":
            ball(0,-.335,.148)
            rect(-.202,-.13,.404,.37,c,.105)
            rect(-.164,.11,.14,.38)
            rect(.024,.11,.14,.38)
        elif shape in ("house","factory","tower"):
            if shape=="factory":
                poly([(-.48,.5),(-.48,-.09),(-.17,-.32),(-.17,-.09),(.15,-.32),(.15,-.09),(.46,-.32),(.46,.5)])
                rect(-.43,-.5,.117,.45)
            elif shape=="house":
                rect(-.37,-.01,.74,.5)
                poly([(-.51,.02),(0,-.48),(.51,.02)])
                rect(-.11,.16,.22,.34,bg)
                return
            else:
                rect(-.24,-.49,.48,.98)
            for i in range(3):
                for j in range(5 if shape=="tower" else 2):
                    rect(i*.122-.16,j*.17+(-.37 if shape=="tower" else .07),.07,.103,bg,.003)
        elif shape=="tree":
            stroke([(0,.5),(0,-.24)],c,.052)
            ball(0,-.219,.279)
            ball(-.146,-.071,.167)
            ball(.136,-.092,.165)
        elif shape=="cloud":
            for u,v,r in ((-.29,.06,.17),(-.11,-.04,.23),(.13,0,.2),(.31,.06,.16)):
                ball(u,v,r)
            rect(-.31,.04,.62,.19)
        elif shape in ("sun","bulb"):
            lit=shape=="sun" or q>.55 or self.play!="saved"
            ball(0,-.035,.316,c if lit else self.edge)
            if lit:
                for i in range(10):
                    t=i*TAU/10+self.clock*.27
                    stroke([(cos(t)*r,sin(t)*r-.035) for r in (.379,.48)],c,.038)
            if shape=="bulb":
                rect(-.134,.25,.268,.17,self.dim)
                stroke([(-.11,-.095),(0,.03),(.11,-.095)],bg)
        elif shape=="document":
            poly([(-.36,-.47),(.19,-.47),(.36,-.3),(.36,.47),(-.36,.47)])
            stroke([(.19,-.47),(.19,-.3),(.36,-.3)],bg,.027)
            for i in range(5):
                rect(-.245,-.205+i*.119,.43 if i!=4 else .27,.046,bg)
        elif shape in ("clock","coin","lens"):
            r=.34 if shape=="lens" else .46
            ball(0,0,r)
            ball(0,0,r-.052,bg)
            if shape=="clock":
                for i in range(12):
                    t=TAU*i/12
                    stroke([(cos(t)*r,sin(t)*r) for r in (.35,.39)],c,.023)
                for k,rad in ((1.7,.28),(.14,.155)):
                    t=-TAU/4+TAU*q*k
                    stroke([(0,0),(cos(t)*rad,sin(t)*rad)])
            elif shape=="coin":
                ball(0,0,.345)
                rect(-.055,-.203,.11,.406,bg)
            else:
                stroke([(.23,.23),(.5,.5)],c,.099)
        elif shape in ("screen","phone","image","book"):
            w,b=(.26,.49) if shape=="phone" else (.48,.33)
            rect(-w,-b,2*w,2*b,c,.048)
            rect(-w+.052,-b+.052,2*w-.104,2*b-.104,bg)
            if shape=="screen":
                rect(-.07,b,.14,.103)
                rect(-.26,b+.088,.52,.057)
            if shape=="book":
                stroke([(0,-.34),(0,.34)])
            if shape=="image":
                ball(.18,-.116,.065,self.b)
                poly([(-.36,.217),(-.121,-.124),(.12,.217)])
                poly([(-.03,.217),(.179,-.021),(.36,.217)],self.a)
        elif shape in ("car","train"):
            rect(-.48,-.17,.96,.33,c,.067)
            if shape=="car":
                poly([(-.33,-.1),(-.18,-.315),(.167,-.315),(.33,-.1)])
            else:
                for j in range(5):
                    rect(-.399+j*.17,-.109,.121,.113,bg)
            for side in (-.295,.295):
                ball(side,.156,.101,bg)
                ball(side,.156,.055,self.dim)
        elif shape=="battery":
            rect(-.49,-.277,.88,.554)
            rect(-.443,-.231,.785,.461,bg)
            rect(.39,-.105,.075,.21)
            for i in range(5):
                if q>.11*i:
                    rect(-.414+.15*i,-.198,.123,.396)
        elif shape=="gear":
            poly([(cos(i*TAU/36+self.clock)*(.48 if i%4<2 else .373),
                   sin(i*TAU/36+self.clock)*(.48 if i%4<2 else .373)) for i in range(36)])
            ball(0,0,.15,bg)
        elif shape=="camera":
            rect(-.46,-.26,.92,.6,c,.06)
            rect(-.21,-.37,.42,.18)
            ball(0,0,.215,bg)
            ball(0,0,.141,self.dim)
            ball(-.035,-.035,.043,self.ink)
        elif shape=="key":
            ball(-.29,0,.19)
            ball(-.29,0,.089,bg)
            rect(-.15,-.047,.62,.094)
            rect(.24,0,.072,.15)
            rect(.401,0,.072,.15)
        elif shape=="lock":
            ball(0,-.183,.272)
            ball(0,-.183,.166,bg)
            rect(-.382,-.127,.764,.568,c,.066)
            ball(0,.086,.073,bg)
            rect(-.028,.111,.056,.165,bg)
        elif shape=="mic":
            rect(-.168,-.482,.336,.602,c,.155)
            stroke([(-.282,-.134),(-.282,.12),(-.146,.23),(.146,.23),(.282,.12),(.282,-.134)])
            stroke([(0,.21),(0,.43)])
            stroke([(-.19,.43),(.19,.43)])
        elif shape=="arrow":
            stroke([(-.49,0),(.46,0)])
            stroke([(.1,-.28),(.46,0),(.1,.28)])
        elif shape=="heart":
            ball(-.198,-.14,.236)
            ball(.198,-.14,.236)
            poly([(-.4,-.01),(0,.471),(.4,-.01)])
        elif shape=="pin":
            ball(0,-.14,.305)
            poly([(-.266,.012),(0,.48),(.266,.012)])
            ball(0,-.14,.12,bg)
        elif shape=="flag":
            stroke([(-.23,-.46),(-.23,.49)])
            poly([(-.23,-.46),(.4,-.46),(.26,-.21),(.4,.02),(-.23,.02)])
        elif shape=="check":
            stroke([(-.39,0),(-.092,.287),(.387,-.29)],c,.112)
        elif shape=="cross":
            for j in (-1,1):
                stroke([(-.33,.33*j),(.33,-.33*j)],c,.09)
        else:
            rect(-.386,-.368,.772,.736)
            stroke([(-.384,-.14),(.386,-.14)],bg,.029)
            rect(-.069,-.368,.138,.313,bg)

    def frame(self,t):
        self.t=t
        self.clock=t+float(self.g.get("epoch",0))
        hit=float(self.g.get("hit",self.duration*.5))
        from .video_continuity import action_time
        q=action_time(self.g,t,self.duration)
        self.canvas=Image.new("RGBA",self.size)
        self.brush=ImageDraw.Draw(self.canvas)
        if self.play in ("commute","dispatch","growth","capture"):
            horizon=(self.cy+self.radius*.244)*self.ss
            self.brush.rectangle((0,horizon,self.size[0],self.size[1]),fill=(*self.shade,150))
            self.brush.line((0,horizon,self.size[0],horizon),self.edge,width=3)
        for i,a in sorted(enumerate(self.actors[:32]),key=lambda v:v[1].get("z",0)):
            self.actor(i,a,q)
        rail=self.g.get("rail",self.cam)
        d=1+.09*phase(q,0,.92) if rail=="push" else 1+.115*(1-phase(q,0,.92)) if rail=="pull" else 1
        w,h=self.size
        cx,cy=self.cx*self.ss,self.cy*self.ss
        crop=(max(0,round(cx*(1-1/d))),max(0,round(cy*(1-1/d))),
              min(w,round(cx+(w-cx)/d)),min(h,round(cy+(h-cy)/d)))
        frame=self.paper.copy()
        frame.alpha_composite(self.canvas.resize(frame.size,Image.Resampling.LANCZOS,box=crop))
        self.stamp(frame,self.label,.08,min(self.duration,1.86))
        return frame


def along(a,b,q):
    return tuple(lerp(x,y,q) for x,y in zip(a,b))
