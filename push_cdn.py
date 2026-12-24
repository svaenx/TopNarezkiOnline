# -*- coding: utf-8 -*-
"""Публикация клипов в ветку cdn: raw.githubusercontent = CORS-CDN для сайта.

Почему ветка: файлы GitHub Releases отдаются с Content-Disposition: attachment
и без CORS — браузер не может ни играть их, ни качать через fetch.
raw.githubusercontent.com отдаёт с Access-Control-Allow-Origin: * и нормальным
content-type. Ветка cdn не трогает Pages (собирается только из main).

Делает:
- clips/*.mp4 -> cdn-ветка/clips/, превью (кадр из 25%) -> cdn/thumbs/*.jpg
- превью для каждого клипа генерятся, если ещё нет
- держит последние KEEP_FILES клипов, старые удаляет из ветки
- при разрастании истории (> SQUASH_GB) сплющивает ветку орфан-коммитом
"""
import glob
import json
import os
import shutil
import subprocess

KEEP_FILES = 80
SQUASH_BYTES = 2 * 1024 ** 3          # 2 ГБ истории -> сплющить
REPO = os.environ.get("GITHUB_REPOSITORY", "svaenx/TopNarezkiOnline")
BRANCH = "cdn"


def run(cmd, cwd=None, check=True):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:3])}: {r.stderr[-300:]}")
    return r


def ffprobe_dur(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration", "-of", "default=nw=1:nk=1", path],
                       capture_output=True, text=True, timeout=60)
    try:
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def make_thumb(src, out):
    dur = ffprobe_dur(src)
    at = max(1.0, dur * 0.25)
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{at:.1f}",
                        "-i", src, "-frames:v", "1", "-vf", "scale=480:-2",
                        "-q:v", "6", out], capture_output=True, text=True, timeout=180)
    return r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 1000


def branch_exists():
    r = subprocess.run(["git", "ls-remote", "origin", BRANCH],
                       capture_output=True, text=True, timeout=60)
    return bool(r.stdout.strip())


def _token():
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""


def _auth_url(url):
    """В Actions клон/пуш в отдельной папке не видит креды checkout —
    подставляем токен в URL (нигде не печатаем его)."""
    tok = _token()
    if tok and url.startswith("https://github.com/") and "@" not in url:
        return f"https://x-access-token:{tok}@github.com/{url.split('https://github.com/')[1]}"
    return url


def clone_store(store):
    shutil.rmtree(store, ignore_errors=True)
    os.makedirs(store, exist_ok=True)
    if branch_exists():
        url = run(["git", "remote", "get-url", "origin"]).stdout.strip()
        run(["git", "clone", "--depth", "1", "--branch", BRANCH,
             _auth_url(url or f"https://github.com/{REPO}.git"), store])
    else:
        run(["git", "init", "-b", BRANCH, store])
    run(["git", "config", "user.name", "clipper-bot"], cwd=store)
    run(["git", "config", "user.email", "actions@github.com"], cwd=store)


def main():
    clips_dir = os.environ.get("CLIPS_DIR", "clips")
    store = os.path.join("work", "cdn_store")
    clone_store(store)
    os.makedirs(os.path.join(store, "clips"), exist_ok=True)
    os.makedirs(os.path.join(store, "thumbs"), exist_ok=True)

    clips = sorted(glob.glob(os.path.join(clips_dir, "*.mp4")),
                   key=os.path.getmtime, reverse=True)
    if not clips:
        print("cdn: нет новых клипов")
        return
    copied = 0
    new_names: set = set()
    for c in clips:
        name = os.path.basename(c)
        dst = os.path.join(store, "clips", name)
        shutil.copy2(c, dst)
        new_names.add(name)
        copied += 1
        thumb = os.path.join(store, "thumbs", name.replace(".mp4", ".jpg"))
        if not os.path.exists(thumb):
            make_thumb(dst, thumb)

    # ФАЙЛЫ, НА КОТОРЫЕ ССЫЛАЕТСЯ clips.json (карточки сайта), УДАЛЯТЬ НЕЛЬЗЯ:
    # карточка с несуществующим файлом = 404 = «видео не грузится» на сайте.
    # Раньше прореживание сортировало старые файлы по mtime, но клон ветки
    # штампует всем одинаковый mtime -> сортировка вырождалась в алфавитную
    # и убивала clip_01*, clip_02*... прямо из ленты сайта (баг 2026-12-24).
    keep_refs: set = set()
    try:
        cj = json.load(open(os.path.join(os.getcwd(), "clips.json")))
        for card in (cj.get("clips") or []):
            f = os.path.basename(str(card.get("file") or ""))
            if f:
                keep_refs.add(f)
    except Exception as e:
        print(f"cdn: clips.json не прочитан ({e}) — защита карточек отключена")

    # держим последние KEEP_FILES клипов, старые вычищаем из ветки.
    # ВАЖНО: только что скопированные файлы НИКОГДА не удаляем. Клон ветки
    # штампует всем старым файлам свежий mtime (=сейчас), поэтому сортировка
    # «по mtime» обязана исключать новые файлы — иначе прореживание удаляло
    # именно их (баг: «cdn: изменений нет» при новых клипах).
    existing = sorted(
        (p for p in glob.glob(os.path.join(store, "clips", "*.mp4"))
         if os.path.basename(p) not in new_names
         and os.path.basename(p) not in keep_refs),
        key=lambda p: (os.path.getmtime(p), os.path.basename(p)))
    # карточки, которых нет в ветке (удалены старым багом) — чинит их следующий
    # прогон, который их перезальёт из clips/; сообщаем, если такие есть
    store_names = {os.path.basename(p)
                   for p in glob.glob(os.path.join(store, "clips", "*.mp4"))}
    gone = sorted(keep_refs - store_names - new_names)
    if gone:
        print(f"cdn: ВНИМАНИЕ, карточек сайта без файла в ветке: {len(gone)} "
              f"(например {gone[0]})")
    removed = 0
    excess = max(0, len(existing) + len(new_names) - KEEP_FILES)
    for old in existing[:excess]:
        os.remove(old)
        th = os.path.join(store, "thumbs",
                          os.path.basename(old).replace(".mp4", ".jpg"))
        if os.path.exists(th):
            os.remove(th)
        removed += 1
    # осиротевшие превью (клип удалён в прошлый раз, а thumb остался);
    # превью карточек сайта (keep_refs) не трогаем
    live_names = {os.path.basename(p) for p in glob.glob(os.path.join(store, "clips", "*.mp4"))}
    ref_thumbs = {f.replace(".mp4", ".jpg") for f in keep_refs}
    for th in glob.glob(os.path.join(store, "thumbs", "*.jpg")):
        if (os.path.basename(th).replace(".jpg", ".mp4") not in live_names
                and os.path.basename(th) not in ref_thumbs):
            os.remove(th)

    run(["git", "add", "-A"], cwd=store)
    diff = run(["git", "diff", "--cached", "--quiet"], cwd=store, check=False)
    if diff.returncode == 0:
        print("cdn: изменений нет")
        return

    msg = f"cdn: +{copied} клипов" + (f", −{removed} старых" if removed else "")
    run(["git", "commit", "-m", msg], cwd=store)

    # сплющивание разросшейся истории
    total = 0
    for root, _, files in os.walk(os.path.join(store, "clips")):
        for f in files:
            total += os.path.getsize(os.path.join(root, f))
    for root, _, files in os.walk(os.path.join(store, "thumbs")):
        for f in files:
            total += os.path.getsize(os.path.join(root, f))
    history = int(run(["git", "rev-list", "--all", "--count"], cwd=store).stdout.strip() or 0)
    if total > SQUASH_BYTES // 2:         # HEAD > 1 ГБ контента — смысла хранить историю нет
        run(["git", "checkout", "--orphan", "cdn-new"], cwd=store)
        run(["git", "commit", "-m", "cdn: squash истории"], cwd=store)
        run(["git", "branch", "-D", BRANCH], cwd=store)
        run(["git", "branch", "-m", BRANCH], cwd=store)
        push = ["git", "push", "--force", "origin", BRANCH]
        msg += " (squash)"
    else:
        push = ["git", "push", "origin", BRANCH]

    push_url = os.environ.get("CDN_PUSH_URL") or _auth_url(
        run(["git", "remote", "get-url", "origin"]).stdout.strip()) or "origin"
    force = "--force" in push
    push = ["git", "push"] + (["--force"] if force else []) + [push_url, BRANCH]
    r = run(push, cwd=store, check=False)
    if r.returncode != 0:
        print(f"cdn: push не прошёл: {r.stderr[-200:]}")
        return
    print(f"cdn: {msg}; файлов в ветке: {len(existing) - removed + copied}, история {history} коммитов")
    shutil.rmtree(store, ignore_errors=True)


if __name__ == "__main__":
    import sys
    main()
