"""Structured document publishing. Do not execute formulas from imported tables."""
from contextlib import contextmanager
from html import escape
import json
import re
from . import tool,choice,many,obj,S,O,save
from era.studio.tools import tools_for as _studio


@contextmanager
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        for channel in ("msedge","chrome",None):
            try:
                app=pw.chromium.launch(channel=channel,headless=True,chromium_sandbox=True,timeout=14000)
                break
            except Exception:
                if channel is None:
                    raise RuntimeError("Нужен Edge, Chrome или Chromium для Playwright")
        try:
            ctx=app.new_context(offline=True,service_workers="block",java_script_enabled=False)
            ctx.route("**/*",lambda route:route.abort())
            yield ctx.new_page()
        finally:
            app.close()


def sheet(book,title,rows):
    from openpyxl.styles import Font,PatternFill,Alignment
    from openpyxl.utils import get_column_letter
    tab=book.create_sheet(re.sub(r"[\\/?*\[\]:]","_",title).strip("'")[:31] or "Лист")
    tab.freeze_panes="A2"
    widths={}
    if len(rows)>60000 or any(len(row)>200 for row in rows):
        raise ValueError("Раздели таблицу на части")
    for i,row in enumerate(rows,1):
        for j,value in enumerate(row,1):
            cell=tab.cell(i,j,value)
            if isinstance(value,str):
                cell.data_type="s"
            if i==1:
                cell.fill=PatternFill("solid",fgColor="193852")
                cell.font=Font(name="Calibri",bold=True,color="FFFFFF")
            elif i%2==0:
                cell.fill=PatternFill("solid",fgColor="EFF5F9")
            if i<=250:
                widths[j]=max(widths.get(j,12),min(55,len(str(value))+4))
            if isinstance(value,str) and len(value)>50:
                cell.alignment=Alignment(wrap_text=True,vertical="top")
    for j,width in widths.items():
        tab.column_dimensions[get_column_letter(j)].width=width
    if len(rows)>1:
        tab.auto_filter.ref=tab.dimensions
    tab.sheet_view.showGridLines=False
    return tab


def word(w,title,sections,out):
    from era.docs import source_paragraph
    from docx import Document
    from docx.shared import Cm,Pt
    doc=Document()
    doc.core_properties.title=title
    page=doc.sections[0]
    page.page_width,page.page_height=Cm(21),Cm(29.7)
    page.left_margin,page.right_margin=Cm(2.5),Cm(1.8)
    normal=doc.styles["Normal"]
    normal.font.name="Times New Roman"
    normal.font.size=Pt(12)
    normal.paragraph_format.line_spacing=1.25
    doc.add_heading(title,0)
    for s in sections:
        doc.add_heading(s["heading"],1)
        for p in s.get("body",[]):
            source_paragraph(doc, p)
        for b in s.get("bullets",[]):
            source_paragraph(doc, b, style="List Bullet")
        if s.get("image"):
            from PIL import Image
            path=w.source(s["image"])
            with Image.open(path) as im:
                width=min(16,19*im.width/im.height)
            doc.add_picture(str(path),width=Cm(width))
        rows=s.get("rows",[])
        if rows:
            table=doc.add_table(rows=0,cols=max(map(len,rows)))
            table.style="Table Grid"
            for i,row in enumerate(rows):
                cells=table.add_row().cells
                for cell,value in zip(cells,row):
                    cell.paragraphs[0].add_run(str(value)).bold=not i
        if s.get("caption"):
            doc.add_paragraph(s["caption"],style="Caption")
    doc.save(out)


def pdf(w,title,sections,out):
    import base64,io
    from PIL import Image,ImageOps
    html=["""<!doctype html><meta charset="UTF-8"><style>
    @page{size:A4;margin:20mm}body{font:12pt/1.5 'Segoe UI';color:#172e42}
    h1{font-size:25pt}h2{font-size:17pt;break-after:avoid}p,td{overflow-wrap:anywhere}
    table{width:100%;border-collapse:collapse;font-size:10pt}td{padding:5px;border:1px solid #becad6}
    tr{break-inside:avoid}tr:first-child{color:white;background:#193852}img{max-width:100%;max-height:160mm}
    </style><h1>""",escape(title),"</h1>"]
    for s in sections:
        html.append("<h2>"+escape(s["heading"])+"</h2>")
        html.extend("<p>"+escape(p)+"</p>" for p in s.get("body",[]))
        html.append("<ul>"+"".join("<li>"+escape(b)+"</li>" for b in s.get("bullets",[]))+"</ul>")
        if s.get("image"):
            with Image.open(w.source(s["image"])) as img:
                im=ImageOps.exif_transpose(img).convert("RGB")
                im.thumbnail((1800,1800))
                buf=io.BytesIO()
                im.save(buf,format="JPEG",quality=94)
                html.append('<img src="data:image/jpeg;base64,'+base64.b64encode(buf.getvalue()).decode()+'">')
        if s.get("rows"):
            html.append("<table>")
            for row in s["rows"]:
                html.append("<tr>"+"".join("<td>"+escape(str(v))+"</td>" for v in row)+"</tr>")
            html.append("</table>")
        html.append("<small>"+escape(s.get("caption",""))+"</small>")
    with browser() as page:
        page.set_content("".join(html))
        page.pdf(path=str(out),format="A4",prefer_css_page_size=True,print_background=True)


def slides(w,title,sections,out):
    from pptx import Presentation
    from pptx.util import Inches,Pt
    from pptx.dml.color import RGBColor
    from PIL import Image
    doc=Presentation()
    doc.slide_width,doc.slide_height=Inches(13.333),Inches(7.5)
    doc.core_properties.title=title
    def add(text,x,y,width,height,size,bold=False,color="172E42"):
        shape=slide.shapes.add_textbox(Inches(x),Inches(y),Inches(width),Inches(height))
        frame=shape.text_frame
        frame.word_wrap=True
        frame.auto_size=None
        frame.text=text
        for p in frame.paragraphs:
            p.font.name="Segoe UI"
            p.font.size=Pt(size)
            p.font.bold=bold
            p.font.color.rgb=RGBColor.from_string(color)
            p.space_after=Pt(9)
    for i,s in enumerate(sections,1):
        slide=doc.slides.add_slide(doc.slide_layouts[6])
        add(f"{i:02}   /   {len(sections):02}    {title[:75]}",.62,.23,12,.45,12,True,"167C79")
        add(s["heading"],.62,.78,12,1.3,30 if len(s["heading"])<60 else 24,True)
        rows=s.get("rows",[])
        copy="\n".join(s.get("body",[])+["•  "+b for b in s.get("bullets",[])])
        if len(copy)>(245 if rows or s.get("image") else 510) or len(s["heading"])>110:
            raise ValueError(f"Раздели слайд {i} на две части")
        if copy:
            add(copy,.62,2.1,5.2 if rows or s.get("image") else 11.9,4.35,18)
        x,width=(6.2,6.35) if copy else (.62,11.9)
        if rows:
            if len(rows)>9 or max(map(len,rows))>6 or s.get("image"):
                raise ValueError(f"На слайде {i} оставь одну таблицу до 9×6 или фото")
            table=slide.shapes.add_table(len(rows),max(map(len,rows)),Inches(x),Inches(2.1),Inches(width),Inches(4.2)).table
            for y,row in enumerate(rows):
                for j,v in enumerate(row):
                    cell=table.cell(y,j)
                    cell.text=str(v)
                    for p in cell.text_frame.paragraphs:
                        p.font.size=Pt(14)
        elif s.get("image"):
            path=w.source(s["image"])
            with Image.open(path) as im:
                scale=min(width/im.width,4.4/im.height)
                sw,sh=im.width*scale,im.height*scale
            slide.shapes.add_picture(str(path),Inches(x+(width-sw)/2),Inches(2.1+(4.4-sh)/2),width=Inches(sw))
        add(s.get("caption",""),.62,6.75,12,.5,12,False,"516777")
    doc.save(out)


def publish(w,a):
    title,sections=a["title"],a["sections"]
    if not isinstance(sections, list) or not all(isinstance(s, dict) for s in sections):
        raise ValueError("Передай sections как массив объектов с полем heading. Проверь кавычки и тип данных.")
    if not sections or len(sections)>150:
        raise ValueError("Нужно от 1 до 150 разделов")
    save(w.out("publication.json"),a)
    done=[]
    errors=[]
    for fmt in dict.fromkeys(a["formats"]):
        try:
            if fmt not in ("docx","xlsx","pptx","pdf"):
                raise ValueError("Неизвестный формат")
            path=w.out("publication."+fmt)
            if fmt=="xlsx":
                from openpyxl import Workbook
                book=Workbook()
                book.remove(book.active)
                for s in sections:
                    rows=s.get("rows") or [[s["heading"]]]
                    tab=sheet(book,s["heading"],rows)
                    notes=s.get("body",[])+s.get("bullets",[])+([s["caption"]] if s.get("caption") else [])
                    for line in notes:
                        cell=tab.cell(tab.max_row+1,1,line)
                        cell.data_type="s"
                    if s.get("image"):
                        from openpyxl.drawing.image import Image
                        pic=Image(str(w.source(s["image"])))
                        scale=min(1,780/pic.width,450/pic.height)
                        pic.width,pic.height=pic.width*scale,pic.height*scale
                        tab.add_image(pic,f"A{tab.max_row+3}")
                book.save(path)
            else:
                {"docx":word,"pptx":slides,"pdf":pdf}[fmt](w,title,sections,path)
            done.append(path)
        except Exception as exc:
            errors.append(f"{fmt}: {str(exc)[:240]}")
    if not done:
        raise ValueError(f"Исходник {w.out('publication.json')}. "+str(errors))
    return w.result(done[0],created=[str(p) for p in done],missing=errors)


def tools():
    section=obj(heading=S,body=many(S),bullets=many(S),image=S,caption=S,rows=many(many({})))
    return [tool("documents","office_publish","Опубликовать разделы в одном или нескольких форматах. heading обязателен. body и bullets — списки, rows — таблица с заголовками. Один раздел = лист или слайд.",
        dict(formats=many(choice("docx","xlsx","pptx","pdf")),title=S,sections=many(section)),"title sections formats",publish)] + _studio("documents")
