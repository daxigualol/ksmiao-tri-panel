"""下载缓存：连接「下载」与「合成」两个阶段

下载阶段把提取到的课时元数据（docs / 白板事件 / 时长 / 视频音频信息）写到
`Download/{标题}/未分类/.lesson_{classid}.json`，PPT 图片落到 `.ppt_*` 目录、
老师视频与音频落到 `.media_*` 目录。

合成阶段只读这些本地文件，不再访问网络：

  - 可以先把所有课时下载完，再离线批量合成；
  - 回放 token 过期后，仍能合成已经下载好的课时；
  - 合成失败（例如换 --fps 重试）不需要重新下载。

本模块只做本地文件读写，不碰网络。
"""
from __future__ import annotations

import json
import os

MANIFEST_VERSION = 1

# PPT 页面图片可能出现的扩展名（下载器固定写 .png，这里放宽是为了兼容手工替换）
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")


def manifest_path(lesson_dir: str, classid: str) -> str:
    """下载缓存的固定位置：课时目录下的隐藏 json"""
    return os.path.join(lesson_dir, f".lesson_{classid}.json")


def save_manifest(path: str, data: dict) -> bool:
    """原子写入下载缓存（先写 .tmp 再替换，避免写一半留下坏文件）"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, path)
        return True
    except OSError as exc:
        print(f"  ⚠️  写入下载缓存失败: {exc}")
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return False


def load_manifest(path: str) -> dict | None:
    """读取下载缓存；不存在或损坏时返回 None"""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"  ⚠️  读取下载缓存失败: {exc}")
        return None
    if not isinstance(data, dict) or "docs" not in data:
        print("  ⚠️  下载缓存格式不正确")
        return None
    return data


def scan_doc_images(ppt_root: str) -> dict[str, dict[int, str]]:
    """扫描本地 PPT 图片，返回 {doc_id: {页码(0 起): 路径}}

    以磁盘为准（而不是下载缓存里的记录），这样断点续传、手工补页都能生效。
    """
    result: dict[str, dict[int, str]] = {}
    if not os.path.isdir(ppt_root):
        return result

    for name in sorted(os.listdir(ppt_root)):
        doc_dir = os.path.join(ppt_root, name)
        if not os.path.isdir(doc_dir):
            continue
        pages: dict[int, str] = {}
        for filename in sorted(os.listdir(doc_dir)):
            stem, ext = os.path.splitext(filename)
            if ext.lower() not in _IMAGE_EXTS or not stem.isdigit():
                continue
            path = os.path.join(doc_dir, filename)
            try:
                if os.path.getsize(path) <= 0:
                    continue
            except OSError:
                continue
            pages[int(stem)] = path
        if pages:
            result[name] = pages
    return result


def find_media_files(media_dir: str) -> dict:
    """扫描本地老师视频 / 课程音频，返回 {"video": path|None, "audio": path|None}"""
    result = {"video": None, "audio": None}
    if not os.path.isdir(media_dir):
        return result

    for filename in sorted(os.listdir(media_dir)):
        path = os.path.join(media_dir, filename)
        if not os.path.isfile(path):
            continue
        lower = filename.lower()
        try:
            if os.path.getsize(path) <= 0:
                continue
        except OSError:
            continue
        # 跳过 .part / .ffmpeg.log 等中间文件（它们不以 video./audio. 开头）
        if lower.startswith("video.") and result["video"] is None:
            result["video"] = path
        elif lower.startswith("audio.") and result["audio"] is None:
            result["audio"] = path
    return result
