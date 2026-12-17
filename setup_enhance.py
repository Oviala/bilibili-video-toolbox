#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安装 B 站视频工具箱的 AI 增强工具（仅支持 macOS）。

会下载并解压到 bilibili-tool/bin/enhance/：
  * RIFE (rife-ncnn-vulkan)       — AI 补帧，按原片帧率选择目标帧率（如 30fps 源可选 60fps / 120fps）
  * Real-ESRGAN (ncnn-vulkan)     — AI 超分，分辨率 ×2

用法:
    python3 setup_enhance.py
    python3 setup_enhance.py --force
"""

from __future__ import annotations

import argparse
import os
import shutil
import ssl
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENHANCE_DIR = BASE_DIR / "bin" / "enhance"

TOOLS = [
    {
        "key": "rife",
        "label": "RIFE 补帧",
        "url": "https://github.com/nihui/rife-ncnn-vulkan/releases/download/20221029/rife-ncnn-vulkan-20221029-macos.zip",
        "expected": 436537917,
        "marker": "rife-ncnn-vulkan",
        "target": ENHANCE_DIR / "rife",
    },
    {
        "key": "realesrgan",
        "label": "Real-ESRGAN 超分",
        "url": "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesrgan-ncnn-vulkan-20220424-macos.zip",
        "expected": 51817124,
        "marker": "realesrgan-ncnn-vulkan",
        "target": ENHANCE_DIR / "realesrgan",
    },
]


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    for cafile in ("/etc/ssl/cert.pem", "/usr/local/etc/openssl/cert.pem"):
        if os.path.exists(cafile):
            try:
                return ssl.create_default_context(cafile=cafile)
            except Exception:
                pass
    return ssl.create_default_context()


def _download(url: str, dest: Path, expected: int) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "bilibili-tool-setup/1.0"})
    total = expected
    got = 0
    print(f"  下载 {url}")
    with urllib.request.urlopen(req, timeout=60, context=_ssl_context()) as resp, open(dest, "wb") as fh:
        header = resp.headers.get("Content-Length") or ""
        if header.isdigit():
            total = int(header)
        while True:
            chunk = resp.read(262144)
            if not chunk:
                break
            fh.write(chunk)
            got += len(chunk)
            if total:
                print(
                    f"\r  {got / 1048576:.1f} / {total / 1048576:.1f} MB  "
                    f"({got * 100 // total}%)",
                    end="",
                    flush=True,
                )
    if total:
        print()
    if got < 1_000_000:
        raise RuntimeError(f"下载的文件太小（{got} 字节），可能下载失败了")


def _install(tool: dict, force: bool) -> bool:
    target: Path = tool["target"]
    marker: str = tool["marker"]
    if (target / marker).is_file() and not force:
        print(f"✓ {tool['label']} 已安装：{target}")
        return True
    print(f"\n安装 {tool['label']} …")
    with tempfile.TemporaryDirectory(prefix="bili-enhance-setup-") as tmp:
        tmp_path = Path(tmp)
        archive = tmp_path / "download.zip"
        _download(tool["url"], archive, tool["expected"])
        extract_dir = tmp_path / "extract"
        extract_dir.mkdir()
        print("  解压 …")
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(extract_dir)
        found = None
        for p in extract_dir.rglob(marker):
            if p.is_file():
                found = p
                break
        if not found:
            raise RuntimeError(f"压缩包里找不到 {marker}")
        src = found.parent
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(target))
        for name in (marker, marker + ".exe"):
            exe = target / name
            if exe.is_file():
                os.chmod(exe, 0o755)
        if not (target / marker).is_file():
            raise RuntimeError("安装后找不到可执行文件，请重试")
    print(f"✓ {tool['label']} 安装完成")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="安装 B 站视频工具箱的 AI 增强工具")
    parser.add_argument("--force", action="store_true", help="重新下载并覆盖已安装的工具")
    args = parser.parse_args()
    if sys.platform != "darwin":
        print("这个自动安装脚本目前仅支持 macOS。")
        print("其他系统请从下面的项目 Releases 下载对应的可执行文件，放到 bin/enhance/：")
        print("  https://github.com/nihui/rife-ncnn-vulkan/releases")
        print("  https://github.com/xinntao/Real-ESRGAN/releases")
        return 2
    print("B 站视频工具箱 · AI 增强工具安装")
    print(f"安装位置：{ENHANCE_DIR}")
    print("（RIFE 补帧 + Real-ESRGAN 超分，共约 470MB 下载、530MB 磁盘）")
    try:
        for tool in TOOLS:
            _install(tool, args.force)
    except Exception as exc:  # noqa: BLE001
        print(f"\n安装失败：{exc}")
        print("可以重试；如果网络不稳，建议稍后再运行一次。")
        return 1
    print("\n✅ AI 增强工具已就绪。")
    print("请重新启动 B 站视频工具箱（终端里 Ctrl+C 后重新运行 start.command），")
    print("然后下载视频 → 页面上的「AI 增强」→ 开始增强。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
