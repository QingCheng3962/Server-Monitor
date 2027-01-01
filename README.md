# Server Monitor · 内网服务器状态监测面板

一个零第三方依赖（仅 Python 标准库 + 单文件前端）的 Windows 内网服务器监控与管理面板。
启动后浏览器访问 `http://<内网 IP>:8899/` 即可查看。

## 功能

- **系统状态**：CPU / 内存 / 磁盘占用、系统运行时长
- **端口占用**：TCP LISTENING + UDP 绑定列表（含进程名），支持按进程结束占用端口的程序
- **SSH 信息**：只读展示 sshd 监听端口与 `sshd_config` 关键配置
- **Cloudflare Tunnel**：一键启动 / 停止 / 重启并查看日志
- **自定义服务**：填写脚本/程序的绝对路径保存后自动启动，转发日志，支持启动 / 停止 / 重启 / 删除
- **常用服务置顶（pins）**：将常用端口或服务固定到面板顶部，方便快速操作

## 运行

要求：Windows + Python 3.8+（无第三方依赖）。

```bat
python monitor.py
```

环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MONITOR_HOST` | `0.0.0.0` | 监听地址 |
| `MONITOR_PORT` | `8899` | 监听端口 |

启动后打开 `http://127.0.0.1:8899/` 或 `http://<本机内网IP>:8899/`。

## 文件

- `monitor.py`：后端服务（HTTP API + 系统信息采集 + 进程/隧道/服务管理）
- `monitor.html`：前端页面（单文件，无外部依赖）

运行时会自动生成 `logs/`（日志）、`apps.json`（自定义服务）、`state.json`、
`pins.json`（置顶）等数据文件，均已在 `.gitignore` 中忽略。

## 说明

- 面板本身没有登录鉴权，**仅建议在内网使用**；如需公网访问请套反向代理并自行加鉴权。
- 部分功能（结束进程、启动 `.bat`/`.ps1`/`.exe`、Cloudflare Tunnel）依赖 Windows，
  且路径为示例默认值，请按自己的环境修改 `monitor.py` 中的常量（如 `TUNNEL_EXE`、`TUNNEL_TOKEN`）。
