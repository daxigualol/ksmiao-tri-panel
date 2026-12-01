"""资源下载器

  - PPT 页面图片：并发下载，支持断点续传
  - 老师视频 / 课程音频：流式下载、Range 续传、进度显示
  - 视频 + 音频：调用 ffmpeg 合并
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import requests
from PIL import Image

from config import CDN_HEADERS, FFMPEG_PATH
from extractor import pick_best_video

# 常见图片文件头，用于拒绝服务器返回的错误页/JSON
_IMAGE_MAGIC = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",          # JPEG
    b"GIF87a",
    b"GIF89a",
    b"BM",                    # BMP
    b"RIFF",                  # WebP
)


def _looks_like_image(data: bytes) -> bool:
    return any(data.startswith(magic) for magic in _IMAGE_MAGIC)


def _image_size(data: bytes) -> tuple[int, int]:
    try:
        with Image.open(BytesIO(data)) as img:
            return img.size
    except Exception:
        return 0, 0


# ─────────────────────────────────────────────────────────────
# PPT 图片
# ─────────────────────────────────────────────────────────────
def _page_urls(doc: dict, page: int) -> list[str]:
    """一页图片的候选地址（page 从 0 开始）"""
    urls: list[str] = []
    pages = doc.get("pages") or []
    if page < len(pages) and pages[page]:
        urls.append(pages[page])

    prefix = doc.get("urlPrefix") or ""
    if prefix:
        if prefix.lower().endswith((".png", ".jpg", ".jpeg")):
            urls.append(prefix)
        else:
            urls.append(f"{prefix}_{page + 1}.png")

    # 去重且保持顺序
    seen = set()
    result = []
    for url in urls:
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


def download_doc_images(doc: dict, save_dir: str,
                        max_workers: int = 5, retries: int = 3) -> dict:
    """并发下载一个文档的所有页面图片

    Args:
        doc: extractor 返回的文档字典（totalPages / pages / urlPrefix / width）
        save_dir: 保存目录
        max_workers: 并发线程数
        retries: 单页重试次数

    Returns:
        {页码(0 起): 图片路径}
    """
    total_pages = int(doc.get("totalPages") or 0)
    if total_pages <= 0:
        return {}

    os.makedirs(save_dir, exist_ok=True)
    results: dict[int, str] = {}
    expected_width = int(doc.get("width") or 0)

    def _download_one(page: int):
        img_path = os.path.join(save_dir, f"{page}.png")

        # 断点续传：已存在的非空文件直接复用
        if os.path.isfile(img_path) and os.path.getsize(img_path) > 0:
            return page, img_path

        candidates = _page_urls(doc, page)
        if not candidates:
            return page, None

        best_fallback = None
        for url in candidates:
            for attempt in range(retries):
                try:
                    resp = requests.get(url, headers=CDN_HEADERS, timeout=45)
                    resp.raise_for_status()
                    data = resp.content
                    if not _looks_like_image(data):
                        raise ValueError("响应不是图片")

                    width, _ = _image_size(data)
                    # 正常文档页图片应该接近 PPT 原始尺寸；
                    # 如果拿到的是缩略图，先保留，继续尝试下一个候选地址。
                    if expected_width > 0 and width < expected_width * 0.5:
                        best_fallback = (data, img_path)
                        raise ValueError(f"图片尺寸偏小: {width}px")

                    tmp_path = img_path + ".tmp"
                    with open(tmp_path, "wb") as f:
                        f.write(data)
                    os.replace(tmp_path, img_path)
                    return page, img_path
                except Exception:
                    if attempt + 1 < retries:
                        time.sleep(1.0 * (attempt + 1))

        if best_fallback:
            data, path = best_fallback
            tmp_path = path + ".tmp"
            with open(tmp_path, "wb") as f:
                f.write(data)
            os.replace(tmp_path, path)
            return page, path
        return page, None

    workers = max(1, min(max_workers, total_pages))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for page, path in pool.map(_download_one, range(total_pages)):
            if path:
                results[page] = path

    failed = total_pages - len(results)
    print(f"  文档 [{doc.get('id')}] 图片: {len(results)}/{total_pages} 页"
          + (f"，失败 {failed} 页" if failed else ""))
    return results


def download_ppt_images(url_prefix: str, total_pages: int, save_dir: str,
                        max_workers: int = 5, retries: int = 3) -> dict:
    """兼容旧接口：按 urlPrefix + 页码下载 PPT 图片"""
    doc = {
        "id": "ppt",
        "totalPages": int(total_pages),
        "urlPrefix": url_prefix,
        "pages": [],
        "width": 0,
    }
    return download_doc_images(doc, save_dir, max_workers=max_workers,
                               retries=retries)


# ─────────────────────────────────────────────────────────────
# 视频 / 音频
# ─────────────────────────────────────────────────────────────
def _human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.1f}{unit}"
        num /= 1024
    return f"{num:.1f}GB"


def download_file(url: str, path: str, *, desc: str = "",
                  retries: int = 3, timeout: int = 60) -> bool:
    """流式下载文件，支持 .part 断点续传与进度显示"""
    if not url:
        return False
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        print(f"  ⏭️  {desc or os.path.basename(path)} 已存在")
        return True

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    part_path = path + ".part"

    for attempt in range(retries):
        start = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
        headers = dict(CDN_HEADERS)
        if start > 0:
            headers["Range"] = f"bytes={start}-"

        try:
            with requests.get(url, headers=headers, stream=True,
                              timeout=(15, timeout)) as resp:
                if resp.status_code == 416:
                    # .part 已经完整或越界，从头再来
                    if os.path.isfile(part_path):
                        os.remove(part_path)
                    start = 0
                    raise requests.HTTPError("Range 越界，重新下载")

                resp.raise_for_status()
                if resp.status_code == 200:
                    start = 0

                content_length = int(resp.headers.get("Content-Length") or 0)
                total = start + content_length if content_length else 0
                mode = "ab" if start > 0 else "wb"

                downloaded = start
                last_report = 0.0
                with open(part_path, mode) as fh:
                    for chunk in resp.iter_content(chunk_size=1024 * 256):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        downloaded += len(chunk)
                        now = time.time()
                        if now - last_report >= 1.0:
                            last_report = now
                            if total:
                                pct = downloaded / total * 100
                                print(f"\r  {desc}: {pct:5.1f}% "
                                      f"{_human_size(downloaded)}/"
                                      f"{_human_size(total)}", end="")
                            else:
                                print(f"\r  {desc}: {_human_size(downloaded)}",
                                      end="")

                if total and downloaded < total:
                    raise IOError(f"下载不完整: {downloaded}/{total}")

                os.replace(part_path, path)
                print(f"\r  ✅ {desc or os.path.basename(path)}: "
                      f"{_human_size(os.path.getsize(path))}" + " " * 20)
                return True

        except Exception as exc:                      # noqa: BLE001
            print(f"\r  ⚠️  {desc} 下载失败 ({attempt + 1}/{retries}): "
                  f"{str(exc)[:120]}" + " " * 20)
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))

    return False


def download_media(media: dict, save_dir: str, stem: str) -> dict:
    """下载老师视频与音频

    Returns:
        {"video": path|None, "audio": path|None}
    """
    os.makedirs(save_dir, exist_ok=True)
    result = {"video": None, "audio": None}

    video = pick_best_video(media)
    video_name = f"{stem}_视频.mp4" if stem else "video.mp4"
    audio_name = f"{stem}_音频.mp3" if stem else "audio.mp3"
    if video:
        video_path = os.path.join(save_dir, video_name)
        # 先试最佳 CDN，失败再依次试其它清晰度/CDN
        candidates = [video]
        for entries in (media.get("videos") or {}).values():
            for entry in entries:
                if entry.get("url") != video.get("url"):
                    candidates.append(entry)
        for idx, entry in enumerate(candidates):
            if idx > 0:
                # 换 CDN 时丢弃上一个 CDN 留下的半截文件，避免拼接损坏
                part = video_path + ".part"
                if os.path.isfile(part):
                    try:
                        os.remove(part)
                    except OSError:
                        pass
            if download_file(entry["url"], video_path,
                             desc=os.path.basename(video_path)):
                result["video"] = video_path
                break
        else:
            print("  ⚠️  视频下载失败")
    else:
        print("  ⚠️  没有可用的视频地址")

    audio_url = media.get("audioUrl") or ""
    if audio_url:
        audio_path = os.path.join(save_dir, audio_name)
        if download_file(audio_url, audio_path,
                         desc=os.path.basename(audio_path)):
            result["audio"] = audio_path
    else:
        print("  ⚠️  没有音频地址")

    return result


# ─────────────────────────────────────────────────────────────
# ffmpeg 合并
# ─────────────────────────────────────────────────────────────
def mux_audio(video_path: str, audio_path: str, output_path: str) -> bool:
    """把课程音频合并进视频（视频流直接复制）"""
    if not video_path or not os.path.isfile(video_path):
        return False
    if os.path.isfile(output_path) and os.path.getsize(output_path) > 0:
        print(f"  ⏭️  {os.path.basename(output_path)} 已存在")
        return True
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    if not audio_path or not os.path.isfile(audio_path):
        shutil.copyfile(video_path, output_path)
        return True

    cmd = [
        FFMPEG_PATH, "-y",
        "-i", video_path,
        "-i", audio_path,
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "copy",
        "-c:a", "aac",
        "-b:a", "128k",
        "-shortest",
        output_path,
    ]
    log_path = output_path + ".ffmpeg.log"
    with open(log_path, "w", encoding="utf-8", errors="replace") as log:
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                              stderr=log, check=False)
    if proc.returncode != 0:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            err = f.read(800)
        print(f"  ❌ 音视频合并失败: {err.strip()[:300]}")
        return False

    try:
        os.remove(log_path)
    except OSError:
        pass
    print(f"  ✅ 已合并音频: {os.path.basename(output_path)} "
          f"({_human_size(os.path.getsize(output_path))})")
    return True
