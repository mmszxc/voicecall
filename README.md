# 实时语音电话亭

这是一个在网页里和 AstrBot 进行实时语音交流的插件。它可以使用 AstrBot 中已有的人格、会话记忆和大模型，合成语音回复。对使用者来说，可以把它理解成 AstrBot 的网页语音通话入口。对话请求默认保留最近 8 轮（在 AstrBot 插件配置中可调整，范围 1–32）。

> 本项目目前为开发原型。HTTP/WebSocket 监听 `0.0.0.0:18080`，并尝试同时启用 HTTPS `0.0.0.0:18443`（默认非特权端口；若要使用 443，需 root 或授予 `CAP_NET_BIND_SERVICE`）。证书从插件目录 `data/certs/` 读取；若无用户证书则自动生成局域网自签证书（详见下方证书说明）。HTTPS 端口被占用或证书生成失败时会记录警告，HTTP 服务仍继续运行。请只在可信的隔离网络试用。开发用 `debug_text` 消息会调用大模型和 TTS，可能产生费用。


## 部署依赖说明

开始前可把下面几项交给管理员核对：

- AstrBot 版本需要是 v4.x。
- 项目结构：`server/session/` 包含会话处理；`server/vad/` 包含 VAD 与说话边界检测（`vad.py`、`turn_detector.py`）。
- AstrBot 需有可用的 STT（语音识别）与 TTS（语音合成）服务。插件使用 AstrBot 当前可用的 STT provider；TTS 默认 provider id 是 `mimo_tts`，可在插件配置面板选择。
- 需要 **ffmpeg**（用于 TTS 音频解码）。插件通过 `requirements.txt` 中的 **`imageio-ffmpeg`**（BSD-2-Clause）自动随依赖安装，其中捆绑了各平台静态 ffmpeg 二进制（由 imageio-ffmpeg 分发，ffmpeg 本身为 GPL/LGPL 构建；详见 [imageio-ffmpeg PyPI 页面](https://pypi.org/project/imageio-ffmpeg/)）。**无需手动安装系统 ffmpeg**。
  - 若 `imageio-ffmpeg` 安装失败，可手动执行 `uv pip install imageio-ffmpeg` 或 `pip install imageio-ffmpeg`，或把 ffmpeg 静态二进制放入插件目录 `bin/ffmpeg`（Windows 为 `bin/ffmpeg.exe`）。
  - 系统 PATH 中的 ffmpeg 作为最终兜底（优先级最低）。
  - 仓库不内置 ffmpeg 二进制；插件启动时会记录 `VC_DEPS` 日志说明解析来源（`source=imageio/plugin-bin/system`）；找不到时记录 `source=none` 警告，TTS 功能不可用。
- 需要 ONNX Runtime。本仓库已包含 `models/silero_vad_v4.onnx`（Silero VAD v4，MIT 许可，来源：[snakers4/silero-vad](https://github.com/snakers4/silero-vad)，SHA256 `A35EBF52FD3CE5F1469B2A36158DBA761BC47B973EA3382B3186CA15B1F5AF28`，版权声明见 [`models/LICENSE-silero-vad.txt`](models/LICENSE-silero-vad.txt)）；新用户无需手动下载模型。ONNX Runtime 本身须由管理员按服务环境安装/准备。
- 浏览器麦克风需 HTTPS 安全上下文。插件监听 HTTP `0.0.0.0:18080`，并尝试 HTTPS `0.0.0.0:18443`（默认非特权端口）。证书优先级如下：
  1. **用户真实证书**（优先）：`data/certs/fullchain.crt` + `data/certs/cert.key`（插件目录下），两文件均存在且可加载时直接使用。
  2. **插件自动生成的局域网自签证书**（兜底）：用户证书缺失或无法加载时，插件自动在 `data/certs/` 目录生成含 `localhost`、`127.0.0.1` 及本机所有局域网 IPv4 的自签证书，有效期 825 天，重启后自动复用；IP 变更或 SAN 缺少配置的额外地址或证书临近过期（< 30 天）时自动重新生成。
  - **首次使用自签证书**：浏览器会显示"您的连接不是私密连接"警告。点击「高级」→「继续访问」（仅需一次，同一浏览器/设备同一 IP 下后续无需重复）。`http://localhost` 访问本机时通常无需此步骤。
  - HTTPS 端口被占用或证书生成失败时会记录警告，HTTP 仍可启动。
  - **使用 443 端口**：需以 root 运行，或执行 `sudo setcap cap_net_bind_service=+ep $(which python3)` 授予 `CAP_NET_BIND_SERVICE`，然后在配置面板将 HTTPS 端口改为 443。
- **配置面板**：AstrBot 管理页面 → 插件 → 实时语音电话亭 → 配置。可调整 HTTP/HTTPS 监听端口与 HTTPS 开关、历史裁剪及轮数、voicecall 专属 TTS provider、LLM 首字/总超时、最大会话数和自签证书额外 SAN。VAD/打断与 TTS 重试参数维持当前实现，不在第一期面板中修改。保存配置即自动重载插件：会断开正在进行的通话、重新绑定端口和加载模型；请选维护窗口操作。证书从插件目录 `data/certs/` 读取。

  | 配置项 | 位置（插件目录相对路径） | 说明 |
  |---|---|---|
  | 真实证书 | `data/certs/fullchain.crt` + `data/certs/cert.key` | 两文件均存在且可加载时使用；缺失时自动生成自签证书 |
  | 自签证书（自动生成） | `data/certs/lan-selfsigned.crt` + `.key` | 无真实证书时自动创建，不覆盖用户证书 |
  | VAD 模型 | `models/silero_vad_v4.onnx` | 仓库已含，无需手动放置 |
  | 额外 SAN（面板字段 `extra_san`） | 配置面板 | 逗号分隔的 IP 或域名（例如 `203.0.113.10`）；用于公网 IP 不在网卡上的云主机；自签证书重生成后生效 |

  `data/` 目录已加入 `.gitignore`，不会误提交证书或私有配置。

## 目前能做什么

- 在浏览器中连接语音服务。
- 将消息送入专用测试会话，并由 AstrBot 生成回复。
- 按统一协议返回字幕及 24 kHz PCM 音频。

## 新用户安装指南

### 安装插件

**方式一（推荐）**：AstrBot 管理页面 → 插件 → 从链接安装，填入仓库地址：
```
https://github.com/mmszxc/voicecall
```

**方式二**：克隆仓库到 AstrBot 插件目录：
```bash
git clone https://github.com/mmszxc/voicecall \
  <astrbot_root>/data/plugins/astrbot_plugin_voicecall
```

### 安装依赖

**通过 AstrBot 插件管理器安装（方式一）**：AstrBot 4.x 在插件管理器安装流程中会自动调用 `pip_install_plugin_requirements()`，安装 `requirements.txt` 中的依赖。

**手动克隆后（方式二）**：管理器的依赖安装器不会被触发，需以 AstrBot 运行用户手动安装：

```bash
# 以 AstrBot 服务用户身份（切勿使用 root）在其工作目录执行
# 国内可用腾讯云镜像：https://mirrors.cloud.tencent.com/pypi/simple/
uv pip install \
  --python /path/to/astrbot_venv/bin/python \
  -r requirements.txt \
  --index-url https://mirrors.cloud.tencent.com/pypi/simple/
```

> **注意**：以非服务用户身份切换调用 `uv` 时，可能遭遇其他用户目录下 `uv.toml` 的权限错误；请确保以 AstrBot 服务用户身份、在其可写工作目录执行。

`requirements.txt` 含 `cryptography>=42`、`onnxruntime>=1.20` 和 `imageio-ffmpeg>=0.4.9`（自带跨平台 ffmpeg 静态二进制，无需系统安装 ffmpeg）。VAD 模型文件已包含在仓库中，无需手动下载。

### 云主机端口放行

在云控制台安全组（入方向）开放：

| 端口 | 协议 | 用途 |
|---|---|---|
| 18080 | TCP | HTTP/WebSocket（非 HTTPS 环境） |
| 18443 | TCP | HTTPS/WSS（默认 HTTPS 端口） |

> 若将 HTTPS 端口改为 443（配置面板可调），需放行 443 并确保以 root 或授予 `CAP_NET_BIND_SERVICE` 运行。

### 云主机公网 IP 加入证书 SAN

云主机公网 IP 通常不在网卡上，自签证书默认 SAN 不含公网 IP，导致浏览器用公网 IP 访问时 HTTPS 报错。解决方法：

在配置面板 → `extra_san` 填入公网 IP（例如 `203.0.113.10`），保存后插件自动重新生成包含该 IP 的自签证书。

### 首次使用自签证书（浏览器放行步骤）

1. 用浏览器访问 `https://<服务器IP>:18443`
2. 出现"您的连接不是私密连接"（Chrome）或类似提示
3. 点击「高级」→「继续访问 xxx（不安全）」
4. 返回主页面重新连接语音服务

> 同一浏览器/设备/IP 组合只需操作一次。如果 IP 变化或证书重新生成，需再次放行。

### 麦克风权限

浏览器麦克风 API 需要 **HTTPS 安全上下文**。请始终通过 `https://` 访问，不支持 `http://`（localhost 除外）。

---

## 开发调试

连接后服务端先发送 `ready`。可发送 `{"type":"debug_text","text":"你好"}` 进行开发测试；服务可能依次返回状态、字幕、`audio_start`、二进制 PCM 音频块及 `audio_end`。该接口仅供隔离测试，勿暴露至不可信网络。
