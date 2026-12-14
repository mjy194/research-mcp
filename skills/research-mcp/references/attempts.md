# 本地尝试台账

单个研究根使用 `benchmark/skill-loops/knowledge/attempts.jsonl`。仅本地 `scripts/attempts.py` 追加 begin、finish、alias；MCP 不登记、不接管执行。使用可信本地项目及自己核对过的文件，避免多机同时写同步盘。文件锁只覆盖追加与复查，不覆盖整个实验。哈希链检测历史不一致，不是签名，也无法单独发现整段尾部丢失。损坏或截断时停止写入，保留现场。

### 登记流程

以下为 POSIX shell 示例。令 `tool` 为所安装 Skill 下 `scripts/attempts.py` 的绝对路径，`project` 为研究根，`round` 为本轮目录，`py` 为可信 Python 解释器。用新文件保存每次回执，不重复执行已成功的写入。

```sh
ledger="$project/benchmark/skill-loops/knowledge/attempts.jsonl"
"$py" -I "$tool" --ledger "$ledger" lookup --hypothesis repeated-allocation
"$py" -I "$tool" --ledger "$ledger" --out "$round/preflight.json" check --candidate "$round/candidate.json"
# 先读 preflight。只在允许时登记；review 另见下文。
"$py" -I "$tool" --ledger "$ledger" --out "$round/begin.json" begin --attempt trial-001 --candidate "$round/candidate.json"
# 仅在 begin 成功并返回 can_execute=true 后开展获准工作。收集完证据再执行：
"$py" -I "$tool" --ledger "$ledger" finish --attempt trial-001 --result "$round/result.json"
"$py" -I "$tool" --ledger "$ledger" lookup --attempt trial-001
```

`check` 只读，`--out` 另写新回执；`begin` 加锁重新检查。若输出回执时失败，先按 attempt ID 查询。退出码 0 为查询或登记成功，3 为 skip / reuse / resume，4 为 review，2 为输入或记录异常。非零不是自动重跑信号。

安装同版 `research-mcp` 包后，可给 check、begin **同时**在子命令前加 `--evidence-root "$project"`。历史文件缺失或旧路径在研究根之外时，仅按已登记 SHA-256 复核本地 [证据索引](memory.md) 中的替代副本。不装服务也可用直接路径，但无法验证已迁移副本。原路径仍在而内容变化、索引不可用或验证失败须 review。finish 仍要求本轮冻结文件在原位，不能用替代件通过。

### 输入

`candidate.json` 包含：

- `schema` 为 `researchmcp-candidate.v1`。兼容旧 v1 输入和账本，向老账本追加时沿用原事件 schema，不重写旧行。
- `hypothesis_id` 标识原因，`intervention_id` 标识机制，`description` 说明改动与预期。ID 长度 1–120，小写字母或数字开头，允许点、短横和下划线。
- `target` 含 `project`（稳定、真实的项目绝对目录）、`component`；跨主机使用时从第一轮起另设稳定的 `project_id`。旧记录只有路径时需人工核对迁移关系，不因新路径未命中就重跑。
- `scope` 含 metric、window、architecture、workload_sha256（真实输入清单完整哈希）、非空对象 config。仅加实际影响结果的维度；时间戳、临时目录不属于范围。
- `dependencies` 为相关源码及配置文件的非空数组，每个引用含唯一 key、绝对 path、可选预期 sha256。选择的集合要覆盖影响假设的代码。脚本计算实际哈希；只移动相同内容的依赖不算机制变化。
- `baseline` 和 `plan` 各为冻结文件引用（绝对 path、可选 sha256），见 [六道门](gates.md)。

先查相同假设和近似机制。确认同义后可用 `alias --kind hypothesis --alias <旧ID> --canonical <规范ID>`，或 kind 为 intervention。不要改名规避失败记录，也不要由一个实现失败否定全部路线。

### 预检与重试

| decision | 行动 |
|---|---|
| allow | 阅读 related_attempts 后可申请 begin |
| reuse | 已接受且条件一致，复用证据，保留回归检查 |
| skip | 条件一致且已有无收益、退化或正确性失败，换实质不同的机制 |
| resume | 续接原 attempt，先查现场，不另开 |
| review | 核对条件变化、冲突、证据缺口或未决结论，不能直接开工 |

仅 review 可在 begin 后加 `--revisit "$round/revisit.json"`。记录 reason、全部 matched_attempts 对应的 prior_attempts、expected_observation，以及非空 changes 数组，每项写 kind、description、evidence 文件引用。kind 是 scope、dependency、measurement（原无效或未决且真实改变计划）或 evidence_recovery（有缺失且提供补救依据）。优先恢复原证据。未解决的活动尝试、单纯换版本名、重建同一基线不能借此重开。证据冲突须引入可区分的新条件。

### 结案

`result.json` 写 verdict、reason、evidence（非空的绝对文件引用数组）、gates 和 revisit_when。六门字段见 [判据](gates.md)。门内 evidence 是已登记文件的绝对路径数组；pass 和 fail 不能为空。correctness、structure 标 pass 时须另写正整数 executed 表示实际执行数。失败与无效尝试也须真实证据。冻结基线或计划漂移且无法恢复时只能登记 validity=fail 并结为 invalid，已有正确性失败则保留 correctness_failed。每条尝试只 finish 一次。
