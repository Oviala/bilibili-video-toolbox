#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B 站视频工具箱 —— 本地后端（只依赖 Python 3 标准库）。

用法:
    python3 server.py                # http://127.0.0.1:8787
    python3 server.py --port 8788
    python3 server.py --open         # 启动后自动打开浏览器

设计:
    * 只监听 127.0.0.1，不对外网开放；页面和接口同源。
    * /api/* 转发到 api.bilibili.com（带 WBI 签名），浏览器不需要跨域。
    * 下载：先取 DASH 的视频流和音频流到本地临时目录，再用 ffmpeg 无损合并。
    * Cookie 只在内存里转发给 B 站，不写日志、不落盘。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / ".data"
DOWNLOAD_DIR = DATA_DIR / "downloads"
INDEX_FILE = BASE_DIR / "index.html"
QRCODE_JS_FILE = BASE_DIR / "qrcode.min.js"
ENHANCE_DIR = BASE_DIR / "bin" / "enhance"
ENHANCE_TMP_DIR = DATA_DIR / "enhance"
RIFE_MODEL = "rife-v4.6"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
API_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://www.bilibili.com/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

BVID_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")
QR_KEY_RE = re.compile(r"^[0-9A-Za-z]{16,64}$")
JOB_TTL = 6 * 3600
STREAM_TTL = 2 * 3600

# 画质名称兜底（B 站 support_formats 里一般会给出更准确的描述）
QUALITY_FALLBACK = {
    6: "240P",
    16: "360P",
    32: "480P",
    64: "720P",
    74: "720P60",
    80: "1080P",
    112: "1080P+",
    116: "1080P60",
    120: "4K",
    125: "HDR",
    126: "杜比视界",
    127: "8K",
}
AUDIO_NAMES = {
    30216: "64K",
    30232: "132K",
    30280: "192K",
    30250: "杜比全景声",
    30251: "Hi-Res 无损",
}

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_API_ERROR_TEXT = {
    -2: "请求过于频繁，请稍后再试",
    -400: "请求参数有误",
    -403: "没有权限访问该内容",
    -404: "视频不存在或已被删除",
    -412: "请求被 B 站风控拦截，请稍后再试",
    -101: "未登录或 Cookie 已失效",
    62002: "稿件不可见（可能已下架）",
    62004: "稿件审核中",
    62012: "该视频仅 UP 主自己可见",
}


class UpstreamError(Exception):
    """可以直接展示给用户的错误。"""


def _make_ssl_context() -> ssl.SSLContext:
    """Python.org 的 macOS Python 默认没有可用 CA，依次尝试 certifi 与系统包。"""
    candidates: list[str] = []
    try:
        import certifi  # type: ignore

        candidates.append(certifi.where())
    except Exception:
        pass
    candidates += ["/etc/ssl/cert.pem", "/usr/local/etc/openssl/cert.pem"]
    for cafile in candidates:
        try:
            if cafile and os.path.exists(cafile):
                return ssl.create_default_context(cafile=cafile)
        except Exception:
            continue
    return ssl.create_default_context()


SSL_CONTEXT = _make_ssl_context()


# --------------------------------------------------------------------------- #
# 上游 HTTP / B 站 API
# --------------------------------------------------------------------------- #


def _read_json_response(
    url: str, headers: dict | None = None, timeout: float = 25
) -> tuple[dict, list[str]]:
    """读取 JSON，并带回响应里的 Set-Cookie（扫码登录成功后要保存到页面内存）。"""
    req = urllib.request.Request(url, headers={**API_HEADERS, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
            raw = resp.read()
            set_cookies = resp.headers.get_all("Set-Cookie") or []
    except urllib.error.HTTPError as exc:
        raise UpstreamError(
            f"B 站接口返回 HTTP {exc.code}，可能被风控拦截，请稍后再试"
        ) from None
    except Exception as exc:  # URLError / timeout / SSL ...
        reason = getattr(exc, "reason", exc)
        raise UpstreamError(f"连接 B 站接口失败：{reason}") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        raise UpstreamError("B 站返回了无法解析的内容，可能被风控拦截，请稍后再试") from None
    if not isinstance(data, dict):
        raise UpstreamError("B 站返回了意外的数据格式")
    return data, list(set_cookies)


def _read_json(url: str, headers: dict | None = None, timeout: float = 25) -> dict:
    return _read_json_response(url, headers=headers, timeout=timeout)[0]


def _api_data(payload: dict, action: str = "获取数据"):
    code = payload.get("code")
    if code == 0:
        return payload.get("data") or {}
    hint = _API_ERROR_TEXT.get(code)
    msg = payload.get("message") or ""
    if hint:
        raise UpstreamError(f"{hint}（{action}失败，code {code}）")
    raise UpstreamError(f"{action}失败：{msg or '未知错误'}（code {code}）")


def normalize_cookie(raw: str) -> str:
    """接受整段 Cookie 或仅 SESSDATA 的值；去掉换行，防止头部注入。"""
    if not raw:
        return ""
    raw = raw.replace("\r", "").replace("\n", "").strip()
    if not raw:
        return ""
    if "sessdata=" in raw.lower():
        return raw
    return "SESSDATA=" + raw


def _cookie_headers(cookie: str) -> dict:
    return {"Cookie": cookie} if cookie else {}


_WBI_LOCK = threading.Lock()
_WBI_CACHE: dict[str, tuple[float, str, str]] = {}


def _get_wbi_keys(cookie: str) -> tuple[str, str]:
    cache_key = hashlib.sha256(cookie.encode("utf-8")).hexdigest()
    now = time.time()
    with _WBI_LOCK:
        hit = _WBI_CACHE.get(cache_key)
        if hit and now - hit[0] < 600:
            return hit[1], hit[2]
    payload = _read_json(
        "https://api.bilibili.com/x/web-interface/nav",
        headers=_cookie_headers(cookie),
    )
    data = payload.get("data") or {}
    wbi = data.get("wbi_img") or {}
    img_url = wbi.get("img_url") or ""
    sub_url = wbi.get("sub_url") or ""
    img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
    if not img_key or not sub_key:
        raise UpstreamError("获取 B 站 WBI 签名密钥失败，请稍后重试")
    with _WBI_LOCK:
        _WBI_CACHE[cache_key] = (now, img_key, sub_key)
    return img_key, sub_key


def _wbi_query(params: dict, cookie: str) -> str:
    img_key, sub_key = _get_wbi_keys(cookie)
    orig = img_key + sub_key
    mixin = "".join(orig[i] for i in MIXIN_KEY_ENC_TAB)[:32]
    signed = dict(params)
    signed["wts"] = int(time.time())
    query = urllib.parse.urlencode(sorted((str(k), str(v)) for k, v in signed.items()))
    w_rid = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
    return query + "&w_rid=" + w_rid


def _api_payload(path: str, params: dict | None = None, cookie: str = "", wbi: bool = False) -> dict:
    params = params or {}
    if wbi:
        query = _wbi_query(params, cookie)
    else:
        query = urllib.parse.urlencode(params)
    url = "https://api.bilibili.com" + path + ("?" + query if query else "")
    return _read_json(url, headers=_cookie_headers(cookie))


def fetch_view(ref: dict, cookie: str = "") -> dict:
    """ref: {"bvid": "BV..."} 或 {"aid": "123"}。WBI 失败时退回旧接口。"""
    try:
        payload = _api_payload("/x/web-interface/wbi/view", ref, cookie, wbi=True)
        return _api_data(payload, "读取视频信息")
    except UpstreamError:
        payload = _api_payload("/x/web-interface/view", ref, cookie)
        return _api_data(payload, "读取视频信息")


def fetch_play(bvid: str, cid: int, qn: int = 127, cookie: str = "") -> dict:
    """取 DASH 播放信息（含所有可用清晰度的音视频流）。"""
    params = {
        "bvid": bvid,
        "cid": str(cid),
        "qn": str(qn),
        "fnval": "4048",
        "fourk": "1",
        "platform": "pc",
        "high_quality": "1",
        "gaia_source": "pre-load",
    }
    try:
        payload = _api_payload("/x/player/wbi/playurl", params, cookie, wbi=True)
        data = _api_data(payload, "解析播放地址")
        if not data.get("dash"):
            raise UpstreamError("B 站没有返回 DASH 播放信息（可能需要登录）")
        return data
    except UpstreamError:
        legacy = {
            "bvid": bvid,
            "cid": str(cid),
            "qn": str(qn),
            "fnval": "4048",
            "fourk": "1",
        }
        payload = _api_payload("/x/player/playurl", legacy, cookie)
        return _api_data(payload, "解析播放地址")


def fetch_me(cookie: str = "") -> dict:
    payload = _read_json(
        "https://api.bilibili.com/x/web-interface/nav",
        headers=_cookie_headers(cookie),
    )
    data = payload.get("data") or {}
    if payload.get("code") == 0 and data.get("isLogin"):
        vip = data.get("vipLabel") or {}
        return {
            "logged_in": True,
            "uname": data.get("uname") or "",
            "mid": data.get("mid"),
            "level": (data.get("level_info") or {}).get("current_level") or 0,
            "vip": vip.get("label") or "",
        }
    return {"logged_in": False, "uname": "", "mid": None, "level": 0, "vip": ""}


def fetch_qr_generate() -> dict:
    """向 B 站申请一张登录用二维码（不发送任何账号 Cookie）。"""
    payload = _read_json(
        "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
        timeout=15,
    )
    data = _api_data(payload, "生成登录二维码")
    url = str(data.get("url") or "")
    key = str(data.get("qrcode_key") or "")
    if not url.startswith("https://") or not QR_KEY_RE.fullmatch(key):
        raise UpstreamError("B 站返回的登录二维码不完整，请稍后重试")
    return {"url": url, "key": key}


def _set_cookie_header(set_cookies: list[str]) -> str:
    """把多条 Set-Cookie 转成发给 B 站用的 Cookie 头（只保留 name=value）。"""
    pairs: dict[str, str] = {}
    for raw in set_cookies:
        pair = raw.split(";", 1)[0].strip()
        if "=" not in pair:
            continue
        name = pair.split("=", 1)[0].strip()
        if name:
            pairs[name] = pair
    return "; ".join(pairs.values())


def fetch_qr_poll(key: str) -> dict:
    """查询扫码状态；登录成功时把 Set-Cookie 拼成 Cookie 头返回给本机页面。"""
    key = (key or "").strip()
    if not QR_KEY_RE.fullmatch(key):
        raise UpstreamError("二维码参数无效，请点「刷新二维码」")
    query = urllib.parse.urlencode({"qrcode_key": key})
    payload, set_cookies = _read_json_response(
        "https://passport.bilibili.com/x/passport-login/web/qrcode/poll?" + query,
        timeout=15,
    )
    data = _api_data(payload, "查询扫码状态")
    try:
        code = int(data.get("code"))
    except (TypeError, ValueError):
        code = -1
    if code == 0:
        cookie = _set_cookie_header(set_cookies)
        if "SESSDATA=" not in cookie:
            raise UpstreamError("B 站没有返回登录凭据，请点「刷新二维码」再试")
        return {"status": "confirmed", "cookie": cookie}
    if code == 86101:
        return {"status": "waiting"}
    if code == 86090:
        return {"status": "scanned"}
    if code == 86038:
        return {"status": "expired"}
    message = data.get("message") or "未知状态"
    raise UpstreamError(f"查询扫码状态失败：{message}（code {code}）")


def resolve_input(text: str) -> dict:
    """从用户输入里找出 BV 号 / av 号；支持 b23.tv 等短链。"""
    text = (text or "").strip()
    if not text:
        raise UpstreamError("请输入 B 站视频链接或 BV 号")

    m = re.search(r"(?i)BV([0-9A-Za-z]{10})", text)
    if m:
        return {"bvid": "BV" + m.group(1)}
    m = re.search(r"(?:^|[^0-9A-Za-z])[aA][vV](\d+)", text)
    if m:
        return {"aid": m.group(1)}

    m = re.search(r"https?://[^\s]+", text)
    if not m:
        raise UpstreamError("无法识别这个输入，请粘贴 B 站视频链接或 BV 号（例如 BV1GJ411x7h7）")
    url = m.group(0).rstrip("，。）；)],.、>\"'")
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    allowed_short = host == "b23.tv" or host.endswith(".b23.tv") or host == "bili2233.cn" or host.endswith(".bili2233.cn")
    if not (allowed_short or host.endswith("bilibili.com")):
        raise UpstreamError("只支持 B 站链接（bilibili.com / b23.tv）")
    try:
        req = urllib.request.Request(
            url, headers={**API_HEADERS, "Accept": "text/html,application/xhtml+xml,*/*"}
        )
        with urllib.request.urlopen(req, timeout=20, context=SSL_CONTEXT) as resp:
            final_url = resp.geturl()
            mm = re.search(r"(?i)BV([0-9A-Za-z]{10})", final_url)
            if mm:
                return {"bvid": "BV" + mm.group(1)}
            body = resp.read(400_000).decode("utf-8", "ignore")
            mm = re.search(r"(?i)BV([0-9A-Za-z]{10})", body)
            if mm:
                return {"bvid": "BV" + mm.group(1)}
    except Exception as exc:
        raise UpstreamError(f"短链接解析失败：{exc}") from None
    raise UpstreamError("链接里没有找到视频 BV 号")


# --------------------------------------------------------------------------- #
# 数据精简
# --------------------------------------------------------------------------- #


def simplify_view(d: dict) -> dict:
    owner = d.get("owner") or {}
    stat = d.get("stat") or {}
    pages = []
    for p in d.get("pages") or []:
        pages.append(
            {
                "cid": p.get("cid"),
                "page": p.get("page"),
                "part": (p.get("part") or "").strip() or f"P{p.get('page')}",
                "duration": p.get("duration") or 0,
            }
        )
    return {
        "bvid": d.get("bvid"),
        "aid": d.get("aid"),
        "title": d.get("title") or "未命名视频",
        "desc": d.get("desc") or "",
        "pic": d.get("pic") or "",
        "pubdate": d.get("pubdate") or 0,
        "duration": d.get("duration") or 0,
        "tname": d.get("tname") or (d.get("tname_v2") or ""),
        "videos": d.get("videos") or len(pages),
        "owner": {
            "name": owner.get("name") or "",
            "mid": owner.get("mid"),
            "face": owner.get("face") or "",
        },
        "stat": {
            k: stat.get(k) or 0
            for k in ("view", "danmaku", "reply", "favorite", "coin", "share", "like")
        },
        "pages": pages,
    }


def _track_urls(track: dict) -> list[str]:
    urls: list[str] = []
    base = track.get("baseUrl") or track.get("base_url")
    if base:
        urls.append(base)
    for key in ("backupUrl", "backup_url"):
        for u in track.get(key) or []:
            if u and u not in urls:
                urls.append(u)
    return urls


_STREAMS_LOCK = threading.Lock()
_STREAMS: dict[str, dict] = {}


def _make_stream_token(urls: list[str]) -> str:
    token = secrets.token_hex(12)
    now = time.time()
    with _STREAMS_LOCK:
        for t in [k for k, v in _STREAMS.items() if now - v["created"] > STREAM_TTL]:
            del _STREAMS[t]
        _STREAMS[token] = {"urls": list(urls), "created": now}
    return token


def _quality_label(qn: int, support: dict) -> str:
    s = support.get(qn) or {}
    label = (s.get("new_description") or "").strip()
    if not label:
        label = (s.get("display_desc") or "").strip()
    if not label:
        label = QUALITY_FALLBACK.get(qn, f"清晰度 {qn}")
    sup = (s.get("superscript") or "").strip()
    if sup and sup not in label:
        label = f"{label} {sup}"
    return label


def simplify_play(data: dict) -> dict:
    dash = data.get("dash") or {}
    support: dict[int, dict] = {}
    for s in data.get("support_formats") or []:
        if s.get("quality") is not None:
            support[s["quality"]] = s

    videos_out = []
    for v in dash.get("video") or []:
        urls = _track_urls(v)
        if not urls:
            continue
        codecs = v.get("codecs") or ""
        if codecs.startswith("avc1"):
            codec_name = "H.264"
        elif codecs.startswith(("hev1", "hvc1")):
            codec_name = "H.265"
        elif codecs.startswith("av01"):
            codec_name = "AV1"
        else:
            codec_name = codecs or "未知编码"
        videos_out.append(
            {
                "id": v.get("id"),
                "label": _quality_label(v.get("id"), support),
                "codecs": codecs,
                "codecName": codec_name,
                "codecid": v.get("codecid"),
                "width": v.get("width") or 0,
                "height": v.get("height") or 0,
                "bandwidth": v.get("bandwidth") or 0,
                "frameRate": v.get("frameRate") or "",
                "token": _make_stream_token(urls),
            }
        )

    audios_out = []
    for a in dash.get("audio") or []:
        urls = _track_urls(a)
        if not urls:
            continue
        audios_out.append(
            {
                "id": a.get("id"),
                "label": AUDIO_NAMES.get(a.get("id"), f"{a.get('id')}"),
                "bandwidth": a.get("bandwidth") or 0,
                "codecs": a.get("codecs") or "",
                "token": _make_stream_token(urls),
            }
        )

    qualities = sorted({v["id"] for v in videos_out}, reverse=True)
    quality_items = [{"qn": q, "label": _quality_label(q, support)} for q in qualities]
    support_items = []
    for qn in sorted(support, reverse=True):
        s = support[qn]
        support_items.append(
            {
                "qn": qn,
                "label": _quality_label(qn, support),
                "display": (s.get("display_desc") or "").strip(),
            }
        )

    return {
        "quality": quality_items[0]["qn"] if quality_items else data.get("quality"),
        "qualities": quality_items,
        "duration": dash.get("duration") or round((data.get("timelength") or 0) / 1000),
        "video": videos_out,
        "audio": audios_out,
        "support": support_items,
        "accept_quality": data.get("accept_quality") or [],
    }


# --------------------------------------------------------------------------- #
# 下载任务（ffmpeg 合并）
# --------------------------------------------------------------------------- #


def _find_ffmpeg() -> str | None:
    env = os.environ.get("BILI_FFMPEG")
    candidates: list[str | None] = [
        env,
        str(BASE_DIR / "bin" / "ffmpeg"),
        str(BASE_DIR / "bin" / "ffmpeg.exe"),
        shutil.which("ffmpeg"),
    ]
    for c in candidates:
        if not c:
            continue
        p = Path(c).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def _safe_filename(name: str, max_len: int = 80) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", name or "")
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return name[:max_len] or "video"


_JOBS_LOCK = threading.Lock()
JOBS: dict[str, dict] = {}


def _cleanup_jobs() -> None:
    now = time.time()
    with _JOBS_LOCK:
        stale = [
            jid
            for jid, j in JOBS.items()
            if now - j.get("created", 0) > JOB_TTL and j.get("phase") in ("done", "error")
        ]
    for jid in stale:
        with _JOBS_LOCK:
            job = JOBS.pop(jid, None)
        if not job:
            continue
        for key in ("file",):
            path = job.get(key)
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
    # 清理遗留的临时分片
    try:
        for p in DOWNLOAD_DIR.glob("*.m4s"):
            if now - p.stat().st_mtime > JOB_TTL:
                p.unlink(missing_ok=True)
    except OSError:
        pass


def _cleanup_old_files() -> None:
    """启动时清理过期的历史下载文件，避免重启后残留堆积。"""
    cutoff = time.time() - JOB_TTL
    try:
        for p in DOWNLOAD_DIR.iterdir():
            if p.is_file() and p.stat().st_mtime < cutoff:
                try:
                    p.unlink()
                except OSError:
                    pass
    except OSError:
        pass
    try:
        for p in ENHANCE_TMP_DIR.iterdir():
            if p.is_dir() and p.stat().st_mtime < cutoff:
                shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


def _run_ffmpeg(cmd: list[str], timeout: int = 1800) -> None:
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except FileNotFoundError:
        raise UpstreamError("未找到 ffmpeg，无法合并音视频") from None
    except subprocess.TimeoutExpired:
        raise UpstreamError("ffmpeg 处理超时") from None
    if proc.returncode != 0:
        lines = proc.stderr.decode("utf-8", "ignore").strip().splitlines()
        tail = " / ".join(lines[-3:]) if lines else f"退出码 {proc.returncode}"
        raise UpstreamError(f"ffmpeg 处理失败：{tail[:300]}")


def _download_one(
    job: dict,
    urls: list[str],
    dest: str,
    phase: str,
    pct_from: float,
    pct_span: float,
) -> int:
    """依次尝试主/备用 URL，下载单个流并用百分比更新 job。"""
    before = job["downloaded"]
    old_total = job["total"]
    last_err = ""
    for url in urls:
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Referer": "https://www.bilibili.com/",
                    "Accept": "*/*",
                    "Accept-Encoding": "identity",
                    "Range": "bytes=0-",
                },
            )
            with urllib.request.urlopen(req, timeout=60, context=SSL_CONTEXT) as resp:
                length_header = resp.headers.get("Content-Length") or ""
                length = int(length_header) if length_header.isdigit() else 0
                job["total"] = old_total + length
                got = 0
                with open(dest, "wb") as fh:
                    while True:
                        chunk = resp.read(262_144)
                        if not chunk:
                            break
                        fh.write(chunk)
                        got += len(chunk)
                        job["downloaded"] = before + got
                        if length:
                            job["percent"] = int(pct_from + pct_span * min(1.0, got / length))
                if length and got != length:
                    raise UpstreamError("下载不完整：连接提前中断")
                job["downloaded"] = before + got
                job["phase"] = phase
                return got
        except Exception as exc:  # 换下一个备用地址
            last_err = str(exc) or exc.__class__.__name__
            job["downloaded"] = before
            job["total"] = old_total
            try:
                os.remove(dest)
            except OSError:
                pass
            continue
    raise UpstreamError(f"下载失败（已尝试全部备用地址）：{last_err or '未知错误'}")


def _pick_video(videos: list[dict], qn: int) -> dict:
    group = [v for v in videos if v.get("id") == qn]
    if not group:
        top = max((v.get("id") or 0) for v in videos)
        group = [v for v in videos if v.get("id") == top]
    priority = {7: 0, 12: 1, 13: 2, 14: 3}
    group.sort(key=lambda v: priority.get(v.get("codecid"), 9))
    return group[0]


def _run_job(job: dict, bvid: str, cid: int, qn: int, title: str, page: int, cookie: str) -> None:
    tmp_files: list[str] = []
    try:
        job["phase"] = "resolving"
        job["message"] = "解析播放地址…"
        data = fetch_play(bvid, cid, 127, cookie)
        dash = data.get("dash") or {}
        videos = [v for v in (dash.get("video") or []) if _track_urls(v)]
        audios = [a for a in (dash.get("audio") or []) if _track_urls(a)]
        if not videos or not audios:
            raise UpstreamError("B 站没有返回可用的 DASH 音视频流（该视频可能需要登录或充电）")

        support = {
            s.get("quality"): s
            for s in (data.get("support_formats") or [])
            if s.get("quality") is not None
        }
        mode = job["mode"]
        ffmpeg = _find_ffmpeg()

        if mode == "video":
            chosen = _pick_video(videos, qn)
            audio = max(audios, key=lambda a: a.get("bandwidth") or 0)
            qlabel = _quality_label(chosen.get("id") or 0, support)
            vfile = str(DOWNLOAD_DIR / f"{job['id']}.video.m4s")
            afile = str(DOWNLOAD_DIR / f"{job['id']}.audio.m4s")
            tmp_files += [vfile, afile]

            job["phase"] = "downloading_video"
            job["message"] = f"下载视频流（{qlabel}）…"
            job["percent"] = 0
            _download_one(job, _track_urls(chosen), vfile, "downloading_video", 0, 70)

            job["phase"] = "downloading_audio"
            job["message"] = "下载音频流…"
            job["percent"] = 70
            _download_one(job, _track_urls(audio), afile, "downloading_audio", 70, 20)

            job["phase"] = "merging"
            job["message"] = "合并音视频（ffmpeg）…"
            job["percent"] = 92
            if not ffmpeg:
                raise UpstreamError(
                    "未找到 ffmpeg，无法合并音视频。请安装 ffmpeg，或把可执行文件放到 bilibili-tool/bin/ffmpeg（详见 README）。"
                )
            out = str(DOWNLOAD_DIR / f"{job['id']}.mp4")
            _run_ffmpeg(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", vfile, "-i", afile,
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c", "copy", "-movflags", "+faststart", out,
                ]
            )
            job["file"] = out
            job["filename"] = f"{_safe_filename(title)} [{bvid}] P{page} {qlabel}.mp4"
            try:
                job["fps"] = round(_probe_fps(out), 2)
            except Exception:
                job["fps"] = None
        else:
            audio = max(audios, key=lambda a: a.get("bandwidth") or 0)
            alabel = AUDIO_NAMES.get(audio.get("id"), str(audio.get("id")))
            afile = str(DOWNLOAD_DIR / f"{job['id']}.audio.m4s")
            tmp_files.append(afile)
            job["phase"] = "downloading_audio"
            job["message"] = f"下载音频流（{alabel}）…"
            job["percent"] = 0
            _download_one(job, _track_urls(audio), afile, "downloading_audio", 0, 85)

            job["phase"] = "merging"
            job["message"] = "整理音频文件（ffmpeg）…"
            job["percent"] = 92
            codec = (audio.get("codecs") or "").lower()
            ext = ".flac" if "flac" in codec else ".m4a"
            if not ffmpeg:
                raise UpstreamError(
                    "未找到 ffmpeg，无法整理音频文件。请安装 ffmpeg，或放到 bilibili-tool/bin/ffmpeg（详见 README）。"
                )
            out = str(DOWNLOAD_DIR / f"{job['id']}{ext}")
            cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", afile, "-vn", "-c:a", "copy",
            ]
            if ext == ".m4a":
                cmd += ["-movflags", "+faststart"]
            cmd.append(out)
            _run_ffmpeg(cmd)
            job["file"] = out
            job["filename"] = f"{_safe_filename(title)} [{bvid}] P{page} 音频 {alabel}{ext}"

        job["size"] = os.path.getsize(job["file"])
        job["percent"] = 100
        job["phase"] = "done"
        job["message"] = "下载完成"
    except Exception as exc:
        job["phase"] = "error"
        job["error"] = str(exc)
        job["message"] = "下载失败"
    finally:
        for path in tmp_files:
            try:
                os.remove(path)
            except OSError:
                pass
        job["cookie"] = ""


def _find_enhance_tools() -> tuple[str | None, str | None]:
    """返回 (RIFE 可执行文件, Real-ESRGAN 可执行文件)，未安装则为 None。"""
    rife = None
    for name in ("rife-ncnn-vulkan", "rife-ncnn-vulkan.exe"):
        p = ENHANCE_DIR / "rife" / name
        if p.is_file() and os.access(p, os.X_OK) and (p.parent / RIFE_MODEL).is_dir():
            rife = str(p)
            break
    esr = None
    for name in ("realesrgan-ncnn-vulkan", "realesrgan-ncnn-vulkan.exe"):
        p = ENHANCE_DIR / "realesrgan" / name
        if p.is_file() and os.access(p, os.X_OK) and (p.parent / "models").is_dir():
            esr = str(p)
            break
    return rife, esr


def enhance_status() -> dict:
    rife, esr = _find_enhance_tools()
    missing = [n for n, ok in (("RIFE 补帧", bool(rife)), ("Real-ESRGAN 超分", bool(esr))) if not ok]
    hint = ""
    if missing:
        hint = (
            "缺少 " + "、".join(missing) + "：请在 bilibili-tool 目录运行 "
            "python3 setup_enhance.py 安装（约 480MB 下载）。"
        )
    return {
        "installed": not missing,
        "rife": bool(rife),
        "realesrgan": bool(esr),
        "missing": missing,
        "hint": hint,
    }


def _probe_fps(path: str) -> float:
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        raise UpstreamError("未找到 ffmpeg，无法处理 AI 增强")
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise UpstreamError("读取视频信息超时") from None
    text = proc.stderr.decode("utf-8", "ignore")
    m = re.search(r"(\d+(?:\.\d+)?)\s+fps", text)
    if not m:
        raise UpstreamError("无法读取视频帧率，不能进行 AI 增强")
    fps = float(m.group(1))
    if fps <= 0 or fps > 240:
        raise UpstreamError("视频帧率异常，不能进行 AI 增强")
    return fps


def _count_pngs(folder: Path) -> int:
    try:
        return sum(1 for _ in folder.glob("*.png"))
    except OSError:
        return 0


def _run_enhance_tool(
    cmd: list[str],
    cwd: Path,
    log_path: Path,
    out_dir: Path,
    total: int,
    job: dict,
    pct_start: int,
    pct_span: int,
    label: str,
) -> None:
    """运行增强工具，并按输出帧数更新任务百分比。"""
    try:
        log = open(log_path, "wb")
    except OSError as exc:
        raise UpstreamError(f"无法写入 AI 增强日志：{exc}") from None
    try:
        try:
            proc = subprocess.Popen(cmd, cwd=str(cwd), stdout=log, stderr=subprocess.STDOUT)
        except OSError as exc:
            raise UpstreamError(f"{label} 启动失败：{exc}") from None
        try:
            while proc.poll() is None:
                done = _count_pngs(out_dir)
                if total > 0:
                    pct = int(pct_start + pct_span * min(1.0, done / total))
                    if pct > job.get("percent", 0):
                        job["percent"] = pct
                time.sleep(0.4)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        ok = proc.returncode == 0
        rc = proc.returncode
    finally:
        log.close()
    if not ok:
        tail = ""
        try:
            lines = [x.strip() for x in log_path.read_text("utf-8", "ignore").splitlines() if x.strip()]
            tail = " | ".join(lines[-3:])[:300]
        except OSError:
            pass
        raise UpstreamError(f"{label} 处理失败：{tail or ('退出码 %s' % rc)}")


def _run_enhance_job(job: dict) -> None:
    work: Path | None = None
    try:
        source = job.get("sourceFile") or ""
        if not source or not os.path.isfile(source):
            raise UpstreamError("原视频文件不存在或已被清理，请重新下载后再试")
        ffmpeg = _find_ffmpeg()
        if not ffmpeg:
            raise UpstreamError("未找到 ffmpeg，无法进行 AI 增强")
        rife, esr = _find_enhance_tools()
        interpolate = bool(job.get("interpolate"))
        upscale = bool(job.get("upscale"))
        interp_factor = int(job.get("interpolateFactor") or 2)
        if interpolate and interp_factor not in (2, 4):
            raise UpstreamError("补帧倍率只支持 ×2 或 ×4")
        if interpolate and not rife:
            raise UpstreamError("未找到 RIFE 补帧工具，请运行 python3 setup_enhance.py 安装")
        if upscale and not esr:
            raise UpstreamError("未找到 Real-ESRGAN 超分工具，请运行 python3 setup_enhance.py 安装")

        fps = _probe_fps(source)
        ENHANCE_TMP_DIR.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=job["id"] + "-", dir=str(ENHANCE_TMP_DIR)))
        job["workdir"] = str(work)
        frames_in = work / "in"
        frames_in.mkdir()

        job["phase"] = "extracting"
        job["message"] = "提取视频帧…"
        job["percent"] = 2
        _run_ffmpeg(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", source, "-fps_mode", "passthrough", str(frames_in / "%08d.png"),
            ],
            timeout=2 * 3600,
        )
        total = _count_pngs(frames_in)
        if total <= 0:
            raise UpstreamError("视频中没有可处理的画面")
        job["percent"] = 10

        stage_dir = frames_in
        base = 10
        if upscale:
            out_dir = work / "upscaled"
            out_dir.mkdir()
            job["phase"] = "upscaling"
            job["message"] = f"AI 超分 ×2（Real-ESRGAN，共 {total} 帧）…"
            _run_enhance_tool(
                [
                    esr, "-i", str(stage_dir), "-o", str(out_dir),
                    "-n", "realesr-animevideov3", "-s", "2", "-f", "png",
                ],
                Path(esr).parent,
                work / "realesrgan.log",
                out_dir,
                total,
                job,
                10,
                45,
                "Real-ESRGAN 超分",
            )
            stage_dir = out_dir
            base = 55
            job["percent"] = base
            job["message"] = "AI 超分完成"

        if interpolate:
            out_dir = work / "interpolated"
            out_dir.mkdir()
            job["phase"] = "interpolating"
            job["message"] = f"AI 补帧 → {round(fps * interp_factor)}fps（RIFE，共 {total} 帧）…"
            _run_enhance_tool(
                [
                    rife, "-i", str(stage_dir), "-o", str(out_dir),
                    "-n", str(total * interp_factor),
                    "-m", str(Path(rife).parent / RIFE_MODEL),
                ],
                Path(rife).parent,
                work / "rife.log",
                out_dir,
                total * interp_factor,
                job,
                base,
                85 - base,
                "RIFE 补帧",
            )
            stage_dir = out_dir

        frames_out = _count_pngs(stage_dir)
        expected = total * (interp_factor if interpolate else 1)
        if frames_out != expected:
            raise UpstreamError(
                f"画面帧处理数量不对（应有 {expected} 帧，实际 {frames_out} 帧），请重试"
            )
        job["percent"] = 88
        job["phase"] = "encoding"
        job["message"] = "编码输出 MP4（保留原音频）…"
        out_file = str(DOWNLOAD_DIR / f"{job['id']}.mp4")
        out_fps = fps * (interp_factor if interpolate else 1)
        _run_ffmpeg(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-framerate", f"{out_fps:.6f}",
                "-i", str(stage_dir / "%08d.png"),
                "-i", source,
                "-map", "0:v:0", "-map", "1:a:0?",
                "-c:v", "libx264", "-crf", "18", "-preset", "fast", "-pix_fmt", "yuv420p",
                "-c:a", "copy", "-movflags", "+faststart", "-shortest", out_file,
            ],
            timeout=4 * 3600,
        )
        job["file"] = out_file
        if interpolate and upscale:
            tag = f"AI增强 {round(out_fps)}fps+超分"
        elif interpolate:
            tag = f"AI增强 {round(out_fps)}fps"
        else:
            tag = "AI增强 超分"
        stem = os.path.splitext(job.get("sourceName") or "video.mp4")[0] or "video"
        job["filename"] = f"{stem} · {tag}.mp4"
        job["size"] = os.path.getsize(out_file)
        job["percent"] = 100
        job["phase"] = "done"
        job["message"] = "AI 增强完成"
    except Exception as exc:  # noqa: BLE001
        job["phase"] = "error"
        job["error"] = str(exc)
        job["message"] = "AI 增强失败"
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
        job.pop("workdir", None)


def create_enhance_job(payload: dict) -> dict:
    source_id = str(payload.get("jobId") or "")
    interpolate = bool(payload.get("interpolate"))
    upscale = bool(payload.get("upscale"))
    try:
        interp_factor = int(payload.get("interpolateFactor") or 2)
    except (TypeError, ValueError):
        raise UpstreamError("补帧倍率只支持 ×2 或 ×4") from None
    if interpolate and interp_factor not in (2, 4):
        raise UpstreamError("补帧倍率只支持 ×2 或 ×4")
    if not interpolate and not upscale:
        raise UpstreamError("AI 增强至少需要选择「补帧」或「超分」中的一项")
    with _JOBS_LOCK:
        source = JOBS.get(source_id)
    if (
        not source
        or source.get("phase") != "done"
        or source.get("mode") != "video"
        or not source.get("file")
        or not os.path.isfile(source.get("file") or "")
    ):
        raise UpstreamError("请先完成原视频下载，再进行 AI 增强")
    rife, esr = _find_enhance_tools()
    missing = []
    if interpolate and not rife:
        missing.append("RIFE 补帧")
    if upscale and not esr:
        missing.append("Real-ESRGAN 超分")
    if missing:
        raise UpstreamError(
            "缺少 AI 增强工具（" + "、".join(missing) + "）。请在 bilibili-tool 目录运行 "
            "python3 setup_enhance.py 安装（约 480MB 下载）。"
        )

    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    ENHANCE_TMP_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_jobs()
    job = {
        "id": secrets.token_hex(8),
        "created": time.time(),
        "mode": "enhance",
        "phase": "queued",
        "message": "排队中…",
        "percent": 0,
        "downloaded": 0,
        "total": 0,
        "file": None,
        "filename": None,
        "error": None,
        "size": 0,
        "cookie": "",
        "sourceJobId": source_id,
        "sourceFile": source["file"],
        "sourceName": source.get("filename") or "video.mp4",
        "interpolate": interpolate,
        "interpolateFactor": interp_factor,
        "upscale": upscale,
    }
    with _JOBS_LOCK:
        JOBS[job["id"]] = job
    threading.Thread(target=_run_enhance_job, args=(job,), daemon=True).start()
    return job


def _public_job(job: dict) -> dict:
    out = {
        k: job.get(k)
        for k in ("id", "mode", "phase", "message", "percent", "downloaded", "total", "error", "filename", "size", "fps")
    }
    out["done"] = job.get("phase") == "done"
    if out["done"]:
        out["fileUrl"] = "/api/job-file?id=" + job["id"]
    return out


def create_job(payload: dict, cookie: str) -> dict:
    try:
        bvid = str(payload.get("bvid") or "")
        cid = int(payload.get("cid") or 0)
        qn = int(payload.get("qn") or 0)
        page = int(payload.get("page") or 1)
        mode = str(payload.get("mode") or "")
        title = str(payload.get("title") or "")[:200]
    except (TypeError, ValueError):
        raise UpstreamError("创建下载任务的参数不完整") from None
    if not BVID_RE.match(bvid) or cid <= 0:
        raise UpstreamError("视频参数无效，请重新查询")
    if mode not in ("video", "audio"):
        raise UpstreamError("不支持的下载类型")

    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_jobs()
    job = {
        "id": secrets.token_hex(8),
        "created": time.time(),
        "mode": mode,
        "phase": "queued",
        "message": "排队中…",
        "percent": 0,
        "downloaded": 0,
        "total": 0,
        "file": None,
        "filename": None,
        "error": None,
        "size": 0,
        "cookie": cookie,
    }
    with _JOBS_LOCK:
        JOBS[job["id"]] = job
    threading.Thread(
        target=_run_job,
        args=(job, bvid, cid, qn, title, page, cookie),
        daemon=True,
    ).start()
    return job


# --------------------------------------------------------------------------- #
# HTTP 服务
# --------------------------------------------------------------------------- #


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "BiliTool/1.0"

    def log_message(self, fmt, *args):  # 默认日志会打印路径（可能含 token），静默掉
        return

    # ---- helpers --------------------------------------------------------- #
    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host") or ""
        return origin in (f"http://{host}", f"https://{host}")

    def _cookie(self) -> str:
        raw = self.headers.get("X-Bili-Cookie") or ""
        if raw:
            raw = urllib.parse.unquote(raw)
        return normalize_cookie(raw)

    def _json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    @staticmethod
    def _q(query: dict, key: str, default: str = "") -> str:
        vals = query.get(key)
        return vals[0] if vals else default

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            raise UpstreamError("请求体无效")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise UpstreamError("请求体不是合法 JSON") from None
        if not isinstance(data, dict):
            raise UpstreamError("请求体格式不正确")
        return data

    def _serve_index(self) -> None:
        try:
            body = INDEX_FILE.read_bytes()
        except OSError:
            self._json(500, {"ok": False, "error": "找不到 index.html，请确认文件完整"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _serve_qrcode_js(self) -> None:
        try:
            body = QRCODE_JS_FILE.read_bytes()
        except OSError:
            self._json(500, {"ok": False, "error": "找不到 qrcode.min.js，请确认文件完整"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _serve_file(self, path: str, download_name: str | None = None) -> None:
        try:
            size = os.path.getsize(path)
        except OSError:
            self._json(404, {"ok": False, "error": "文件不存在或已被清理"})
            return
        start, end = 0, size - 1
        status = 200
        rng = self.headers.get("Range")
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            ok = bool(m)
            if ok:
                a, b = m.groups()
                if a == "" and b == "":
                    ok = False
                elif a == "":
                    length = int(b)
                    start = max(0, size - length)
                    end = size - 1
                else:
                    start = int(a)
                    end = int(b) if b else size - 1
                    end = min(end, size - 1)
                if start >= size or start > end:
                    ok = False
            if not ok:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download_name:
            ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", download_name) or "download"
            quoted = urllib.parse.quote(download_name, safe="")
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}",
            )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                remain = length
                while remain > 0:
                    chunk = fh.read(min(262_144, remain))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remain -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _proxy_media(self, urls: list[str], download_name: str | None) -> None:
        range_header = self.headers.get("Range")
        resp = None
        last_err = ""
        for url in urls:
            headers = {
                "User-Agent": UA,
                "Referer": "https://www.bilibili.com/",
                "Accept": "*/*",
                "Accept-Encoding": "identity",
            }
            if range_header:
                headers["Range"] = range_header
            try:
                req = urllib.request.Request(url, headers=headers)
                resp = urllib.request.urlopen(req, timeout=60, context=SSL_CONTEXT)
                break
            except Exception as exc:
                last_err = str(exc)
                resp = None
        if resp is None:
            self._json(502, {"ok": False, "error": f"上游下载失败：{last_err}"})
            return
        try:
            self.close_connection = True
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.headers.get("Content-Type") or "application/octet-stream")
            for h in ("Content-Length", "Content-Range"):
                v = resp.headers.get(h)
                if v:
                    self.send_header(h, v)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Connection", "close")
            if download_name:
                ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", download_name) or "download"
                quoted = urllib.parse.quote(download_name, safe="")
                self.send_header(
                    "Content-Disposition",
                    f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}",
                )
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            while True:
                chunk = resp.read(262_144)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            resp.close()

    # ---- routing --------------------------------------------------------- #
    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self):
        try:
            if not self._origin_ok():
                self._json(403, {"ok": False, "error": "只允许本页面发起的请求"})
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                if self.command == "POST":
                    self._json(405, {"ok": False, "error": "不支持的请求方法"})
                    return
                self._serve_index()
            elif path == "/qrcode.min.js":
                if self.command == "POST":
                    self._json(405, {"ok": False, "error": "不支持的请求方法"})
                    return
                self._serve_qrcode_js()
            elif path == "/api/info":
                if self.command == "POST":
                    self._json(405, {"ok": False, "error": "不支持的请求方法"})
                    return
                ref = resolve_input(self._q(query, "q"))
                view = simplify_view(fetch_view(ref, self._cookie()))
                self._json(200, {"ok": True, "data": view})
            elif path == "/api/play":
                if self.command == "POST":
                    self._json(405, {"ok": False, "error": "不支持的请求方法"})
                    return
                bvid = self._q(query, "bvid").strip()
                cid = self._q(query, "cid").strip()
                if not BVID_RE.match(bvid) or not cid.isdigit():
                    raise UpstreamError("视频参数无效，请重新查询")
                data = fetch_play(bvid, int(cid), 127, self._cookie())
                self._json(200, {"ok": True, "data": simplify_play(data)})
            elif path == "/api/me":
                self._json(200, {"ok": True, "data": fetch_me(self._cookie())})
            elif path == "/api/qr/generate":
                if self.command == "POST":
                    self._json(405, {"ok": False, "error": "不支持的请求方法"})
                    return
                self._json(200, {"ok": True, "data": fetch_qr_generate()})
            elif path == "/api/qr/poll":
                if self.command == "POST":
                    self._json(405, {"ok": False, "error": "不支持的请求方法"})
                    return
                key = self._q(query, "key")
                self._json(200, {"ok": True, "data": fetch_qr_poll(key)})
            elif path == "/api/enhance/status":
                if self.command == "POST":
                    self._json(405, {"ok": False, "error": "不支持的请求方法"})
                    return
                self._json(200, {"ok": True, "data": enhance_status()})
            elif path == "/api/enhance":
                if self.command != "POST":
                    self._json(405, {"ok": False, "error": "请使用 POST"})
                    return
                payload = self._read_json_body()
                job = create_enhance_job(payload)
                self._json(200, {"ok": True, "job": _public_job(job)})
            elif path == "/api/stream":
                token = self._q(query, "token")
                with _STREAMS_LOCK:
                    info = _STREAMS.get(token)
                if not info:
                    self._json(404, {"ok": False, "error": "下载链接已失效，请重新查询"})
                    return
                dl_name = None
                if self._q(query, "dl") == "1":
                    raw_name = self._q(query, "name")[:200]
                    dl_name = _safe_filename(raw_name, 120) if raw_name else None
                    if dl_name and not re.search(r"\.\w{1,5}$", dl_name):
                        dl_name += ".m4s"
                self._proxy_media(info["urls"], dl_name)
            elif path == "/api/jobs":
                if self.command != "POST":
                    self._json(405, {"ok": False, "error": "请使用 POST"})
                    return
                payload = self._read_json_body()
                job = create_job(payload, self._cookie())
                self._json(200, {"ok": True, "job": _public_job(job)})
            elif path == "/api/job":
                jid = self._q(query, "id")
                with _JOBS_LOCK:
                    job = JOBS.get(jid)
                if not job:
                    self._json(404, {"ok": False, "error": "任务不存在或已过期"})
                    return
                self._json(200, {"ok": True, "job": _public_job(job)})
            elif path == "/api/job-file":
                jid = self._q(query, "id")
                with _JOBS_LOCK:
                    job = JOBS.get(jid)
                if not job or job.get("phase") != "done" or not job.get("file"):
                    self._json(404, {"ok": False, "error": "文件还没有准备好，或任务已过期"})
                    return
                self._serve_file(job["file"], job.get("filename"))
            elif path == "/api/health":
                self._json(200, {"ok": True, "service": "bilibili-tool", "time": int(time.time())})
            else:
                self._json(404, {"ok": False, "error": "接口不存在"})
        except UpstreamError as exc:
            try:
                self._json(502, {"ok": False, "error": str(exc)})
            except (BrokenPipeError, ConnectionResetError):
                pass
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            try:
                self._json(500, {"ok": False, "error": f"服务器内部错误：{exc}"})
            except (BrokenPipeError, ConnectionResetError):
                pass


def _open_browser(url: str) -> bool:
    """打开浏览器。macOS 上系统 open URL 在本机送不到 Chrome，改用 AppleScript 显式打开。"""
    if sys.platform == "darwin" and Path("/Applications/Google Chrome.app").is_dir():
        safe_url = url.replace("\\", "\\\\").replace('"', '\\"')
        try:
            result = subprocess.run(
                ["osascript", "-e", f'tell application "Google Chrome" to open location "{safe_url}"'],
                capture_output=True,
                timeout=15,
            )
            if result.returncode == 0:
                return True
        except Exception:
            pass
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="B 站视频工具箱 · 本地后端")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("BILI_TOOL_PORT", "8787")),
        help="监听端口（默认 8787）",
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（为安全仅允许 127.0.0.1）")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()
    if args.host not in ("127.0.0.1", "localhost"):
        parser.error("为了安全，本工具只允许监听 127.0.0.1")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    ENHANCE_TMP_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_old_files()

    try:
        httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        print(f"无法在 {args.host}:{args.port} 启动：{exc}")
        print(f"如果已经有实例在运行，直接打开 http://{args.host}:{args.port}/ 即可。")
        print(f"端口可能被占用，换一个端口试试：python3 server.py --port {args.port + 1}")
        sys.exit(1)
    httpd.daemon_threads = True
    url = f"http://{args.host}:{args.port}/"
    print("B 站视频工具箱 · 本地后端已启动")
    print(f"  打开浏览器访问 → {url}")
    print("  按 Ctrl+C 停止；关闭这个终端也会停止服务")
    if not _find_ffmpeg():
        print("  ⚠️ 未找到 ffmpeg，视频/音频合并下载将不可用（详见 README）")
    if enhance_status()["installed"]:
        print("  AI 增强：RIFE 补帧 + Real-ESRGAN 超分已就绪")
    else:
        print("  提示：AI 增强工具未安装，可在 bilibili-tool 目录运行 python3 setup_enhance.py")
    if args.open:
        threading.Timer(0.5, _open_browser, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
