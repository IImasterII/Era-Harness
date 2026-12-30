"""Animated explanations on a shared 3-D stage. Geometry and trajectories are illustrative."""
from __future__ import annotations

import math
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from .video_motion import background, clamp, ease, font, mix, palette, smooth

TAU = math.tau
sin, cos = math.sin, math.cos
WORLDS = {
    "silicon":"Потоки сходятся к процессору, импульс проходит по дорожкам и зажигает вычислительные ядра.",
    "experts":"Маршрутизатор выбирает часть ветвей, ответы проходят в общий выход.",
    "memory":"Блоки данных движутся из общего хранилища через узкий канал в быструю память.",
    "queue":"Запросы скапливаются перед узким местом, после изменения пропускной способности хвост уходит.",
    "layers":"Разнесённые слои сходятся в собранный пакет, виден их взаимный порядок.",
    "rotor":"Поток входит в центр колеса, поворачивает между лопатками и уходит к периферии.",
    "print":"Сопло проходит контур в плоскости слоя. Готовые слои образуют объём.",
    "drive":"Сопряжённая зубчатая пара передаёт вращение второму валу.",
    "wave":"Волна проходит через область помех. Отделение шума проявляет исходное колебание.",
    "spectrum":"Сложный сигнал раскладывается на три гармоники и собирается обратно.",
    "pixels":"Растр из крупных ячеек уточняется, проявляя изображение.",
    "lens":"Пучок лучей преломляется и сходится на плоскости фокуса.",
    "gravity":"Траектории частиц искривляются в центральном поле, образуя диск.",
    "paths":"Из множества развилок постепенно выделяется один сквозной маршрут.",
    "race":"Две дорожки с общей точкой старта и разными временами прохождения.",
    "balance":"Один и тот же запас распределяется между двумя связанными объёмами.",
}
CAMERAS = ("wide","push","macro","follow","reverse","pull","overhead","profile")


def phase(x, a, b):
    return smooth((x-a)/max(.001,b-a))


def lerp(a,b,t):
    return a+(b-a)*t


def along(a,b,t):
    return tuple(lerp(x,y,t) for x,y in zip(a,b))


def circle(r,a,z=0):
    return (r*cos(a),r*sin(a),z)


def arc(r,a,b,n=64,z=0):
    return [circle(r,a+(b-a)*i/n,z) for i in range(n+1)]


def path_point(pts,p):
    ix = clamp(p)*(len(pts)-1)
    j = min(len(pts)-2,int(ix))
    return along(pts[j],pts[j+1],ix-j)


@lru_cache(maxsize=3)
def backdrop(w,h,c):
    return background((w,h),c,False)


class Stage:
    """Perspective camera, depth-sorted solids, luminous trails and safe-area captions."""
    def __init__(self,scene,spec,plan):
        self.s = scene
        self.g = scene["graphic"]
        self.world = self.g.get("world","paths")
        self.w,self.h,self.fps = spec["w"],spec["h"],spec["fps"]
        self.overlay = False
        self.u = min(self.w,self.h)
        self.ss = 2 if self.u<=720 else 1.5
        self.size = round(self.w*self.ss),round(self.h*self.ss)
        x,r,y,b = spec["safe"]
        self.safe = x,y,self.w-r,self.h-b
        self.cx = (x+self.w-r)/2
        self.cy = (y+self.h-b)/2 - (.053*self.u if plan["subtitles"] else 0)
        self.radius = min(self.w-x-r,self.h-y-b- (spec["sub"]*2.35 if plan["subtitles"] else 0))
        self.base = self.radius*.405
        self.colors = tuple(palette(self.g.get("style",plan["style"]),self.g.get("accent",plan.get("accent"))))
        self.bg,self.shade,self.ink,self.dim,self.a,self.b = self.colors
        self.dark = sum(self.bg)<390
        self.edge = mix(self.shade,self.dim,.46)
        self.wire = mix(self.shade,self.dim,.26)
        self.paper = backdrop(self.w,self.h,self.colors)
        self.duration = scene["duration"]
        self.cam = self.g.get("camera","push")
        self.seed = int(self.g.get("seed",11))
        self.values = self.g.get("values",[])
        self.rng = np.random.default_rng(self.seed)
        self.stars = self.rng.uniform(-1,1,(86,3))
        self.beats = self.g.get("beats",[])
        self.hits = self.g.get("hits",[])
        self.label = str(self.g.get("title",""))
        self.info = str(self.g.get("detail",""))
        self.stamps = {}
        self.focus = self.g.get("target",[0,0,0])
        if len(self.focus)!=3:
            self.focus=[0,0,0]

    def camera(self):
        p = self.p
        cam = self.cam
        flat = self.world in ("race","queue","balance","wave","spectrum","lens","paths","experts","pixels")
        yaw = (.05 if flat else -.45) + (.08 if flat else .30)*(p-.5)
        pitch = .04 if flat else .72
        dist = 1.04
        x=y=z=0.
        if cam=="push":
            dist = .91+.39*phase(p,-.12,.93)
        elif cam=="macro":
            dist = 1.88-.28*p
            x = .23*sin(p*2.4-1.6)
            yaw += .16*(p-.5)
        elif cam=="follow":
            x = (.86*phase(p,-.1,.94)-.43)
            dist = 1.51
        elif cam=="pull":
            dist = 1.49-.55*phase(p,0,.91)
        elif cam=="overhead":
            pitch = .10+.1*p
            yaw = -.12+.16*p
        elif cam=="profile":
            pitch = .25 if flat else 1.17-.34*p
            yaw = -.08+.13*p
        elif cam=="reverse":
            yaw = .49-.32*p
            pitch = .12 if flat else .42+.21*p
        # A second angle inside a long shot follows a stressed syllable or phrase boundary.
        hit = self.g.get("cut")
        if hit and self.t>=float(hit) and self.duration-float(hit)>.55:
            q = (self.t-float(hit))/(self.duration-float(hit))
            if cam in ("follow","macro","push","profile"):
                dist = 1.08-.13*q
                yaw = .05 if flat else .26-.22*q
                x=0
                pitch = .04 if flat else .32+.17*q
            else:
                dist=1.36+.2*q
                pitch=.07 if flat else .86
                yaw=-.14+.15*q
        self.center = (x+float(self.focus[0]),y+float(self.focus[1]),z+float(self.focus[2]))
        self.c,self.sine = cos(yaw),sin(yaw)
        self.cp,self.sp = cos(pitch),sin(pitch)
        self.zoom = self.base*self.ss*dist

    def project(self,v):
        x,y,z = v[0]-self.center[0],v[1]-self.center[1],v[2]-self.center[2]
        side = self.c*x-self.sine*y
        fore = self.sine*x+self.c*y
        depth = fore*self.sp + z*self.cp
        scale = self.zoom/(1.-min(3.,depth)*.13)
        return self.cx*self.ss+side*scale,self.cy*self.ss+(fore*self.cp-z*self.sp)*scale,depth

    def line(self,pts,col=None,th=.005,lit=False):
        if len(pts)<2:
            return
        coords = [self.project(v) for v in pts]
        self.items.append((sum(v[2] for v in coords)/len(coords),"l",[(x,y) for x,y,_ in coords],
                           col or self.edge,max(1,round(th*self.zoom)),lit))

    def face(self,pts,col,stroke=None):
        coords = [self.project(v) for v in pts]
        self.items.append((sum(v[2] for v in coords)/len(coords),"f",[(x,y) for x,y,_ in coords],
                           col,stroke,False))

    def dot(self,v,r=.022,col=None,lit=False):
        x,y,z = self.project(v)
        r = max(1.,r*self.zoom/(1-.13*min(3,z)))
        self.items.append((z+.002,"d",(x-r,y-r,x+r,y+r),col or self.a,None,lit))

    def box(self,pos,size,c,outline=None):
        x,y,z=pos
        a,b,h=(d/2 for d in size)
        slab=[(x-a,y-b,z+h),(x+a,y-b,z+h),(x+a,y+b,z+h),(x-a,y+b,z+h)]
        low=[(u,v,z-h) for u,v,_ in slab]
        for j in range(4):
            k=(j+1)%4
            if (self.project(slab[k])[0] - self.project(slab[j])[0])<0:
                self.face([slab[j],slab[k],low[k],low[j]],mix(self.bg,c,.41 if j%2 else .65),outline)
        self.face(slab,c,outline)

    def tracer(self,pts,q,col=None,tail=.21,r=.021):
        col = col or self.a
        if not 0<=q<=1:
            return
        path = [path_point(pts,max(0,q-tail*i/8)) for i in range(8,-1,-1)]
        for j in range(8):
            self.line(path[j:j+2],mix(self.wire,col,(j+1)/8),r*.62)
        self.dot(path[-1],r,col,True)
        self.dot(path[-1],r*.43,self.ink)

    def draw(self):
        layer = Image.new("RGBA",self.size)
        brush = ImageDraw.Draw(layer)
        halo = Image.new("RGBA",(self.w//4,self.h//4))
        glow = ImageDraw.Draw(halo)
        glow_used=False
        scale = 4*self.ss
        for depth,kind,p,c,opt,emission in sorted(self.items,key=lambda v:v[0]):
            if kind=="f":
                brush.polygon(p,fill=c,outline=opt)
            elif kind=="l":
                brush.line(p,c,opt,joint="curve")
            else:
                brush.ellipse(p,c)
            if emission and self.dark:
                glow_used=True
                if kind=="d":
                    x,y,u,v = [a/scale for a in p]
                    d = max(1.5,(u-x)*.8)
                    glow.ellipse((x-d,y-d,u+d,v+d),(*c,143))
                elif kind=="l":
                    glow.line([(x/scale,y/scale) for x,y in p],(*c,106),max(2,round(opt/scale*2.5)))
        frame = self.paper.copy()
        if glow_used:
            frame.alpha_composite(halo.filter(ImageFilter.GaussianBlur(max(2,self.u*.004))).resize(frame.size,Image.Resampling.BILINEAR))
        frame.alpha_composite(layer.resize(frame.size,Image.Resampling.LANCZOS))
        return frame

    def stamp(self,frame,label,start,end,secondary=False):
        if not label or self.t<start or self.t>end:
            return
        x,y,x1,y1=self.safe
        maxw = (x1-x)*.85
        h = round(self.radius*(.045 if secondary else .064))
        if label not in self.stamps:
            for px in range(max(13,h),9,-1):
                f = font(px,"sub" if secondary else "caption")
                if f.getlength(label)<maxw:
                    break
            if f.getlength(label)>maxw:
                return
            l,top,r,bottom=f.getbbox(label)
            pad = round(px*.5)
            tile = Image.new("RGBA",(r-l+2*pad,bottom-top+2*pad))
            d = ImageDraw.Draw(tile)
            d.rounded_rectangle((0,0,tile.width-1,tile.height-1),radius=round(pad*.35),fill=(*self.bg,219))
            d.rectangle((0,pad*.32,max(2,px*.08),tile.height-pad*.32),fill=self.a)
            d.text((pad-l,pad-top),label,fill=self.ink,font=f)
            self.stamps[label]=tile
        tile = self.stamps[label]
        q = min(ease((self.t-start)/.26),smooth((end-self.t)/.16))
        old = tile
        if q<1:
            tile=old.copy()
            tile.putalpha(tile.getchannel("A").point([int(i*q) for i in range(256)]))
        frame.alpha_composite(tile,(round(x+.025*self.radius),round(y+.04*self.radius+(1-q)*.032*self.radius)))

    def frame(self,t):
        self.t=t
        self.p=clamp(t/self.duration)
        self.clock=t+float(self.g.get("epoch",0))
        self.hit=float(self.g.get("hit",self.duration*.48))
        from .video_continuity import action_time
        self.action = action_time(self.g,t,self.duration)
        self.items=[]
        self.camera()
        if self.world not in ("wave","race","spectrum","lens","pixels"):
            for x,y,z in self.stars:
                self.dot((x*2.6,y*2.2,-1.2+z*.12),.0025,self.wire)
        getattr(self,"paint_"+self.world)()
        frame=self.draw()
        if self.hits:
            for h in self.hits:
                self.stamp(frame,h["text"],float(h["at"]),float(h["end"]))
        else:
            d=min(2.1,self.duration*.74)
            self.stamp(frame,self.label,.08,d)
            if self.duration>=3.3:
                self.stamp(frame,self.info,d+.12,self.duration-.03,True)
        return frame

    def paint_silicon(self):
        t=self.clock
        q=self.action
        for i in range(4):
            a=TAU*i/4
            def side(x,y,z):
                return x*cos(a)-y*sin(a),x*sin(a)+y*cos(a),z
            for j in range(-6,7):
                y=j*.07
                pts=[side(x,v,-.11) for x,v in ((1.85,y*2.6),(1.2+abs(y),y*2.6),(.82,y),(.48,y))]
                self.line(pts,self.edge,.006)
                self.dot(pts[1],.011,self.edge)
                k=(t*.63+i*.23+j*.17)%1.3
                if k<1 and (j+i)%3==0:
                    self.tracer(pts,k,self.b if i==1 else self.a,r=.014)
                self.box(side(.506,y,-.008),(.046,.046,.048),self.dim)
        self.box((0,0,-.074),(1.,1.,.14),self.shade,self.edge)
        self.box((0,0,.014),(.884,.884,.06),self.edge,self.dim)
        for i in range(6):
            for j in range(6):
                x,y = (i-2.5)*.136,(j-2.5)*.136
                wave = clamp(1-abs(q*1.6-(i+j)*.081-.3)*4)
                powered = .18+.7*wave
                self.box((x,y,.084+.03*wave),(.122,.122,.056+.05*wave),
                         mix(self.shade,self.a,powered),self.edge)
                if wave>.7:
                    self.dot((x,y,.16),.017,self.a,True)

    def paint_experts(self):
        t=self.action
        a=(-1.19,0,0)
        router=(-.66,0,0)
        merge=(.64,0,0)
        b=(1.15,0,0)
        self.line([a,router],self.dim,.009)
        self.line([merge,b],self.dim,.009)
        self.tracer([a,router],t*4)
        picks=(1,4) if self.seed%2 else (2,5)
        for i in range(7):
            y=(i-3)*.233
            node=(.02,y,0)
            path=[router,(-.49,0,0),(-.25,y,0),node,(.26,y,0),(.49,0,0),merge]
            self.line(path,self.wire,.008)
            active=i in picks
            q=(t-.23)*1.74
            if active:
                self.line(path,mix(self.edge,self.a,phase(q,0,.34)*.6),.012)
                self.tracer(path,q,self.a,r=.034)
            lit=active and q>.39
            self.box(node,(.26,.158,.08),self.a if lit else self.shade,self.dim if lit else self.edge)
            for j in range(3):
                self.line([(-.058+j*.075,y-.039,.05),(-.058+j*.075,y+.039,.05)],
                          self.bg if lit else self.edge,.015)
        for pos in (router,merge):
            self.dot(pos,.091,self.dim)
            self.dot(pos,.063,self.bg)
            self.dot(pos,.032,self.a if t>.21 else self.dim,True)
        self.tracer([merge,b],(t-.8)*5,self.b,r=.039)

    def paint_memory(self):
        t=self.clock
        q=self.action
        for sign in (-1,1):
            x=.85*sign
            self.box((x,0,-.14),(.67,1.31,.1),self.shade,self.edge)
            for i in range(4):
                for j in range(8):
                    filled= j*4+i<round(q*32)
                    c=self.a if (filled if sign>0 else not filled) else self.wire
                    self.box((x+(i-1.5)*.14,(j-3.5)*.144,-.016),(.12,.12,.1),c,self.edge)
        for k in range(-2,3):
            y=k*.081
            path=[(-.57,y*2,0),(-.22,y,.07),(.22,y,.07),(.57,y*2,0)]
            self.line(path,self.dim,.006)
            if q<.96:
                self.tracer(path,(t*.78+.23*k)%1,self.b,r=.025)

    def paint_queue(self):
        q=self.action
        gate=.08+phase(q,.46,.74)*.27
        for sign in (-1,1):
            y=sign*gate
            self.box((.13,sign*(.73+gate)*.5,0),(.093,.73-gate,.085),self.edge,self.dim)
            self.dot((.13,y,.02),.026,self.a,True)
        for i in range(18):
            row=i%3-1
            j=i//3
            x0=-.03-j*.175
            x=lerp(x0-.72,x0,phase(q,-.22,.31))
            launch=.31+.23*min(1,i)+.047*j
            if i==0:
                row=0
            k=phase(q,launch,launch+.32)
            x=lerp(x,1.94,k)
            y=row*.184
            self.box((x,y,0),(.126,.126,.08),self.a if k or i==0 else self.dim)
        self.line([(-1.6,-.45,0),(-.1,-.45,0)],self.wire)
        self.line([(-1.6,.45,0),(-.1,.45,0)],self.wire)

    def paint_layers(self):
        spread=1-phase(self.action,.12,.83)
        for i in range(5):
            z=(i-2)*(.09+spread*.27)
            x=(i-2)*spread*.07
            col=mix(self.shade,self.a,.73 if i==2 else .055+.025*i)
            self.box((x,0,z),(1.45,1.14,.067),col,self.dim)
            for j in range(-5,6):
                y=j*.088
                self.line([(x-.65,y,z+.035),(x+.65,y,z+.035)],self.edge,.006)
            for k in (-1,1):
                self.dot((x+k*.6,-.42,z+.05),.035,self.bg)
        for i in (-1,1):
            self.line([(i*.6,-.42,-.8),(i*.6,-.42,.85)],self.dim,.004)


    def paint_rotor(self):
        spin=self.clock*1.14
        for radius in (.19,.24,.895,.926):
            self.line(arc(radius,0,TAU,92,-.13),self.dim if radius<.9 else self.wire,.009)
        for i in range(12):
            angle=TAU*i/12+spin
            rail=[circle(.215+.63*u,angle-.55*u**1.65,.17-.185*u) for u in np.linspace(0,1,18)]
            for p,q in zip(rail,rail[1:]):
                self.face([p,q,(q[0],q[1],-.126),(p[0],p[1],-.126)],
                          mix(self.shade,self.dim,.33+.18*sin(angle)))
            self.line(rail,self.ink if i==0 else self.dim,.018)
            flow=[circle(.158,angle+.265,.88),circle(.17,angle+.265,.52)]
            flow.extend(circle(.2+.78*u,angle+.265-.55*u**1.65,.115-.16*u) for u in np.linspace(0,1,7))
            flow.append(circle(1.37,angle-.31,-.06))
            self.tracer(flow,(self.clock*.78+i*.117)%1,self.a,r=.024)
        self.dot((0,0,.03),.124,self.edge)
        self.dot((0,0,.047),.048,self.bg)

    def paint_print(self):
        # Continuous perimeter with discrete layer changes and an independent carriage.
        path=[(-.65,-.465),(.35,-.465),(.65,-.165),(.65,.465),(-.35,.465),(-.65,.165),(-.65,-.465)]
        lengths=np.cumsum([0]+[math.dist(a,b) for a,b in zip(path,path[1:])])
        self.box((0,0,-.52),(1.96,1.56,.075),self.shade,self.edge)
        for j in range(-5,6):
            self.line([(j*.16,-.73,-.48),(j*.16,.73,-.48)],self.wire)
        depth=3+8*self.action
        for level in range(int(depth)+1):
            z=-.45+level*.059
            u=min(1.,depth-level)*lengths[-1]
            k=min(len(path)-2,max(0,int(np.searchsorted(lengths,u))-1))
            end=along(path[k],path[k+1],(u-lengths[k])/(lengths[k+1]-lengths[k]))
            outline=[(*v,z) for v in path[:k+1]+[end]]
            for a,b in zip(outline,outline[1:]):
                self.line([a,b],self.a if level==int(depth) else mix(self.shade,self.dim,.57),.048)
                self.line([(a[0],a[1],z+.017),(b[0],b[1],z+.017)],self.ink,.004)
        x,y=end
        self.box((x,y,z+.386),(.32,.33,.31),self.edge,self.dim)
        self.box((x,y,z+.182),(.205,.205,.13),self.b)
        self.line([(x,y,z+.128),(x,y,z+.034)],self.b,.065)
        self.dot((x,y,z+.018),.024,self.a,True)

    def paint_drive(self):
        spin=self.clock*.71
        for x,n,angle,col in ((-.57,24,spin,self.dim),(.45,16,-spin*1.5+math.pi/16,self.a)):
            r=.0255*n
            def point(a,r,z):
                return x+cos(a)*r,r*sin(a),z
            rim=[point(angle+TAU*(j+k)/n,r+d,.05) for j in range(n)
                 for k,d in [(-.5,-.042),(-.32,-.042),(-.155,.044),(.155,.044),(.32,-.042)]]
            for a,b in zip(rim,rim[1:]+rim[:1]):
                if self.project(a)[0]>self.project(b)[0]:
                    self.face([a,b,(*b[:2],-.093),(*a[:2],-.093)],mix(self.bg,col,.49))
            self.face(rim,mix(self.shade,col,.34),col)
            for size in (r*.74,r*.32,r*.19):
                self.line([point(TAU*i/48,size,.056) for i in range(49)],col,.009)
            for j in range(6):
                a=angle+j*TAU/6
                self.line([point(a,r*.345,.061),point(a,r*.684,.061)],self.bg,.075)
            self.dot(point(angle,r*.76,.068),.028,self.ink,True)

    def paint_wave(self):
        for j in range(9):
            y=(j-4)*.175
            self.line([(-1.59,y,0),(1.59,y,0)],self.wire,.002)
        cursor=lerp(-1.48,1.48,phase(self.action,.08,.91))
        self.line([(cursor,-.78,.02),(cursor,.78,.02)],self.a,.006,True)
        groups=[[],[]]
        for x in np.linspace(-1.63,1.63,240):
            v=x*7-self.clock*2.7
            y=.33*sin(v)+.15*sin(2*v+.53)
            if x>cursor:
                y+=.131*sin(17*v)+.072*cos(11.8*v)
            groups[int(x>cursor)].append((x,y,0))
        for pts,c in zip(groups,[self.a,self.dim]):
            self.line(pts,c,.017,c==self.a)

    def paint_spectrum(self):
        k=sin(math.pi*self.action)**2
        pts=[[],[],[]]
        for x in np.linspace(-1.44,1.44,140):
            v=TAU*x-self.clock*1.69
            signals=[.26*sin(v),.127*cos(2*v),.072*sin(4*v+.5)]
            for j,y in enumerate(signals):
                pts[j].append((x,lerp(sum(signals),(j-1)*.52+y,k),0))
        for a,c in zip(pts,(self.a,self.b,self.dim)):
            self.line(a,c,.013,True)

    def paint_pixels(self):
        level=min(5,max(0,int(phase(self.action,.06,.96)*5)))
        n=(6,9,13,18,26,34)[level]
        for i in range(n):
            for j in range(n):
                x=(i+.5)/n*2-1
                y=(j+.5)/n*2-1
                r=math.hypot(x,y)
                a=math.atan2(y,x)+self.clock*.25
                z=math.exp(-((r-.55-.12*sin(a*5))**2)/.022)
                self.dot((x,y,z*.17),.79/n,mix(self.wire,self.a,z))
        self.line([(-1,-1,0),(1,-1,0),(1,1,0),(-1,1,0),(-1,-1,0)],self.edge)

    def paint_lens(self):
        q=phase(self.action,.09,.69)
        x0=lerp(-.73,-.25,q)
        focal= .95
        self.line([(-1.66,0,0),(1.62,0,0)],self.edge,.004)
        self.line([(.7,-.82,0),(.7,.82,0)],self.ink,.021)
        ys=np.linspace(-.75,.75,44)
        rim=[(x0+s*.14*(1-(y/.76)**2),y,.02) for s,seq in [(-1,ys),(1,ys[::-1])] for y in seq]
        self.face(rim,mix(self.bg,self.b,.23),self.b)
        for i in range(-5,6):
            y=i*.125
            pts=[(-1.73,y,.024),(x0,y,.024),(.7,y*(1-(.7-x0)/focal),.024)]
            self.line(pts,self.dim,.005)
            self.tracer(pts,(self.clock*.78)%1,self.a,r=.016)
            self.dot(pts[-1],.017,self.a,True)

    def paint_gravity(self):
        for i in range(9):
            r=.31+i*.113
            self.line(arc(r,0,TAU,80,-.177/r),self.wire,.003)
        for i in range(180):
            r=.32+((i*.68+1.25-self.clock*.09)%1)**1.37
            a=i*2.399+self.clock*.58/r**1.5
            z=-.177/r+.04*cos(i*27)
            c=mix(self.a,self.dim,clamp((r-.32)*1.16))
            self.line(arc(r,a-.045/r,a,5,z),c,.008)
            self.dot(circle(r,a,z),.008,c,i%11==0)
        self.dot((0,0,-.23),.24,self.bg)

    def paint_paths(self):
        q=self.action
        for i in range(4):
            for j in range(2**i):
                a=(-1.12+.55*i,(j-(2**i-1)/2)*1.54/(2**i),0)
                for k in range(2):
                    b=(a[0]+.55,a[1]+(2*k-1)*.385/(2**i),0)
                    self.line([a,b],self.wire,.013)
                    self.dot(b,.032,self.edge)
        ix = (self.seed%12)+2
        path=[(-1.12+.55*i,((ix>>(4-i))-(2**i-1)/2)*1.54/(2**i),.025) for i in range(5)]
        f=phase(q,.015,.88)
        lit=path[:1+int(4*f)]+[path_point(path,f)]
        self.line(lit,self.a,.022,True)
        for p in lit:
            self.dot(p,.038,self.a,True)
        self.dot(path_point(path,f),.047,self.ink)

    def paint_race(self):
        values=[float(v) for v in self.values[:2]]
        if len(values)!=2 or min(values)<=0:
            from .videomake import VideoError
            raise VideoError("race: нужны два положительных времени")
        for i,(v,c) in enumerate(zip(values,(self.a,self.b))):
            y=(i-.5)*.49
            q=min(1,max(0,((self.t+self.g.get("sequence_offset",0))/self.g.get("sequence_length",self.duration)-.08)/.74)*max(values)/v)
            x=-1.05+q*2.1
            self.line([(-1.05,y,0),(1.05,y,0)],self.wire,.055)
            self.line([(-1.05,y,0),(x,y,0)],c,.043,True)
            self.dot((x,y,.04),.073,c,True)
            for j in range(11):
                self.line([(-1.05+j*.21,y+.093,0),(-1.05+j*.21,y+.13,0)],self.dim,.006)
        self.line([(1.05,-.51,0),(1.05,.51,0)],self.ink,.009)

    def paint_balance(self):
        q=phase(self.action,.14,.83)
        for i,x in enumerate((-.52,.52)):
            n=round(24*q)
            for j in range(24):
                xx=x+(j%4-1.5)*.155
                y=.51-(j//4)*.166
                if i==0:
                    y=-y
                col=self.a if (j<n if i else j>=n) else self.wire
                self.box((xx,y,0),(.123,.14,.03),col)
        if .01<q<.99:
            self.tracer([(-.24,0,.07),(.24,0,.07)],(q*9)%1,self.a,r=.05)
