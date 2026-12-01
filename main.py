"""百家云回放页下载器 - 主入口

只保留一种下载方式：**直接传入百家云回放页地址**。

地址格式：
  https://xxxx.at.baijiayun.com/web/playback/index?classid=...&token=...
  &user_number=...&user_name=...

不再需要考试喵登录、课程列表、getPcRoomCode 等接口；回放地址自带
classid/token，直接从百家云接口取 PPT、白板事件、老师视频和音频。

用法：
  python main.py --url "<百家云回放页地址>"
  python main.py --url "<百家云回放页地址>" --mode ppt
  python main.py --url "<百家云回放页地址>" --mode board
  python main.py --url "<百家云回放页地址>" --mode tri
  python main.py --url "<百家云回放页地址>" --mode video

--fps 只控制板书重放帧率；三分屏成片帧率由 --video-fps 决定（默认跟随老师视频）。
"""
from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import parse_qs, unquote, urlparse

from board_renderer import BoardRenderer
from config import DOWNLOAD_DIR
from downloader import (
    download_doc_images,
    download_media,
    mux_audio,
)
from extractor import ExtractError, extract_lesson_data

MODE_ALL = "all"
MODE_PPT = "ppt"
MODE_BOARD = "board"
MODE_VIDEO = "video"
MODE_TRI = "tri"


# ─────────────────────────────────────────────────────────────
# 工具函数
# ─────────────────────────────────────────────────────────────
def _safe(name: str) -> str:
    """把标题转成合法的 Windows 文件名"""
    for ch in '<>:"/\\|?*':
        name = name.replace(ch, "_")
    return name.strip().rstrip(".") or "未命名"


def _to_seconds(value, reference: float = 0.0) -> float:
    """把播放信息里的时长统一成秒（百家云可能返回毫秒）"""
    try:
        seconds = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if seconds <= 0:
        return 0.0
    if seconds > 86400:                                  # 超过 24 小时，必是毫秒
        return seconds / 1000.0
    if reference > 0 and seconds > 10000:                # 与白板结束时间比对后再判断
        if abs(seconds / 1000.0 - reference) < abs(seconds - reference):
            return seconds / 1000.0
    return seconds


def _estimate_duration(data: dict) -> float:
    """估算课时时长（秒）"""
    playback = data.get("playbackInfo") or {}
    for key in ("duration", "timeLong", "videoLength"):
        seconds = _to_seconds(playback.get(key))
        if seconds > 0:
            return seconds

    messages = data.get("whiteboardMessages") or []
    wb_end = 0.0
    if messages:
        last_ts = max((m.get("offset_timestamp") or 0) for m in messages)
        wb_end = last_ts / 1000.0 if last_ts > 10000 else float(last_ts)

    video_info = data.get("videoInfo") or {}
    videos = video_info.get("videos") or {}
    for entries in videos.values():
        for entry in entries or []:
            seconds = _to_seconds(entry.get("duration"), wb_end)
            if seconds > 0:
                return seconds

    if wb_end > 0:
        return wb_end + 15
    return 60.0


def pick_primary_doc(docs: list[dict]) -> dict | None:
    """选出主文档（通常是 PPT，页数最多的 is_doc 文档）"""
    if not docs:
        return None
    with_pages = [d for d in docs if int(d.get("totalPages") or 0) > 0]
    candidates = [d for d in with_pages if d.get("isDoc")] or with_pages or docs
    return max(candidates, key=lambda d: int(d.get("totalPages") or 0))


# ─────────────────────────────────────────────────────────────
# 百家云回放页地址
# ─────────────────────────────────────────────────────────────
def is_bjy_playback_url(url: str) -> bool:
    parsed = urlparse(url)
    return "baijiayun.com" in parsed.netloc and "/web/playback/" in parsed.path


def parse_bjy_url(url: str) -> dict:
    """校验并解析百家云回放页地址

    Returns:
        {"web_url": 原地址, "classid": ..., "token": ..., "title": ...}
    """
    url = (url or "").strip().strip('"\'')
    url = url.replace("&amp;", "&")
    if not is_bjy_playback_url(url):
        raise ValueError(
            "只支持百家云回放页地址，例如：\n"
            "  https://xxxx.at.baijiayun.com/web/playback/index"
            "?classid=...&token=..."
        )

    parsed = urlparse(url)
    query = parse_qs(parsed.query)

    def first(*names):
        for name in names:
            value = query.get(name)
            if value:
                return value[0]
        return ""

    classid = first("classid", "room_id", "roomId")
    token = first("token")
    if not classid:
        raise ValueError("回放地址缺少 classid，无法定位课堂")
    if not token:
        raise ValueError("回放地址缺少 token，无法获取回放数据")

    # 百家云地址通常没有 name/title；有则使用，没有就用 classid 命名
    title = unquote(unquote(first("title")))
    if not title:
        name = unquote(unquote(first("name")))
        user_name = unquote(unquote(first("user_name")))
        if name and name != user_name:
            title = name
    title = title or f"百家云回放_{classid}"

    return {
        "web_url": url,
        "classid": classid,
        "token": token,
        "title": title,
    }


# ─────────────────────────────────────────────────────────────
# 单个课时
# ─────────────────────────────────────────────────────────────
def _lesson_paths(lesson_dir: str, stem: str, classid: str):
    # 保持原有输出结构：Download/{标题}/未分类/[1]--{标题}_*.mp4
    return {
        "board": os.path.join(lesson_dir, f"{stem}_板书.mp4"),
        "tri": os.path.join(lesson_dir, f"{stem}_三分屏.mp4"),
        "video": os.path.join(lesson_dir, f"{stem}_视频.mp4"),
        "ppt_dir": os.path.join(lesson_dir, f".ppt_{classid}"),
        "media_dir": os.path.join(lesson_dir, f".media_{classid}"),
    }


def _download_doc_images(docs: list[dict], ppt_root: str,
                         workers: int) -> dict:
    """下载所有文档的页面图片，返回 {doc_id: {page: path}}"""
    doc_images: dict[str, dict] = {}
    for doc in docs:
        total = int(doc.get("totalPages") or 0)
        if total <= 0:
            continue
        doc_dir = os.path.join(ppt_root, str(doc.get("id")))
        images = download_doc_images(doc, doc_dir, max_workers=workers)
        if images:
            doc_images[str(doc.get("id"))] = images
    return doc_images


def process_bjy_lesson(web_url: str, title: str, classid: str, args) -> bool:
    """处理一个百家云回放课时：PPT / 板书 / 三分屏 / 老师视频"""
    print(f"\n{'=' * 50}")
    print(f"  课时: {title}")
    print(f"{'=' * 50}")

    lesson_dir = os.path.join(DOWNLOAD_DIR, _safe(title), "未分类")
    stem = _safe(f"[1]--{title}")
    paths = _lesson_paths(lesson_dir, stem, classid)

    mode = args.mode
    need_ppt = mode in (MODE_ALL, MODE_PPT, MODE_BOARD, MODE_TRI)
    need_video = mode in (MODE_ALL, MODE_VIDEO, MODE_TRI)

    # 已经生成过的直接跳过（PPT 模式则交给图片下载器逐页跳过）
    if mode == MODE_BOARD and os.path.exists(paths["board"]):
        print("  ⏭️  板书视频已存在，跳过")
        return True
    if mode in (MODE_ALL, MODE_TRI) and os.path.exists(paths["tri"]):
        print("  ⏭️  三分屏视频已存在，跳过")
        return True
    if mode == MODE_VIDEO and os.path.exists(paths["video"]):
        print("  ⏭️  老师视频已存在，跳过")
        return True

    try:
        data = extract_lesson_data(web_url)
    except ExtractError as exc:
        print(f"  ⚠️  提取回放数据失败: {exc}")
        return False

    docs = data.get("docs") or []
    primary = pick_primary_doc(docs)
    if primary is None:
        print("  ⚠️  没有文档信息，无法下载课件")
        if not need_video:
            return False

    doc_images: dict[str, dict] = {}
    if need_ppt and docs:
        print("  下载文档图片...")
        doc_images = _download_doc_images(docs, paths["ppt_dir"], args.workers)
        if not doc_images:
            print("  ⚠️  没有下载到任何文档图片")
        if mode == MODE_PPT:
            return bool(doc_images)

    if primary is None and mode in (MODE_BOARD, MODE_TRI, MODE_ALL):
        return False

    duration = _estimate_duration(data)
    print(f"    课时时长: {duration:.1f} 秒")

    messages = data.get("whiteboardMessages") or []
    media = data.get("media") or {}

    media_paths = {"video": None, "audio": None}
    if need_video:
        print("  下载老师视频 / 音频...")
        media_paths = download_media(media, paths["media_dir"], stem="")

    if mode == MODE_VIDEO:
        video_path = media_paths.get("video")
        if not video_path:
            print("  ⚠️  没有下载到老师视频")
            return False
        return mux_audio(video_path, media_paths.get("audio"), paths["video"])

    if mode == MODE_BOARD:
        if not doc_images:
            print("  ⚠️  缺少 PPT 图片，跳过板书合成")
            return False
        if not messages:
            print("  ⚠️  没有白板事件，跳过板书合成")
            return False
        renderer = BoardRenderer(doc_images, messages, docs=docs,
                                 fps=args.fps,
                                 primary_doc_id=(primary or {}).get("id"))
        return renderer.render_video(paths["board"], duration)

    if mode in (MODE_ALL, MODE_TRI):
        if not doc_images:
            print("  ⚠️  缺少 PPT 图片，跳过三分屏合成")
            return False
        if not messages:
            print("  ⚠️  没有白板事件，跳过三分屏合成")
            return False

        video_path = media_paths.get("video")
        audio_path = media_paths.get("audio")
        renderer = BoardRenderer(doc_images, messages, docs=docs,
                                 fps=args.fps, video_fps=args.video_fps,
                                 primary_doc_id=(primary or {}).get("id"))

        if video_path:
            return renderer.render_tri(
                paths["tri"], duration,
                video_path=video_path,
                audio_path=audio_path,
                title=title,
                teacher="",
            )

        # 老师视频没下载到就退回带音频的板书视频
        print("  ⚠️  老师视频不可用，回退为板书视频")
        return renderer.render_video(paths["board"], duration,
                                     audio_path=audio_path)

    return False


# ─────────────────────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────────────────────
def parse_args():
    parser = argparse.ArgumentParser(
        description="百家云回放页下载器：PPT / 板书 / 三分屏 / 老师视频")
    parser.add_argument(
        "--url", required=True,
        help="百家云回放页地址（https://xxxx.at.baijiayun.com/web/playback/index?...）")
    parser.add_argument(
        "--mode",
        choices=[MODE_ALL, MODE_PPT, MODE_BOARD, MODE_VIDEO, MODE_TRI],
        default=MODE_ALL,
        help="all=PPT+三分屏（默认）；ppt=只下载 PPT；board=无声板书；"
             "tri=三分屏；video=老师视频+音频")
    parser.add_argument("--fps", type=int, default=3,
                        help="板书重放帧率（不是成片帧率），越高越流畅也越慢（默认 3）")
    parser.add_argument("--video-fps", type=int, default=0,
                        help="三分屏成片帧率；0=跟随老师视频原始帧率（默认 0）")
    parser.add_argument("--workers", type=int, default=5,
                        help="PPT 图片并发下载线程数（默认 5）")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.fps < 1:
        print("--fps 必须大于 0")
        return 1
    if args.video_fps < 0:
        print("--video-fps 不能为负数")
        return 1

    print("=" * 50)
    print("  百家云回放页下载器 · PPT / 板书 / 三分屏")
    print("=" * 50)

    try:
        info = parse_bjy_url(args.url)
    except ValueError as exc:
        print(f"❌ {exc}")
        return 1

    print(f"  classid = {info['classid']}")
    print(f"  title   = {info['title']}")

    ok = process_bjy_lesson(info["web_url"], info["title"],
                            info["classid"], args)
    print("\n完成!" if ok else "\n未生成文件，请查看上面的提示。")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
