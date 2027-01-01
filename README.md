# Server Monitor · 内网服务器状态监测面板 & Web 虚拟桌面

一个零第三方依赖（仅 Python 标准库）的内网服务器监控与管理面板，支持 **Windows / macOS / Linux**。
启动后浏览器访问 `http://<内网 IP>:8899/`，即可在同一个页面中使用：

- **管理面板**：系统状态、端口占用、SSH 信息、Cloudflare Tunnel、自定义服务与常用服务置顶；
- **虚拟桌面**：在浏览器里模拟一套桌面环境，直接管理服务器上的文件、运行终端命令、监视进程与查看服务器信息。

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

启动后打开 `http://127.0.0.1:8899/` 或 `http://<本机内网IP>:8899/`。
页面顶部可切换「管理面板」与「虚拟桌面」两个标签页，当前标签与登录态分别保存在 `localStorage` / `sessionStorage`。

### 各平台依赖说明

- **Windows**：进程 / 网卡信息优先使用系统原生 API（`Toolhelp32`、`GetProcessTimes`、`K32GetProcessMemoryInfo`、`GetAdaptersAddresses`），必要时回退到 PowerShell；终端使用 ConPTY。
- **macOS**：依赖系统自带的 `ps`、`lsof`、`top`、`df`、`sysctl`、`vm_stat`；实际使用 `python3`。
- **Linux**：依赖 `ps`、`ss`（或 `netstat`）、`df`、`/proc`、`ip`（或 `ifconfig`）。

## 文件

- `monitor.py`：主服务（HTTP 静态页面 + 管理面板 API + 桌面 API 路由 + WebSocket PTY 升级）
- `desktop_api.py`：虚拟桌面后端（文件管理、进程枚举、服务器信息、PTY / ConPTY 终端）
- `monitor.html`：管理面板页面 + 两个标签页的切换外壳
- `desktop.css` / `desktop.js`：虚拟桌面的样式与全部前端逻辑（独立命名空间，不改动管理面板）
- `start.bat` / `start.command` / `start.sh`：各平台启动脚本
- `README.md`：本说明

运行时会自动生成 `logs/`（日志）、`monitor.db`（SQLite：置顶端口 / 自定义服务 / 运行状态 / 定时任务）、`*.migrated`（旧版 JSON 迁移归档）等数据文件，均已在 `.gitignore` 中忽略。

## 安全提示

- 面板本身**没有登录鉴权**，虚拟桌面还可以读写服务器文件并执行 Shell 命令；
  请仅在内网使用，不要直接暴露到公网；确需公网访问请套反向代理并自行增加鉴权（如 Basic Auth / VPN / Cloudflare Access）。
- 默认监听 `0.0.0.0`；如只允许本机使用，请设置 `MONITOR_HOST=127.0.0.1`。
- 应用启动脚本路径、Cloudflare Tunnel 等常量在 `monitor.py` 中有示例默认值，请按自己的环境修改（如 `TUNNEL_EXE`、`TUNNEL_TOKEN`）。

## 更新记录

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
| `ServerMonitor-v0.3.0-windows.zip` | Windows 10 / 11（Python 3.8+） | 双击 `start.bat` |
| `ServerMonitor-v0.3.0-macos.zip` | macOS 12+（Python 3.8+） | 双击 `start.command` |
| `ServerMonitor-v0.3.0-linux.zip` | 主流 Linux 发行版（Python 3.8+） | `./start.sh` |

每个包都包含可运行的全部源码；Release 附件另提供 `SHA256SUMS.txt` 校验和，也可以直接克隆仓库运行。
（以上为 v0.3.0 Release 的发布包；v0.3.1 的「定时任务 + SQLite 持久化」改动位于仓库 `main`，可直接克隆运行或升级现有部署的 `monitor.py` / `monitor.html` 等文件。）
