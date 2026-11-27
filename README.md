# 实时语音电话亭

这是一个在网页里和 AstrBot 进行实时语音交流的插件。它可以使用 AstrBot 中已有的人格、会话记忆和大模型，合成语音回复。对使用者来说，可以把它理解成 AstrBot 的网页语音通话入口。对话请求默认保留最近 8 轮(可通过私有文件 history_trim_limit 调整,范围 1–32)。

> 本项目目前为开发原型。HTTP/WebSocket 监听 `0.0.0.0:18080`，并尝试同时启用 HTTPS `0.0.0.0:443`。证书从插件目录 `data/certs/` 读取；若无用户证书则自动生成局域网自签证书（详见下方证书说明）。443 端口被占用或证书生成失败时会记录警告，HTTP 服务仍继续运行。请只在可信的隔离网络试用。开发用 `debug_text` 消息会调用大模型和 TTS，可能产生费用。


## 部署依赖说明

开始前可把下面几项交给管理员核对：

- AstrBot 版本需要是 v4.x。
- 项目结构：`server/session/` 包含会话处理；`server/vad/` 包含 VAD 与说话边界检测（`vad.py`、`turn_detector.py`）。
- AstrBot 需有可用的 STT（语音识别）与 TTS（语音合成）服务。插件使用 AstrBot 当前可用的 STT provider；TTS 默认 provider id 是 `mimo_tts`，可用私有文件覆盖。
- 需要 ONNX Runtime。本仓库已包含 `models/silero_vad_v4.onnx`（Silero VAD v4，MIT 许可，来源：[snakers4/silero-vad](https://github.com/snakers4/silero-vad)，SHA256 `A35EBF52FD3CE5F1469B2A36158DBA761BC47B973EA3382B3186CA15B1F5AF28`，版权声明见 [`models/LICENSE-silero-vad.txt`](models/LICENSE-silero-vad.txt)）；新用户无需手动下载模型。ONNX Runtime 本身须由管理员按服务环境安装/准备。
- 浏览器麦克风需 HTTPS 安全上下文。插件监听 HTTP `0.0.0.0:18080`，并尝试 HTTPS `0.0.0.0:443`。证书优先级如下：
  1. **用户真实证书**（优先）：`data/certs/fullchain.crt` + `data/certs/cert.key`（插件目录下），两文件均存在且可加载时直接使用。
  2. **插件自动生成的局域网自签证书**（兜底）：用户证书缺失或无法加载时，插件自动在 `data/certs/` 目录生成含 `localhost`、`127.0.0.1` 及本机所有局域网 IPv4 的自签证书，有效期 825 天，重启后自动复用；IP 变更或证书临近过期（< 30 天）时自动重新生成。
  - **首次使用自签证书**：浏览器会显示"您的连接不是私密连接"警告。点击「高级」→「继续访问」（仅需一次，同一浏览器/设备同一 IP 下后续无需重复）。`http://localhost` 访问本机时通常无需此步骤。
  - 443 被占用或证书生成失败时会记录警告，HTTP 仍可启动。
- 管理员可在服务器本机设置私有开关（不要放到网页目录）。**所有配置文件只认插件目录下的新位置**，旧位置 `/root/voicecall/` 不再自动读取；升级部署时须先按下方迁移清单复制文件：

  | 配置项 | 位置（插件目录相对路径） | 说明 |
  |---|---|---|
  | 真实证书 | `data/certs/fullchain.crt` + `data/certs/cert.key` | 两文件均存在且可加载时使用；缺失时自动生成自签证书 |
  | 自签证书（自动生成） | `data/certs/lan-selfsigned.crt` + `.key` | 无真实证书时自动创建，不覆盖用户证书 |
  | VAD 模型 | `models/silero_vad_v4.onnx` | 仓库已含，无需手动放置 |
  | 历史裁剪开关 | `data/history_trim_enabled` | 缺失默认开启；`0`/`false`/`off` 关闭 |
  | 历史轮数上限 | `data/history_trim_limit` | 默认 8，范围 1–32 |
  | TTS provider | `data/tts_provider_id` | 可选 `mimo_tts` 或 `mimo_tts_clone` |

  `data/` 目录已加入 `.gitignore`，不会误提交证书或私有配置。

### 升级迁移清单（服务器操作，由运维执行）

| 旧路径 | 新路径（相对插件根） | 权限/属主要求 |
|---|---|---|
| `/root/voicecall/certs/fullchain.crt` | `data/certs/fullchain.crt` | 644, 任意属主 |
| `/root/voicecall/certs/cert.key` | `data/certs/cert.key` | **600**, 属主须为 AstrBot 进程用户 |
| `/root/voicecall/models/silero_vad_v4.onnx` | `models/silero_vad_v4.onnx` | 644（仓库已含，可跳过） |
| `/root/voicecall/history_trim_enabled` | `data/history_trim_enabled` | 600, root 属主（严格校验） |
| `/root/voicecall/history_trim_limit` | `data/history_trim_limit` | 600, root 属主（严格校验） |
| `/root/voicecall/tts_provider_id` | `data/tts_provider_id` | 600, root 属主（严格校验） |
| `/root/voicecall/pylibs/`（整目录） | `pylibs/` | 755, root:root（`pylibs/` 已加入 `.gitignore`，不入库）；服务器须手动复制此目录，或由运维在 AstrBot Python 环境中执行 `pip install onnxruntime>=1.20.0` |

> **临时目录**：STT 录音临时 WAV 文件现使用系统 `tempfile.gettempdir()`（Linux: /tmp，Windows: %TEMP%），无需手动创建或迁移。

## 目前能做什么

- 在浏览器中连接语音服务。
- 将消息送入专用测试会话，并由 AstrBot 生成回复。
- 按统一协议返回字幕及 24 kHz PCM 音频。

## 开发调试

连接后服务端先发送 `ready`。可发送 `{"type":"debug_text","text":"你好"}` 进行开发测试；服务可能依次返回状态、字幕、`audio_start`、二进制 PCM 音频块及 `audio_end`。该接口仅供隔离测试，勿暴露至不可信网络。
