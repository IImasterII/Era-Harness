"""Reproducible CSV and Excel summaries without executing spreadsheet formulas."""
import csv
import math
import re
import statistics as st
from collections import defaultdict, Counter
from itertools import combinations
from datetime import date
from . import tool,choice,S,B,I,many,save,desc
from .documents import sheet
from era.studio.tools import tools_for as _studio


def numeric(value):
    if isinstance(value,(bool,date)) or value is None:
        return None
    try:
        x=float("".join(str(value).split()).replace(",","."))
        return x if math.isfinite(x) else None
    except (ValueError,TypeError):
        return None


def read(w,a):
    path=w.source(a["path"])
    if path.stat().st_size>48*1024**2:
        raise ValueError("Раздели исходник на части до 48 МиБ")
    sheets=[]
    def take(rows):
        result=[]
        width=0
        for row in rows:
            width=max(width,len(row))
            if width>120 or len(result)>25000 or width*(len(result)+1)>350000:
                raise ValueError("Предел — 25 000 записей, 120 колонок и 350 000 ячеек")
            result.append([v.strip() if isinstance(v,str) else v for v in row])
        return result,width
    if path.suffix.lower() in (".xlsx",".xlsm"):
        from openpyxl import load_workbook
        book=load_workbook(path,read_only=True,data_only=True,keep_links=False)
        try:
            sheets=book.sheetnames
            data,width=take((book[a["sheet"]] if a.get("sheet") else book.active).values)
        finally:
            book.close()
    elif path.suffix.lower() in (".csv",".tsv",".txt"):
        with path.open(encoding=a.get("encoding","utf-8-sig"),newline="") as src:
            sample=src.read(8192)
            src.seek(0)
            try:
                sep=a.get("separator") or csv.Sniffer().sniff(sample,delimiters=";,\t|").delimiter
            except csv.Error:
                sep="\t" if path.suffix.lower()==".tsv" else ";"
            data,width=take(csv.reader(src,delimiter=sep))
    else:
        raise ValueError("Поддерживаются CSV, TSV, XLSX, XLSM")
    head=int(a.get("header",1))-1
    if not 0<=head<len(data)-1:
        raise ValueError("Нет строки заголовков или данных")
    cols=[]
    for j in range(width):
        name=str(data[head][j] or "").strip() if j<len(data[head]) else ""
        name=name or f"Поле {j+1}"
        while name in cols:
            name+="_"
        cols.append(name)
    rows=[tuple(row+[None]*(width-len(row))) for row in data[head+1:]]
    return cols,rows,sheets


def missing(v):
    return v is None or v==""


def identifier(name):
    """Узнаём названия целиком. Уникальные суммы и последовательные числа тоже бывают метриками."""
    label = re.sub(r"[\s_-]+", " ", name.casefold().replace("ё", "е")).strip()
    return bool(re.fullmatch(
        r"(?:№|#|id|ид|идентификатор|код|номер|артикул|sku)"
        r"|(?:№|id|ид|идентификатор|код|номер) ?(?:заказа|клиента|счета|покупателя|"
        r"транзакции|товара|сотрудника|записи|строки|пользователя|договора|телефона)"
        r"|(?:order|client|customer|invoice|product|user|record|row|transaction) ?(?:id|code|no\.?|number)",
        label))


def auto_metrics(names, rows, group):
    fields = []
    for name, col in zip(names, zip(*rows)):
        if name == group or identifier(name):
            continue
        present = [v for v in col if not missing(v)]
        if sum(numeric(v) is not None for v in present) * 2 > len(present):
            fields.append(name)
    if not fields:
        raise ValueError("Не найдены числовые показатели. Укажи columns явно.")
    return fields


def profile(w,a):
    names,rows,sheets=read(w,a)
    columns=[]
    for name,col in zip(names,zip(*rows)):
        columns.append(dict(name=name,identifier=identifier(name),
                            empty=sum(map(missing,col)),numeric=sum(numeric(x)!=None for x in col),
                            distinct=len({x for x in col if not missing(x)})))
    return dict(sheets=sheets,rows=len(rows),columns=columns,duplicates=len(rows)-len(set(rows)),
                sample=[[str(x)[:85] for x in row[:12]] for row in rows[:4]],
                note="Формулы Excel читаются из кэша. Пустое значение может означать отсутствие кэша.")


def report(w,a):
    from openpyxl import Workbook
    from openpyxl.chart import BarChart,Reference
    names,rows,_=read(w,a)
    if "columns" in a:
        fields=list(dict.fromkeys(a["columns"]))
    else:
        fields=auto_metrics(names, rows, a.get("group"))
    if not 1<=len(fields)<=16:
        raise ValueError("Выбери от 1 до 16 числовых полей")
    indexes=[names.index(f) for f in fields]
    group=names.index(a["group"]) if a.get("group") else None
    total=len(rows)
    if a.get("deduplicate"):
        rows=list(dict.fromkeys(rows))
    table=defaultdict(list)
    clean=[]
    numbers=[]
    for row in rows:
        key=row[group] if group is not None else "Все"
        values=[numeric(row[j]) for j in indexes]
        if a.get("complete_only") and None in values:
            continue
        table[(type(key).__name__,str(key)) if not missing(key) else ("","(пропуск)")].append(values)
        clean.append(row)
        numbers.append(values)
    if not clean or len(table)>500:
        raise ValueError("Нужны данные и до 500 групп")
    if not any(x is not None for row in numbers for x in row):
        raise ValueError("Нет числовых наблюдений. Уточни разделитель, шапку и поля.")
    book=Workbook()
    book.remove(book.active)
    summary=[["Группа","Показатель","Строк","Чисел","Пропусков и ошибок","Сумма","Среднее","Медиана","σ выборки","Мин.","Макс.","Выбросы IQR"]]
    for (_,label),batch in table.items():
        for name,col in zip(fields,zip(*batch)):
            values=[x for x in col if x is not None]
            size=len(values)
            stats=[None]*7
            if values:
                count=None
                if size>=4:
                    lo,_,hi=st.quantiles(values,n=4,method="inclusive")
                    delta=1.5*(hi-lo)
                    count=sum(x<lo-delta or x>hi+delta for x in values)
                stats=[math.fsum(values),st.fmean(values),st.median(values),st.stdev(values) if size>1 else None,
                       min(values),max(values),count]
            summary.append([label,name,len(batch),size,len(batch)-size,*stats])
    sheet(book,"Показатели",summary)
    corr=[["X","Y","Пар","Коэффициент Пирсона"]]
    for i,j in combinations(range(len(fields)),2):
        pairs=[(row[i],row[j]) for row in numbers if row[i] is not None and row[j] is not None]
        try:
            value=st.correlation(*zip(*pairs)) if len(pairs)>=2 else None
        except st.StatisticsError:
            value=None
        corr.append([fields[i],fields[j],len(pairs),value])
    if len(corr)>1:
        sheet(book,"Корреляции по всей выборке",corr)
    if group is not None and 1<len(table)<=40:
        metric=next((f for i,f in enumerate(fields) if not identifier(f)
                     and any(row[i] is not None for row in numbers)),fields[0])
        points=[[a["group"],"Среднее · "+metric]]+[[r[0],r[6]] for r in summary[1:] if r[1]==metric]
        tab=sheet(book,"Сравнение",points)
        chart=BarChart()
        chart.title=points[0][1]
        chart.add_data(Reference(tab,min_col=2,min_row=1,max_row=len(points)),titles_from_data=True)
        chart.set_categories(Reference(tab,min_col=1,min_row=2,max_row=len(points)))
        chart.height=10
        chart.width=19
        tab.add_chart(chart,"D2")
    sheet(book,"Выборка",[names]+clean)
    sheet(book,"Методика",[["Параметр","Значение"],["Исходных строк",total],["Использовано",len(clean)],
        ["Дубли исключены",bool(a.get("deduplicate"))],["Только полные строки",bool(a.get("complete_only"))],
        ["Выбросы","За пределами Q1−1,5 IQR и Q3+1,5 IQR при n≥4. Не удалены."],
        ["Расчёт","Пустоты и нечисловые значения пропущены. Корреляция по полным парам."],
        ["Лист Выборка","Значения после отбора строк. Числовые строки сохранены как в источнике."]])
    save(w.out("recipe.json"),dict(a,columns=fields))
    out=w.out("Анализ.xlsx")
    book.save(out)
    return w.result(out,before=total,retained=len(clean),groups=len(table),stats=summary[:10],correlations=corr[:8])


def tools():
    from era.table_check import reconcile
    props=dict(path=S,encoding=choice("utf-8-sig","cp1251","utf-16"),sheet=S,header=I,separator=S)
    return [tool("analyst","data_profile","Поля, типы по значениям, пропуски и повторы CSV/XLSX. identifier=true отмечает вероятный идентификатор по названию. header — строка заголовка от 1.",props,"path",profile),
            tool("analyst", "data_reconcile",
                 "Точная сумма по группам CSV или Excel. Сначала оставляет максимальную числовую revision "
                 "для каждого key, затем применяет все where и знаки direction. Возвращает до 100 групп "
                 "по убыванию и общий итог. Не записывает файл. Для сверки готовой двухколоночной "
                 "сводки передай её путь в output.",
                 dict(props, group=desc("Поле группировки"), amount=desc("Числовое поле суммы"),
                      key=desc("Поле идентификатора"), revision=desc("Поле номера редакции"),
                      where=many(dict(type="object", properties=dict(field=S,values=many(S)),
                                      required=["field","values"])),
                      direction=desc("Поле категории, определяющей знак неотрицательной суммы"),
                      plus=many(S), minus=many(S), output=S, descending=B, total_required=B),
                 "path group amount", reconcile),
            tool("analyst","data_report","Сформировать Excel со статистикой, парными корреляциями и выборкой. "
                 "В columns перечисли числовые показатели. Идентификаторы и коды включай "
                 "только по прямой просьбе. Без columns поля с большинством чисел выбираются автоматически "
                 "без известных идентификаторов и поля группировки group. Удаление полных дублей и исключение неполных строк выключены.",
                dict(props,columns=many(S),group=S,deduplicate=B,complete_only=B),"path",report)] + _studio("analyst")
