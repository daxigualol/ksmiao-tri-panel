"""百家云回放页下载器 - 配置文件

只保留一种数据来源：**百家云回放页地址**
  https://xxxx.at.baijiayun.com/web/playback/index?classid=...&token=...

功能：
  1. PPT 课件下载：并发下载所有 PPT 页面图片
  2. 板书视频合成：白板手写事件 + PPT 页面 → MP4
  3. 三分屏视频：老师视频 + PPT/板书 + 信息栏 → 带声音的 MP4
  4. 老师视频下载：原始视频 + 课程音频合并

数据接口：
  GET {bjy_host}/web/playback/getPlayInfo?room_id=&token=&...
    → data.duration / data.play_info / data.audio_url
    → data.signal.{doc,all}.url → doc.json / all.json
"""
import os
import shutil

# === 目录配置 ===
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "Download")


def _find_ffmpeg() -> str:
    """定位 ffmpeg：环境变量 → 仓库自带 → 系统 PATH"""
    env_path = os.environ.get("FFMPEG_PATH", "")
    if env_path and os.path.isfile(env_path):
        return env_path

    bundled = os.path.join(os.path.dirname(BASE_DIR), "Source", "ffmpeg.exe")
    if os.path.isfile(bundled):
        return bundled

    return shutil.which("ffmpeg") or "ffmpeg"


FFMPEG_PATH = _find_ffmpeg()

# === 请求头 ===
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36")

# 图片 CDN / 视频 CDN 请求头
CDN_HEADERS = {
    "User-Agent": _UA,
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Referer": "https://www.baijiayun.com/",
}

# 百家云回放页请求头（getPlayInfo / signal）
BJL_HEADERS = {
    "User-Agent": _UA,
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://www.baijiayun.com/",
}
