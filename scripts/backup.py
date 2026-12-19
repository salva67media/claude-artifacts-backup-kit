#!/usr/bin/env python3
"""Механика бэкапа артефактов Claude. Порядок работы описан в CLAUDE.md.

Команды:
  listing-from-json <list_files.txt> <out.tsv>   сохранённый ответ list_files -> TSV
  batches <listing.tsv>                          пачки путей для read_file (paths)
  ingest <meta.json> <listing.tsv> <src_dir>     положить скачанное в папку артефакта
  assets <slug> <list_assets.json> <src_dir>     добавить ассеты (/_blob/…) в _assets/ папки артефакта
  extract-text <tool-result.txt> <out>           вынуть текст ассета из сохранённого ответа read_asset
  rewrite-blobs <folder> <map.json> <out_dir>    копия файлов с заменой /_blob/<старый id> на новые url (восстановление)
  retitle <slug> <new title>                     записать новое название (папка не переименовывается)
  archive <slug>                                 перенести папку удалённого артефакта в archive/
  verify                                         сверить все папки с artifact.json
  index                                          пересобрать manifest.json и README.md
  plan <work_dir>                                сверить ответы Artifact (list, files, assets) из
                                                 журнала этой сессии с репозиторием и подготовить
                                                 work_dir: что скачать, meta.json и listing для ingest

Формат listing.tsv: size<TAB>of_type(0|1)<TAB>path[<TAB>sha256]
"""
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TYPE_DIRS = {"Design": "design", "Design System": "design-system", "Slides": "slides",
             "Docs": "doc", "": "page"}
META_FILE = "artifact.json"
BATCH_FILES, BATCH_BYTES, SINGLE_TEXT_MAX = 32, 4 * 1024 * 1024, 11 * 1024 * 1024

TRANSLIT = dict(zip("абвгдеёзийклмнопрстуфхыэ", "abvgdeezijklmnoprstufhye"))
TRANSLIT.update({"ж": "zh", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ю": "yu", "я": "ya",
                 "ь": "", "ъ": ""})


def slugify(title):
    s = "".join(TRANSLIT.get(c, c) for c in (title or "").lower())
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:60].strip("-")
    return s or "untitled"


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def all_metas():
    for p in sorted(ROOT.glob("**/" + META_FILE)):
        if ".git" in p.parts:
            continue
        yield p.parent, json.loads(p.read_text())


def folder_for(meta):
    for d, m in all_metas():
        if m["slug"] == meta["slug"]:
            return d  # папка уже есть: никогда не переименовываем
    tdir = TYPE_DIRS.get(meta.get("type") or "", "other")
    return ROOT / tdir / f"{slugify(meta['title'])}--{meta['slug'][:8]}"


def read_listing(path):
    rows = []
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        rows.append({"size": int(parts[0]), "of_type": parts[1] == "1", "path": parts[2],
                     "sha256": parts[3] if len(parts) > 3 else None})
    return rows


def cmd_listing_from_json(src, out):
    t = re.sub(r"</?untrusted-document-[0-9a-f]+>", "", Path(src).read_text())
    j = t.find('"files":[')
    data = json.JSONDecoder().raw_decode(t[t.rfind("{", 0, j):])[0]
    with open(out, "w") as f:
        for x in data["files"]:
            f.write(f"{x.get('size', 0)}\t{int(bool(x.get('of_type')))}\t{x['path']}\t{x.get('sha256', '')}\n")
    print(f"{len(data['files'])} files, version {data.get('version')}")


def cmd_batches(listing):
    batch, size = [], 0
    for r in read_listing(listing):
        if r["size"] > BATCH_BYTES:
            print(json.dumps([r["path"]], ensure_ascii=False))
            continue
        if batch and (len(batch) == BATCH_FILES or size + r["size"] > BATCH_BYTES):
            print(json.dumps(batch, ensure_ascii=False))
            batch, size = [], 0
        batch.append(r["path"])
        size += r["size"]
    if batch:
        print(json.dumps(batch, ensure_ascii=False))


def cmd_ingest(meta_path, listing, src):
    meta = json.loads(Path(meta_path).read_text())
    rows = read_listing(listing)
    src, dest = Path(src), folder_for(meta)
    errors, files = [], {}
    for r in rows:
        p = src / r["path"]
        if not p.is_file():
            errors.append(f"нет файла: {r['path']}")
            continue
        size, digest = p.stat().st_size, sha256(p)
        if size != r["size"]:
            errors.append(f"размер {r['path']}: {size} != {r['size']}")
        if r["sha256"] and not digest.startswith(r["sha256"]):  # сервер может отдать начало sha256
            errors.append(f"sha256 {r['path']} не совпадает")
        files[r["path"]] = {"size": size, "sha256": digest, "of_type": r["of_type"]}
    if errors:
        print("ОШИБКА, папка не тронута:\n  " + "\n  ".join(errors))
        sys.exit(1)
    old = dest / META_FILE
    created = not old.exists()
    prev = json.loads(old.read_text()) if not created else {}
    for k, v in prev.get("files", {}).items():  # ассеты обновляет только команда assets
        if k.startswith("_assets/") and k not in files:
            files[k] = v
    dest.mkdir(parents=True, exist_ok=True)
    for path in files:
        if path.startswith("_assets/") and path not in {r["path"] for r in rows}:
            continue
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src / path, target)
    for p in sorted(dest.rglob("*"), reverse=True):  # зеркало: лишнее удаляем
        rel = p.relative_to(dest).as_posix()
        if p.is_file() and rel != META_FILE and rel not in files:
            p.unlink()
        elif p.is_dir() and not any(p.iterdir()):
            p.rmdir()
    meta.setdefault("blank", not any(not f["of_type"] for f in files.values()))
    meta.setdefault("assets", prev.get("assets", 0))
    for k in ("note", "previous_titles"):
        if k in prev:
            meta.setdefault(k, prev[k])
    meta.update({"backed_up_at": now(), "files": files})
    meta.setdefault("first_backed_up_at", prev.get("first_backed_up_at", meta["backed_up_at"]))
    old.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    print(f"{'new' if created else 'updated'} {dest.relative_to(ROOT)}: {len(files)} files")


EXT = {"text/css": "css", "text/javascript": "js", "application/javascript": "js", "image/png": "png",
       "image/jpeg": "jpg", "image/webp": "webp", "image/svg+xml": "svg", "image/gif": "gif",
       "font/woff2": "woff2", "font/woff": "woff", "application/json": "json", "text/html": "html",
       "text/plain": "txt", "video/mp4": "mp4", "application/pdf": "pdf"}


def find_meta(slug):
    for d, m in all_metas():
        if m["slug"] == slug and "archive" not in d.relative_to(ROOT).parts:
            return d, m
    print(f"нет активной папки для {slug}"); sys.exit(1)


def cmd_assets(slug, listing_json, src):
    """Ассеты лежат в _assets/<opaque_id>.<ext>, их список с url — в _assets/assets.json."""
    d, m = find_meta(slug)
    assets = json.loads(Path(listing_json).read_text())
    assets = assets["assets"] if isinstance(assets, dict) else assets
    src, errors, staged = Path(src), [], {}
    for a in assets:
        name = f"{a['opaque_id']}.{EXT.get(a['content_type'], 'bin')}"
        cand = [src / name] + sorted(src.glob(a["opaque_id"] + ".*"))
        p = next((c for c in cand if c.is_file()), None)
        if p is None:
            errors.append(f"нет ассета {a['opaque_id']}"); continue
        if p.stat().st_size != a["size_bytes"] or sha256(p) != a["sha256"]:
            errors.append(f"ассет {a['opaque_id']}: размер или sha256 не совпадает"); continue
        staged["_assets/" + name] = p
    if errors:
        print("ОШИБКА, папка не тронута:\n  " + "\n  ".join(errors)); sys.exit(1)
    files = {k: v for k, v in m.get("files", {}).items() if not k.startswith("_assets/")}
    for old in (d / "_assets").glob("*") if (d / "_assets").is_dir() else []:
        old.unlink()
    (d / "_assets").mkdir(exist_ok=True)
    for rel, p in staged.items():
        shutil.copyfile(p, d / rel)
        files[rel] = {"size": p.stat().st_size, "sha256": sha256(p), "of_type": False}
    index = [{k: a.get(k) for k in ("opaque_id", "url", "content_type", "size_bytes", "sha256")} |
             {"file": f"_assets/{a['opaque_id']}.{EXT.get(a['content_type'], 'bin')}"} for a in assets]
    (d / "_assets" / "assets.json").write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n")
    files["_assets/assets.json"] = {"size": (d / "_assets/assets.json").stat().st_size,
                                    "sha256": sha256(d / "_assets/assets.json"), "of_type": False}
    if not staged:
        for f in ("_assets/assets.json",):
            (d / f).unlink(); files.pop(f)
        (d / "_assets").rmdir()
    m["files"], m["assets"] = files, len(staged)
    (d / META_FILE).write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n")
    print(f"{d.relative_to(ROOT)}: {len(staged)} assets")


def cmd_extract_text(src, out):
    """Текст ассета из сохранённого ответа read_asset: между тегами untrusted-document-…"""
    raw = Path(src).read_text()
    if raw.lstrip().startswith("["):  # ответ сохранён как JSON-массив блоков
        raw = "".join(b.get("text", "") for b in json.loads(raw))
    start = re.search(r"<(untrusted-document-[0-9a-f]+)>", raw)
    end = raw.rfind(f"</{start.group(1)}>")
    Path(out).write_text(raw[start.end():end], encoding="utf-8", newline="")
    print(f"{out}: {Path(out).stat().st_size} bytes, sha256 {sha256(out)}")


def cmd_rewrite_blobs(folder, map_json, out):
    """map.json: {"<старый opaque_id>": "<новый url>"} после upload_asset в новый артефакт."""
    folder, out, mapping = ROOT / folder, Path(out), json.loads(Path(map_json).read_text())
    meta = json.loads((folder / META_FILE).read_text())
    own = [r for r, f in meta["files"].items() if not f.get("of_type") and not r.startswith("_assets/")]
    changed = 0
    for rel in own:
        p = folder / rel
        data = p.read_bytes()
        for old, new in mapping.items():
            data = data.replace(f"/_blob/{old}".encode(), new.encode())
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_bytes(data)
        changed += data != p.read_bytes()
    old_ids = {a["opaque_id"] for a in json.loads((folder / "_assets/assets.json").read_text())} \
        if (folder / "_assets/assets.json").exists() else set()
    old_ids |= set(mapping)
    left = sorted({m.decode() for p in out.rglob("*") if p.is_file()
                   for m in re.findall(rb"/_blob/([0-9a-f]{32})", p.read_bytes())} & old_ids)
    unknown = sorted(set(old_ids) - set(mapping))
    print(f"{out}: файлов {len(own)}, изменено {changed}; старых ссылок без замены: {len(left)}; ассетов без нового url: {len(unknown)}")
    if left or unknown:
        sys.exit(1)


def cmd_retitle(slug, title):
    d, m = find_meta(slug)
    if m.get("title") != title:
        m.setdefault("previous_titles", []).append(m.get("title"))
        m["title"] = title
        (d / META_FILE).write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n")
        print(f"{d.relative_to(ROOT)}: новое название")


def cmd_archive(slug):
    for d, m in all_metas():
        if m["slug"] == slug and "archive" not in d.relative_to(ROOT).parts:
            target = ROOT / "archive" / d.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(d), str(target))
            m["deleted_at"] = now()
            (target / META_FILE).write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n")
            print(f"archived {target.relative_to(ROOT)}")
            return
    print(f"нет активной папки для {slug}")
    sys.exit(1)


def cmd_verify():
    bad = 0
    for d, m in all_metas():
        on_disk = {p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()} - {META_FILE}
        listed = set(m.get("files", {}))
        for extra in sorted(on_disk - listed):
            print(f"{d.relative_to(ROOT)}: лишний файл {extra}"); bad += 1
        for miss in sorted(listed - on_disk):
            print(f"{d.relative_to(ROOT)}: нет файла {miss}"); bad += 1
        for path in sorted(on_disk & listed):
            if sha256(d / path) != m["files"][path]["sha256"]:
                print(f"{d.relative_to(ROOT)}: sha256 {path}"); bad += 1
    print("OK" if not bad else f"ОШИБОК: {bad}")
    sys.exit(1 if bad else 0)


def cmd_index():
    items = []
    for d, m in all_metas():
        rel = d.relative_to(ROOT).as_posix()
        items.append({k: m.get(k) for k in ("slug", "title", "type", "url", "version", "updated_at",
                                             "backed_up_at", "deleted_at")} |
                     {"folder": rel, "files": len(m.get("files", {})),
                      "bytes": sum(f["size"] for f in m.get("files", {}).values())})
    items.sort(key=lambda x: (x["folder"].startswith("archive/"), x["folder"]))
    (ROOT / "manifest.json").write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n")
    lines = ["# Бэкап артефактов Claude", "",
             "Физическая копия файлов артефактов. Как устроено и как восстановить: [CLAUDE.md](CLAUDE.md).",
             "Этот файл генерирует `scripts/backup.py index`, руками не правится.", ""]
    for archived in (False, True):
        rows = [i for i in items if i["folder"].startswith("archive/") == archived]
        if not rows:
            continue
        lines += ["## Удалённые в Claude" if archived else "## Артефакты", "",
                  "| Название | Тип | Изменён в Claude | Файлов | Размер | Папка |",
                  "| :- | :- | :- | -: | -: | :- |"]
        for i in rows:
            mb = f"{i['bytes'] / 1048576:.1f} МБ"
            title = (i["title"] or "Untitled").replace("|", "\\|")
            lines.append(f"| [{title}]({i['url']}) | {i['type'] or 'Страница'} | "
                         f"{(i['updated_at'] or '')[:10]} | {i['files']} | {mb} | [`{i['folder']}`]({i['folder']}) |")
        lines.append("")
    (ROOT / "README.md").write_text("\n".join(lines))
    print(f"{len(items)} artifacts indexed")


TOOL_MARKERS = ("published artifacts", "Published files of", "Assets of")


def transcript_texts():
    """Ответы инструментов из журнала текущей сессии Claude Code, по порядку.
    Журнал: ~/.claude/projects/<путь репозитория через ->/*.jsonl, берём самый свежий.
    Путь можно задать переменной BACKUP_TRANSCRIPT."""
    path = os.environ.get("BACKUP_TRANSCRIPT")
    if not path:
        d = Path.home() / ".claude" / "projects" / str(ROOT).replace("/", "-")
        logs = sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
        if not logs:  # сессия открыта не в папке репозитория: берём самый свежий журнал
            logs = sorted(d.parent.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime)
        if not logs:
            print(f"нет журнала сессии в {d.parent}; задайте BACKUP_TRANSCRIPT"); sys.exit(1)
        path = logs[-1]

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                yield from walk(v)
        elif isinstance(o, list):
            for v in o:
                yield from walk(v)
        elif isinstance(o, str) and any(m in o for m in TOOL_MARKERS):
            yield o

    for line in open(path, encoding="utf-8"):  # только ответы инструментов, не наши вызовы
        try:
            o = json.loads(line)
        except ValueError:
            continue
        content = o.get("message", {}).get("content") if o.get("type") == "user" else None
        for item in content if isinstance(content, list) else []:
            if isinstance(item, dict) and item.get("type") == "tool_result":
                yield from walk(item.get("content"))


def is_type_file(meta_type, path):
    return bool(meta_type) and (path.startswith("artifact-type/") or path in ("SKILL.md", "index.html"))


def cmd_plan(work):
    """Читает последние ответы Artifact list / list files / list assets из журнала сессии
    и для каждого артефакта готовит в work_dir:
      <key>.tsv        listing для ingest (sha256 — начало, как отдаёт сервер)
      <key>.meta.json  meta для ingest
      <key>/           файлы без изменений уже скопированы из репозитория
      <key>.dl.json    пути, которые осталось скачать (Artifact read, out_dir=<work>/<key>)
      <key>.assets.json  список ассетов для команды assets (если ассеты изменились)
    и печатает план. <key> — id из ссылки артефакта."""
    work = Path(work); work.mkdir(parents=True, exist_ok=True)
    listing, files, assets = None, {}, {}
    for t in transcript_texts():
        if re.search(r"^\d+ published artifacts", t, re.M):
            listing = re.findall(r"^- \((mine|shared)[^,)]*(?:, ([^)]*))?\) (.*) — (https://claude\.ai/artifact/\S+)"
                                 r" — updated (\S+)", t, re.M)
        m = re.search(r"Published files of (\S+) \(version ([^)]+)\)", t)
        if m:
            files[m.group(1)] = (m.group(2), re.findall(
                r'^- "(.+?)"  (\S+)  (\d+) bytes  sha256 ([0-9a-f]+)', t, re.M))
        m = re.match(r"(?:<[^>]+>\s*)*Assets of (\S+):", t)
        if m:
            assets[m.group(1)] = re.findall(
                r"^- (/_blob/([0-9a-f]+))  (\S+)  (\d+) bytes  \S+  sha256 ([0-9a-f]{64})", t, re.M)
    if listing is None:
        print("в журнале нет ответа Artifact list: сначала вызвать его"); sys.exit(1)
    mine = [x for x in listing if x[0] == "mine"]
    if not mine:
        print("СТОП: список артефактов пуст, ничего не делаем"); sys.exit(1)
    metas = {m["url"]: (d, m) for d, m in all_metas() if "archive" not in d.relative_to(ROOT).parts}
    index = {}
    for d, m in all_metas():
        for k, v in m.get("files", {}).items():
            index.setdefault((v["size"], v["sha256"][:32]), d / k)
    type_slugs = {m.get("type"): m.get("type_slug") for _, m in metas.values() if m.get("type_slug")}
    report = {"changed": [], "new": [], "same": [], "retitle": [], "docs": [], "no_files": [],
              "assets": [], "archive": []}
    for _, kind, title, url, updated in mine:
        key = url.rsplit("/", 1)[1]
        kind = {"web page, not a Doc": ""}.get(kind or "", kind or "")
        d, old = metas.get(url, (None, None))
        if old and old.get("title") != title:
            report["retitle"].append((old["slug"], title))
        if kind == "Docs":
            report["docs"].append((url, d.relative_to(ROOT).as_posix() if d else "новый"))
            continue
        if url not in files:
            report["no_files"].append(url); continue
        ver, rows = files[url]
        old_files = {k: v for k, v in (old or {}).get("files", {}).items() if not k.startswith("_assets/")}
        stage, dl = work / key, []
        with open(work / f"{key}.tsv", "w") as f:
            for path, _ct, size, pre in rows:
                of = is_type_file(kind, path)
                f.write(f"{size}\t{int(of)}\t{path}\t{pre}\n")
                src = index.get((int(size), pre[:32]))
                dst = stage / path
                if not dst.exists():
                    if src:
                        dst.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(src, dst)
                    else:
                        dl.append(path)
        changed = set(old_files) != {r[0] for r in rows} or any(
            not (o := old_files.get(p)) or o["size"] != int(s) or not o["sha256"].startswith(pre)
            for p, _c, s, pre in rows)
        (work / f"{key}.dl.json").write_text(json.dumps(dl, ensure_ascii=False))
        if old:
            meta = {k: v for k, v in old.items() if k not in ("files", "backed_up_at")}
        else:
            meta = {"slug": key, "title": title, "type": kind, "type_slug": type_slugs.get(kind), "url": url,
                    "assets": 0, "note": "slug (UUID) недоступен инструментам сессии: записан id из ссылки"}
        meta.update({"version": ver, "updated_at": updated if not old or old.get("version") != ver
                     else old.get("updated_at")})
        (work / f"{key}.meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))
        if not old:
            report["new"].append((key, len(rows), len(dl), title))
        elif changed or old.get("version") != ver:
            report["changed"].append((key, len(rows), len(dl), d.relative_to(ROOT).as_posix()))
        else:
            report["same"].append(key)
        if url in assets:
            srv = assets[url]
            aj = d / "_assets/assets.json" if d else None
            loc = {(a["opaque_id"], a["sha256"]) for a in json.loads(aj.read_text())} if aj and aj.exists() else set()
            if {(a[1], a[4]) for a in srv} != loc:
                lst = [{"opaque_id": a[1], "url": a[0], "content_type": a[2], "size_bytes": int(a[3]),
                        "sha256": a[4]} for a in srv]
                (work / f"{key}.assets.json").write_text(json.dumps(lst, ensure_ascii=False, indent=2))
                report["assets"].append((key, [a[1] for a in srv]))
    listed = {x[3] for x in mine}
    report["archive"] = [(m["slug"], u) for u, (_, m) in metas.items() if u not in listed]
    p = lambda *a: print(*a)
    p(f"Артефактов в списке: {len(mine)}, в репозитории: {len(metas)}")
    for key, n, k, title in report["new"]:
        p(f"НОВЫЙ {key} «{title}»: файлов {n}, скачать {k} → out_dir {work / key}, пути в {key}.dl.json")
    for key, n, k, folder in report["changed"]:
        p(f"ИЗМЕНЁН {key} ({folder}): файлов {n}, скачать {k} → out_dir {work / key}, пути в {key}.dl.json")
    p(f"без изменений: {len(report['same'])}")
    for slug, title in report["retitle"]:
        p(f"ПЕРЕИМЕНОВАН {slug}: retitle {slug} «{title}»")
    for key, ids in report["assets"]:
        p(f"АССЕТЫ {key}: скачать {len(ids)} ассетов в {work / (key + '_assets')}, затем assets <slug> {key}.assets.json")
    for url, folder in report["docs"]:
        p(f"ДОКУМЕНТ {url} ({folder}): сверить ревизию вручную")
    for url in report["no_files"]:
        p(f"НЕТ СПИСКА ФАЙЛОВ {url}: вызвать Artifact list scope=files")
    if len(report["archive"]) > 2:
        p(f"СТОП: пропало {len(report['archive'])} артефактов — не архивировать, сообщить владельцу")
    else:
        for slug, url in report["archive"]:
            p(f"ПРОПАЛ {slug} ({url}): archive {slug}")


if __name__ == "__main__":
    cmds = {"listing-from-json": cmd_listing_from_json, "batches": cmd_batches, "ingest": cmd_ingest,
            "archive": cmd_archive, "assets": cmd_assets, "plan": cmd_plan,
            "extract-text": cmd_extract_text, "rewrite-blobs": cmd_rewrite_blobs, "retitle": cmd_retitle, "verify": cmd_verify, "index": cmd_index}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        print(__doc__); sys.exit(2)
    cmds[sys.argv[1]](*sys.argv[2:])
