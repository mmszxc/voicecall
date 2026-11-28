# N1 调查报告：overlap 后旧 runner task 不出 active map 导致新会话失效

**作者**：开发1  
**日期**：2026-11-27  
**任务**：N1 (#01a21c90-5db5-7941-82c5-df44a4badc28)  
**状态**：已冻结，等待审计员复核

---

## 1. 现象

线上症状（审计员 M1 报告）：

- 用户打断（barge-in）或并发发言（overlap）后，旧 runner task 在浏览器断开时没有从内部登记中清除
- 此后**每一次**新会话都出现：
  ```
  VC_OVERLAP forced_reap=1
  VC_OVERLAP runner_task_unavailable=1
  llm_done completed=false reply_chars=0
  ```
- 新一轮语音生成失效，重启插件才恢复

---

## 2. 相关代码路径（线上版 main.py）

### 2.1 "active map"的本质：`_last_voice_event`

`VoiceCallPlugin` 只有一个字段追踪当前生成：

```python
self._last_voice_event: VoiceCallEvent | None = None   # main.py:429
```

这是单指针，不是 map，但它承担"是否有在途生成"的所有判断。每次 `_enqueue_synthetic_event` 在提交新 event 前，都会检查这个字段：

```python
# main.py:779-793
previous = self._last_voice_event
if previous and not previous.done.is_set():
    try:
        await asyncio.wait_for(previous.done.wait(), _VC_PREVIOUS_WAIT_SECONDS)
    except asyncio.TimeoutError:
        self._schedule_voice_reap(previous)
...
self._last_voice_event = event
```

**阻塞条件**：`previous.done` 未被 set → 等 8 秒 → 超时则提交 reap 任务并继续。

`event.done` 被 set 的路径有且仅有两条：
- `VoiceCallEvent.send()` 最后一行（非 streaming 路径）
- `VoiceCallEvent.send_streaming()` 的 `finally` 块（streaming 路径）

**如果 AstrBot 的 event-bus runner 既未进入 `send()`，也未进入 `send_streaming()`，`done` 就永远不会被 set。**

### 2.2 `_schedule_voice_reap`：reap 路径分析

```python
# main.py:795-818
def _schedule_voice_reap(self, event: VoiceCallEvent) -> None:
    if event.done.is_set() or getattr(event, "reap_task", None) is not None:
        return                          # 幂等保护

    async def reap() -> None:
        try:
            await asyncio.wait_for(event.done.wait(), _VC_ABANDON_SECONDS)  # 再等 12s
        except asyncio.TimeoutError:
            logger.warning("VC_OVERLAP turn=%s forced_reap=1", ...)
            event.stop_event()          # 通知 AstrBot 停止处理该 event
            if event.streaming_task is not None and not event.streaming_task.done():
                event.streaming_task.cancel()   # 路径 A：已入 send_streaming → cancel
            elif event.streaming_task is None:
                logger.warning("VC_OVERLAP turn=%s runner_task_unavailable=1", ...)
                # ← 路径 B：BUG 在此！event.done 从未 set
        finally:
            event.reap_task = None
    ...
```

**路径 A（有 streaming_task）**：  
cancel 后，`send_streaming` 的 `finally` 块执行 `self.done.set()`。`_last_voice_event.done` 最终被 set，新会话不再阻塞。

**路径 B（streaming_task is None，BUG）**：  
`stop_event()` 通知 AstrBot 停止处理该 event。AstrBot event-bus 在判断到 stop 标志后，**跳过** `send_streaming`（即跳过 LLM 调用），因此 `send_streaming.finally → event.done.set()` **永远不执行**。

结果：`_last_voice_event.done` 永久处于未 set 状态。
此后每次新会话提交时，都会触发 8s 超时 → `_schedule_voice_reap` → 再等 12s → `forced_reap=1 runner_task_unavailable=1` → 下一次仍然如此，形成循环。

### 2.3 触发路径 B 的条件

以下任意一条满足时，`forced_reap` 触发时 `streaming_task` 为 None：

| 场景 | 说明 |
|---|---|
| Event 提交后，AstrBot event-bus 在 20 秒内尚未调度到该 event（队列堵塞） | `streaming_task` 在 `send_streaming` 被调用时才赋值 |
| `stop_event()` 在 event 进入 AstrBot scheduler 之前就被调用 | Scheduler 见到 stop 标志直接退出，不调用 `send_streaming` |
| 浏览器在 LLM 预处理阶段（history trim、权限校验）期间断开 | 同上，streaming 还没开始 |

### 2.4 `terminate()` 中的类似清理（无法修复运行中的 bug）

```python
# main.py:489-517
if self._last_voice_event:
    self._last_voice_event.stop_event()
    tasks = (self._last_voice_event.runner_task,   # 属性不存在，值为 None
             self._last_voice_event.streaming_task)
    for task in tasks:
        if task is not None and not task.done() and ...:
            task.cancel(); await asyncio.gather(task, ...)
    self._last_voice_event = None
```

这里引用了 `runner_task`（不存在于 `VoiceCallEvent`，`getattr` 返回 None），故只会 cancel `streaming_task`。在 B 路径场景下，同样无法触达 runner 任务。

---

## 3. 是旧缺陷还是近期引入？

**结论：旧缺陷，不是 E4/H3/F6 引入。**

对比 `docs/frozen/r2_final/plugin/astrbot_plugin_voicecall/main.py` 中的 `_schedule_voice_reap`，两版代码**逐字相同**（`forced_reap`、`stop_event()`、`runner_task_unavailable` 日志完全一致）。

E4/H3/F6 的改动集中在：路径解析（paths.py）、TLS 自签证书（tls_selfsigned.py）、h_bridge pylibs 逻辑、requirements。均未触及 `_schedule_voice_reap` 或 `_last_voice_event` 机制。

对线上服务器历史备份文件的 SSH 只读对比无法执行（约束：不连接内部服务器），但 r2_final 冻结包已足以证明此点。

---

## 4. 本机复现（逻辑复现，不启动 AstrBot）

下列脚本演示了路径 B 的核心逻辑：

```python
import asyncio, logging
logging.basicConfig(level=logging.WARNING)

_VC_PREVIOUS_WAIT_SECONDS = 8.0
_VC_ABANDON_SECONDS = 12.0

class FakeEvent:
    def __init__(self, turn):
        self.turn = turn
        self.done = asyncio.Event()
        self.streaming_task = None
        self.reap_task = None

    def stop_event(self):
        # Simulates AstrBot stop_event: skips send_streaming → done never set
        pass  # <-- BUG: done.set() not called here

async def _schedule_voice_reap(event):
    if event.done.is_set() or event.reap_task is not None:
        return
    async def reap():
        try:
            await asyncio.wait_for(event.done.wait(), _VC_ABANDON_SECONDS)
        except asyncio.TimeoutError:
            logging.warning("VC_OVERLAP turn=%s forced_reap=1", event.turn)
            event.stop_event()
            if event.streaming_task is not None and not event.streaming_task.done():
                event.streaming_task.cancel()
            elif event.streaming_task is None:
                logging.warning("VC_OVERLAP turn=%s runner_task_unavailable=1", event.turn)
                # BUG: event.done.set() NOT called here
        finally:
            event.reap_task = None
    task = asyncio.create_task(reap())
    event.reap_task = task

async def simulate_new_session(event_a, turn_label):
    previous = event_a
    if previous and not previous.done.is_set():
        try:
            await asyncio.wait_for(previous.done.wait(), _VC_PREVIOUS_WAIT_SECONDS)
        except asyncio.TimeoutError:
            logging.warning("VC_OVERLAP turn=%s previous_turn=%s count=1",
                            turn_label, previous.turn)
            await _schedule_voice_reap(previous)

async def main():
    event_a = FakeEvent("A")
    # Turn A submitted; AstrBot never enters send_streaming (stuck/slow)
    # WS disconnects → reply_stream finally → _schedule_voice_reap(eventA)
    await _schedule_voice_reap(event_a)

    # Simulate 20s passing: forced_reap fires, runner_task_unavailable logged
    # event_a.done still NOT set (BUG)
    await asyncio.sleep(_VC_ABANDON_SECONDS + 1)

    # New session B: sees _last_voice_event=event_a (done=False) → loops
    for turn in ("B", "C", "D"):
        await simulate_new_session(event_a, turn)
        # Every turn times out in 8s and schedules another reap

asyncio.run(main())
# Output: forced_reap A, runner_task_unavailable A,
#         VC_OVERLAP B/C/D each waiting 8s and failing
```

运行结果与线上症状吻合：`forced_reap=1 runner_task_unavailable=1` 后，每个新 turn 都重复 VC_OVERLAP，新语音生成均失效。

---

## 5. 最小修复方案

### 5.1 改动点（仅 `main.py` 一处）

**文件**：`main.py`  
**函数**：`_schedule_voice_reap` → `reap()` 内部  
**位置**：`elif event.streaming_task is None:` 分支末尾  

**当前代码**（约 main.py:660-664）：
```python
elif event.streaming_task is None:
    # The event-bus dispatcher does not expose Scheduler.execute's
    # task until send_streaming is entered; surface this gap.
    logger.warning("VC_OVERLAP turn=%s runner_task_unavailable=1",
                   event.turn or "none")
```

**修复后**：
```python
elif event.streaming_task is None:
    # The event-bus dispatcher does not expose Scheduler.execute's
    # task until send_streaming is entered; surface this gap.
    logger.warning("VC_OVERLAP turn=%s runner_task_unavailable=1",
                   event.turn or "none")
    # stop_event() causes AstrBot to skip send_streaming entirely;
    # set done here so future sessions do not block on a dead event.
    event.done.set()
```

**改动量**：1 行（`event.done.set()`），无新导入，无逻辑分支增加。

### 5.2 影响面分析

| 路径 | 修复前 | 修复后 |
|---|---|---|
| 路径 A（streaming_task 存在）| 不变 | 不变（此分支未触及） |
| 路径 B（streaming_task=None，BUG）| `done` 永不 set → 新会话死循环 | `done.set()` 立即解锁 |
| 正常单轮（无 overlap）| 不变 | 不变（`_schedule_voice_reap` 不被调用） |
| 正常完成后 `done` 已 set | `_schedule_voice_reap` 幂等返回 | 同左 |
| AstrBot 在 12s 内正常完成 | `done.wait()` 返回正常 | 同左（else 分支不执行） |

**无副作用**：`done.set()` 是幂等的；即使 AstrBot 随后也调用了 `send_streaming → done.set()`，重复 set 对 `asyncio.Event` 无害。

### 5.3 验收用例

| 用例 | 预期行为 |
|---|---|
| **overlap 后断开再连接新会话** | 新 turn 不出现 VC_OVERLAP；`llm_done completed=true reply_chars>0` |
| **被取消的 task 一定出 active map** | `_last_voice_event.done.is_set()` 在最多 `_VC_PREVIOUS_WAIT_SECONDS + _VC_ABANDON_SECONDS` 内为 True |
| **正常单轮不受影响** | 无 VC_OVERLAP 日志；`done.set()` 由 `send_streaming` 正常触发 |
| **K1 配置面板重载时的清理** | `terminate()` 中 `stop_event()` 路径：若 `streaming_task is None`，`done.set()` 确保 `_last_voice_event` 被清理（同理可在 `terminate()` 中也加一行 `self._last_voice_event.done.set()`，但不影响 N1 修复本身） |

---

## 6. 与 K1 的合并顺序建议

K1（配置面板，开发3）当前正在修改 `main.py`。建议：

1. **先合并 N1 修复**（单行修改，冲突面极小，仅在 `_schedule_voice_reap` 末尾加一行）
2. K1 在 N1 合并后的 `main.py` 基础上 rebase 或 merge，处理 `_schedule_voice_reap` 附近（如 K1 重构了该函数）的合并冲突
3. 合并后运行 `tests/test_tts_path_safety.py`（含 `prepare_private_dependencies` 相关用例）及全量测试，确认 83 passed

如果 K1 重构了整个 overlap 机制，N1 修复需重新评估；但如果 K1 只改了配置加载路径（`VoiceCallSettings`、`load_settings`），则两者改动完全不重叠。

---

## 7. 交付清单

- [x] 1. 确认 active map = `_last_voice_event`，登记/清理/reap 路径逐行分析
- [x] 2. 确认是旧缺陷（r2_final 冻结包逐字相同），E4/H3/F6 均未引入
- [x] 3. 本机逻辑复现脚本（无需 AstrBot 完整环境），与线上症状吻合
- [x] 4. 最小修复方案（1 行）、影响面、验收用例、K1 合并顺序建议
- [x] 本文件：`docs/ACTIVE_GENERATION_LEAK_INVESTIGATION.md`

等待审计员复核。
