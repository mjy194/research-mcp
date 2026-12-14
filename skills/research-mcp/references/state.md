# 按轮交接

从用户指定的研究根目录开始。新 run 使用未占用、稳定的短 ID，不能命名为 `knowledge`。恢复旧 run 时先看最后一轮原始材料和台账；不要仅凭描述判定已经做过。涉及旧状态格式时先核实字段，不原地重写无关工具的记录。

```text
benchmark/skill-loops/
  knowledge/attempts.jsonl
  <run>/state.json
  <run>/rounds/0001/intent.json
  <run>/rounds/0001/outcome.json
```

- **state.json**：`schema=researchmcp-skill.v1`、goal、project、scope、acceptance、mode、stage、status、budget、active_round、next_action、history。预算包括已用轮次、已用时间、上限和修改原因。history 用路径引用各轮，不内嵌日志。当前状态只在已有结果落盘后更新，先写同目录临时文件再原子替换。
- **intent.json**：动作前记录问题、假设、单一变量、输入、配置、计划、通过条件、否证条件和预定输出。需要测量时加主指标、保护指标、窗口和基线。优化另存 candidate、preflight、begin、可选 revisit，保留 attempt_id。
- **outcome.json**：动作后记 stage、status、summary、next_stage、next_action；evidence 每项写 path、locator、claim 和实算 sha256，checks 每项写 name、status、evidence。先保存证据和适用的 finish，再写 outcome、更新 state、回写主题。不要覆盖已完成轮次。

## 恢复顺序

1. 有 intent、无 outcome：核对实际产物、版本和日志。动作是否执行不明确时先查证，不盲目重跑。
2. 有 begin、无 finish：先 `lookup --attempt`，复用活动 ID 与原计划。已有有效输出就复算；不确定的检查写 unknown。意外中断不伪造结果。已有 finish、缺回执或 outcome 时从台账恢复交接，不再 finish。
3. 有 outcome、状态滞后：从最新可核对的结果补状态。修正结论或变更口径另开编号，引用原轮。
4. 分开标记 active、complete、paused（用户要求）、budget_exhausted、blocked。记清阻塞与最小可验证下一步。一条候选的无收益不表示整个目标已完成。
