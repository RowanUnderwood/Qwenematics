"""Read-only access to the images of every project, for the Slideshow tab.

Other projects aren't open, so this reads their project.db directly with sqlite3 in read-only
mode (no ORM: an older project may lack newer columns) and never writes to them, except
thumbnails in their media/thumbs folder, as the open project's thumbnails are.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from PIL import Image


class GalleryError(ValueError):
    pass


def project_dir(projects_root: Path, project: str) -> Path:
    """A project folder from a client-supplied path or folder name; must be a project under projects_root."""
    root = Path(projects_root).resolve()
    p = Path(project)
    p = (p if p.is_absolute() else root / p).resolve()
    if p.parent != root or not (p / "project.db").is_file():
        raise GalleryError(f"not a project: {project}")
    return p


def _connect(db: Path) -> sqlite3.Connection:
    try:
        con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=5)
        con.execute("select 1 from reference limit 1")
    except sqlite3.Error:
        con = sqlite3.connect(db, timeout=5)        # a WAL database without its -shm file needs write access to open
    con.row_factory = sqlite3.Row
    return con


def _columns(con, table: str) -> set[str]:
    return {r["name"] for r in con.execute(f'pragma table_info("{table}")')}


def images(projects_root: Path, project: str | None = None, collection: str | None = None,
           versions: str = "current", sources: bool = False) -> list[dict]:
    """Images of one project (or all, when project is None or 'all'), oldest first.
    versions: 'current' (each image's current version) or 'all'. sources: add MiSTer and Reimagine screenshots."""
    root = Path(projects_root)
    dirs = [project_dir(root, project)] if project and project != "all" else \
        sorted(d.parent for d in root.glob("*/project.db"))
    out = []
    for d in dirs:
        try:
            con = _connect(d / "project.db")
        except sqlite3.Error:
            continue
        try:
            out += _project_images(con, d, collection, versions, sources)
        except sqlite3.Error:
            continue                       # a damaged or foreign DB: skip it, the rest still shows
        finally:
            con.close()
    out.sort(key=lambda x: x["created"] or "")
    return out


def _project_images(con, d: Path, collection, versions, sources) -> list[dict]:
    has_coll = "collection" in _columns(con, "reference")
    name_row = con.execute("select value from meta where key='name'").fetchone()
    pname = name_row["value"] if name_row else d.name
    sql = (f"select r.id ref_id, r.name, r.kind, {'r.collection' if has_coll else chr(39) + chr(39)} collection, "
           "v.id version_id, v.n, v.file_id, v.created, v.params, f.path, f.location, f.kind fkind "
           "from refversion v join reference r on r.id = v.ref_id join filerec f on f.id = v.file_id")
    where, args = [], []
    if versions == "current":
        where.append("v.id = r.current_version_id")
    if collection is not None and has_coll:
        where.append("r.collection = ?")
        args.append(collection)
    if where:
        sql += " where " + " and ".join(where)
    out = []
    for r in con.execute(sql, args):
        item = {"project": str(d), "project_name": pname, "file_id": r["file_id"], "ref_id": r["ref_id"],
                "label": f"{r['name']} v{r['n']}", "collection": r["collection"] or "", "created": r["created"],
                "source": False}
        out.append(item)
        if sources:
            src = (json.loads(r["params"] or "{}") or {}).get("source_file_id")
            if src:
                out.append({**item, "file_id": src, "label": f"{r['name']} (screenshot)", "source": True})
    return out


def file_path(projects_root: Path, project: str, file_id: int) -> Path:
    d = project_dir(projects_root, project)
    con = _connect(d / "project.db")
    try:
        r = con.execute("select path, location from filerec where id = ?", (file_id,)).fetchone()
    finally:
        con.close()
    if r is None:
        raise GalleryError("no such file")
    p = (d / r["path"]).resolve() if r["location"] == "project" else Path(r["path"])
    if r["location"] == "project" and d not in p.parents:
        raise GalleryError("file outside its project")
    return p


def thumb(path: Path, tdir: Path, key: str, size: int) -> Path:
    """A cached JPEG thumbnail (images only)."""
    tdir.mkdir(parents=True, exist_ok=True)
    out = tdir / f"{key}_{int(path.stat().st_mtime)}_{size}.jpg"
    if not out.exists():
        with Image.open(path) as im:
            im = im.convert("RGB")
            im.thumbnail((size, size))
            im.save(out, "JPEG", quality=85)
    return out
