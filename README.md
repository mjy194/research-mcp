# research-mcp

让下一次研究从上次的证据继续，而不是重跑一次。

- **[Codex Skill](skills/research-mcp/SKILL.md)** 负责研究、基准测试、优化验证与交接。当前会话按预算推进，本地脚本登记尝试。
- **[MCP 服务](researchmcp/)** 以 stdio 提供五个只读工具。它只读取已有材料，不执行实验、不写台账、不清理磁盘。

两者使用同一个研究目录，可以分别安装。基础运行只需 Python 3.10+ 标准库。无需外部数据库或 Basic Memory。

## 使用

从 [research-mcp 仓库](https://github.com/mjy194/research-mcp) 根目录运行以下命令。将 `project` 指向**已有的研究目录**，不必是本仓库；请只选本次允许读取的可信目录，避免把整个用户目录作为根。一个服务实例对应一个研究根。

### 1. 安装 MCP 服务

```sh
project="/absolute/path/to/research-project"
python3 -m venv .venv
py="$PWD/.venv/bin/python"
"$py" -m pip install .
codex mcp add research-mcp -- "$py" -I -m researchmcp --root "$project"
```

Python 模块仍叫 `researchmcp`；安装后也可用 `research-mcp` 命令，旧命令 `researchmcp` 仍可用。已有 MCP 配置无需修改。如果旧版包已装在同一个环境里，建议新建虚拟环境安装。

Windows 下用 `.venv\Scripts\python.exe` 的绝对路径代替 `$py`。其他 MCP 客户端使用同样的命令和参数。开发时也可直接在可信的仓库根运行 `python3 -m researchmcp --root "$project"`，等待客户端发来逐行 JSON-RPC 请求；不启动监听端口。

### 2. 安装 Skill

把 `skills/research-mcp/` 整个目录复制到 Codex 的 skills 目录。下面的命令拒绝覆盖已有安装。若只用 Skill，可以用本机 Python 代替 `"$py"`，不必安装服务。

```sh
"$py" -I -c 'import os, shutil; from pathlib import Path; home = Path(os.getenv("CODEX_HOME") or (Path.home() / ".codex")); shutil.copytree("skills/research-mcp", home / "skills/research-mcp")'
```

在可用该 Skill 的 Codex 会话中试试：

> $research-mcp 只读接续当前项目的延迟研究。查最近一次失败的原因、证据是否还在、下一步还缺什么。不要新跑实验。

如果只需查资料，直接调用 MCP 即可。若授权持续研究，Skill 默认至多 6 轮或 60 分钟，先到即停。不会因读到历史计划就扩大授权。

## 数据放在哪里

```text
<project>/
├── mem/
│   ├── README.md                       # 按问题索引
│   ├── <主题>_YYYYMMDD/README.md         # 结论、失败路线、条件和下一步
│   └── evidence.jsonl                  # 可选：证据 ID → 文件或 ZIP 成员
└── benchmark/skill-loops/
    ├── knowledge/attempts.jsonl        # 本地追加式尝试台账
    └── <run>/
        ├── state.json                 # 当前任务状态
        └── rounds/0001/               # intent、outcome、必要的逐次观测和回执
```

空目录可直接查询，不会自动生成示例记录。项目内相对路径用 `/`。先查主题，再按需取证据，避免把历史日志、源码树和可重建产物整份复制到记忆目录。只在本地保存真实数据，仓库中不需要提交任何实际研究记录。

旧项目沿用原台账位置，无需导入、改名或重写哈希链。写入端和查询端兼容原 v1 事件。只允许一个本地写入源，不在多机同步盘并发追加。新项目建议给候选设置稳定的 `target.project_id`。参见 [登记与恢复](skills/research-mcp/references/attempts.md)、[归档与空间](skills/research-mcp/references/memory.md)。

## MCP 工具

| 工具 | 输入与边界 |
|---|---|
| `project_status()` | 最近的 run、活动尝试及索引数量，不代表任务已验收 |
| `recall(query, limit=5, include_bm=false, bm_query?)` | 按关键词查主题与尝试，limit 为 1–10，默认只查本地 |
| `evidence(id, verify=false)` | 按证据 ID、SHA-256 或尝试 ID 定位。显式 verify 才读字节核验；不会解压到磁盘 |
| `compare(baseline, candidate)` | 读取两份项目相对路径的 JSON。条件和正确性匹配才给描述性差值 |
| `disk_preview(planned_bytes=0, staging_bytes=0, reserve_bytes=0)` | 盘点目录并估算当前卷预算。输出峰值、临时空间、最低余量都用字节；候选量不是可回收量 |

MCP 文件读取限普通文件，不跟随符号链接、硬链接或目录联接。台账和证据索引的服务读取上限分别为 8 MiB、1 万行、每行 1 MiB。检查 `scan.skipped`、`truncated` 等标记，未命中不等于从未尝试。证据校验限普通文件或展开后单成员 512 MiB、ZIP 本身 64 MiB。仅支持普通单卷 ZIP（不含 ZIP64），中央目录最多 1 MiB、4096 项，目标成员限 STORE 或 DEFLATE。不可用、校验不一致、未校验和已校验是不同状态。文件一致不代表结论正确。

例如 `compare` 的两份文件可使用如下结构（合成数字）：

```json
{
  "cell": {
    "metric": "latency", "unit": "ms", "window": "request",
    "workload": "demo", "config": "single-thread", "machine": "local"
  },
  "build": "a",
  "values": [12, 11, null, 13],
  "correctness": "pass"
}
```

另一份文件保持完整 `cell` 不变，`build` 改为 `"b"`，`values` 为 `[10, 9, 11]`。中位数差为候选减基线，即 −2 ms；基线有一条无效值。这不是性能通过结论。真正的优化还需要 [六道门](skills/research-mcp/references/gates.md)。

## 可选：检索 Basic Memory 已发布知识

以下启动配置二选一。不要把私有研究目录整体接到共享检索端。

- `--bm-published <目录>`：本地只读检索已发布的 Markdown 镜像。
- `--bm-url <HTTPS MCP 端点> --bm-project <已发布项目>`：连接支持 `bm_search` 的独立项目。按需从进程环境注入 `RESEARCHMCP_BM_TOKEN`，不要写进仓库或命令行。仅在允许该目标及查询内容时使用。

两种配置都要显式 `include_bm=true`。远端还必须单独给出可分享的 `bm_query`，不会自动转发本地 query；失败不会把远端不可用解释为“无历史”。不向远端同步台账或上传原始材料。

## 验证

```sh
python3 -B -m unittest discover -s tests -v
python3 -B skills/research-mcp/scripts/attempts.py --help
```

测试使用独立临时目录与合成记录。Skill 台账测试包括重复登记、断点恢复、旧格式、证据迁移、错误哈希与门禁。真实项目的测量口径与结果仍需单独核对。
