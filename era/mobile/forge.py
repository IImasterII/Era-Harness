"""Read the latest Forge collection, without loading Forge or its inference stack."""
from __future__ import annotations

import io
import json
import re
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageOps

from era import config, job_results


class Gallery:
    def __init__(self, folder=None):
        self.folder = Path(folder) if folder else Path(config.BASE).parent / "forge2027-v3"
        self.path = self.folder / "state" / "forge_v3.sqlite3"

    def _read(self, ident=""):
        if not self.path.is_file():
            return
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=0.6)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            item = conn.execute("SELECT id, status, root_path, config_json FROM sessions "
                                "ORDER BY started_at DESC LIMIT 1").fetchone()
            if not item:
                return
            sql = ("SELECT id, sequence_no, title, qa_json, image_path, state FROM jobs "
                   "WHERE session_id=? AND image_path IS NOT NULL AND image_path<>''")
            rows = conn.execute(sql + (" AND id=?" if ident else " ORDER BY sequence_no DESC LIMIT 200"),
                                (item["id"], ident) if ident else (item["id"],)).fetchall()
            total = conn.execute("SELECT COUNT(*) FROM jobs WHERE session_id=?", (item["id"],)).fetchone()[0]
            return item, rows, total

    def overview(self):
        try:
            snapshot = self._read()
            if not snapshot:
                return None
            session, rows, total = snapshot
            settings = json.loads(session["config_json"])
            target = int(settings.get("production", {}).get("candidate_target") or total)
            images = []
            for row in rows:
                if (row["state"] not in ("review", "accepted", "rejected", "exported")
                        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", row["id"])):
                    continue
                qa = json.loads(row["qa_json"] or "{}")
                images.append(dict(id=row["id"], number=row["sequence_no"],
                                   title=str(row["title"] or "")[:180],
                                   ext=Path(row["image_path"]).suffix.lower(),
                                   w=int(qa.get("width") or 0), h=int(qa.get("height") or 0)))
            return {"images": images, "total": target, "active": session["status"] == "running"}
        except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
            return {"error": True}

    def picture(self, ident):
        snapshot = self._read(ident)
        if not snapshot or not snapshot[1]:
            raise ValueError("Изображение недоступно")
        session, rows, _ = snapshot
        base = self.folder.resolve(strict=True)
        folder = Path(session["root_path"])
        name = Path(rows[0]["image_path"]).name
        if (folder.parent.parent != base / "output" or not re.fullmatch(r"\d{4}-\d\d-\d\d", folder.parent.name)
                or folder.name != "session_" + session["id"]
                or folder.resolve(strict=True) != folder or Path(name).suffix.lower() not in {".jpeg", ".jpg", ".png"}
                or rows[0]["state"] not in ("review", "accepted", "rejected", "exported")):
            raise ValueError("Изображение недоступно")
        for category in ("review", "accepted", "rejected", "working"):
            try:
                path = job_results.file_inside(folder, category + "/" + name)
                if path.stat().st_nlink == 1:
                    return path
            except FileNotFoundError:
                continue
        raise ValueError("Изображение перемещено")


@lru_cache(maxsize=36)
def thumbnail(path: Path, stamp: int, large: bool = False):
    width = 1440 if large else 480
    with Image.open(path, formats=["JPEG", "PNG", "WEBP"]) as source:
        if source.width * source.height > 36_000_000:
            raise ValueError("Изображение слишком велико")
        source.draft("RGB", (width, width))
        source.thumbnail((width, width), Image.Resampling.LANCZOS, reducing_gap=2)
        stream = io.BytesIO()
        ImageOps.exif_transpose(source).convert("RGB").save(stream, "JPEG", quality=89 if large else 83)
        return stream.getvalue()
