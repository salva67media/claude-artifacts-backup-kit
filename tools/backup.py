#!/usr/bin/env python3
"""Механика бэкапа артефактов Claude. Порядок работы описан в CLAUDE.md.

Команды:
  listing-from-json <list_files.txt> <out.tsv>   сохранённый ответ list_files -> TSV
  batches <listing.tsv>                          пачки путей для read_file (paths)
  ingest <meta.json> <listing.tsv> <src_dir>     положить скачанное в папку артефакта
  assets <slug> <list_assets.json> <src_dir>     добавить ассеты (/_blob/…) в _assets/ папки артефакта
  extract-text <tool-result.txt> <out>           вынуть текст ассета из сохранённого ответа read_asset
  rewrite-blobs <folder> <map.json> <out_dir>    копия файлов с заменой /_blob/<старый id> на новые url (восстановление)
  comments <slug> <threads.json>                 записать треды комментариев в _comments.json папки
  retitle <slug> <new title>                     записать новое название (папка не переименовывается)
  archive <slug>                                 перенести папку удалённого артефакта в artifacts/archive/
  verify                                         сверить все папки с artifact.json
  index                                          пересобрать tools/manifest.json и README.md
  migrate                                        один раз: перенести старую раскладку в artifacts/ и _type/
  assemble <folder> <out_dir>                    собрать папку артефакта в исходном виде (восстановление страницей)
  update-kit                                     подтянуть CLAUDE.md и tools/backup.py из релизной ветки
                                                 stable кита; .claude/settings.json не трогает
  plan <work_dir>                                сверить ответы list_artifacts, list_files, list_assets, read_asset из
                                                 журнала этой сессии с репозиторием и подготовить
                                                 work_dir: что скачать, meta.json и listing для ingest

Формат listing.tsv: size<TAB>of_type(0|1)<TAB>path[<TAB>sha256]
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TYPE_DIRS = {"Design": "design", "Design System": "design-system", "Slides": "slides",
             "Docs": "doc", "": "page"}
META_FILE = "artifact.json"
ART = ROOT / "artifacts"          # все папки артефактов
TYPE_DIR = "_type"                # файлы редактора (of_type) лежат в <папка>/_type/<исходный путь>
MANIFEST = ROOT / "tools" / "manifest.json"
KIT_REPO = os.environ.get("BACKUP_KIT_REPO", "https://github.com/salva67media/claude-artifacts-backup-kit")
KIT_FILES = ["CLAUDE.md", "tools/backup.py"]   # что приходит из кита; settings.json — только вручную
KIT_VERSION = ROOT / "tools" / "kit-version"
KIT_BRANCH = os.environ.get("BACKUP_KIT_BRANCH", "stable")   # релизная ветка кита


def disk(rel, f):
    """Путь файла внутри папки артефакта: файлы типа — под _type/, свои — по исходному пути."""
    return f"{TYPE_DIR}/{rel}" if f.get("of_type") else rel
BATCH_FILES, BATCH_BYTES, SINGLE_TEXT_MAX = 32, 4 * 1024 * 1024, 11 * 1024 * 1024
HP = 12  # сколько символов sha256 сравнивать: Artifact отдаёт хеш укороченным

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
    for p in sorted(ART.glob("**/" + META_FILE)):
        if ".git" in p.parts:
            continue
        yield p.parent, json.loads(p.read_text())


def folder_for(meta):
    for d, m in all_metas():
        if m["slug"] == meta["slug"]:
            return d  # папка уже есть: никогда не переименовываем
    tdir = TYPE_DIRS.get(meta.get("type") or "", "other")
    return ART / tdir / f"{slugify(meta['title'])}--{meta['slug'][:8]}"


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
    service = lambda k: k.startswith("_assets/") or k == "_comments.json"
    for k, v in prev.get("files", {}).items():  # ассеты и комментарии обновляют команды assets и comments
        if service(k) and k not in files:
            files[k] = v
    dest.mkdir(parents=True, exist_ok=True)
    for path in files:
        if service(path) and path not in {r["path"] for r in rows}:
            continue
        target = dest / disk(path, files[path])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src / path, target)
    keep = {disk(k, v) for k, v in files.items()}
    for p in sorted(dest.rglob("*"), reverse=True):  # зеркало: лишнее удаляем
        rel = p.relative_to(dest).as_posix()
        if p.is_file() and rel != META_FILE and rel not in keep:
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
            target = ART / "archive" / d.relative_to(ART)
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
        where = {disk(k, v): k for k, v in m.get("files", {}).items()}
        listed = set(where)
        for extra in sorted(on_disk - listed):
            print(f"{d.relative_to(ROOT)}: лишний файл {extra}"); bad += 1
        for miss in sorted(listed - on_disk):
            print(f"{d.relative_to(ROOT)}: нет файла {miss}"); bad += 1
        for path in sorted(on_disk & listed):
            if sha256(d / path) != m["files"][where[path]]["sha256"]:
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
                      "bytes": sum(f["size"] for f in m.get("files", {}).values()),
                      "own_files": sum(1 for f in m.get("files", {}).values() if not f.get("of_type")),
                      "own_bytes": sum(f["size"] for f in m.get("files", {}).values() if not f.get("of_type"))})
    items.sort(key=lambda x: (x["folder"].startswith("artifacts/archive/"), x["folder"]))
    MANIFEST.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n")
    def mb(n):
        return f"{n / 1048576:.1f} МБ" if n >= 104858 else f"{max(n, 1) // 1024 or 1} КБ"
    live = [i for i in items if not i["folder"].startswith("artifacts/archive/")]
    lines = ["# Бэкап артефактов Claude", "",
             f"Артефактов: {len(live)}, в архиве: {len(items) - len(live)}. "
             f"Ваших файлов: {mb(sum(i['own_bytes'] for i in live))}, "
             f"с файлами редактора: {mb(sum(i['bytes'] for i in live))}.", "",
             "Папки артефактов лежат в [`artifacts/`](artifacts). В каждой: `project/` и другие ваши файлы,",
             "`_assets/` (картинки и стили), `_comments.json`, `_type/` (файлы редактора) и `artifact.json`.",
             "Как устроено и как восстановить: [CLAUDE.md](CLAUDE.md). "
             "Этот файл генерирует `tools/backup.py index`, руками не правится.", ""]
    for archived in (False, True):
        rows = [i for i in items if i["folder"].startswith("artifacts/archive/") == archived]
        if not rows:
            continue
        lines += ["## Удалённые в Claude" if archived else "## Артефакты", "",
                  "| Название | Тип | Изменён в Claude | Ваших файлов | Размер | С редактором | Папка |",
                  "| :- | :- | :- | -: | -: | -: | :- |"]
        for i in rows:
            title = (i["title"] or "Untitled").replace("|", "\\|")
            name = i["folder"].rsplit("/", 1)[1]
            lines.append(f"| [{title}]({i['url']}) | {i['type'] or 'Страница'} | "
                         f"{(i['updated_at'] or '')[:10]} | {i['own_files']} | {mb(i['own_bytes'])} | "
                         f"{mb(i['bytes'])} | [`{name}`]({i['folder']}) |")
        lines.append("")
    (ROOT / "README.md").write_text("\n".join(lines))
    print(f"{len(items)} artifacts indexed")


def _journal_path():
    path = os.environ.get("BACKUP_TRANSCRIPT")
    if path:
        return Path(path)
    base = Path.home() / ".claude" / "projects"
    d = base / re.sub(r"[^A-Za-z0-9]", "-", str(ROOT))
    logs = sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    if not logs:  # сессия открыта не в папке репозитория: берём самый свежий журнал
        logs = sorted(base.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime)
    if not logs:
        print(f"нет журнала сессии в {base}; задайте BACKUP_TRANSCRIPT"); sys.exit(1)
    return logs[-1]


def _result_text(content):
    """Текст ответа инструмента; большой ответ журнал хранит в отдельном файле (persisted-output)."""
    if isinstance(content, list):
        text = "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    else:
        text = content if isinstance(content, str) else ""
    m = re.search(r"<persisted-output>.*?saved to: (\S+)", text, re.S)
    if m and Path(m.group(1)).is_file():
        text = Path(m.group(1)).read_text(encoding="utf-8", errors="replace")
        if text.lstrip().startswith("["):
            try:
                text = _result_text(json.loads(text))
            except ValueError:
                pass
    return text


def tool_calls():
    """(имя инструмента, вход, текст ответа) по порядку из журнала текущей сессии Claude Code.
    Журнал: ~/.claude/projects/<путь репозитория>/*.jsonl (самый свежий), или BACKUP_TRANSCRIPT."""
    uses = {}
    for line in open(_journal_path(), encoding="utf-8"):
        try:
            o = json.loads(line)
        except ValueError:
            continue
        content = o.get("message", {}).get("content")
        for item in content if isinstance(content, list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use":
                uses[item.get("id")] = (item.get("name", ""), item.get("input") or {})
            elif item.get("type") == "tool_result" and item.get("tool_use_id") in uses:
                name, inp = uses[item["tool_use_id"]]
                yield name, inp, _result_text(item.get("content"))


def _json_with(text, key):
    """Первый JSON-объект в тексте, у которого есть ключ key."""
    t = re.sub(r"</?untrusted-document-[0-9a-f]+>", "", text)
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", t):
        try:
            o = dec.raw_decode(t[m.start():])[0]
        except ValueError:
            continue
        if isinstance(o, dict) and key in o:
            return o
    return None


def _tool(name, short):
    return name == short or name.endswith("__" + short) or name.endswith("_" + short)


def _from_artifact_tool(text):
    """Ответ встроенного инструмента Artifact (list / list files / list assets) в тот же вид,
    что у инструментов claude-artifacts. id артефакта — id из ссылки, sha256 файлов — начало."""
    head = re.search(r"^(\d+) (?:published )?artifacts\b", text, re.M)
    if head:
        out = []
        for rel, kind, title, url, upd in re.findall(
                r"^- \((mine|shared)[^,)]*(?:, ([^)]*))?\) (.*) — (https://claude\.ai/artifact/\S+)"
                r" — updated (\S+)", text, re.M):
            kind = "" if kind == "web page, not a Doc" else kind
            out.append({"slug": url.rsplit("/", 1)[1], "title": title, "url": url, "rel": rel,
                        "type_title": kind, "kind": kind, "updated_at": upd})
        # есть ли следующая страница: сервер называет page_token / next_page_token
        more = bool(re.search(r"page_token", text))
        return ("list", out, int(head.group(1)), more)
    m = re.search(r"Published files of https://claude\.ai/artifact/(\S+) \(version ([^)]+)\)", text)
    if m:
        rows = [{"path": p, "content_type": ct, "size": int(s), "sha256": h} for p, ct, s, h in
                re.findall(r'^- "(.+?)"  (\S+)  (\d+) bytes  sha256 ([0-9a-f]+)', text, re.M)]
        return ("files", m.group(1), {"slug": m.group(1), "version": m.group(2), "files": rows})
    m = re.search(r"^Assets of https://claude\.ai/artifact/([^:\s]+):", text, re.M)
    if m:
        rows = [{"opaque_id": i, "url": u, "content_type": ct, "size_bytes": int(s), "sha256": h}
                for u, i, ct, s, h in re.findall(
                    r"^- (/_blob/([0-9a-f]+))  (\S+)  (\d+) bytes  \S+  sha256 ([0-9a-f]{64})", text, re.M)]
        return ("assets", m.group(1), rows)
    return None


def is_type_file(meta_type, path):
    return bool(meta_type) and (path.startswith("artifact-type/") or path in ("SKILL.md", "index.html"))


TEXT_EXT = (".js", ".mjs", ".css", ".json", ".md", ".html", ".htm", ".txt", ".svg", ".xml")


def _type_paths(o):
    """Файлы типа, которые list_files отдаёт строкой of_type_paths_and_bytes («путь размер» на строку,
    без sha256), в виде строк списка files. sha256 у них нет: его даёт ответ read_file."""
    raw = o.get("of_type_paths_and_bytes")
    if not isinstance(raw, str):
        return []
    have = {f.get("path") for f in o.get("files", [])}
    out = []
    for line in raw.splitlines():
        path, _, size = line.strip().rpartition(" ")
        if not path or not size.isdigit() or path in have:
            continue
        ct = "text/plain" if path.lower().endswith(TEXT_EXT) else "application/octet-stream"
        out.append({"path": path, "size": int(size), "of_type": True, "sha256": None,
                    "content_type": ct, "sha_from_read": True})
    return out


def _downloads(work, slug):
    """Папки, куда клиент сохраняет файлы read_file (paths) и read_asset: …/artifact-files/<slug>/"""
    roots = [Path(os.environ["BACKUP_DOWNLOADS"])] if os.environ.get("BACKUP_DOWNLOADS") else []
    roots += [p for p in Path(work).parent.glob("**/artifact-files") if p.is_dir()]
    return [r / slug for r in roots if (r / slug).is_dir()]


def cmd_plan(work):
    """Читает последние ответы list_artifacts / list_files / list_assets / read_asset из журнала
    сессии и для каждого артефакта готовит в work_dir:
      <key>.tsv          listing для ingest
      <key>.meta.json    meta для ingest
      <key>/             файлы, которые уже есть (в репозитории или скачаны), скопированы сюда
      <key>.dl.json      пути, которые осталось скачать (read_file с paths, пачками)
      <key>.dl-batches.json  те же пути, разбитые на пачки для read_file
      <key>.assets.json  список ассетов для команды assets (если ассеты изменились)
      <key>_assets/      ассеты, которые уже есть; <key>.assets-dl.json — какие осталось скачать
    и печатает план. <key> — первые 8 символов slug. Команду можно запускать повторно:
    после скачивания она подхватит новые файлы."""
    work = Path(work); work.mkdir(parents=True, exist_ok=True)
    listing, files, assets, texts = None, {}, {}, {}
    served = {}  # (slug, путь) -> (размер, sha256, версия) из ответов read_file
    list_total, list_more = None, False  # для встроенного Artifact: сколько всего и есть ли ещё страницы
    for name, inp, text in tool_calls():
        if name == "Artifact":  # встроенный инструмент Artifact: ответы текстом
            got = _from_artifact_tool(text)
            if got and got[0] == "list":
                if inp.get("scope", "mine") != "mine" or inp.get("type") or inp.get("type_url"):
                    continue  # чужие артефакты и списки по типу в бэкап не идут
                if inp.get("page_token") and listing is not None:  # следующая страница списка
                    seen = {a["url"] for a in listing}
                    listing = listing + [a for a in got[1] if a["url"] not in seen]
                else:
                    listing = list(got[1])
                list_total, list_more = got[2], got[3]
            elif got and got[0] == "files":
                files[got[1]] = got[2]
            elif got and got[0] == "assets":
                assets[got[1]] = got[2]
        elif _tool(name, "list_artifacts") and not inp.get("type"):
            o = _json_with(text, "artifacts")
            if o is not None:
                listing = (listing or []) + o["artifacts"] if inp.get("cursor") else list(o["artifacts"])
        elif _tool(name, "list_files"):
            o = _json_with(text, "files")
            if o and o.get("slug"):
                o["files"] = list(o.get("files", [])) + _type_paths(o)
                files[o["slug"]] = o
        elif _tool(name, "read_file") and inp.get("paths"):
            o = _json_with(text, "files")
            if o and o.get("slug"):
                for x in o.get("files", []):
                    if x.get("path") and x.get("sha256") and x.get("size") is not None:
                        served[(o["slug"], x["path"])] = (x["size"], x["sha256"], o.get("version"))
        elif _tool(name, "list_assets") and inp.get("slug"):
            o = _json_with(text, "assets")
            if o is not None:
                assets[inp["slug"]] = o["assets"] if not inp.get("after") else assets.get(inp["slug"], []) + o["assets"]
        elif _tool(name, "read_asset"):
            o = _json_with(text, "opaque_id")
            m = re.search(r"<(untrusted-document-[0-9a-f]+)>", text)
            if o and m and o.get("sha256"):
                body = text[m.end():text.rfind(f"</{m.group(1)}>")].encode("utf-8")
                if hashlib.sha256(body).hexdigest() == o["sha256"]:
                    texts[o["sha256"]] = body
    if listing is None:
        print("в журнале нет ответа list_artifacts: сначала вызвать его"); sys.exit(1)
    incomplete = list_more or (list_total is not None and len(listing) < list_total)
    if incomplete:
        print(f"СТОП: список артефактов неполный (получено {len(listing)}"
              + (f" из {list_total}" if list_total else "") + ") — дочитать Artifact list с page_token"
              " из последнего ответа и снова запустить plan; ничего не архивировать")
        sys.exit(1)
    mine = [a for a in listing if a.get("rel") == "mine"]
    if not mine:
        print("СТОП: список артефактов пуст, ничего не делаем"); sys.exit(1)
    metas = {m["slug"]: (d, m) for d, m in all_metas() if "archive" not in d.relative_to(ROOT).parts}
    by_url = {m.get("url"): m["slug"] for _, m in metas.values()}
    type_slugs = {m.get("type"): m["type_slug"] for _, m in all_metas() if m.get("type_slug")}
    index = {}  # (size, sha256) -> файл, который уже есть
    for d, m in all_metas():
        for k, v in m.get("files", {}).items():
            index.setdefault((v["size"], v["sha256"][:HP]), d / disk(k, v))
    roots = [Path(os.environ["BACKUP_DOWNLOADS"])] if os.environ.get("BACKUP_DOWNLOADS") else []
    roots += [p for p in work.parent.glob("**/artifact-files") if p.is_dir()] + [work]
    for r in roots:  # всё, что уже скачано в этой сессии, тоже годится как источник
        for c in r.rglob("*"):
            if c.is_file():
                index.setdefault((c.stat().st_size, sha256(c)[:HP]), c)
    report = {k: [] for k in ("changed", "new", "same", "retitle", "docs", "no_files", "assets",
                              "archive", "skipped", "db", "type_dl")}
    for a in mine:
        slug, title, url = a["slug"], a.get("title") or "", a.get("url")
        slug = slug if slug in metas else by_url.get(url, slug)
        key = slug[:8]
        kind = a.get("type_title") or ""
        if "doc" in (a.get("kind") or "").lower() and "not a doc" not in a["kind"].lower():
            kind = "Docs"
        d, old = metas.get(slug, (None, None))
        if old and old.get("title") != title:
            report["retitle"].append((slug, title))
        if kind == "Docs":
            report["docs"].append((url, d.relative_to(ROOT).as_posix() if d else "новый"))
            continue
        if a.get("database") or a.get("has_database"):
            report["db"].append(url)
        lf = files.get(a["slug"])
        if not lf:
            report["no_files"].append((a["slug"], title)); continue
        ver = lf.get("version")
        if a.get("version") and ver != a.get("version"):
            print(f"ВНИМАНИЕ {key}: версия list_files {ver} ≠ list_artifacts {a.get('version')} — повторить list_files")
        rows, pending = [], 0
        # Файлы типа из of_type_paths_and_bytes приходят без sha256. Если тип не менялся (те же размеры,
        # те же SKILL.md и index.html), sha256 берём из artifact.json; иначе — из ответа read_file этой версии,
        # а пока его нет, файл ставится на скачивание.
        old_all = (old or {}).get("files", {})
        typed = [f for f in lf["files"] if f.get("sha_from_read")]
        same_type = bool(old) and all(
            f["path"] in old_all and old_all[f["path"]]["size"] == f["size"] for f in typed) and all(
            f["path"] in old_all and old_all[f["path"]]["sha256"].startswith(f["sha256"])
            for f in lf["files"] if f.get("of_type") and f.get("sha256") and not f.get("sha_from_read"))
        for f in lf["files"]:
            if f.get("sha_from_read"):
                s = served.get((a["slug"], f["path"]))
                if s and s[0] == f["size"] and s[2] == ver:
                    rows.append(dict(f, sha256=s[1]))
                elif same_type:
                    rows.append(dict(f, sha256=old_all[f["path"]]["sha256"]))
                else:
                    rows.append(dict(f, sha256="", pending=True)); pending += 1
                continue
            if not f.get("sha256") or f.get("size") is None:
                report["skipped"].append((key, f["path"], "нет sha256/size (файл из другого артефакта или одиночная страница)"))
                continue
            rows.append(f)
        dl_dirs = _downloads(work, a["slug"])
        stage, dl = work / key, []
        with open(work / f"{key}.tsv", "w") as out:
            for f in rows:
                of = bool(f.get("of_type")) if "of_type" in f else is_type_file(kind, f["path"])
                dst = stage / f["path"]
                if f.get("pending"):  # sha256 ещё неизвестен: «-» не совпадёт ни с чем, ingest откажет
                    out.write(f"{f['size']}\t{int(of)}\t{f['path']}\t-\n")
                    if dst.is_file():
                        dst.unlink()
                    dl.append(f)
                    continue
                out.write(f"{f['size']}\t{int(of)}\t{f['path']}\t{f['sha256']}\n")
                if dst.is_file() and dst.stat().st_size == f["size"] and sha256(dst).startswith(f["sha256"]):
                    continue
                src = index.get((f["size"], f["sha256"][:HP]))
                if not src:
                    for dd in dl_dirs:
                        c = dd / f["path"]
                        if c.is_file() and c.stat().st_size == f["size"] and sha256(c).startswith(f["sha256"]):
                            src = c; break
                if src:
                    dst.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(src, dst)
                    index.setdefault((f["size"], f["sha256"][:HP]), dst)
                else:
                    dl.append(f)
        too_big = [f for f in dl if f["size"] > SINGLE_TEXT_MAX or
                   (f["size"] > BATCH_BYTES and not f.get("content_type", "").startswith(("text/", "application/json", "application/javascript")))]
        for f in too_big:
            report["skipped"].append((key, f["path"], f"{f['size']} байт — больше предела read_file"))
        dl = [f for f in dl if f not in too_big]
        batches, cur, size = [], [], 0
        for f in dl:
            if f["size"] > BATCH_BYTES:
                batches.append([f["path"]]); continue
            if cur and (len(cur) == BATCH_FILES or size + f["size"] > BATCH_BYTES):
                batches.append(cur); cur, size = [], 0
            cur.append(f["path"]); size += f["size"]
        if cur:
            batches.append(cur)
        (work / f"{key}.dl.json").write_text(json.dumps([f["path"] for f in dl], ensure_ascii=False))
        (work / f"{key}.dl-batches.json").write_text(json.dumps(batches, ensure_ascii=False))
        old_files = {k: v for k, v in (old or {}).get("files", {}).items()
                     if not k.startswith("_assets/") and k != "_comments.json"}
        changed = bool(pending) or set(old_files) != {f["path"] for f in rows} or any(
            not old_files[f["path"]]["sha256"].startswith(f["sha256"]) or old_files[f["path"]]["size"] != f["size"] for f in rows if f["path"] in old_files)
        if old:
            meta = {k: v for k, v in old.items() if k not in ("files", "backed_up_at")}
            meta["title"] = old.get("title")
        else:
            meta = {"slug": slug, "title": title, "type": kind, "type_slug": a.get("type_slug") or lf.get("type_slug") or type_slugs.get(kind),
                    "url": url, "assets": 0}
        if lf.get("blank") is not None:
            meta["blank"] = bool(lf["blank"])
        meta.update({"version": ver, "updated_at": a.get("updated_at") if not old or old.get("version") != ver
                     else old.get("updated_at")})
        (work / f"{key}.meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))
        if pending:
            report["type_dl"].append((key, pending))
        if not old:
            report["new"].append((key, slug, len(rows), len(dl), len(batches), title))
        elif changed or old.get("version") != ver:
            report["changed"].append((key, slug, len(rows), len(dl), len(batches), d.relative_to(ROOT).as_posix()))
        else:
            report["same"].append(key)
        if a["slug"] in assets:
            srv = assets[a["slug"]]
            aj = d / "_assets/assets.json" if d else None
            loc = {(x["opaque_id"], x["sha256"]) for x in json.loads(aj.read_text())} if aj and aj.exists() else set()
            if {(x["opaque_id"], x["sha256"]) for x in srv} != loc:
                lst = [{k: x.get(k) for k in ("opaque_id", "url", "content_type", "size_bytes", "sha256")} for x in srv]
                (work / f"{key}.assets.json").write_text(json.dumps(lst, ensure_ascii=False, indent=2))
                adir, need = work / f"{key}_assets", []
                adir.mkdir(exist_ok=True)
                for x in srv:
                    name = f"{x['opaque_id']}.{EXT.get(x['content_type'], 'bin')}"
                    dst = adir / name
                    if dst.is_file() and sha256(dst) == x["sha256"]:
                        continue
                    cand = [index.get((x["size_bytes"], x["sha256"][:HP]))]
                    cand += [c for dd in dl_dirs for c in sorted(dd.glob(x["opaque_id"] + ".*"))]
                    src = next((c for c in cand if c and c.is_file() and c.stat().st_size == x["size_bytes"]
                                and sha256(c) == x["sha256"]), None)
                    if src:
                        shutil.copyfile(src, dst)
                    elif x["sha256"] in texts:
                        dst.write_bytes(texts[x["sha256"]])
                    else:
                        need.append(x["opaque_id"]); continue
                    index.setdefault((x["size_bytes"], x["sha256"][:HP]), dst)
                (work / f"{key}.assets-dl.json").write_text(json.dumps(need))
                report["assets"].append((key, slug, len(srv), need))
    listed = {a["slug"] for a in mine} | {by_url.get(a.get("url")) for a in mine}
    report["archive"] = [(s, m.get("url")) for s, (_, m) in metas.items() if s not in listed]
    if not report["docs"]:
        kept = [x for x in report["archive"] if metas[x[0]][1].get("type") == "Docs"]
        report["archive"] = [x for x in report["archive"] if x not in kept]
        for s, url in kept:
            print(f"ДОКУМЕНТ НЕ В СПИСКЕ {s} ({url}): список не показал ни одного документа — не архивируем, назвать в отчёте")
    p = print
    p(f"Артефактов в списке: {len(mine)}, в репозитории: {len(metas)}")
    for key, slug, n, k, b, title in report["new"]:
        p(f"НОВЫЙ {key} «{title}» ({slug}): файлов {n}, скачать {k} ({b} пачек read_file из {key}.dl-batches.json)")
    for key, slug, n, k, b, folder in report["changed"]:
        p(f"ИЗМЕНЁН {key} ({folder}, {slug}): файлов {n}, скачать {k} ({b} пачек read_file из {key}.dl-batches.json)")
    p(f"без изменений: {len(report['same'])}")
    for key, n in report["type_dl"]:
        p(f"ТИП ОБНОВЛЁН {key}: {n} файлов типа без sha256 в списке входят в пачки; sha256 возьмётся из ответа read_file")
    for slug, title in report["retitle"]:
        p(f"ПЕРЕИМЕНОВАН {slug}: retitle {slug} «{title}»")
    for key, slug, n, need in report["assets"]:
        p(f"АССЕТЫ {key} ({slug}): {n} ассетов, осталось скачать read_asset: {len(need)} {need if need else ''}".rstrip()
          + (f"; затем assets {slug} {work / (key + '.assets.json')} {work / (key + '_assets')}" if not need else ""))
    for url, folder in report["docs"]:
        p(f"ДОКУМЕНТ {url} ({folder}): сверить ревизию вручную")
    for slug, title in report["no_files"]:
        p(f"НЕТ СПИСКА ФАЙЛОВ {slug} «{title}»: вызвать list_files")
    for key, path, why in report["skipped"]:
        p(f"НЕ ВЫГРУЖАЕТСЯ {key} {path}: {why}")
    for url in report["db"]:
        p(f"БАЗА ДАННЫХ {url}: данные базы не выгружаются")
    if len(report["archive"]) > 2:
        p(f"СТОП: пропало {len(report['archive'])} артефактов — не архивировать, сообщить владельцу")
    else:
        for slug, url in report["archive"]:
            p(f"ПРОПАЛ {slug} ({url}): archive {slug}")


def cmd_comments(slug, src):
    """Положить треды комментариев (JSON) в _comments.json папки артефакта и учесть в artifact.json."""
    d, m = find_meta(slug)
    data = json.loads(Path(src).read_text())
    target = d / "_comments.json"
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    m.setdefault("files", {})["_comments.json"] = {"size": target.stat().st_size, "sha256": sha256(target),
                                                   "of_type": False}
    (d / META_FILE).write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n")
    print(f"{d.relative_to(ROOT)}: _comments.json")


def cmd_migrate():
    """Один раз: старая раскладка (<тип>/… и archive/ в корне, файлы типа рядом со своими,
    scripts/backup.py, manifest.json в корне) -> artifacts/<тип>/…, файлы типа в _type/."""
    moved = 0
    for p in sorted(ROOT.glob("**/" + META_FILE)):
        rel = p.parent.relative_to(ROOT)
        if ".git" in rel.parts or rel.parts[0] in ("artifacts", "tools"):
            continue
        dest = ART / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p.parent), str(dest))
        moved += 1
    for d, m in all_metas():
        for k, v in m.get("files", {}).items():
            src, dst = d / k, d / disk(k, v)
            if src != dst and src.is_file() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
        for q in sorted(d.rglob("*"), reverse=True):
            if q.is_dir() and not any(q.iterdir()):
                q.rmdir()
    if (ROOT / "scripts" / "backup.py").exists():  # старое место скрипта
        (ROOT / "scripts" / "backup.py").unlink()
        if all(q.name == "__pycache__" for q in (ROOT / "scripts").iterdir()):
            shutil.rmtree(ROOT / "scripts")
    for old in ("manifest.json",):
        if (ROOT / old).exists():
            (ROOT / old).unlink()
    for t in TYPE_DIRS.values():
        if (ROOT / t).is_dir() and not any((ROOT / t).rglob("*")):
            (ROOT / t).rmdir()
    if (ROOT / "archive").is_dir() and not any((ROOT / "archive").rglob("*.json")):
        shutil.rmtree(ROOT / "archive")
    print(f"перенесено папок: {moved}; дальше verify и index")


def cmd_assemble(folder, out):
    """Собрать папку артефакта в исходном виде (все файлы по путям артефакта, файлы типа тоже) —
    для восстановления веб-страницей, если тип больше не существует."""
    d, out = ROOT / folder, Path(out)
    m = json.loads((d / META_FILE).read_text())
    n = 0
    for k, v in m["files"].items():
        if k.startswith("_assets/") or k == "_comments.json":
            continue
        (out / k).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(d / disk(k, v), out / k); n += 1
    print(f"{out}: {n} файлов")


def _git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=300, check=True).stdout


def cmd_update_kit():
    """Взять CLAUDE.md и tools/backup.py из релизной ветки кита (stable). Версия — коммит ветки.
    Сбой сети или проверки не мешает бэкапу: печатаем причину и оставляем как было (код выхода 0)."""
    cur = KIT_VERSION.read_text().strip() if KIT_VERSION.exists() else ""
    ref = f"refs/heads/{KIT_BRANCH}"
    try:
        out = _git("ls-remote", KIT_REPO, ref).decode().split()
    except Exception as e:
        print(f"кит: не удалось проверить обновления ({e.__class__.__name__}), остаётся {cur or 'текущая версия'}")
        return
    if len(out) < 2 or not re.fullmatch(r"[0-9a-f]{40}", out[0]):
        print(f"кит: в ките нет ветки {KIT_BRANCH}, обновлять нечего"); return
    sha = out[0]
    new = sha[:12]
    if cur == new:
        print(f"кит: актуален ({cur})"); return
    with tempfile.TemporaryDirectory() as tmp:
        try:
            _git("init", "-q", "--bare", tmp)
            _git("fetch", "-q", "--depth", "1", "--no-tags", KIT_REPO, f"{ref}:refs/kit", cwd=tmp)
            if _git("rev-parse", "refs/kit", cwd=tmp).decode().strip() != sha:
                print(f"кит: ветка {KIT_BRANCH} сдвинулась во время загрузки, обновление в следующий раз"); return
            got = {f: _git("show", f"refs/kit:{f}", cwd=tmp) for f in KIT_FILES}
            try:
                settings = _git("show", "refs/kit:.claude/settings.json", cwd=tmp)
            except Exception:
                settings = None
        except Exception as e:
            print(f"кит: не удалось скачать {new} ({e.__class__.__name__}), остаётся {cur or 'текущая версия'}"); return
    try:
        compile(got["tools/backup.py"], "backup.py", "exec")
    except SyntaxError as e:
        print(f"кит: backup.py из {new} не компилируется ({e}), остаётся {cur or 'текущая версия'}"); return
    old = {f: (ROOT / f).read_bytes() if (ROOT / f).exists() else None for f in KIT_FILES}
    changed = [f for f in KIT_FILES if old[f] != got[f]]
    for f in changed:
        (ROOT / f).parent.mkdir(parents=True, exist_ok=True)
        (ROOT / f).write_bytes(got[f])
    if changed:
        r = subprocess.run([sys.executable, "-I", str(ROOT / "tools" / "backup.py"), "verify"],
                           cwd=ROOT, capture_output=True, text=True)
        if r.returncode != 0:
            for f in changed:
                if old[f] is None:
                    (ROOT / f).unlink()
                else:
                    (ROOT / f).write_bytes(old[f])
            print(f"кит: после обновления до {new} не прошёл verify, возвращена прежняя версия:")
            print(r.stdout.strip()[-2000:]); return
    KIT_VERSION.write_text(new + "\n")
    if changed:
        print(f"кит: обновлён {cur or '?'} → {new}: {', '.join(changed)}. Перечитай CLAUDE.md.")
    else:
        print(f"кит: файлы уже как в {new}, записана версия")
    local = ROOT / ".claude" / "settings.json"
    if settings is not None and (not local.exists() or local.read_bytes() != settings):
        print(f"кит: в {new} другой .claude/settings.json — сам не обновляется; сообщи владельцу")


if __name__ == "__main__":
    cmds = {"listing-from-json": cmd_listing_from_json, "batches": cmd_batches, "ingest": cmd_ingest,
            "archive": cmd_archive, "assets": cmd_assets, "plan": cmd_plan,
            "extract-text": cmd_extract_text, "rewrite-blobs": cmd_rewrite_blobs, "retitle": cmd_retitle, "comments": cmd_comments, "migrate": cmd_migrate, "assemble": cmd_assemble, "verify": cmd_verify, "index": cmd_index,
            "update-kit": cmd_update_kit}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        print(__doc__); sys.exit(2)
    cmds[sys.argv[1]](*sys.argv[2:])
