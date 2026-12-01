# 🐟 TriPanel — 百家云回放页下载 & 三分屏视频合成

把一节百家云回放的 **PPT + 老师手写板书 + 老师视频 + 课程音频** 重新合成一个可以离线播放的
MP4：左侧 PPT 与板书，右侧老师画面和信息栏。

> 基于 [FishDuM/TriPanel](https://github.com/FishDuM/TriPanel) 修改。
> **只保留一种下载方式：直接传入百家云回放页地址。**

> [!CAUTION]
> 本项目仅供学习交流使用，请尊重知识产权，下载内容仅限个人学习，严禁用于商业用途或二次传播。

> 开发 / 实现细节请看 [DEVELOPER.md](DEVELOPER.md)。

## 📦 安装

需要 Python 3.10+ 和 [ffmpeg](https://ffmpeg.org/)：

```bash
pip install -r requirements.txt
winget install ffmpeg          # 或者自己下载 ffmpeg 放进 PATH
```

脚本会依次查找 ffmpeg：环境变量 `FFMPEG_PATH` → 脚本上级目录的 `Source\ffmpeg.exe` →
系统 `PATH` 里的 `ffmpeg`。

## 🔗 准备回放地址

本工具只接受 **百家云回放页地址**：

```text
https://xxxx.at.baijiayun.com/web/playback/index?classid=...&token=...
&user_number=...&user_name=...
```

获取方式（以考试喵为例）：

1. 浏览器打开考试喵的播放页（`https://www.ksmiao.com/live?...`）并让视频开始播放；
2. 按 `F12` 打开开发者工具；
3. 在 Elements 面板找到 `id="frame"` 的 iframe，复制它的 `src`；
   或在 Network 面板搜索 `getPcRoomCode`，复制响应里的 `web_url`；
4. 这个地址就是下面命令里的 `--url`。

地址自带 `classid` 和 `token`，所以**不需要登录 Cookie**；`token` 有时效，过期后重新复制即可。

## 🚀 使用

`--url` 必填，其余都有默认值：

```bash
python main.py --url "<百家云回放页地址>"                  # 默认：下载 PPT + 合成三分屏
python main.py --url "<百家云回放页地址>" --mode ppt       # 只要 PPT 图片
python main.py --url "<百家云回放页地址>" --mode board     # 无声板书视频
python main.py --url "<百家云回放页地址>" --mode tri       # 三分屏（老师视频 + 音频）
python main.py --url "<百家云回放页地址>" --mode video     # 只要老师视频 + 音频
python main.py --url "<百家云回放页地址>" --fps 6          # 板书更流畅（更慢）
python main.py --url "<百家云回放页地址>" --video-fps 30   # 指定成片帧率
python main.py --url "<百家云回放页地址>" --workers 8      # PPT 图片下载更快
```

| 参数 | 默认 | 说明 |
|------|------|------|
| `--url` | 必填 | 百家云回放页地址 |
| `--mode` | `all` | `all` / `ppt` / `board` / `tri` / `video`，见下表 |
| `--fps` | `3` | **板书重放**帧率：白板笔迹多久刷新一次，越大越流畅也越慢 |
| `--video-fps` | `0` | 三分屏**成片**帧率；`0` = 跟随老师视频原始帧率（一般 15） |
| `--workers` | `5` | PPT 图片并发下载线程数 |

各模式的产物：

| 模式 | 产物 | 说明 |
|------|------|------|
| `all`（默认） | `_三分屏.mp4` + PPT 图片 | 三分屏，挂课程音频 |
| `ppt` | PPT 页面图片 | 并发下载，已有的页面自动跳过 |
| `board` | `_板书.mp4` | PPT + 手写板书，无声 |
| `tri` | `_三分屏.mp4` | 三分屏 + 课程音频 |
| `video` | `_视频.mp4` | 老师视频 + 课程音频 |

老师视频下载失败时，`all` / `tri` 会自动退回成**带音频的板书视频**。

`--fps` 和 `--video-fps` 是两件事：前者决定板书多久更新一次（板书只在老师落笔时才变），
后者决定成片帧率。默认成片按老师视频的原始帧率出，人物不会跟着板书变卡。

## 📂 输出

```
Download/
└── 百家云回放_课堂ID/
    └── 未分类/
        ├── [1]--百家云回放_课堂ID_三分屏.mp4   # 默认
        ├── [1]--百家云回放_课堂ID_板书.mp4     # --mode board
        ├── [1]--百家云回放_课堂ID_视频.mp4     # --mode video
        ├── .ppt_课堂ID/                       # 下载的 PPT 原图（按文档分目录）
        └── .media_课堂ID/                     # 老师视频 / 音频缓存，删了也能重新下
```

已存在的成片和 PPT 页面会自动跳过（想重新生成就先删掉对应文件）。
`.ppt_*`、`.media_*` 是隐藏缓存目录，删掉只是下次要重新下载。

## ❓ 常见问题

- **提示 `token` 失效 / 提取回放数据失败**：回放地址有时效，回浏览器重新复制一次。
- **运行后直接显示「已存在」**：对应的成片已经生成过了，删掉那个 mp4 再跑。
- **老师画面又小又糊**：源视频本身只有 `320×180`（高一点的课也只有 `960×540`），
  右侧面板用 480×270 显示，画质受源视频限制，不是合成参数问题。
- **板书笔迹一卡一卡的**：默认板书只重放 3 帧/秒，用 `--fps 6` 或更高重新生成。
- **合成要很久**：渲染 + 编码是纯 CPU 活，一节 70 分钟的课通常要十几分钟到半小时，
  进度条会显示板书帧进度。
- **提示暂不支持加密回放**：该回放开启了加密（`is_encrypt=1`），本工具无法处理。
- **只支持回放页地址**：考试喵 `/live?...` 那种页面地址不能直接用，要上面那个 iframe 的 `src`。

## 📄 许可证

本项目基于 [MIT License](LICENSE) 开源 — 可自由使用、修改和分发。
