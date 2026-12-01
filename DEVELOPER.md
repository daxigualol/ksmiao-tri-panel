# TriPanel 开发者文档

面向要改代码 / 排查问题的人。用户使用说明见 [README.md](README.md)。

## 1. 模块与调用链

```
main.py            # 入口：解析地址 → 按 --step 走下载 / 合成
├── config.py      # 路径、ffmpeg 定位、请求头
├── extractor.py   # getPlayInfo + signal/doc.json + signal/all.json → 统一的 docs / messages
├── downloader.py  # PPT 图片、老师视频、MP3 音频下载；纯音频合并
├── lesson_store.py  # 下载缓存（.lesson_*.json）读写、本地 PPT 图片/视频音频扫描
└── board_renderer.py  # 白板事件重放 + 三分屏合成
```

下载和合成拆成两个阶段，由 `--step` 选择：

| `--step` | 走哪段代码 |
|----------|-----------|
| `all`（默认） | `download_lesson()` → `compose_lesson()` |
| `download` | 只走 `download_lesson()` |
| `compose` | 只走 `compose_lesson()`，不发任何网络请求 |

`main.process_bjy_lesson()` 负责编排，两个阶段之间的契约是下载缓存
`Download/{标题}/未分类/.lesson_{classid}.json`：

```
download_lesson(url, title, classid, args)
    extract_lesson_data(url)          → docs / whiteboardMessages / media / duration
    download_doc_images()             → .ppt_{classid}/{doc_id}/{page}.png
    download_media()                  → .media_{classid}/video.mp4 + audio.mp3
    save_manifest(.lesson_{classid}.json)
        {version, savedAt, webUrl, classid, title, duration,
         docs, whiteboardMessages, media, downloaded}

compose_lesson(paths, title, args)
    load_manifest()                   → docs / whiteboardMessages / duration（离线）
    scan_doc_images(.ppt_{classid})   → 以磁盘为准，断点续传/手工补页都能生效
    find_media_files(.media_{classid})→ video.* / audio.*
    BoardRenderer(...).render_tri / render_video / mux_audio
```

合成阶段不读 `media` 里的 URL（token 会过期），素材一律从磁盘扫描；所以
「先下载全部课时、再批量离线合成」和「token 过期后继续合成」都成立。

`--mode` 决定要处理什么：`_mode_needs()` 给出 `(是否需要 PPT 图片, 是否需要视频音频)`，
下载阶段只下当前模式需要的素材（例如 `--mode board` 不下老师视频）。
成片已存在时 `all` / `compose` 都会在 `_skip_existing()` 里直接跳过。

## 2. 数据来源

### 回放信息 `GET {origin}/web/playback/getPlayInfo`

参数：`room_id`、`token`、`user_name`、`user_number`、`render=jsonp`、
`is_screen_record=0`、`use_encrypt=0`、`skip_encrypt=0`、`version`（默认 `0.0.8`），
地址里带 `session_id / access_key / sign / play_key` 时一并透传。

返回里用到：

| 字段 | 用途 |
|------|------|
| `duration` | 课时时长（秒） |
| `play_info.{清晰度}.cdn_list[]` | 老师视频 CDN 列表（`enc_url` 加密地址） |
| `audio_url` | 课程音频 MP3 |
| `signal.doc.url` / `signal.all.url` | 文档信息 / 白板事件流 |
| `is_encrypt` | 加密回放直接报错退出 |

`render=jsonp` 可能返回 `callback({...})`，`_get_json` 会剥掉外层再解析。

### `doc.json` → `docs`

`_normalize_doc()` 从 `page_info` 取 `total_pages / url_prefix / width / height`，
没有 `page_list` 时按 `url_prefix_{i+1}.png` 拼页地址。`width/height` 是**页面原始像素尺寸**，
后面渲染笔迹要用（见 §4.2）。`docs` 缺失时还会从 `doc_add / doc_all_res / wb` 消息里兜底提取。

### `all.json` → `whiteboardMessages`

关键点：**`offset_timestamp` 是秒，`offset_timestamp_ms` 才是毫秒**。`_normalize_messages()`
优先用 `offset_timestamp_ms`，否则按「绝对值 > 1e5 视为已是毫秒」的启发式换算，统一成 `int` 毫秒。

## 3. 白板事件模型

`BoardRenderer._parse_messages()` 按时间顺序重放事件，每产生一次状态变化就压一条快照：

```
timeline = [(ts_ms, doc_id, page, [当前页可见的形状...]), ...]
```

`_find_state(ts)` 用 `bisect_right` 在时间戳上二分，取最后一条 `<= ts` 的快照。

| `message_type` | 处理 |
|----------------|------|
| `page_change` | 切换 `doc_id/page`，压快照 |
| `shape_add` | 抬笔时的**完整**笔迹；同 `number` 已存在则整条替换（覆盖由 `shape_append` 累积的增量版本） |
| `shape_append` | 实时增量点，把 `points` 拼到已有笔迹后面，其余字段以新消息为准 |
| `shape_update` | `shape_list` 里逐条合并（输入文字时 `Text` 的 `text` 会连续变化） |
| `shape_del` | 优先按 `shape_list[].number` 删，取不到再按 `shape_name` 删 |

形状的稳定标识是 `(doc_id, number)`，不是 `id`——`id` 在同一页内会重复。

## 4. 笔迹解码与绘制

### 4.1 坐标编码

- `encodeType == 2`：自定义 Base64，每 4 个字符 = 24bit，高 12bit 是 `x`、低 12bit 是 `y`，
  各自 `/4095` 归一化到 `0~1`（`decode_doodle_points`）。
- 其它（`encodeType == 0`）：`points` 是 JSON 数组，元素形如 `{"x":"0.445880","y":"0.631066"}`。

两者都在 `_pre_parse_points()` 里预解析成 `shape["_norm_points"]`，避免每帧重复解码。

### 4.2 线宽 / 字号换算

归一化坐标是相对**页面宽高**的，但 `lineWidth`、`fontSize` 是以**页面原始像素尺寸**为基准的：
播放器用 `page_info.width/height` 建白板画布（PPT 页常见 2000×1125，纯白板页 1920×1440），
`lineWidth` 就是那块画布上的 px，`fontSize` 是相对页面宽度的比例。

所以绘制时：

```python
scale = 内容区宽 / 页面宽          # 页面尺寸来自图片实际像素或 docs[].width
line_width = round(lineWidth * scale)
font_size  = round(fontSize * 内容区宽)   # fontSize 本身已是比例
```

页面尺寸未知时（既没有页面图片、`docs` 里也没有宽高）退化成 `scale = 1`。

### 4.3 绘制语义

- `autoClosePath` / `close`：方框、多边形的最后一个点要接回起点，否则会缺一条边。
- `isFill` + `fillAlpha`：先 `polygon()` 填充；`isStroke` + `strokeAlpha` 再描边。
- `strokeAlpha < 1`（激光笔 / 荧光笔轨迹常见 0.3）：在 RGBA 图层上画，再用 `paste(overlay, mask)`
  合成回 RGB 帧，否则半透明轨迹会画成实心色。
- `Text`：`x/y` 是归一化坐标，字号按 §4.2 算，颜色取 `fillStyle`。
- 单点笔迹画成圆点，半径按线宽算。

### 4.4 背景与多文档

`_load_background(doc_id, page)` 把该页图片等比缩放居中贴到输出画布，返回
`(整帧背景, 内容区 rect, 页面像素尺寸)`，按 `(doc_id, page)` 做 LRU（最多 6 页）。
纯白板文档（`doc_id=0`）只有一页，页码对不上时回退到第 0 页。

## 5. 三分屏布局

以 1920×1080 为例（`render_tri` 里按 `self.width/height` 算）：

| 区域 | 位置 / 尺寸 |
|------|-------------|
| 左：PPT + 板书 | `1440×810`，`(0, 135)` 垂直居中 |
| 右：老师视频 | `480×270`，`(1440, 0)` |
| 右下：信息栏 | `480×810`，`(1440, 270)`，含标题、页码、进度、进度条 |

板书面板宽 `right_w = width * 0.25`，左侧按 16:9 取高。信息栏每帧重绘（文字 + 进度条），
板书只有在状态变化时才重新合成并缩放。

## 6. 视频管线：板书帧率 ≠ 成片帧率

板书只在白板事件发生时才变化，按 `--fps`（默认 3）逐帧渲染即可；成片则要按老师视频的帧率出，
人物才连贯。

- Python 每帧只产出 `1920×1080` 的「板书 + 空视频位 + 信息栏」；
- 帧通过管道喂给 ffmpeg（`rawvideo` / `rgb24`，`-r self.fps`）；
- ffmpeg 负责补帧和叠加老师视频：

```text
[0:v]fps=15[board];
[1:v]fps=15,scale=480:270:force_original_aspect_ratio=decrease,
     pad=480:270:(ow-iw)/2:(oh-ih)/2:color=black[teacher];
[board][teacher]overlay=1440:0:eof_action=repeat[vout]
```

成片帧率 `_pick_output_fps()`：`--video-fps > 0` 用它；否则 `ffprobe` 探老师视频原始帧率，
夹到 `15~30`（探测失败用 25），且不小于板书帧率。

必须给 ffmpeg 显式 `-t <时长>`：板书流喂完后 `overlay` 的 `eof_action=repeat` 会一直重复最后一帧，
输出会被拉长到音视频的长度，所以时长要显式截断。

编码参数：`libx264 -preset fast -crf 27 -tune fastdecode -pix_fmt yuv420p -movflags +faststart`，
有音频时 `-c:a aac -b:a 128k -shortest`。

`render_video`（板书模式）走另一条路：`image2pipe` + JPEG（quality 78），
板书状态没变化时直接复用上一帧 JPEG，省掉编码前后的重复计算。

## 7. 老师视频解密

`play_info` 里的 `enc_url` 形如 `bjcloudvod://...`，与 bplayer 同样的还原方式（`decode_bjcloudvod`）：

1. 去掉前缀，URL-safe Base64 换回标准 Base64，按长度补 `=`；
2. 解码后第一个字节的最低 3 位作为位移种子 `n`；
3. 从第二个字节开始，每个字节减去 `(i % 4) * n + i % 3 + 1`；
4. 得到的是去掉协议头的地址，补上 `https:` 即为 MP4 直链。

清晰度选择：`superHD → super → high → medium → low → superLow`，同一清晰度优先非 `-bak` 的 CDN；
某个 CDN 失败会依次换下一个，换 CDN 前先丢掉 `.part` 半截文件。

## 8. 网络下载细节

- **断点续传**：先写 `xxx.part`，重试时带 `Range: bytes=<已有长度>-`；收到 `416` 就丢掉重下。
- **图片校验**：先看文件头 magic（PNG/JPEG/GIF/BMP/WebP），再比宽度是否接近 `docs[].width`，
  偏小的先留作兜底，继续试下一个候选地址（`pages[]` → `urlPrefix_{n}.png`）。
- **Header 编码**：HTTP Header 只能是 latin-1，`user_name` 带中文会炸
  （`'latin-1' codec can't encode`）。`_safe_headers()` 对非 latin-1 的值百分号编码，
  `_safe_referer()` 只保留 `origin`，不带查询串。
- **重试**：JSON 请求 3 次、下载 3 次，退避 `1s * 次数`。

## 9. 性能

- 一节 70 分钟的课：板书约 13000 帧（3fps），成片约 65000 帧（15fps），耗时主要花在编码。
- 板书合成有状态缓存（`(doc_id, page, id(shapes))` 不变就复用缩放后的图），
  页面背景按页缓存，字体按字号缓存。
- 提高 `--fps` 会增加 Python 渲染时间；提高 `--video-fps` 主要增加编码时间。

## 10. 调试

单帧排查最快的方式是直接调渲染器（不用起 ffmpeg）：

```python
from board_renderer import BoardRenderer
r = BoardRenderer(doc_images, messages, docs=docs, primary_doc_id="<ppt doc id>")
r._compose_frame(600000).save("frame.png")     # 第 600 秒那一帧
```

- 想确认某一页有哪些形状：`r._find_state(ts)` 拿 `(doc_id, page, shapes)`。
- 想核对线宽：看 `shapes[i]["lineWidth"]` 与 `r._load_background(...)` 返回的页面尺寸。
- 成片核帧率：`ffprobe -show_entries stream=r_frame_rate,nb_frames`；
  核人物是否在动：抽相邻 1/15 秒的帧，比较右侧 `480×270` 区域。
- 合成本身会写 `<输出>.ffmpeg.log`，失败时日志尾巴会打印出来。

## 11. 已知限制 / TODO

- 板书按 `--fps` 步进（默认 3），不是逐点动画；想要更顺滑就调大 `--fps`。
- `lineWidthFactors`（可变笔宽 / 笔锋）尚未实现，目前按基准线宽等宽绘制。
- 输出固定 1920×1080、三分屏 75/25 布局，没有做参数化。
- 只处理 16:9 页面；`h5_doc` 类型页面和加密回放不支持。
- 老师视频画质受源文件限制（常见 320×180 或 960×540），放大到 480×270 显示。
- 音频以课程 `audio_url` 为准，视频自带音轨会被忽略。
