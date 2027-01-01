# Server Monitor · 内网服务器状态监测面板 & Web 虚拟桌面 & 远程控制

一个零第三方依赖（仅 Python 标准库）的内网服务器监控与管理面板，支持 **Windows / macOS / Linux**。
启动后浏览器访问 `http://<内网 IP>:8899/`，即可在同一个页面中使用：

- **管理面板**：系统状态、端口占用、SSH 信息、Cloudflare Tunnel、自定义服务、定时任务与常用服务置顶；
- **虚拟桌面**：在浏览器里模拟一套桌面环境，直接管理服务器上的文件、运行终端命令、监视进程与查看服务器信息；
- **远程控制**：在浏览器内实时查看并操作服务器的真实桌面（屏幕画面 + 鼠标键盘注入），思路参考 [orange0cat/remote-desktop](https://github.com/orange0cat/remote-desktop)，改为纯 Web 的 WebSocket 画面流与输入注入。

## 功能

### 标签页一：管理与状态面板

- **系统状态**：CPU / 内存 / 磁盘占用、系统运行时长
- **端口占用**：TCP LISTENING + UDP 绑定列表（含进程名），支持按进程结束占用端口的程序
- **SSH 信息**：只读展示 sshd 监听端口、会话与关键配置
- **Cloudflare Tunnel**：一键启动 / 停止 / 重启并查看日志
- **自定义服务**：填写脚本/程序的绝对路径保存后自动启动，转发日志，支持启动 / 停止 / 重启 / 删除
- **定时任务**：5 段 cron（分 时 日 月 周）或 `HH:MM` / `*/N` 简写，按计划自动执行脚本；支持立即运行、启用 / 停用、编辑、查看任务日志（单次最长 300 秒）
- **常用服务置顶（pins）**：将常用端口或服务固定到面板顶部，方便快速操作
- 置顶端口、自定义服务、运行状态与定时任务持久化在 SQLite 数据库 `monitor.db`（WAL 模式），首次启动会自动迁移旧版 JSON 数据

### 标签页二：虚拟桌面

- **桌面体验**
  - 登录 / 锁屏界面（本地演示会话，用户名可改，无需密码）
  - 桌面图标、开始菜单、任务栏（任务项、托盘按钮、时钟、会话菜单）
  - 窗口：拖动、8 方向缩放、最大化 / 还原、最小化（点击任务栏恢复）、贴靠分屏
    - 拖到左 / 右边缘：左 / 右半屏
    - 拖到顶部：停留 **超过 2 秒** → 上半屏；否则松手直接最大化
    - 从最大化状态拖出：还原为浮动窗口
  - 桌面右键菜单、托盘菜单（设置 / 更换壁纸 / 锁定 / 退出登录）
- **文件管理**：浏览目录、路径输入、根目录快捷入口、过滤、新建文件夹 / 文件、重命名、删除、上传（按钮与拖放）、下载、图片预览；双击文本文件在编辑器中打开，并可「在当前目录打开终端」
- **终端**：基于服务端伪终端（PTY）的交互式 Shell，通过 WebSocket 双向传输
  - 支持 ANSI 颜色、256 色 / 真彩色、光标控制、备用屏幕（vim、top、less 等）、历史回看（1500 行）
  - 快捷命令、复制 / 粘贴、鼠标选择松开自动复制、滚轮滚动
  - 窗口尺寸变化自动同步 rows/cols；断线自动重连、支持会话重启
  - Windows 使用 ConPTY，macOS / Linux 使用系统 PTY
- **系统监视器**：CPU / 内存 / 根磁盘 / 负载卡片、CPU 与内存历史曲线、进程列表（排序、搜索、结束进程）
- **服务器信息**：系统、处理器、内存与交换分区、磁盘分区、网络接口（含 MAC 与回环标记）与面板信息
- **文本编辑器**：打开 / 新建 / 保存文件、行号、行列与字符统计、Tab 缩进 / Shift+Tab 反缩进、自动换行切换、未保存更改提示、`Ctrl+S` 保存
- **设置**：深色 / 浅色主题、8 款界面主题色、6 款桌面壁纸、会话锁定与退出登录、恢复默认（保存在浏览器 `localStorage`）
- **响应式布局**：窄屏与移动端自动调整窗口、任务栏与应用布局

### 标签页三：远程控制（浏览器内远程桌面）

- **实时画面**：服务端采集真实屏幕，经 WebSocket 推送到浏览器 canvas
  - 画面无变化时不重发；浏览器逐帧确认（ACK）做流控，最多 3 帧在途（隐藏一次 RTT），客户端变慢时丢帧而不是堆积；标签页隐藏时自动暂停采集
  - 顶部实时显示分辨率、fps、码率、解码耗时
  - 画质（35% / 50% / 65% / 80% / 100%）、帧率（6 / 10 / 15 / 24 / 30 fps，默认 15）、多显示器时可切换屏幕
  - 适应窗口 / 原始大小切换、全屏、断线自动重连（1.5s 起指数退避）
  - 切到其它标签页自动断开并释放屏幕采集，返回时重新连接
- **鼠标键盘控制**：默认「仅查看」，点击「启用控制」后才向远端发送输入；可随时「退出控制」
  - 鼠标移动、左 / 中 / 右键、滚轮（含横向滚动）；画布坐标归一化，与窗口缩放无关
  - 键盘：方向 / 功能键 / 组合键（Ctrl+C、Alt+Tab 等）、文本输入与中文输入法（隐藏输入代理收集 IME 提交文本），支持粘贴到远端、`Shift+点击` 等
  - 双击以原生方式触发；控制时隐藏本地指针，画面中绘制远端鼠标指针；失焦 / 隐藏标签页自动释放按下的键
- **各平台实现**
  - Windows：屏幕采集 `CreateDIBSection` 直接映射 + `StretchBlt`（纯 ctypes，附带绘制鼠标指针），`GDI+` 编码 JPEG（失败时回退标准库 `zlib` PNG）；输入注入 `SendInput`（含 Unicode 文本）；**无第三方依赖**。进程启动时把 Windows 定时器精度提到 1ms，避免帧间隔被 15.6ms 的默认精度拖慢
  - macOS：优先 Pillow（`ImageGrab`，JPEG），否则 `screencapture`；输入注入 Quartz `CGEvent`（需在「系统设置 → 隐私与安全性 → 辅助功能」授权）
  - Linux：优先 Pillow（`ImageGrab`），否则依次尝试 `grim`（Wayland）/ ImageMagick `import` / `scrot` / `gnome-screenshot`；输入注入 `xdotool`（X11）
  - 缺少采集或注入能力时，页面会给出原因并降级为仅查看 / 不可用提示

## 运行

要求：Python 3.8+，无第三方依赖。

| 平台 | 启动方式 |
| --- | --- |
| Windows | 双击 `start.bat`，或 `python monitor.py` |
| macOS | 双击 `start.command`，或终端执行 `./start.sh` |
| Linux | `./start.sh`，或 `python3 monitor.py` |

如脚本没有执行权限：`chmod +x start.sh start.command`。

环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MONITOR_HOST` | `0.0.0.0` | 监听地址（仅本机访问可设为 `127.0.0.1`） |
| `MONITOR_PORT` | `8899` | 监听端口 |
| `MONITOR_PASSWORD` | 空 | 直接指定访问密码（优先于其它方式，且在面板内不可修改；适合容器 / 自动化部署） |

启动后打开 `http://127.0.0.1:8899/` 或 `http://<本机内网IP>:8899/`。
页面顶部可切换「管理面板」「虚拟桌面」「远程控制」三个标签页，当前标签、桌面登录态与远程控制偏好分别保存在 `localStorage` / `sessionStorage`。

### 访问密码

进入面板前需要登录，密码来源按优先级如下：

1. 环境变量 `MONITOR_PASSWORD`（设置了就必须按它登录，面板内不可改）；
2. 在「虚拟桌面 → 设置 → 访问密码」里设置的自定义密码（至少 4 位，PBKDF2-HMAC-SHA256 哈希存于 `auth.json`）；
3. 否则使用**系统用户的密码**：
   - Windows：用 `LogonUserW` 校验当前交互式登录的用户（例如 `Administrator`）；
   - Linux / macOS：通过 PAM 校验当前用户；
   - 若系统用户本身没有设置密码（Windows 可直接检测；Linux 需可读 `/etc/shadow`），则**不启用登录校验**，直接进入面板。

登录成功后写入 `HttpOnly` + `SameSite=Lax` 的 Cookie（有效期 7 天，签名密钥保存在 `auth.json`）；未登录访问页面会看到登录页，访问 `/api/*` 返回 `401`，`/ws/*` 拒绝升级。同一 IP 连续输错会触发限流（5 次失败后冷却）。

### 各平台依赖说明

- **Windows**：进程 / 网卡信息优先使用系统原生 API（`Toolhelp32`、`GetProcessTimes`、`K32GetProcessMemoryInfo`、`GetAdaptersAddresses`），必要时回退到 PowerShell；终端使用 ConPTY；远程控制使用原生 GDI + SendInput，无需安装任何第三方包。
- **macOS**：依赖系统自带的 `ps`、`lsof`、`top`、`df`、`sysctl`、`vm_stat`；实际使用 `python3`。远程控制需要辅助功能授权；推荐 `pip3 install pillow` 以启用 JPEG 采集（否则使用 `screencapture`）。
- **Linux**：依赖 `ps`、`ss`（或 `netstat`）、`df`、`/proc`、`ip`（或 `ifconfig`）；远程控制的输入注入需要 `xdotool`（`sudo apt install xdotool`），采集推荐 `pip3 install pillow`（或安装 ImageMagick / scrot / grim）。无图形会话时远程控制不可用，其余功能正常。

## 文件

- `monitor.py`：主服务（HTTP 静态页面 + 访问密码校验 + 管理面板 API + 桌面 API 路由 + WebSocket PTY / 远程控制升级）
- `auth.py`：访问密码模块（系统账户 / 自定义 / 环境变量三种来源、Cookie 会话、失败限流）
- `login.html`：登录页
- `desktop_api.py`：虚拟桌面后端（文件管理、进程枚举、服务器信息、PTY / ConPTY 终端）
- `remote_desktop.py`：远程控制后端（屏幕采集、GDI+ JPEG / PNG 编码、鼠标键盘注入、`/ws/remote` 会话与流控、会话 0 场景下的交互式桌面代理）
- `monitor.html`：管理面板页面 + 三个标签页的切换外壳
- `desktop.css` / `desktop.js`：虚拟桌面的样式与全部前端逻辑（独立命名空间，不改动管理面板）
- `remote.css` / `remote.js`：远程控制标签页的样式与前端逻辑（画面渲染、输入采集、工具条、重连）
- `start.bat` / `start.command` / `start.sh`：各平台启动脚本
- `README.md`：本说明

运行时会自动生成 `logs/`（日志）、`monitor.db`（SQLite：置顶端口 / 自定义服务 / 运行状态 / 定时任务）、`auth.json`（Cookie 签名密钥与自定义密码哈希）、`*.migrated`（旧版 JSON 迁移归档）等数据文件，均已在 `.gitignore` 中忽略。

## 安全提示

- 面板已带访问密码校验（见上文「访问密码」），但虚拟桌面仍可读写服务器文件、执行 Shell 命令，远程控制更能直接操作鼠标键盘；
  对外暴露时请叠加更外层保护：Cloudflare Access（邮箱 OTP / Service Token）、VPN、或反向代理的 Basic Auth 等，并避免长期无人看管地开启远程控制。
- 使用 Cloudflare Tunnel 暴露到公网时：免费版 Universal SSL 只覆盖 `你的域名` 与 `*.你的域名`（**一级**子域），
  像 `a.b.c.你的域名` 这种多级子域没有边缘证书，浏览器会报「使用了不受支持的协议」；请改用一级子域名（如 `ctrl.你的域名`），
  或购买 Advanced Certificate Manager（Total TLS）；SSL/TLS 模式选 Full / Full (strict)，Tunnel 的 service 指向 `http://127.0.0.1:8899`。
- 远程控制默认处于「仅查看」模式，需要手动点击「启用控制」才会发送鼠标键盘事件；切走标签页会立即断开连接。
- Windows 上若面板以 SYSTEM / 会话 0（计划任务、服务）运行，远程控制会自动把采集代理启动到当前交互式登录会话；**锁屏状态下无法截屏**（GDI 取不到安全桌面），需要先解锁。
- 默认监听 `0.0.0.0`；如只允许本机使用，请设置 `MONITOR_HOST=127.0.0.1`。
- 应用启动脚本路径、Cloudflare Tunnel 等常量在 `monitor.py` 中有示例默认值，请按自己的环境修改（如 `TUNNEL_EXE`、`TUNNEL_TOKEN`）。

## 更新记录

### v0.5.0

- 新增访问密码：默认使用系统用户密码校验（Windows `LogonUserW` / Unix PAM），无系统密码时不启用；可在「虚拟桌面 → 设置 → 访问密码」改为自定义密码或恢复系统密码；支持 `MONITOR_PASSWORD` 环境变量；新增登录页 `login.html` 与 `auth.py`（Cookie 会话 7 天、失败限流）
- 远程控制性能大幅提升：Windows 采集改用 `CreateDIBSection` + `GDI+ JPEG` 编码；ACK 流控允许 3 帧在途并支持丢帧；提升 Windows 定时器精度；帧率档位改为 6/10/15/24/30 fps（默认 15）
- 服务器锁屏时远程控制会明确提示「服务器桌面已锁定，无法采集画面」（GDI 取不到安全桌面），不再是含糊的 StretchBlt 错误码

### v0.4.0

- 新增「远程控制」标签页：浏览器内实时查看并操作服务器真实桌面（屏幕画面 WebSocket 流 + 鼠标键盘输入注入）
- 新增 `remote_desktop.py`（/ `remote.css` / `remote.js`）：GDI 采集与 PNG 编码、SendInput / Quartz / xdotool 注入、多屏切换、画质与帧率调节、ACK 流控、断线重连
- Windows 下远程控制零第三方依赖，并绘制远端鼠标指针；macOS / Linux 支持 Pillow 与系统截图工具回退
- 窄屏顶栏适配第三个标签页与远程控制工具条

### v0.3.1

- 新增「定时任务」：cron / `HH:MM` / `*/N` 调度、后台调度线程、手动运行、启用停用、日志查看
- 持久化改用 SQLite（`monitor.db`：pins / apps / runtime_state / tasks / meta），首次启动自动迁移旧版 JSON 并归档为 `*.migrated`
- 修复窄屏下管理面板端口表格撑宽页面的横向溢出问题

### v0.3.0

- 支持 macOS / Linux：系统状态、端口、进程、磁盘、内存、SSH、启动脚本、Tunnel 均按平台适配
- 新增「虚拟桌面」标签页：桌面体验、文件管理、PTY 终端、系统监视器、服务器信息、文本编辑器、设置、响应式布局
- Windows 进程与网卡信息改用原生 API 采集，避免 PowerShell 启动开销
- 页面顶部新增「管理面板 / 虚拟桌面」标签切换

### v0.1.0

- 初始版本：Windows 内网服务器状态监测面板（系统状态 / 端口 / SSH / Cloudflare Tunnel / 自定义服务 / 置顶）

## 发布包

GitHub Releases 按平台分级打包：

| 包名 | 适用平台 | 启动方式 |
| --- | --- | --- |
| `ServerMonitor-v0.5.0-windows.zip` | Windows 10 / 11（Python 3.8+） | 双击 `start.bat` |
| `ServerMonitor-v0.5.0-macos.zip` | macOS 12+（Python 3.8+） | 双击 `start.command` |
| `ServerMonitor-v0.5.0-linux.zip` | 主流 Linux 发行版（Python 3.8+） | `./start.sh` |

每个包都包含可运行的全部源码；Release 附件另提供 `SHA256SUMS.txt` 校验和，也可以直接克隆仓库运行。
各平台「远程控制」的可选依赖见上文「各平台依赖说明」：Windows 开箱即用；macOS / Linux 建议安装 Pillow，Linux 还需 `xdotool`。
