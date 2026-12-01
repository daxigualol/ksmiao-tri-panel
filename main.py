"""百家云回放页下载器 - 主入口

把「下载」和「合成」拆成两个可以单独执行的阶段：

  --step download   只下载：PPT 图片、老师视频 / 音频、白板事件缓存
  --step compose    只合成：读本地缓存出片，完全不联网
  --step all        先下载再合成（默认，等同旧行为）

--mode 决定要处理什么（ppt / board / tri / video / all），
--step 决定只跑下载、只跑合成，还是两段都跑。

地址格式：
  https://xxxx.at.baijiayun.com/web/playback/index?classid=...&token=...
  &user_number=...&user_name=...

下载阶段会把提取到的 docs / 白板事件 / 时长写到
`Download/{标题}/未分类/.lesson_{classid}.json`，合成阶段只读本地文件，
所以先把课下载好，之后 token 过期也能继续合成。

用法：
  python main.py --url "<回放地址>"                        # 下载 + 合成三分屏
  python main.py --url "<回放地址>" --step download         # 只下载（默认 all 模式素材）
  python main.py --url "<回放地址>" --step compose          # 只合成（离线）
  python main.py --url "<回放地址>" --step compose --mode board
  python main.py --url "<回放地址>" --mode ppt             # 只要 PPT 图片

--fps 只控制板书重放帧率；三分屏成片帧率由 --video-fps 决定（默认跟随老师视频）。
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlparse

from board_renderer import BoardRenderer
from config import DOWNLOAD_DIR
from downloader import (
    download_doc_images,
    download_media,
    mux_audio,
)
from extractor import ExtractError, extract_lesson_data
from lesson_store import (
    MANIFEST_VERSION,
    find_media_files,
    load_manifest,
    manifest_path,
    save_manifest,
    scan_doc_images,
)

MODE_ALL = "all"
MODE_PPT = "ppt"
MODE_BOARD = "board"
MODE_VIDEO = "video"
MODE_TRI = "tri"

STEP_ALL = "all"
STEP_DOWNLOAD = "download"
STEP_COMPOSE = "compose"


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


def _manifest_duration(manifest: dict) -> float:
    """从下载缓存里取课时时长；缺失时用白板事件兜底"""
    try:
        duration = float(manifest.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration > 0:
        return duration

    messages = manifest.get("whiteboardMessages") or []
    try:
        last_ms = max(float(m.get("offset_timestamp") or 0) for m in messages)
    except (TypeError, ValueError):
        last_ms = 0.0
    if last_ms > 0:
        return last_ms / 1000.0 + 15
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
# 本地路径 / 阶段判断
# ─────────────────────────────────────────────────────────────
def _lesson_paths(lesson_dir: str, stem: str, classid: str) -> dict:
    # 保持原有输出结构：Download/{标题}/未分类/[1]--{标题}_*.mp4
    return {
        "board": os.path.join(lesson_dir, f"{stem}_板书.mp4"),
        "tri": os.path.join(lesson_dir, f"{stem}_三分屏.mp4"),
        "video": os.path.join(lesson_dir, f"{stem}_视频.mp4"),
        "ppt_dir": os.path.join(lesson_dir, f".ppt_{classid}"),
        "media_dir": os.path.join(lesson_dir, f".media_{classid}"),
        "manifest": manifest_path(lesson_dir, classid),
    }


def _lesson_context(title: str, classid: str) -> tuple[str, dict]:
    """标题 + 课堂 id → (课时目录, 各类产物路径)"""
    lesson_dir = os.path.join(DOWNLOAD_DIR, _safe(title), "未分类")
    stem = _safe(f"[1]--{title}")
    return lesson_dir, _lesson_paths(lesson_dir, stem, classid)


def _mode_needs(mode: str) -> tuple[bool, bool]:
    """当前模式需要哪些素材：(是否需要 PPT 图片, 是否需要老师视频/音频)"""
    need_images = mode in (MODE_ALL, MODE_PPT, MODE_BOARD, MODE_TRI)
    need_media = mode in (MODE_ALL, MODE_VIDEO, MODE_TRI)
    return need_images, need_media


def _output_path(mode: str, paths: dict) -> str | None:
    """当前模式最终要产出的成片"""
    return {
        MODE_BOARD: paths["board"],
        MODE_VIDEO: paths["video"],
        MODE_TRI: paths["tri"],
        MODE_ALL: paths["tri"],
    }.get(mode)


def _skip_existing(mode: str, paths: dict) -> bool:
    """成片已经存在就直接跳过（想重新生成先删掉对应文件）"""
    output = _output_path(mode, paths)
    if output and os.path.isfile(output) and os.path.getsize(output) > 0:
        print(f"  ⏭️  {os.path.basename(output)} 已存在，跳过")
        return True
    return False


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


# ─────────────────────────────────────────────────────────────
# 下载阶段：只把素材落到本地
# ─────────────────────────────────────────────────────────────
def download_lesson(web_url: str, title: str, classid: str, args) -> dict | None:
    """下载阶段：PPT 图片 + 老师视频/音频 + 下载缓存

    不负责出片。返回下载缓存字典，失败返回 None。
    """
    _, paths = _lesson_context(title, classid)
    need_images, need_media = _mode_needs(args.mode)

    print("\n  ⬇️  下载阶段")
    need_parts = []
    if need_images:
        need_parts.append("PPT 图片")
    if need_media:
        need_parts.append("老师视频 / 音频")
    print(f"    素材: {' + '.join(need_parts) or '仅白板事件缓存'}")

    try:
        data = extract_lesson_data(web_url)
    except ExtractError as exc:
        print(f"  ⚠️  提取回放数据失败: {exc}")
        return None

    docs = data.get("docs") or []
    primary = pick_primary_doc(docs)
    if need_images and primary is None:
        print("  ⚠️  没有文档信息，无法下载课件")
        if not need_media:
            return None

    doc_images: dict[str, dict] = {}
    if need_images:
        if docs:
            print("  下载文档图片...")
            doc_images = _download_doc_images(docs, paths["ppt_dir"], args.workers)
            if not doc_images:
                print("  ⚠️  没有下载到任何文档图片")
        else:
            print("  ⚠️  没有文档信息，跳过 PPT 图片下载")

    media_paths = {"video": None, "audio": None}
    if need_media:
        print("  下载老师视频 / 音频...")
        media_paths = download_media(data.get("media") or {},
                                     paths["media_dir"], stem="")

    duration = _estimate_duration(data)
    print(f"    课时时长: {duration:.1f} 秒")

    manifest = {
        "version": MANIFEST_VERSION,
        "savedAt": datetime.now().isoformat(timespec="seconds"),
        "webUrl": web_url,
        "classid": classid,
        "title": title,
        "duration": duration,
        # 合成阶段需要的全部数据；视频/音频 URL 只是记录，合成时不再使用
        "docs": docs,
        "whiteboardMessages": data.get("whiteboardMessages") or [],
        "media": data.get("media") or {},
        "downloaded": {
            "docImages": sum(len(pages) for pages in doc_images.values()),
            "video": bool(media_paths.get("video")),
            "audio": bool(media_paths.get("audio")),
        },
    }
    if not save_manifest(paths["manifest"], manifest):
        return None

    print(f"  ✅ 下载缓存: {os.path.basename(paths['manifest'])}")
    return manifest


# ─────────────────────────────────────────────────────────────
# 合成阶段：只读本地文件，不联网
# ─────────────────────────────────────────────────────────────
def compose_lesson(paths: dict, title: str, args) -> bool:
    """合成阶段：读本地下载缓存 + 素材出片

    不发起任何网络请求，所以回放地址的 token 过期也能用。
    """
    mode = args.mode
    need_images, need_media = _mode_needs(mode)
    manifest_file = paths["manifest"]

    print("\n  🎬 合成阶段（离线）")
    manifest = load_manifest(manifest_file)
    if manifest is None:
        print(f"  ⚠️  找不到下载缓存: {os.path.basename(manifest_file)}")
        print("     请先执行下载阶段：--step download")
        return False

    docs = manifest.get("docs") or []
    messages = manifest.get("whiteboardMessages") or []
    duration = _manifest_duration(manifest)
    title = manifest.get("title") or title
    primary = pick_primary_doc(docs)

    doc_images: dict[str, dict] = {}
    if need_images:
        doc_images = scan_doc_images(paths["ppt_dir"])
        if not doc_images:
            print("  ⚠️  本地没有 PPT 图片，无法合成")
            print("     请先执行下载阶段：--step download")
            return False
        page_count = sum(len(pages) for pages in doc_images.values())
        print(f"    本地 PPT 图片: {page_count} 页")
        if primary is None:
            most_id = max(doc_images, key=lambda k: len(doc_images[k]))
            primary = {
                "id": most_id,
                "totalPages": len(doc_images[most_id]),
            }
        if mode == MODE_PPT:
            print("  ✅ PPT 图片已就绪（--step compose 对 PPT 无需出片）")
            return True

    if primary is None and mode in (MODE_BOARD, MODE_TRI, MODE_ALL):
        print("  ⚠️  下载缓存里没有文档信息，无法合成板书")
        return False
    if mode in (MODE_BOARD, MODE_TRI, MODE_ALL) and not messages:
        print("  ⚠️  下载缓存里没有白板事件，无法合成板书")
        return False

    print(f"    课时时长: {duration:.1f} 秒")

    media_paths = {"video": None, "audio": None}
    if need_media:
        media_paths = find_media_files(paths["media_dir"])

    if mode == MODE_VIDEO:
        video_path = media_paths.get("video")
        if not video_path:
            print("  ⚠️  本地没有老师视频")
            print("     请先执行下载阶段：--step download --mode video")
            return False
        if not media_paths.get("audio"):
            print("  ⚠️  本地没有课程音频，直接使用老师视频原声")
        return mux_audio(video_path, media_paths.get("audio"), paths["video"])

    if mode == MODE_BOARD:
        renderer = BoardRenderer(doc_images, messages, docs=docs,
                                 fps=args.fps,
                                 primary_doc_id=(primary or {}).get("id"))
        return renderer.render_video(paths["board"], duration)

    # all / tri
    video_path = media_paths.get("video")
    audio_path = media_paths.get("audio")
    if need_media and not video_path:
        print("  ⚠️  本地没有老师视频，三分屏回退为板书视频")
        print("     需要老师画面请先 --step download --mode tri")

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

    return renderer.render_video(paths["board"], duration,
                                 audio_path=audio_path)


# ─────────────────────────────────────────────────────────────
# 单个课时：按 --step 串起下载 / 合成
# ─────────────────────────────────────────────────────────────
def process_bjy_lesson(web_url: str, title: str, classid: str, args) -> bool:
    """处理一个百家云回放课时

    --step all       下载 + 合成（成片已存在时直接跳过）
    --step download  只下载素材，写出下载缓存
    --step compose   只用本地缓存合成
    """
    print(f"\n{'=' * 50}")
    print(f"  课时: {title}")
    print(f"{'=' * 50}")

    _, paths = _lesson_context(title, classid)

    # 合成类步骤先看成片是否已存在，避免重复下载 / 重复渲染
    if args.step in (STEP_ALL, STEP_COMPOSE) and _skip_existing(args.mode, paths):
        return True

    if args.step in (STEP_ALL, STEP_DOWNLOAD):
        manifest = download_lesson(web_url, title, classid, args)
        if manifest is None:
            return False
        if args.step == STEP_DOWNLOAD:
            print("\n  ✅ 下载完成。合成时执行："
                  "--step compose（可配 --mode tri/board/video）")
            return True

    return compose_lesson(paths, title, args)


# ─────────────────────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────────────────────
def parse_args():
    parser = argparse.ArgumentParser(
        description="百家云回放页下载器：下载与合成可分开执行")
    parser.add_argument(
        "--url", required=True,
        help="百家云回放页地址（https://xxxx.at.baijiayun.com/web/playback/index?...）")
    parser.add_argument(
        "--step",
        choices=[STEP_ALL, STEP_DOWNLOAD, STEP_COMPOSE],
        default=STEP_ALL,
        help="all=先下载再合成（默认）；download=只下载素材到本地；"
             "compose=只合成（读本地缓存，不联网）")
    parser.add_argument(
        "--mode",
        choices=[MODE_ALL, MODE_PPT, MODE_BOARD, MODE_VIDEO, MODE_TRI],
        default=MODE_ALL,
        help="all=PPT+三分屏（默认）；ppt=只处理 PPT 图片；board=无声板书；"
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
    print(f"  阶段: {args.step}    模式: {args.mode}")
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
