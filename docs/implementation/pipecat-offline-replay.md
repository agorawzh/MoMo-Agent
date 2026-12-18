# MoMo Agent 实时语音 · PR A 离线验收

2026-12-19 · [施工方案 §8](../plan/pipecat-live-voice.md) · Python 3.13 · Pipecat 1.19.0

## 运行

在仓库根目录执行。首次运行由 uv 安装[独立回放依赖](../../Services/LiveVoice/requirements-replay.txt)。依赖已缓存后可给 uv 加 `--offline`。

```sh
uv run --no-project --python 3.13 --with-requirements Services/LiveVoice/requirements-replay.txt python -B -m Services.LiveVoice.realtime.replay Services/LiveVoice/realtime/bilibili.json
uv run --no-project --python 3.13 --with-requirements Services/LiveVoice/requirements-replay.txt python -B -m unittest discover -s Services/LiveVoice -p 'test_*.py'
```

[样例](../../Services/LiveVoice/realtime/bilibili.json) 按 TEN 的 `aligned_periodic_asr_result` 字段合成，时间、语句、模拟模型决策与 Mac 回执均由文件提供。[回放器](../../Services/LiveVoice/realtime/replay.py) 读取单轮输入，每行输出一个事件处理结果。它使用 Pipecat 原生转录帧，所有派发仅写入内存。下表中的时间为伪时钟输入，真机速度由后续联调测量。

| 相对时间 | 事件 | 累计模拟派发 | 当前候选 |
| --- | --- | --- | --- |
| 600ms | 目标尚缺 | 无 | 无 |
| 1150ms | 第 3 个窗口后，模型提出打开首页 | A 打开 B 站 | 无 |
| 1800ms | 搜索英伟达 | A | B 搜索英伟达 |
| 2100ms | 改成 AMD | A | C 搜索 AMD |
| 2200ms | 窗口 5 迟到、6 重放、旧模型返回 | A | C |
| 3050ms | 语义结束，等待 final | A | C、D 按播放量排序 |
| 3100ms | 同窗口晋升 final | A、C | D |
| 3600ms | C 收到确认 | A、C、D | 无 |
| 4100ms | D 收到确认 | A、C、D 均已核实 | 无 |

## 接口与验证

- [网关](../../Services/LiveVoice/sessions.py) 保留原有建会入口。传入实验引擎并由服务端明确选中时，只有新拨出通话可进实验路径。当前生产入口使用 ConvAI。邀请始终保留 ConvAI 开场白。建会事务保存引擎和四个公开 RTC 字段，凭据按需签发。旧数据库原地迁移。[路由测试](../../Services/LiveVoice/test_sessions.py) 模拟启动回执丢失、进程重建、重复启停及旧历史恢复。
- [事件适配](../../Services/LiveVoice/realtime/events.py) 将 TEN 帧时间减去首帧时间，截去滑窗早于语音段的预卷。回放使用 `sentence_text` 作为累计文本。模型样例绑定语音段、窗口、序号与计划版本。工具批次进展、轮询回执与重连连续性由模拟事件提供。
- [回归用例](../../Services/LiveVoice/test_realtime.py) 覆盖乱序、冲突 final、改口、停止、页面核验、断线、15 秒失联、90 秒总预算及 60 批连续无进展。归档用临时 SQLite 和实际 Mac 写入入口，重复投递后读回三条消息。首段起止为 `1800000012500–1800000014300` 毫秒。未确认播放的部分被排除。
- 本地语音套件 124 项通过。核心运行时 440 项，跳过 7 项，其余通过。架构检查通过。PR B 接入真实 TEN 事件桥、RTC 和语音播放。PR C、D 分别验证真实模型决策和 Mac 派发。
