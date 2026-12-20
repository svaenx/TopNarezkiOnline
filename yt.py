# -*- coding: utf-8 -*-
"""Общая обёртка yt-dlp: подхватывает cookies.txt, если он есть (GitHub secret)."""
import os, subprocess

COOKIES = "cookies.txt"

def ytdlp(args: list, timeout: int = 600, capture: bool = True) -> subprocess.CompletedProcess:
    cmd = ["yt-dlp"]
    if os.path.exists(COOKIES):
        cmd += ["--cookies", COOKIES]
    cmd += args
    return subprocess.run(cmd, capture_output=capture, text=True, timeout=timeout)

def stream_url(target: str) -> str | None:
    r = ytdlp(["-g", "--no-playlist", target], timeout=120)
    urls = r.stdout.strip().splitlines()
    return urls[0] if urls else None
