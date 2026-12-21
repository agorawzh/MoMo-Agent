# Dive 待修复 · 表单控件绑定失败，连续填写时丢失后续指令

**P0 · 待修复，暂停施工**　2026-12-21，MoMo Agent 0.8.45，生产网关 `7f0c3319`（Hackday 基线、Qwen3-ASR、JEV 六分类旁路）。

在 Outlook 新建邮件、输入联系人显示名、选中候选人，随即口述主题。两次实测均未完成主题填写。正文、会议纪要提取和实际投递均未验证，转录中也没有明确的最终发送指令。复测使用测试草稿和合成内容，不向真实联系人发信。

## 两次实测的失败位置

| 阶段 | 观测 | 尚未确认 |
| --- | --- | --- |
| 第一次，选择收件人后追加主题 | 打开 Outlook 重试成功。新建时一次 `ax_press` 成功，后续控件操作返回 `outcome_unknown`。收件人文字通过 `ax_insert` 写入并核验。选择候选人的点击在任务修订后才返回 `dispatched=true`。主题指令到达 Mac 时，`steer` 返回 `busy`，工具结束。 | 联系人是否已解析成有效地址，以及 Mac 哪项忙碌条件未满足。 |
| 第二次，组合指令 | 网关合并并派发任务。前三次预检依次返回 `target_changed`、`binding_changed`、`target_changed`，两次刷新后失败。 | 点击实际命中了哪个控件，是否受候选层或布局变化影响。 |
| 第二次，单独口述主题 | 两次聚焦均返回 `binding_changed`。第二次仍为 `retryable=true`，网关因已刷新过一次而以 `editor_changed` 停止。两项任务合计五次预检均为 `dispatched=false`。 | 六次观察均列出 104 个控件，`truncated=true`、`fields_complete=false`。仅凭这些标记无法认定主题字段缺失。 |

## 修复与验收清单

- [ ] **P0 控件定位**　在 [VoiceComputer](../../Apps/MacApp/Desktop/VoiceComputer.swift) 与 [ElementBinding](../../Vendor/OpenDive/Sources/FreefallCore/ElementBinding.swift) 区分身份、几何、焦点、实际命中和授权失效原因。按步骤关联回执，不记录地址、正文或截图。
- [ ] **P0 可重试拒绝**　在 [字段执行逻辑](../../Services/LiveVoice/computer_agent.py) 中验证连续两次预检拒绝后控件恢复的情形。仅在确认未派发、授权仍有效且目标可重新定位时有界恢复。已派发或结果未知时先核实，避免重复输入。
- [ ] **P0 任务接续**　在 [Dive](../../Services/LiveVoice/realtime/dive.py) 和 [CallTasks](../../Services/LiveVoice/realtime/tasks.py) 验证前一步回执迟到、Mac 暂忙及用户继续说话的交错。回执明确后可继续填写主题，停止、改口、撤权后不得重放旧指令。
- [ ] **P0 结果核验**　区分输入显示名、选中候选和地址解析成功。测试同名、无匹配、候选层遮挡。确认目标唯一后，主题与正文各写入一次并逐字段读回。
- [ ] **适用范围**　用 Outlook 草稿和另一种带自动补全的表单复测。复用现有 Pipecat、OpenDive 和 Freefall 的生命周期与回执，不依赖应用名、固定坐标或特定收件人。
- [ ] **P1 单独评估**　控件表不完整、应用及品牌名转录错误、Qwen 中间稿解析异常。分别记录其对具体步骤的影响。
