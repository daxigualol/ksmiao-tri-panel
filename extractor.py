"""百家云回放数据提取器（直接走回放接口，不依赖浏览器 DOM）

输入是百家云回放页地址：
  https://xxxx.at.baijiayun.com/web/playback/index?classid=...&token=...

本模块只做 HTTP 请求：
  1. GET {bjy_host}/web/playback/getPlayInfo
       → duration / play_info（老师视频）/ audio_url
       → signal.doc.url（PPT 文档信息）/ signal.all.url（白板事件流）
  2. 下载 doc.json（文档列表、页码、图片前缀）与 all.json（全部回放消息）
  3. 统一时间戳为毫秒、doc_id 为字符串，供 PPT 下载与板书渲染使用

这样也避免了三分屏页面里 iframe / canvas 跨域读取的问题。
"""
from __future__ import annotations

import base64
import json
import time
from typing import Optional
from urllib.parse import parse_qs, quote, urljoin, urlparse

import requests

from config import BJL_HEADERS


class ExtractError(Exception):
    """回放数据无法提取"""


# 浏览器 UA 里常见的定义优先级（高清优先）
_DEFINITION_ORDER = ("superHD", "super", "high", "medium", "low", "superLow")


# ─────────────────────────────────────────────────────────────
# 百家云 bjcloudvod:// 视频地址解码
# ─────────────────────────────────────────────────────────────
_B64_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


def _b64_decode(data: str) -> bytes:
    """标准 Base64 解码，失败时返回空字节串"""
    try:
        return base64.b64decode(data, validate=False)
    except Exception:
        return b""


def decode_bjcloudvod(encoded: str) -> str:
    """解码百家云 bjcloudvod:// 加密播放地址

    与 bplayer 中的实现一致：
      1. 去掉 bjcloudvod://，把 URL-safe Base64 还原成标准 Base64；
      2. 解码后第一个字节的低 3 位作为位移种子；
      3. 从第二个字节开始，逐字符减去 (i%4)*n + i%3 + 1；
      4. 去掉得到的协议前缀，交给调用方补全 https:。
    """
    if not encoded or not encoded.startswith("bjcloudvod://"):
        return encoded or ""

    payload = encoded[len("bjcloudvod://"):].replace("-", "+").replace("_", "/")
    rem = len(payload) % 4
    if rem == 2:
        payload += "=="
    elif rem == 3:
        payload += "="

    raw = _b64_decode(payload)
    if not raw:
        return ""

    shift = raw[0] % 8
    out = []
    for idx, byte in enumerate(raw[1:]):
        out.append(chr((byte - (idx % 4 * shift + idx % 3 + 1)) % 256))
    url = "".join(out)
    return url.replace("https:", "").replace("http:", "")


def _normalize_url(url: str, default_scheme: str = "https") -> str:
    if not url:
        return ""
    if url.startswith("//"):
        return f"{default_scheme}:{url}"
    return url


def _safe_referer(web_url: str) -> str:
    """生成可放进 HTTP Header 的 Referer（Header 只能 latin-1）"""
    parsed = urlparse(web_url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/"
    return "https://www.baijiayun.com/"


def _safe_headers(headers: dict | None) -> dict:
    """把 Header 值里无法用 latin-1 表示的字符做百分号编码"""
    if not headers:
        return {}
    result = {}
    for key, value in headers.items():
        value = str(value)
        try:
            value.encode("latin-1")
        except UnicodeEncodeError:
            value = quote(value, safe=":/?&=%#[]@!$&'()*+,;=~")
        result[key] = value
    return result


# ─────────────────────────────────────────────────────────────
# HTTP 工具
# ─────────────────────────────────────────────────────────────
def _session(session: Optional[requests.Session] = None) -> requests.Session:
    if session is not None:
        return session
    s = requests.Session()
    s.headers.update(BJL_HEADERS)
    return s


def _get_json(session: requests.Session, url: str, *,
              params: dict | None = None, headers: dict | None = None,
              retries: int = 3, timeout: int = 40):
    """GET 并解析 JSON / JSONP"""
    headers = _safe_headers(headers)
    last_exc = None
    for attempt in range(retries):
        try:
            resp = session.get(url, params=params, headers=headers,
                               timeout=timeout)
            resp.raise_for_status()
            text = resp.text.strip()
            # 兼容 JSONP：callback({...})
            if text and not text.startswith(("{", "[")):
                start = text.find("(")
                end = text.rfind(")")
                if start != -1 and end > start:
                    text = text[start + 1:end].strip()
            return json.loads(text)
        except Exception as exc:                       # noqa: BLE001
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
    raise ExtractError(f"请求失败: {url} ({last_exc})")


def _first(mapping: dict, *names: str) -> str:
    for name in names:
        value = mapping.get(name)
        if isinstance(value, list) and value:
            value = value[0]
        if value not in (None, ""):
            return str(value)
    return ""


# ─────────────────────────────────────────────────────────────
# 回放信息
# ─────────────────────────────────────────────────────────────
def _parse_web_url(web_url: str) -> dict:
    """从百家云回放页 URL 中取出 classid / token / 用户信息"""
    parsed = urlparse(web_url)
    query = parse_qs(parsed.query)

    classid = _first(query, "classid", "room_id", "roomId", "roomid")
    token = _first(query, "token")
    if not classid or not token:
        raise ExtractError(
            "回放地址缺少 classid/token，可能不是百家云回放页: "
            f"{web_url[:160]}"
        )

    if not parsed.scheme or not parsed.netloc:
        raise ExtractError(f"回放地址无效: {web_url[:160]}")

    return {
        "origin": f"{parsed.scheme}://{parsed.netloc}",
        "classid": classid,
        "token": token,
        "user_name": _first(query, "user_name", "name"),
        "user_number": _first(query, "user_number", "userid", "number"),
        "sign": _first(query, "sign"),
        "access_key": _first(query, "access_key", "accessKey"),
        "session_id": _first(query, "session_id", "sessionId"),
        "play_key": _first(query, "play_key", "playKey"),
        "version": _first(query, "version") or "0.0.8",
    }


def fetch_playback_info(web_url: str, session: requests.Session | None = None) -> dict:
    """调用百家云 getPlayInfo，返回 data 字典"""
    info = _parse_web_url(web_url)
    session = _session(session)

    params = {
        "room_id": info["classid"],
        "token": info["token"],
        "user_name": info["user_name"],
        "user_number": info["user_number"],
        "render": "jsonp",
        "is_screen_record": "0",
        "use_encrypt": "0",
        "skip_encrypt": "0",
        "version": info["version"],
    }
    if info["session_id"]:
        params["session_id"] = info["session_id"]
    if info["access_key"]:
        params["access_key"] = info["access_key"]
    if info["sign"]:
        params["sign"] = info["sign"]
    if info["play_key"]:
        params["play_key"] = info["play_key"]

    headers = dict(BJL_HEADERS)
    headers["Referer"] = _safe_referer(web_url)

    url = info["origin"] + "/web/playback/getPlayInfo"
    payload = _get_json(session, url, params=params, headers=headers)
    if not isinstance(payload, dict):
        raise ExtractError("getPlayInfo 返回格式异常")

    code = payload.get("code")
    if code != 0:
        msg = payload.get("msg") or payload.get("message") or "未知错误"
        raise ExtractError(f"getPlayInfo 失败: {msg}（code={code}）")

    data = payload.get("data")
    if not isinstance(data, dict):
        raise ExtractError("getPlayInfo 缺少 data")

    if data.get("is_encrypt") or data.get("encrypt_data"):
        raise ExtractError("该回放启用了加密，暂不支持直接下载")

    return data


# ─────────────────────────────────────────────────────────────
# 文档 / 消息
# ─────────────────────────────────────────────────────────────
def _normalize_doc(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None

    doc_id = raw.get("id")
    if doc_id in (None, ""):
        return None
    doc_id = str(doc_id)

    page_info = raw.get("page_info") or {}
    page_list = raw.get("page_list") or []
    pages = [p.get("url") for p in page_list if isinstance(p, dict) and p.get("url")]

    total = page_info.get("total_pages")
    try:
        total = int(total) if total not in (None, "") else len(pages)
    except (TypeError, ValueError):
        total = len(pages)
    if total <= 0 and pages:
        total = len(pages)

    prefix = page_info.get("url_prefix") or ""
    if not pages and prefix and total > 0:
        if prefix.lower().endswith((".png", ".jpg", ".jpeg")):
            pages = [prefix]
        else:
            pages = [f"{prefix}_{i + 1}.png" for i in range(total)]

    def _int(value, default=0):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default

    first_page = page_list[0] if page_list and isinstance(page_list[0], dict) else {}
    width = _int(page_info.get("width") or first_page.get("width"))
    height = _int(page_info.get("height") or first_page.get("height"))

    return {
        "id": doc_id,
        "name": raw.get("name") or f"文档{doc_id}",
        "number": str(raw.get("number") or ""),
        "ext": raw.get("ext") or "",
        "totalPages": total,
        "urlPrefix": prefix,
        "pages": pages,
        "url": page_info.get("url") or (pages[0] if pages else ""),
        "width": width,
        "height": height,
        "isDoc": bool(page_info.get("is_doc")),
        "isH5Doc": bool(page_info.get("is_h5_doc")),
        "pptUrl": raw.get("ppt_url") or "",
        "uploadTime": raw.get("upload_time"),
        "size": raw.get("size"),
    }


def _normalize_docs(doc_data) -> list[dict]:
    if isinstance(doc_data, dict):
        raw_list = doc_data.get("doc_list") or doc_data.get("docs") or []
    elif isinstance(doc_data, list):
        raw_list = doc_data
    else:
        raw_list = []

    docs: list[dict] = []
    for raw in raw_list:
        doc = _normalize_doc(raw)
        if doc:
            docs.append(doc)

    # 按 id 去重，保留信息更全的一条
    result: dict[str, dict] = {}
    for doc in docs:
        old = result.get(doc["id"])
        if old is None or doc["totalPages"] > old["totalPages"]:
            result[doc["id"]] = doc
    return list(result.values())


def _docs_from_messages(messages: list[dict]) -> list[dict]:
    """doc.json 缺失时，从 doc_add / doc_all_res / wb 消息里提取文档"""
    raw_docs: list[dict] = []
    for msg in messages:
        mt = msg.get("message_type")
        if mt == "doc_add" and isinstance(msg.get("doc"), dict):
            raw_docs.append(msg["doc"])
        elif mt == "doc_all_res":
            raw_docs.extend(msg.get("doc_list") or [])
        elif mt == "wb" and isinstance(msg.get("doc"), dict):
            raw_docs.append(msg["doc"])

    docs: dict[str, dict] = {}
    for raw in raw_docs:
        doc = _normalize_doc(raw)
        if not doc:
            continue
        old = docs.get(doc["id"])
        if old is None or doc["totalPages"] > old["totalPages"]:
            docs[doc["id"]] = doc
    return list(docs.values())


def _normalize_messages(all_data) -> list[dict]:
    if isinstance(all_data, dict):
        raw_list = all_data.get("messages") or all_data.get("list") or []
    elif isinstance(all_data, list):
        raw_list = all_data
    else:
        raw_list = []

    messages: list[dict] = []
    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        msg = dict(raw)

        # 统一成毫秒：原始 all.json 里 offset_timestamp 是“秒”，
        # offset_timestamp_ms 才是毫秒；播放器运行时会把前者覆盖成后者。
        ts = msg.get("offset_timestamp_ms")
        if ts is None:
            raw_ts = msg.get("offset_timestamp")
            try:
                raw_ts = float(raw_ts or 0)
            except (TypeError, ValueError):
                raw_ts = 0.0
            # 大于 1e5 的值基本可以确定已经是毫秒
            ts = raw_ts if abs(raw_ts) > 1e5 else raw_ts * 1000.0
        try:
            msg["offset_timestamp"] = int(round(float(ts)))
        except (TypeError, ValueError):
            msg["offset_timestamp"] = 0

        if msg.get("doc_id") is not None:
            msg["doc_id"] = str(msg["doc_id"])
        if msg.get("page") is not None:
            try:
                msg["page"] = int(msg["page"])
            except (TypeError, ValueError):
                pass

        messages.append(msg)
    return messages


def _fetch_signal(session: requests.Session, web_url: str,
                  data: dict) -> tuple[list[dict], list[dict]]:
    """下载 signal/doc.json 与 signal/all.json"""
    signal = data.get("signal") or {}
    if not isinstance(signal, dict) or not signal:
        return [], []

    headers = dict(BJL_HEADERS)
    headers["Referer"] = _safe_referer(web_url)

    def _load(key: str):
        item = signal.get(key) or {}
        if isinstance(item, str):
            url = item
        elif isinstance(item, dict):
            url = item.get("url") or ""
        else:
            url = ""
        if not url:
            return None
        return _get_json(session, urljoin(web_url, url), headers=headers,
                         timeout=90)

    doc_data = _load("doc")
    all_data = _load("all")

    messages = _normalize_messages(all_data or [])
    docs = _normalize_docs(doc_data or []) if doc_data else []
    if not docs:
        docs = _docs_from_messages(messages)
    return docs, messages


# ─────────────────────────────────────────────────────────────
# 视频 / 音频
# ─────────────────────────────────────────────────────────────
def _media_info(data: dict) -> dict:
    duration = 0.0
    try:
        duration = float(data.get("duration") or 0)
    except (TypeError, ValueError):
        pass

    videos: dict[str, list[dict]] = {}
    for definition, info in (data.get("play_info") or {}).items():
        if not isinstance(info, dict):
            continue
        entries = []
        for cdn in info.get("cdn_list") or []:
            if not isinstance(cdn, dict):
                continue
            raw_url = cdn.get("enc_url") or cdn.get("url") or ""
            url = decode_bjcloudvod(raw_url)
            url = _normalize_url(url)
            if not url:
                continue
            entries.append({
                "url": url,
                "cdn": cdn.get("cdn") or "",
                "width": cdn.get("width") or 0,
                "height": cdn.get("height") or 0,
                "duration": info.get("duration") or duration,
                "size": cdn.get("size") or info.get("size") or 0,
                "format": data.get("format") or "mp4",
            })
        if entries:
            videos[definition] = entries

    audio_url = _normalize_url(data.get("audio_url") or "")
    return {
        "duration": duration,
        "videos": videos,
        "audioUrl": audio_url,
        "audioSize": data.get("audio_size") or 0,
        "videoId": data.get("video_id"),
        "definition": data.get("definition") or [],
        "format": data.get("format") or "mp4",
    }


def pick_best_video(media: dict) -> dict | None:
    """按清晰度挑选一个视频 CDN"""
    videos = media.get("videos") or {}
    for definition in _DEFINITION_ORDER:
        entries = videos.get(definition) or []
        if entries:
            # 优先非 -bak 的 CDN
            entries = sorted(entries, key=lambda e: "-bak" in e.get("url", ""))
            return entries[0]
    # 没匹配到就取第一个
    for entries in videos.values():
        if entries:
            return entries[0]
    return None


# ─────────────────────────────────────────────────────────────
# 主入口
# ─────────────────────────────────────────────────────────────
def extract_lesson_data(web_url: str,
                        session: requests.Session | None = None) -> dict:
    """提取一个课时的 PPT 文档、白板事件、视频/音频地址

    Args:
        web_url: 百家云回放页地址（含 classid/token）
        session: 复用请求会话（可选）

    Returns:
        {
          "playbackUrl": str,
          "docs": [{id,totalPages,urlPrefix,pages,...}],
          "whiteboardMessages": [{message_type,offset_timestamp,doc_id,page,...}],
          "videoInfo": {"videos": {...}},     # 兼容旧 main.py
          "playbackInfo": {"duration": 秒},
          "media": {"videos": {...}, "audioUrl": ...},
        }
    """
    if not web_url:
        raise ExtractError("没有回放地址")

    print("  获取百家云回放信息...")
    session = _session(session)
    data = fetch_playback_info(web_url, session=session)

    print("  下载白板事件 / PPT 文档信息...")
    docs, messages = _fetch_signal(session, web_url, data)
    media = _media_info(data)

    result = {
        "playbackUrl": web_url,
        "docs": docs,
        "whiteboardMessages": messages,
        "videoInfo": {
            "videos": media["videos"],
            "duration": media["duration"],
            "videoId": media.get("videoId"),
        },
        "playbackInfo": {
            "duration": media["duration"],
            "format": media.get("format"),
        },
        "media": media,
    }
    _print_stats(result)
    return result


def _print_stats(result: dict):
    print("  提取结果:")
    docs = result.get("docs") or []
    for doc in docs:
        tag = "PPT" if doc.get("isDoc") else "白板"
        print(f"    {tag} [{doc['id']}] {doc.get('name', '')} "
              f"- {doc.get('totalPages', 0)} 页")
    if not docs:
        print("    ⚠️ 没有文档信息")

    messages = result.get("whiteboardMessages") or []
    print(f"    回放事件: {len(messages)} 条")
    if messages:
        types: dict[str, int] = {}
        for msg in messages:
            mt = msg.get("message_type", "?")
            types[mt] = types.get(mt, 0) + 1
        for mt, count in sorted(types.items(), key=lambda kv: -kv[1])[:8]:
            print(f"      {mt}: {count}")

    media = result.get("media") or {}
    duration = media.get("duration") or 0
    print(f"    视频时长: {duration:.1f} 秒")
    videos = media.get("videos") or {}
    if videos:
        parts = []
        for definition, entries in videos.items():
            first = entries[0]
            parts.append(f"{definition} {first.get('width')}x{first.get('height')}")
        print(f"    视频清晰度: {', '.join(parts)}")
    if media.get("audioUrl"):
        print("    音频: 有")


if __name__ == "__main__":
    import sys

    url = sys.argv[1] if len(sys.argv) > 1 else ""
    if not url:
        print("用法: python extractor.py <百家云回放地址>")
        raise SystemExit(1)
    extract_lesson_data(url)
