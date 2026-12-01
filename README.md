# 🐟 TriPanel — 百家云回放页下载 & 三分屏视频合成

> 基于 [FishDuM/TriPanel](https://github.com/FishDuM/TriPanel) 修改。
> **只保留一种下载方式：直接传入百家云回放页地址。**
>
> 不再需要考试喵登录、课程列表、`getPcRoomCode` 等接口。

> [!CAUTION]
> 本项目仅供学习交流使用，请尊重知识产权，下载内容仅限个人学习，严禁用于商业用途或二次传播。

## 🔗 准备回放地址

本工具只接受 **百家云回放页地址**，格式如下：

```text
https://xxxx.at.baijiayun.com/web/playback/index?classid=...&token=...
&user_number=...&user_name=...
```

获取方式：

1. 在浏览器中打开考试喵的播放页（`https://www.ksmiao.com/live?...`）；
2. 按 `F12` 打开开发者工具；
3. 在 Elements 面板找到 `id="frame"` 的 iframe，复制它的 `src`；
   或在 Network 面板搜索 `getPcRoomCode`，复制响应里的 `web_url`；
4. 这个地址就是本工具需要的 `--url`。

该地址自带 `classid` 和 `token`，所以下载时**不需要考试喵 Cookie**。
`token` 有时效，过期后重新复制地址即可。

## ✨ 功能与模式

| 模式 | 产物 | 说明 |
|------|------|------|
| `all`（默认） | `_三分屏.mp4` + PPT 图片 | 左侧 PPT/板书，右侧老师视频 + 信息栏，挂课程音频 |
| `ppt` | PPT 页面图片 | 并发下载，已下载的页面自动跳过 |
| `board` | `_板书.mp4` | PPT + 手写标注，无声 |
| `tri` | `_三分屏.mp4` | 三分屏 + 课程音频 |
| `video` | `_视频.mp4` | 老师视频 + 课程音频（ffmpeg 合并） |

如果老师视频下载失败，`all` / `tri` 会自动回退成**带音频的板书视频**。

## 📦 安装

需要 Python 3.10+：

```bash
pip install -r requirements.txt
```

板书/三分屏合成依赖 [ffmpeg](https://ffmpeg.org/)。脚本会依次尝试：
环境变量 `FFMPEG_PATH` → 脚本上级目录的 `Source/ffmpeg.exe` → 系统 `PATH` 中的 `ffmpeg`。

```bash
winget install ffmpeg
```

## 🚀 使用

`--url` 是必填参数：

```bash
python main.py --url "<百家云回放页地址>"
python main.py --url "<百家云回放页地址>" --mode ppt
python main.py --url "<百家云回放页地址>" --mode board
python main.py --url "<百家云回放页地址>" --mode tri
python main.py --url "<百家云回放页地址>" --mode video
python main.py --url "<百家云回放页地址>" --fps 2
python main.py --url "<百家云回放页地址>" --workers 8
```

处理流程：

1. 解析回放地址里的 `classid / token`；
2. 调百家云 `getPlayInfo`，拿时长、老师视频、音频；
3. 下载 `signal/doc.json`（PPT 页码、图片前缀）与 `signal/all.json`（白板事件）；
4. 并发下载所有 PPT 页面原图；
5. 需要视频时下载老师视频（优先 `superHD`）和 MP3 音频；
6. 按事件时间轴重放白板，叠加到 PPT 上；三分屏模式再把老师视频和信息栏拼到右侧；
7. 通过管道把帧送入 ffmpeg 编码，三分屏/视频模式同时挂载课程音频。

## 📂 输出结构

```
Download/
└── 百家云回放_课堂ID/
    └── 未分类/
        ├── [1]--百家云回放_课堂ID_三分屏.mp4   # 默认
        ├── [1]--百家云回放_课堂ID_板书.mp4     # --mode board
        ├── [1]--百家云回放_课堂ID_视频.mp4     # --mode video
        ├── .ppt_课堂ID/
        │   ├── 144212064/                     # PPT 文档：0.png、1.png ...
        │   └── 0/                             # 纯白板文档（如有）
        └── .media_课堂ID/                     # 老师视频 / 音频缓存
```

已存在的视频与 PPT 页面会自动跳过，删除后重新运行即可重新生成。
`.media_*` 是隐藏缓存目录，可保留用于重新合成，也可以删除。

## 🏗️ 项目结构

```
TriPanel/
├── main.py              # 主入口：解析回放地址、下载/合成编排
├── config.py            # 配置：路径、ffmpeg 定位、请求头
├── extractor.py         # 百家云回放数据提取（getPlayInfo + signal/*.json）
├── downloader.py        # PPT 图片 / 视频 / 音频下载，ffmpeg 合并
├── board_renderer.py    # 板书与三分屏渲染（多文档、增量笔迹、音频）
└── requirements.txt     # Python 依赖
```

## 🔧 技术要点

- **回放地址**：`classid` 是百家云课堂 ID，`token` 是回放凭证；两者都在 URL 里，直接请求 `getPlayInfo`。
- **白板协议**：`all.json` 里的 `offset_timestamp` 是秒，`offset_timestamp_ms` 才是毫秒；
  提取器统一成毫秒。手写坐标使用 `encodeType=2` 的自定义 Base64，每 4 个字符还原一个点
  （高 12bit 为 x、低 12bit 为 y，除以 4095 归一化）。
- **增量笔迹**：`shape_append` 是实时增量点，`shape_add` 是抬笔时的完整笔迹；
  渲染器先追加、遇到 `shape_add` 再替换，避免断笔。
- **多文档**：PPT 文档和纯白板文档（`doc_id=0`）分别建背景，按 `doc_id/page` 切换。
- **老师视频解密**：`bjcloudvod://` 地址用与 bplayer 相同的 Base64 + 位移算法还原成 MP4 直链。
- **逐帧渲染**：PPT 作为背景，手写标注叠加；三分屏时右侧再拼老师视频和信息栏。
  JPEG/RGB 帧通过管道直接送入 ffmpeg，不落盘中间帧。
- **帧缓存**：相邻帧板书状态相同时复用上一帧 JPEG；三分屏模式缓存已缩放的板书帧。
- **中文 Header**：Referer 只保留 `origin`，其他 Header 值非 latin-1 时自动百分号编码，
  避免 `user_name=中文` 触发 `'latin-1' codec can't encode`。

## ⚠️ 注意事项

- 只支持**百家云回放页地址**；考试喵 `/live?...` 页面地址不能直接作为 `--url`。
- 回放地址里的 `token` 有时效；下载失败时重新从浏览器复制地址。
- 老师视频最高一般为 `superHD`（960×540），PPT 为 2000×1125 原图；
  三分屏右侧视频面板按 480×270 使用，画质受源视频限制。
- 合成为 CPU 密集型任务，`--fps` 越高耗时越长；1920×1080、3fps 下每分钟约 180 帧。
- 若回放启用了加密（`is_encrypt=1`），提取器会明确提示暂不支持。
- 请合理使用，避免频繁请求给服务器造成压力。

## 📄 许可证

本项目基于 [MIT License](LICENSE) 开源 — 可自由使用、修改和分发。
