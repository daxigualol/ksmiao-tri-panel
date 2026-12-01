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

**下载**和**合成**是两个独立的阶段，用 `--step` 选择：

| `--step` | 作用 |
|----------|------|
| `all`（默认） | 先下载素材，再立刻合成（和旧版行为一致） |
| `download` | 只下载：PPT 图片、老师视频 / 音频、白板事件缓存 |
| `compose` | 只合成：读本地缓存出片，**完全不联网** |

```bash
# 一步到底
python main.py --url "<回放地址>"

# 两步走：先下载，之后再合成（合成时 token 过期也没关系）
python main.py --url "<回放地址>" --step download --mode tri
python main.py --url "<回放地址>" --step compose  --mode tri

# 单独执行某一步
python main.py --url "<回放地址>" --step download --mode ppt    # 只下 PPT 图片
python main.py --url "<回放地址>" --step download --mode video  # 只下老师视频 + 音频
python main.py --url "<回放地址>" --step download               # 下载三分屏所需全部素材
python main.py --url "<回放地址>" --step compose  --mode board  # 用已下载素材合成无声板书
python main.py --url "<回放地址>" --step compose  --mode video  # 用已下载视频合成带音频视频
```

`--mode` 决定**要处理什么**，`--step` 决定**只下载、只合成、还是两段都做**。
`download` 只下当前模式需要的素材：`--mode board` 不会下老师视频，`--mode video`
不会下 PPT 图片；想一次下全，用默认的 `--mode all`。

| 参数 | 默认 | 说明 |
|------|------|------|
| `--url` | 必填 | 百家云回放页地址 |
| `--step` | `all` | `all` / `download` / `compose`，见上表 |
| `--mode` | `all` | `all` / `ppt` / `board` / `tri` / `video`，见下表 |
| `--fps` | `3` | **板书重放**帧率：白板笔迹多久刷新一次，越大越流畅也越慢 |
| `--video-fps` | `0` | 三分屏**成片**帧率；`0` = 跟随老师视频原始帧率（一般 15） |
| `--workers` | `5` | PPT 图片并发下载线程数 |

各模式的素材与产物：

| 模式 | 下载阶段要的素材 | 合成阶段产物 |
|------|------------------|--------------|
| `all`（默认） | PPT 图片 + 老师视频 / 音频 | `_三分屏.mp4` |
| `ppt` | PPT 页面图片 | 无（下载即完成） |
| `board` | PPT 图片 | `_板书.mp4`（无声） |
| `tri` | PPT 图片 + 老师视频 / 音频 | `_三分屏.mp4`（挂课程音频） |
| `video` | 老师视频 / 音频 | `_视频.mp4` |

老师视频没下载到（或下载阶段没下）时，`all` / `tri` 的合成会自动退回成
**带音频的板书视频**，并提示先用 `--step download --mode tri` 补素材。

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
        ├── .lesson_课堂ID.json                # 下载缓存（白板事件 + 文档信息）
        ├── .ppt_课堂ID/                       # 下载的 PPT 原图（按文档分目录）
        └── .media_课堂ID/                     # 老师视频 / 音频缓存，删了也能重新下
```

已存在的成片和 PPT 页面会自动跳过（想重新生成就先删掉对应文件）。
`.lesson_*`、`.ppt_*`、`.media_*` 都是本地缓存：`.lesson_*` 删掉后必须重新跑
`--step download`，`.ppt_*`、`.media_*` 删掉只是下次要重新下载。

## ❓ 常见问题

- **提示 `token` 失效 / 提取回放数据失败**：回放地址有时效，回浏览器重新复制一次。
- **提示「找不到下载缓存」**：还没跑过下载阶段，先加 `--step download`（或直接用默认
  `--step all`）。
- **token 过期了还能合成吗**：只要之前用 `--step download` 下载过，`--step compose`
  就不联网，token 过期也能合成。
- **只想换个 `--fps` 重新渲染**：不用重新下载，改参数后加 `--step compose` 即可。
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
