"""Read-only project mapping and explicit release bundles."""
import ast
import hashlib
import os
import zipfile
from collections import Counter
from pathlib import Path
from era.job_results import excluded,linked,file_inside
from . import S,many,tool,save,desc


def inventory(base):
    paths=[]
    truncated=False
    for i,(here,dirs,files) in enumerate(os.walk(base)):
        dirs[:]=sorted(d for d in dirs if not excluded(d) and d not in ("dist","build") and not linked(Path(here)/d))
        for name in sorted(files):
            path=Path(here)/name
            if excluded(name) or linked(path) or not path.is_file():
                continue
            paths.append(path)
            if len(paths)>=3500:
                return paths,True
        if i>=1600:
            truncated=True
            break
    return paths,truncated


def outline(w,a):
    base=w.source(a["folder"],True)
    items,partial=inventory(base)
    docs=[]
    modules={}
    for path in items:
        key=path.relative_to(base).as_posix()
        if path.name.lower() in ("agents.md","readme.md","pyproject.toml","package.json","requirements.txt",
                                  "cargo.toml","go.mod","dockerfile","makefile","start-here.md","main.py","__main__.py"):
            docs.append(key)
        if path.suffix==".py" and len(modules)<250 and path.stat().st_size<600000:
            try:
                tree=ast.parse(path.read_bytes(),filename=key)
                defs=(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)
                names={node.name:node.lineno for node in tree.body if isinstance(node,defs)}
                deps={n.module or "." for n in tree.body if isinstance(n,ast.ImportFrom)}
                deps.update(m.name for n in tree.body if isinstance(n,ast.Import) for m in n.names)
                modules[key]=dict(symbols=names,imports=sorted(deps))
            except (SyntaxError,ValueError,UnicodeError) as err:
                modules[key]={"parse_error":str(err)[:180]}
    counts=Counter(p.suffix.lower() or "без расширения" for p in items)
    path=w.out("structure.json")
    save(path,dict(root=str(base),files=[p.relative_to(base).as_posix() for p in items],python=modules,
                   entry_points=docs,partial=partial))
    return dict(map=str(path),total=len(items),formats=counts.most_common(16),start=docs[:24],
                errors=[k for k,v in modules.items() if "parse_error" in v],partial=partial)


def release(w,a):
    base=w.source(a["folder"],True)
    paths=list(dict.fromkeys(a["files"]))
    if not 1<=len(paths)<=350:
        raise ValueError("Выбери от 1 до 350 файлов")
    files=[file_inside(base,key) for key in paths]
    if len(set(files))!=len(files) or sum(p.stat().st_size for p in files)>200*1024**2:
        raise ValueError("Повторяющиеся пути или размер больше 200 МиБ")
    summary=["# "+a["title"],"",a["changes"],"","## Как запустить","",a["start"],
             "","## Проверки и ограничения","",a.get("checks") or "Не указаны","","## Файлы",""]
    archive=w.out("release.zip")
    with zipfile.ZipFile(archive,"x",compression=zipfile.ZIP_DEFLATED) as z:
        for p in files:
            key=p.relative_to(base).as_posix()
            raw=p.read_bytes()
            summary.append(f"- {key} · SHA-256 {hashlib.sha256(raw).hexdigest()}")
            z.writestr("source/"+key,raw)
        note="\n".join(summary)
        z.writestr("START.md",note)
    w.out("START.md").write_text(note,encoding="utf-8")
    return w.result(archive,count=len(files))


def tools():
    return [tool("developer","code_map","Карта папки, точки входа, имена Python-классов, функций и импорты без запуска проекта.",
                 dict(folder=desc("Папка проекта в рабочей папке Эры")),"folder",outline),
            tool("developer","code_release","Упаковать только перечисленные исходники и инструкцию запуска. files относительно folder.",
                 dict(folder=S,files=many(S),title=S,changes=S,start=S,checks=S),"folder files title changes start",release)]
