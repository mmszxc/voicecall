# 实时语音电话亭

这是一个在网页里和 AstrBot 进行实时语音交流的插件。它可以使用 AstrBot 中已有的人格、会话记忆和大模型，合成语音回复。对使用者来说，可以把它理解成 AstrBot 的网页语音通话入口。对话请求默认保留最近 8 轮(可通过私有文件 history_trim_limit 调整,范围 1–32)。

> 本项目目前为开发原型。HTTP/WebSocket 监听 `0.0.0.0:18080`，并尝试同时启用 HTTPS `0.0.0.0:443`，证书路径固定为 `/root/voicecall/certs/fullchain.crt` 与 `/root/voicecall/certs/cert.key`。443 被占用、证书缺失/权限不符时会记录警告，但 HTTP 服务仍继续运行。请只在可信的隔离网络试用。开发用 `debug_text` 消息会调用大模型和 TTS，可能产生费用。


## 部署依赖说明

开始前可把下面几项交给管理员核对：

- AstrBot 版本需要是 v4.x。
- 项目结构：`server/session/` 包含会话处理；`server/vad/` 包含 VAD 与说话边界检测（`vad.py`、`turn_detector.py`）。
- AstrBot 需有可用的 STT（语音识别）与 TTS（语音合成）服务。插件使用 AstrBot 当前可用的 STT provider；TTS 默认 provider id 是 `mimo_tts`，可用私有文件覆盖。
- 需要 ONNX Runtime 与 Silero VAD v4 ONNX 模型：从官方 Silero 项目获取 ONNX 格式模型，放在 `/root/voicecall/models/silero_vad_v4.onnx`。本仓库不附模型或 ONNX Runtime 私有依赖；部署时须由管理员按服务环境安装/准备。
- 浏览器麦克风需 HTTPS 安全上下文。插件监听 HTTP `0.0.0.0:18080`，并尝试 HTTPS `0.0.0.0:443`；证书固定从 `/root/voicecall/certs/fullchain.crt`、私钥从 `/root/voicecall/certs/cert.key` 读取。443 被占用或证书/私钥不可读时会警告，HTTP 仍可启动。
- 管理员可在服务器本机设置私有开关（不要放到网页目录）：`/root/voicecall/history_trim_enabled` 控制是否裁剪历史；文件不存在默认开启；内容精确为 `0`、`false` 或 `off`（忽略大小写）时关闭；`no`、`disabled` 等其他值会被视为非法并关闭裁剪。`/root/voicecall/history_trim_limit` 设置保留用户轮数上限，默认 8，允许范围 1–32；无效内容会跳过裁剪。`/root/voicecall/tts_provider_id` 覆盖语音 TTS provider，可选 `mimo_tts` 或 `mimo_tts_clone`；缺失、权限不符或值非法时退回 `mimo_tts`。

## 目前能做什么

- 在浏览器中连接语音服务。
- 将消息送入专用测试会话，并由 AstrBot 生成回复。
- 按统一协议返回字幕及 24 kHz PCM 音频。

## 开发调试

连接后服务端先发送 `ready`。可发送 `{"type":"debug_text","text":"你好"}` 进行开发测试；服务可能依次返回状态、字幕、`audio_start`、二进制 PCM 音频块及 `audio_end`。该接口仅供隔离测试，勿暴露至不可信网络。
