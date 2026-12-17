# B 站视频工具箱

一页 HTML + 一个本地小后端：粘贴 B 站视频链接，读取视频信息，下载合并好的 MP4 视频或单独的 M4A 音频。

![界面预览](preview.png)

## 功能

- 支持 BV 号、av 号、完整视频链接（含 `?p=` 分 P）和 b23.tv 短链
- 读取标题、封面、UP 主、发布时间、播放/点赞/投币/收藏/分享/弹幕/评论数、简介，可切换分 P
- 清晰度列表来自 B 站实际返回的 DASH 视频流（不会列出拿不到的清晰度）
- 视频：视频流 + 最高码率音频流，用 ffmpeg 无损合并成 MP4（同清晰度优先 H.264）
- 音频：只下载最高码率音频，输出 M4A（Hi-Res 则输出 FLAC）
- 带下载进度，完成后点「保存到本地」
- 可选：用手机 B 站 App 扫码登录，按账号权限解锁更高清晰度；也保留手动粘贴 `SESSDATA` 的备用方式
- 备用：单独下载未合并的原始视频流 / 音频流（m4s）

## 快速开始

需要 **Python 3.9+**。macOS 一般自带 `python3`；没有的话到 python.org 安装。

### 获取代码

```sh
git clone https://github.com/Oviala/bilibili-video-toolbox.git
cd bilibili-video-toolbox
```

也可以从 GitHub 页面点「Code → Download ZIP」下载后解压。

**macOS：** 双击本目录的 `start.command`，或在终端里：

```sh
python3 server.py --open
```

**Windows：**

```bat
python server.py --open
```

然后访问 <http://127.0.0.1:8787/>。如果浏览器没有自动打开，把这个地址手动粘贴到浏览器里即可。服务只监听 `127.0.0.1`，不会暴露到局域网；关闭终端窗口即停止。

**注意：不要直接双击 `index.html`。** 页面必须通过 `server.py` 提供的 `http://127.0.0.1:8787/` 打开；直接打开（`file://`）连不上本地后端，会提示「连不上本地服务」。

> 如果从 ZIP 解压后 macOS 双击 `start.command` 没反应，在终端进入本目录执行 `chmod +x start.command` 再试，或者直接运行 `python3 server.py --open`。

可选参数：

| 参数 | 说明 |
| --- | --- |
| `--port 8788` | 换端口（8787 被占用时） |
| `--open` | 启动后自动打开浏览器 |
| `--host` | 仅允许 `127.0.0.1`（或 `localhost`） |

也可以用环境变量 `BILI_TOOL_PORT` 指定端口。

## 清晰度与登录

- **不登录**时 B 站只给未登录用户 480P 及以下的流，所以清晰度下拉里只有 480P / 360P，这是 B 站的限制。
- **扫码登录（推荐）**：展开页面上的「未登录 · 点此扫码登录」，用手机 B 站 App 扫码，并在手机上确认。页面会自动登录，刷新清晰度列表并选中当前账号能拿到的最高档。
  - 二维码来自 B 站官方登录接口，约 3 分钟有效；过期后点「刷新二维码」，或收起登录面板再展开。收起面板会停止轮询，重新展开会生成新码。
  - 登录凭据只保存在当前页面的 JS 内存里（`state.cookie`），通过 `X-Bili-Cookie` 请求头发给本地后端；后端只把它用于请求 B 站，不落盘、不写日志。刷新页面或关闭浏览器即清除，需要重新扫码。
  - 展开登录面板后，如果已登录可点「退出登录」。
- **手动粘贴 `SESSDATA`（备用）**：展开「也可以手动粘贴 SESSDATA（备用）」，粘贴后点「检测登录」：
  - 获取方法（Chrome / Edge，在已登录 B 站的标签页里）：
    - **macOS**：按 `Command + Option + I` 打开开发者工具（或菜单 显示 → 开发者 → 开发者工具）→ 顶部「应用 / Application」（看不到就点标签栏最右的 `»` → 应用）→ 左侧 存储 → Cookie → `https://www.bilibili.com` → 找到 `SESSDATA` 复制「值」。
    - **Windows**：按 `F12` 或 `Ctrl + Shift + I` 打开开发者工具（或右键 → 检查）→ 其余同上：应用 / Application → 存储 → Cookie → `https://www.bilibili.com` → `SESSDATA` → 复制「值」。
    - 找不到「应用」：按 `Command + Shift + P`（macOS）或 `Ctrl + Shift + P`（Windows），输入「应用 / Application」。
    - 复制出的值贴到页面输入框，点「检测登录」；整段 Cookie 也可以。无效的 Cookie 会被丢弃，回到未登录状态。
- 能拿到多高的清晰度还取决于账号权限（例如大会员、充电专属等）。

## ffmpeg

仓库不包含 ffmpeg 二进制（体积较大）。macOS 可 `brew install ffmpeg`，或下载适用于 macOS arm64 的 ffmpeg 放到 `bin/ffmpeg`；Windows / Linux 用下面的包管理器安装即可。它用于无损合并 / 封装。

如果换了平台或想用系统版本：

- macOS：`brew install ffmpeg`
- Windows：`winget install ffmpeg`（或从 ffmpeg.org 下载）
- Linux：`sudo apt install ffmpeg`

查找顺序：`BILI_FFMPEG` 环境变量 → `bin/ffmpeg` → `PATH`。找不到 ffmpeg 时，信息查询和原始流仍可用，但需要合并的下载会提示缺少 ffmpeg。

实际执行的命令（`-c copy`，不重新编码，所以快且无损）：

```text
# 视频
ffmpeg -i video.m4s -i audio.m4s -map 0:v:0 -map 1:a:0 -c copy -movflags +faststart out.mp4
# 音频
ffmpeg -i audio.m4s -vn -c:a copy -movflags +faststart out.m4a
```

## 常见问题

- **提示 -412 / 请求过于频繁**：B 站风控，稍等片刻再试。
- **登录了还是 480P**：账号没有更高权限，或登录凭据已过期（退出后重新扫码 / 重新复制一次）。
- **二维码过期或扫码没反应**：点「刷新二维码」重新生成；二维码只在登录面板展开时轮询，收起面板后需重新展开。
- **8787 端口被占用**：`python3 server.py --port 8788 --open`。
- **SSL 证书报错**：`python3 -m pip install --user certifi`；后端也会自动尝试 `/etc/ssl/cert.pem`。
- **b23.tv 短链打不开**：会跟随跳转解析 BV 号；失败时直接粘贴 BV 号。
- **视频需要充电 / 仅会员可见**：无法绕过，请使用有权限的账号。
- **不支持的**：弹幕、字幕、直播。

## 下载文件放在哪

`.data/downloads/`。

- 每个下载任务在内存里保留 6 小时（新建任务时会清理过期项），对应文件一并删除；重启后端后旧任务链接失效，但 `.data/downloads/` 里 6 小时内的文件仍可直接打开。
- 想清理全部临时文件：停止服务后删掉 `.data/` 目录即可。
- 原始流（m4s）的临时分片在合并完成后自动删除。

## 文件结构

```text
bilibili-video-toolbox/
├── index.html      页面：布局 + 样式 + 交互（单文件，无外部依赖）
├── server.py       本地后端：B 站接口转发、WBI 签名、下载任务、ffmpeg 合并
├── qrcode.min.js   二维码生成库（qrcode-generator 1.4.4，MIT，本地内置）
├── qrcode-LICENSE.txt  qrcode-generator 的 MIT 许可证
├── start.command   macOS 双击启动（已 chmod +x）
├── bin/ffmpeg      可选的 ffmpeg 可执行文件（已 gitignore，不入库）
├── preview.png     README 预览图
├── README.md
├── LICENSE         MIT 许可证
└── .data/          运行时数据（已 gitignore）
```

后端只依赖 Python 标准库（`http.server`、`urllib` 等），不需要 `pip install`。
前端的二维码生成使用本地内置的 `qrcode.min.js`，不会从第三方 CDN 加载。

## 接口一览（供二次开发）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 返回 `index.html` |
| GET | `/api/info?q=...` | 链接 / BV 号 → 视频基础信息与分 P 列表 |
| GET | `/api/play?bvid=...&cid=...` | DASH 播放信息（清晰度、音轨、原始流 token） |
| GET | `/api/me` | 用 Cookie 检查 B 站登录状态 |
| GET | `/api/qr/generate` | 申请 B 站登录二维码，返回 `{url, key}` |
| GET | `/api/qr/poll?key=...` | 查询扫码状态（`waiting` / `scanned` / `expired` / `confirmed`）；登录成功时在响应中返回登录 Cookie |
| GET | `/qrcode.min.js` | 本地二维码生成库 |
| POST | `/api/jobs` | 创建下载任务 `{bvid,cid,qn,mode:'video'\|'audio',title,page}` |
| GET | `/api/job?id=...` | 轮询任务进度 |
| GET | `/api/job-file?id=...` | 下载合并好的文件（支持 Range） |
| GET | `/api/stream?token=...&dl=1&name=...` | 代理单个原始流（token 由后端签发，2 小时有效） |
| GET | `/api/health` | 健康检查 |

## 说明

- 仅供个人学习与备份。请遵守 B 站用户协议与版权法规，不要传播下载的内容。
- 下载由本地后端直连 B 站 CDN，不经过第三方服务器。
- 本工具读不到也不保存你的 B 站密码；扫码登录不会接触密码，登录凭据只存在页面内存中。

## 许可证

MIT，见 [LICENSE](LICENSE)。`qrcode.min.js` 为 qrcode-generator v1.4.4，MIT License，见 [qrcode-LICENSE.txt](qrcode-LICENSE.txt)。
