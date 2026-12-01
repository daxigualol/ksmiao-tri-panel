"""板书 / 三分屏视频渲染器

把百家云白板事件流叠加到 PPT 页面上，逐帧渲染成 MP4。

白板事件来自 signal/all.json（runtime.whiteboardMessages 同源），每条带
message_type / page / doc_id / offset_timestamp（统一为毫秒）。
手写笔迹的坐标使用 encodeType=2 的自定义 Base64 编码：每 4 个字符编码
一个点，4 个 6bit 值拼成 24bit，高 12bit 是 x、低 12bit 是 y，再除以
4095 归一化到 0~1。

支持：
  - 多个文档（PPT 文档 + 纯白板 doc 0），按 doc_id/page 切换背景；
  - shape_add / shape_append 的增量笔迹（append 追加点数）；
  - 无声板书视频（render_video）；
  - 三分屏视频（render_tri）：左侧 PPT+板书，右侧老师视频 + 信息栏，
    并可直接挂载课程音频。
"""
from __future__ import annotations

import bisect
import io
import json
import os
import re
import subprocess
import sys
from collections import OrderedDict
from typing import Iterator, Optional

from PIL import Image, ImageDraw, ImageFont

from config import FFMPEG_PATH

_B64_MAP = {c: i for i, c in enumerate(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}


def decode_doodle_points(points_str: str):
    """解码百家云 encodeType=2 编码的手写坐标，返回 [(x, y), ...]（0~1）"""
    coords = []
    for i in range(0, len(points_str) - 3, 4):
        values = [_B64_MAP.get(points_str[i + j]) for j in range(4)]
        if any(v is None for v in values):
            continue
        bits = (values[0] << 18) | (values[1] << 12) | (values[2] << 6) | values[3]
        coords.append((((bits >> 12) & 0xFFF) / 4095.0,
                       (bits & 0xFFF) / 4095.0))
    return coords


def _safe_color(value, default="#000000"):
    """把前端颜色值转成 PIL 可用的颜色"""
    if not value:
        return default
    value = str(value).strip()
    m = re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", value)
    if m:
        return tuple(int(m.group(i)) for i in (1, 2, 3))
    return value


def _try_remove(path: str):
    try:
        os.remove(path)
    except OSError:
        pass


def _fmt_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _ffmpeg_log_tail(path: str, limit: int = 800) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()[-limit:]
    except OSError:
        return ""


class BoardRenderer:
    """板书 / 三分屏视频渲染器"""

    def __init__(self, doc_images, whiteboard_messages: list,
                 docs: list | None = None,
                 output_width: int = 1920, output_height: int = 1080,
                 fps: int = 3, primary_doc_id: str | None = None):
        """
        Args:
            doc_images: {doc_id: {页码(0起): 图片路径}}；
                        也兼容旧格式 {页码: 图片路径}
            whiteboard_messages: 白板事件列表
            docs: 文档元数据（可选，用于知道每份文档的总页数）
            output_width / output_height: 输出分辨率
            fps: 帧率
            primary_doc_id: 主文档（PPT）的 id
        """
        self.width = output_width
        self.height = output_height
        self.fps = max(1, int(fps))
        self.docs = {str(d.get("id")): d for d in (docs or [])}
        self.doc_images = self._normalize_doc_images(doc_images, primary_doc_id)
        self.primary_doc_id = (str(primary_doc_id) if primary_doc_id is not None
                               else self._guess_primary_doc())
        if self.primary_doc_id not in self.doc_images:
            self.primary_doc_id = next(iter(self.doc_images), "0")

        self.messages = sorted(
            whiteboard_messages,
            key=lambda m: m.get("offset_timestamp", 0),
        )

        self._bg_cache: "OrderedDict[tuple, tuple[Image.Image, tuple]]" = OrderedDict()
        self._font_cache: dict[int, ImageFont.FreeTypeFont] = {}

        self._parse_messages()
        self._timeline_ts = [ts for ts, _, _, _ in self.timeline]
        self._initial_doc, self._initial_page = self._guess_initial_state()

    # ── 初始化工具 ────────────────────────────────────────────
    @staticmethod
    def _normalize_doc_images(doc_images, primary_doc_id=None):
        """统一成 {doc_id: {page: path}}"""
        if not doc_images:
            return {}
        values = list(doc_images.values())
        # 旧格式 {page: path}
        if all(isinstance(v, str) for v in values):
            doc_id = str(primary_doc_id) if primary_doc_id is not None else "0"
            return {doc_id: {int(k): v for k, v in doc_images.items()}}
        # 新格式 {doc_id: {page: path}}
        result = {}
        for doc_id, pages in doc_images.items():
            if isinstance(pages, dict):
                result[str(doc_id)] = {int(k): v for k, v in pages.items()}
        return result

    def _guess_primary_doc(self) -> str:
        """主文档：图片最多、页数最多的那个（通常是 PPT）"""
        best_id, best_count = "0", -1
        for doc_id, pages in self.doc_images.items():
            count = len(pages)
            meta = self.docs.get(doc_id) or {}
            count = max(count, int(meta.get("totalPages") or 0))
            if count > best_count:
                best_id, best_count = doc_id, count
        return best_id

    def _guess_initial_state(self) -> tuple[str, int]:
        for ts, doc_id, page, _ in self.timeline:
            if ts <= 0:
                return doc_id, page
        if self.timeline:
            return self.timeline[0][1], self.timeline[0][2]
        return self.primary_doc_id, 0

    # ── 事件解析 ──────────────────────────────────────────────
    def _parse_messages(self):
        """按时间顺序重建白板状态，得到
        [(时间戳, 当前 doc_id, 当前页, 该时刻可见的形状列表)]
        """
        self.timeline = []
        shapes: dict[tuple, dict] = {}
        order: list[tuple] = []

        current_doc = self.primary_doc_id
        current_page = 0

        def snapshot():
            return [
                shapes[key] for key in order
                if key in shapes
                and shapes[key].get("_doc") == current_doc
                and shapes[key].get("_page") == current_page
            ]

        def shape_key(doc_id: str, shape: dict):
            number = shape.get("number") or shape.get("id") or ""
            return doc_id, str(number)

        for msg in self.messages:
            mt = msg.get("message_type")
            ts = msg.get("offset_timestamp", 0)
            doc_id = str(msg.get("doc_id") or current_doc)
            page = msg.get("page")
            page = current_page if page is None else int(page)

            if mt == "page_change":
                current_doc, current_page = doc_id, page
                self.timeline.append((ts, current_doc, current_page, snapshot()))
                continue

            if mt in ("shape_add", "shape_append"):
                shape = msg.get("shape") or {}
                if not isinstance(shape, dict) or not shape:
                    continue
                key = shape_key(doc_id, shape)
                existing = shapes.get(key)

                if mt == "shape_append" and existing is not None:
                    # append 是增量点，拼接到已有笔迹上
                    shape = dict(existing)
                    chunk = (msg.get("shape") or {}).get("points") or ""
                    shape["points"] = (existing.get("points") or "") + chunk
                    for k, v in (msg.get("shape") or {}).items():
                        if k != "points":
                            shape[k] = v
                # shape_add 是抬笔时的完整笔迹，直接替换掉之前的增量版本
                shape["_doc"] = doc_id
                shape["_page"] = page
                self._pre_parse_points(shape)
                if existing is None:
                    order.append(key)
                shapes[key] = shape
                self.timeline.append((ts, current_doc, current_page, snapshot()))

            elif mt == "shape_update":
                changed = False
                for upd in msg.get("shape_list") or []:
                    if not isinstance(upd, dict):
                        continue
                    key = shape_key(doc_id, upd)
                    existing = shapes.get(key)
                    if existing is None:
                        continue
                    existing.update(upd)
                    existing["_doc"] = doc_id
                    existing["_page"] = page
                    self._pre_parse_points(existing)
                    changed = True
                if changed:
                    self.timeline.append((ts, current_doc, current_page,
                                          snapshot()))

            elif mt == "shape_del":
                changed = False
                numbers = set()
                for item in msg.get("shape_list") or []:
                    if isinstance(item, dict):
                        number = item.get("number") or item.get("id")
                    else:
                        number = item
                    if number not in (None, ""):
                        numbers.add(str(number))
                if numbers:
                    for key in list(shapes.keys()):
                        if key[1] in numbers:
                            del shapes[key]
                            changed = True
                else:
                    names = set(msg.get("shape_name") or [])
                    if names:
                        for key, shape in list(shapes.items()):
                            if shape.get("name") in names:
                                del shapes[key]
                                changed = True
                if changed:
                    self.timeline.append((ts, current_doc, current_page,
                                          snapshot()))

    def _pre_parse_points(self, shape: dict):
        """预解析坐标点（归一化 0~1），避免每帧重复解码"""
        points_str = shape.get("points") or ""
        if not points_str:
            shape["_norm_points"] = []
            return
        try:
            if shape.get("encodeType") == 2:
                shape["_norm_points"] = decode_doodle_points(points_str)
            else:
                points = json.loads(points_str)
                shape["_norm_points"] = [
                    (float(p.get("x", 0)), float(p.get("y", 0)))
                    for p in points
                ]
        except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
            shape["_norm_points"] = []

    # ── 背景 / 字体 ──────────────────────────────────────────
    def _load_background(self, doc_id: str, page: int):
        """加载一页背景，返回 (整帧背景图, 内容区域 rect)"""
        key = (doc_id, page)
        cached = self._bg_cache.get(key)
        if cached is not None:
            self._bg_cache.move_to_end(key)
            return cached

        pages = self.doc_images.get(doc_id) or {}
        path = pages.get(page)
        if (not path or not os.path.exists(path)) and pages:
            # 纯白板文档只有一页，页码对不上时回退到第 0 页
            path = pages.get(0)

        canvas = Image.new("RGB", (self.width, self.height), "white")
        rect = (0, 0, self.width, self.height)

        if path and os.path.exists(path):
            try:
                img = Image.open(path).convert("RGB")
                scale = min(self.width / img.width, self.height / img.height)
                new_w = max(1, int(img.width * scale))
                new_h = max(1, int(img.height * scale))
                x0 = (self.width - new_w) // 2
                y0 = (self.height - new_h) // 2
                canvas.paste(img.resize((new_w, new_h), Image.LANCZOS), (x0, y0))
                rect = (x0, y0, new_w, new_h)
                img.close()
            except Exception:
                pass

        self._bg_cache[key] = (canvas, rect)
        while len(self._bg_cache) > 6:
            self._bg_cache.popitem(last=False)
        return canvas, rect

    def _get_font(self, font_size: int) -> ImageFont.FreeTypeFont:
        font_size = max(10, int(font_size))
        if font_size not in self._font_cache:
            font = None
            candidates = (
                "C:/Windows/Fonts/msyh.ttc",
                "C:/Windows/Fonts/msyhbd.ttc",
                "C:/Windows/Fonts/simhei.ttf",
                "msyh.ttc",
                "simhei.ttf",
            )
            for name in candidates:
                try:
                    font = ImageFont.truetype(name, font_size)
                    break
                except (OSError, IOError):
                    continue
            self._font_cache[font_size] = font or ImageFont.load_default()
        return self._font_cache[font_size]

    # ── 绘制 ──────────────────────────────────────────────────
    def _draw_shape(self, draw: ImageDraw.Draw, shape: dict, rect: tuple):
        x0, y0, width, height = rect
        name = shape.get("name", "")

        if name == "Text":
            text = shape.get("text", "")
            if not text:
                return
            try:
                x = x0 + float(shape.get("x", 0)) * width
                y = y0 + float(shape.get("y", 0)) * height
                font_size = max(12, int(float(shape.get("fontSize", "0.02")) * height))
            except (TypeError, ValueError):
                return
            draw.text((x, y), text, font=self._get_font(font_size),
                      fill=_safe_color(shape.get("fillStyle"), "#000000"))
            return

        points = shape.get("_norm_points") or []
        if not points:
            return

        color = _safe_color(shape.get("strokeStyle") or shape.get("fillStyle"),
                            "#000000")
        try:
            line_width = max(1, int(float(shape.get("lineWidth", 2)) * width / 500))
        except (TypeError, ValueError):
            line_width = 2

        mapped = [(x0 + x * width, y0 + y * height) for x, y in points]
        if len(mapped) == 1:
            x, y = mapped[0]
            r = line_width // 2 + 1
            draw.ellipse([x - r, y - r, x + r, y + r], fill=color)
        else:
            try:
                draw.line(mapped, fill=color, width=line_width, joint="curve")
            except TypeError:
                draw.line(mapped, fill=color, width=line_width)

    # ── 帧状态 ────────────────────────────────────────────────
    def _find_state(self, timestamp_ms: int):
        idx = bisect.bisect_right(self._timeline_ts, timestamp_ms) - 1
        if idx < 0:
            return self._initial_doc, self._initial_page, []
        _, doc_id, page, shapes = self.timeline[idx]
        return doc_id, page, shapes

    def _compose_frame(self, timestamp_ms: int) -> Image.Image:
        doc_id, page, shapes = self._find_state(timestamp_ms)
        background, rect = self._load_background(doc_id, page)
        frame = background.copy()
        draw = ImageDraw.Draw(frame)
        for shape in shapes:
            self._draw_shape(draw, shape, rect)
        return frame

    # ── 视频编码 ──────────────────────────────────────────────
    def _start_encoder(self, output_path: str, audio_path: str | None,
                       input_format: str, input_size: str | None = None):
        """启动 ffmpeg 编码进程，stdin 接收帧"""
        cmd = [
            FFMPEG_PATH, "-y",
            "-f", input_format,
        ]
        if input_format == "rawvideo":
            cmd += ["-r", str(self.fps), "-pix_fmt", "rgb24"]
            if input_size:
                cmd += ["-s", input_size]
        else:
            cmd += ["-framerate", str(self.fps)]
        cmd += ["-i", "-"]

        if audio_path and os.path.isfile(audio_path):
            cmd += ["-i", audio_path]

        cmd += [
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "27",
            "-tune", "fastdecode",
            "-pix_fmt", "yuv420p",
            "-r", str(self.fps),
        ]
        if audio_path and os.path.isfile(audio_path):
            cmd += ["-c:a", "aac", "-b:a", "128k", "-shortest"]
        cmd += ["-movflags", "+faststart", output_path]

        log_path = output_path + ".ffmpeg.log"
        log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=log_fh)
        return proc, log_fh, log_path

    def _finish_encoder(self, proc, log_fh, log_path: str,
                        output_path: str) -> bool:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        proc.wait()
        try:
            log_fh.close()
        except Exception:
            pass

        if proc.returncode != 0:
            print(f"\n  ❌ 合成失败: {_ffmpeg_log_tail(log_path)}")
            _try_remove(output_path)
            return False

        _try_remove(log_path)
        size = os.path.getsize(output_path)
        print(f"\n  ✅ 视频完成: {os.path.basename(output_path)} "
              f"({size / 1024 / 1024:.1f}MB)")
        return True

    def _print_progress(self, i: int, total: int, extra: str = ""):
        if i % self.fps == 0 or i == total - 1:
            pct = (i + 1) / total * 100
            done = (i + 1) // self.fps
            bar_len = 30
            filled = int(bar_len * pct / 100)
            bar = "█" * filled + "░" * (bar_len - filled)
            sys.stdout.write(f"\r  [{bar}] {pct:5.1f}%  "
                             f"{done}s{extra}")
            sys.stdout.flush()

    # ── 无声板书视频 ──────────────────────────────────────────
    def render_video(self, output_path: str, duration_sec: float,
                     audio_path: str | None = None) -> bool:
        """逐帧渲染板书视频；audio_path 存在时自动挂载音频"""
        if os.path.exists(output_path):
            size = os.path.getsize(output_path)
            if size > 0:
                print(f"  ⏭️  已存在 ({size / 1024 / 1024:.1f}MB): "
                      f"{os.path.basename(output_path)}")
                return True

        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
        duration_sec = max(1.0, float(duration_sec))
        total_frames = max(1, int(duration_sec * self.fps))
        frame_interval = 1000.0 / self.fps
        print(f"  渲染板书视频: {total_frames} 帧, {self.fps}fps, "
              f"{duration_sec:.1f} 秒"
              + (", 含音频" if audio_path else ""))

        proc = None
        log_fh = None
        log_path = output_path + ".ffmpeg.log"
        try:
            proc, log_fh, log_path = self._start_encoder(
                output_path, audio_path, "image2pipe")

            last_state = None
            last_jpeg = None
            cached_count = 0

            for i in range(total_frames):
                frame = self._compose_frame(int(i * frame_interval))
                state = self._state_key(int(i * frame_interval))

                if state == last_state and last_jpeg is not None:
                    proc.stdin.write(last_jpeg)
                    cached_count += 1
                else:
                    buf = io.BytesIO()
                    frame.save(buf, format="JPEG", quality=78,
                               optimize=False, progressive=False)
                    last_jpeg = buf.getvalue()
                    proc.stdin.write(last_jpeg)
                    last_state = state

                self._print_progress(i, total_frames, f" 缓存{cached_count}")

            return self._finish_encoder(proc, log_fh, log_path, output_path)
        except Exception as exc:                      # noqa: BLE001
            print(f"\n  ❌ 合成失败: {exc}")
            if proc and proc.poll() is None:
                proc.kill()
            if log_fh and not log_fh.closed:
                log_fh.close()
            return False

    def _state_key(self, timestamp_ms: int):
        doc_id, page, shapes = self._find_state(timestamp_ms)
        return doc_id, page, id(shapes)

    # ── 三分屏视频 ────────────────────────────────────────────
    def _iter_video_frames(self, video_path: str, width: int, height: int,
                           total: int) -> Iterator[Optional[Image.Image]]:
        """按输出帧率读取老师视频帧，返回 RGB 图片；视频不足时补最后一帧"""
        if not video_path or not os.path.isfile(video_path):
            for _ in range(total):
                yield None
            return

        cmd = [
            FFMPEG_PATH, "-v", "error",
            "-i", video_path,
            "-vf", (f"fps={self.fps},"
                    f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"),
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL)
        frame_size = width * height * 3
        last = None
        try:
            assert proc.stdout is not None
            for _ in range(total):
                data = proc.stdout.read(frame_size)
                if len(data) < frame_size:
                    yield last
                    continue
                last = Image.frombytes("RGB", (width, height), data)
                yield last
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                proc.kill()

    def render_tri(self, output_path: str, duration_sec: float,
                   video_path: str | None = None,
                   audio_path: str | None = None,
                   title: str = "", teacher: str = "") -> bool:
        """合成三分屏：左侧 PPT+板书，右侧老师视频 + 信息栏"""
        if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
            print(f"  ⏭️  已存在: {os.path.basename(output_path)}")
            return True

        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
        duration_sec = max(1.0, float(duration_sec))
        total_frames = max(1, int(duration_sec * self.fps))
        frame_interval = 1000.0 / self.fps

        right_w = int(self.width * 0.25)
        left_w = self.width - right_w
        left_h = int(left_w * 9 / 16)
        left_y = (self.height - left_h) // 2
        video_w = right_w
        video_h = int(video_w * 9 / 16)
        info_y = video_h
        info_h = self.height - info_y

        print(f"  渲染三分屏视频: {total_frames} 帧, {self.fps}fps, "
              f"{duration_sec:.1f} 秒"
              + (", 含音频" if audio_path else ""))
        print(f"    布局: 左 {left_w}x{left_h} 板书 | 右 {right_w}px "
              f"视频 {video_w}x{video_h} + 信息栏")

        proc = None
        log_fh = None
        log_path = output_path + ".ffmpeg.log"
        try:
            proc, log_fh, log_path = self._start_encoder(
                output_path, audio_path, "rawvideo",
                input_size=f"{self.width}x{self.height}")

            board_cache_key = None
            board_cache_img = None
            video_iter = self._iter_video_frames(video_path, video_w, video_h,
                                                  total_frames)

            for i in range(total_frames):
                ts = int(i * frame_interval)
                doc_id, page, shapes = self._find_state(ts)
                key = (doc_id, page, id(shapes))

                if key != board_cache_key:
                    board = self._compose_frame(ts).resize(
                        (left_w, left_h), Image.LANCZOS)
                    board_cache_key, board_cache_img = key, board

                frame = Image.new("RGB", (self.width, self.height), "#14161a")
                frame.paste(board_cache_img, (0, left_y))

                video_frame = next(video_iter)
                if video_frame is not None:
                    frame.paste(video_frame, (left_w, 0))
                else:
                    draw = ImageDraw.Draw(frame)
                    draw.rectangle([left_w, 0, self.width - 1, video_h - 1],
                                   fill="#000000")
                    draw.text((left_w + 24, video_h // 2 - 12), "老师视频",
                              font=self._get_font(24), fill="#888888")

                self._draw_info_panel(frame, info_y, info_h, right_w,
                                      doc_id, page, ts, title, teacher)

                proc.stdin.write(frame.tobytes())
                self._print_progress(i, total_frames)

            return self._finish_encoder(proc, log_fh, log_path, output_path)
        except Exception as exc:                      # noqa: BLE001
            print(f"\n  ❌ 三分屏合成失败: {exc}")
            if proc and proc.poll() is None:
                proc.kill()
            if log_fh and not log_fh.closed:
                log_fh.close()
            return False

    def _draw_info_panel(self, frame: Image.Image, y0: int, height: int,
                         panel_w: int, doc_id: str, page: int, ts_ms: int,
                         title: str, teacher: str):
        draw = ImageDraw.Draw(frame)
        x0 = self.width - panel_w

        # 分隔线
        draw.line([(x0 - 1, 0), (x0 - 1, self.height)], fill="#2a2e36", width=2)
        draw.rectangle([x0, y0, self.width - 1, self.height - 1],
                       fill="#1b1e24")

        pad = 24
        cursor = y0 + 22
        font_title = self._get_font(26)
        font_small = self._get_font(20)
        font_tiny = self._get_font(17)

        # 标题自动换行
        max_chars = max(8, (panel_w - pad * 2) // 26)
        text = (title or "课程回放").strip()
        for line in [text[i:i + max_chars] for i in range(0, len(text), max_chars)][:4]:
            draw.text((x0 + pad, cursor), line, font=font_title, fill="#f2f4f8")
            cursor += 34

        cursor += 8
        if teacher:
            draw.text((x0 + pad, cursor), f"主讲：{teacher}",
                      font=font_small, fill="#aab3c2")
            cursor += 30

        total_pages = 0
        meta = self.docs.get(str(doc_id)) or {}
        try:
            total_pages = int(meta.get("totalPages") or 0)
        except (TypeError, ValueError):
            total_pages = 0
        if total_pages:
            draw.text((x0 + pad, cursor), f"第 {page + 1} / {total_pages} 页",
                      font=font_small, fill="#8f9bad")
            cursor += 30

        draw.text((x0 + pad, cursor), f"进度：{_fmt_time(ts_ms / 1000)}",
                  font=font_small, fill="#8f9bad")

        # 底部进度条
        bar_y = self.height - 34
        bar_x0, bar_x1 = x0 + pad, self.width - pad
        draw.rectangle([bar_x0, bar_y, bar_x1, bar_y + 6], fill="#2d323c")
        ratio = 0.0
        if self._timeline_ts:
            total_ms = max(1, self._timeline_ts[-1])
            ratio = min(1.0, max(0.0, ts_ms / total_ms))
        draw.rectangle([bar_x0, bar_y,
                        bar_x0 + int((bar_x1 - bar_x0) * ratio), bar_y + 6],
                       fill="#4a9afc")

        draw.text((x0 + pad, self.height - 24), "考试喵 · 课程回放",
                  font=font_tiny, fill="#5d6675")
