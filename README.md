# Codex Copilot v2（Desktop-Bound · AI Infra 四车道协同）

**Gemini 主控负责拆解、冻结基准、减法审查与人类交付；Codex Desktop 引擎在四条隔离车道中承担盲态打假、高风险代码实现、实证压测与 P0 盲审。**

`codex-copilot` 是一套面向 **Antigravity（Gemini 4 Neon + 稀缺 Opus 5.5 会诊）** 与本机 **OpenAI Codex Desktop（`gpt-6.2-astra` + `max` + `Fast`）** 的单文件零常驻协同工作流技能。它通过**行为风险分流 + 原生 Desktop UI 绑定 + 外部实证验收**解决多模型工程协作的三大核心痛点：

1. **避免重型胶水插件开销**：零常驻 MCP Server、零 Sidecar 进程、零 120s 心跳空转，直接复用官方 Codex Desktop UI（`codex://threads/<id>` 静默热打开 + `codex queue` + macOS 原生 `kqueue` 监听），人类随时可在官方 App 中实时观察、Steer 或点 Stop。
2. **避免粗心遗漏与过度防御并存**：按**行为风险**而非行数分工——把 CUDA/Triton/CUTLASS/TIRx Kernel、数值/stride/dtype 语义、CUDA stream 同步、调度状态机与跨文件联动交给细心的 Codex 在独立 `--detach` Worktree 中写严密，再由主控 Agent（Gemini）按**4 要素删护栏证明**做减法去冗余审查，重跑外部验收后合入。
3. **交付物零噪音污染**：Codex 止步于完整 Patch、结构化审查结论与实测原始数据（`metrics.json`/`run_meta.json`/原始日志）；全部面向人类的汇报、PR 描述、图表与论文叙事由主控 Agent 亲自执笔。

![Codex Copilot v2 四车道协同架构图](assets/architecture.png)

---

## 核心分工原则（按行为风险分流）

| 职责归属 | 负责内容 | 硬边界 |
| :--- | :--- | :--- |
| **主控 Agent（Gemini 4 Neon）** | 需求拆解、论文/源码分层导读、**冻结数值参考基准与容差**、低风险局部小改、**Lane D 减法审查与合入裁决**、全部图表/PR/论文交付 | 删任何护栏须过 **4 要素证明**；未实测推断必标“推测”；改同类入口必 `git grep` 查全 |
| **Codex Desktop 引擎（`gpt-6.2-astra` + `max` + `Fast`）** | 盲态反方方案打假、P0/P1/P2 盲审、压测/Profiling/远程 GPU 校验、独立窗口浏览器操作、**隔离 Worktree 高风险代码实现** | 严禁 `git commit`/`git push`；不写人类报告与图表；不把主仓或公共 `.git` 暴露给可写沙箱 |
| **稀缺会诊（Antigravity Opus 5.5）** | 仅限 3 类低 Token 单轮会诊：重大架构僵局终裁、诡异 Bug 两轮未解破局、重磅论文/PR 终稿单轮润色 | 须先由 GPT/Gemini 查证并压成 1 页自包含简报；严禁扫大仓库或跑循环调试 |

---

## 四条隔离工作车道（4-Lane Architecture）

根据任务类型按需加载对应细则，互不干扰：

1. **车道 A · 盲态方案打假与 P0 盲审**（[`references/lane-review.md`](references/lane-review.md)）
   - `--mode review` 在解析层强锁 `read-only`（禁止 `-s` 覆盖）。
   - **盲态双方案**：大架构/优化任务仅传用户原话与代码库/硬件约束（不喂主 Agent 草稿），合并时单列一致项、代码/硬件实证否决项与待拍板分歧。
   - **AI Infra 两级审查 + 2 轮熔断**：仅带精确触发路径的 P0（数值/精度错误、越界/竞争/死锁/OOM、CUDA Graph 破坏、静默慢路径 fallback、API/配置契约破坏、共享 GPU 违规）作阻断项；最多自动复审 2 轮，未收敛则压成 3 句话交人裁决。
2. **车道 B · 压测、Profiling 与远程 GPU 实证卸载**（[`references/lane-offload.md`](references/lane-offload.md)）
   - 所有即弃脚本与日志隔离在 `/tmp/codex-jobs/<task>/`；共享 GPU 机显式绑定 `CUDA_VISIBLE_DEVICES`、按记录 PID 停进程、严禁 `pkill -f`。
   - 强制 **Fail-Fast 与实证口径**：核对生效 backend/`ServerArgs`、CUDA sync + warmup、零静默降精度与 `max_abs`/`rtol`/`cos_sim`；远程验证 Lane D 候选时额外记录 `candidate_patch_sha256` 与实际导入模块/`.so` 路径。
3. **车道 C · Desktop 宿主独立窗口浏览器操作**（[`references/lane-computer-use.md`](references/lane-computer-use.md)）
   - 配合 `--transport desktop --require-desktop` 走 Codex Desktop 原生扩展管道（0 远程调试弹窗），且强制新建并复用**专属独立 Chrome 窗口**，严禁触碰用户个人标签页或短连接 `DevToolsActivePort`。
   - 遇登录/SSO/验证码、支付、对外发布或删除资源立即停手回报。
4. **车道 D · 隔离 Worktree 高风险代码实现与减法审查**（[`references/lane-implement.md`](references/lane-implement.md)）
   - `--worktree <slug>` 在源码仓与 `/tmp` 之外的私有目录（默认 `~/.local/state/codex-copilot/worktrees/`）以 `git worktree add --detach` 创建隔离工作树，源仓有未提交改动时默认拒签（需显式 `--base-ref` 才切基线），避免静默丢改动。
   - 外部原子 `job.json` + `dispatch.lock` 死绑 `1 个物理 Worktree ↔ 1 个固定 thread UUID`；通过 `DesktopTurnTracker` 将完成事件严格归属到本次入队的 `root_turn_id`，并发 UI 插话不误触发验收。
   - **宿主机完整 Patch 交接 + 外部 `--verify-cmd`**：通过独立临时 `GIT_INDEX_FILE` 导出包含新增 `.cu`/`.py` 文件、修改、删除与权限位的完整 `binary/full-index` patch，并在 turn 确认结束后从外部（`shell=False`）独立执行权威验收命令。
   - **退出码硬契约**：`0`（已验证通过）、`3`（已交付未配置验收）、`4`（外部验收失败）、`2`（参数/脏仓/绑定/策略错误）、`1`（传输失败或归属歧义）、`124`（超时）、`130`（UI Stop / 本地 SIGINT）、`143`（SIGTERM）；非 0 一律保留 Worktree，支持 `--mode attach` 无重发重挂与 `--mode verify` 减法后复验。

---

## 快速上手（`scripts/codex_runner.py`）

```bash
# Lane A：强锁只读的快速 Diff 盲审（静默热打开至 Codex Desktop）
python3 scripts/codex_runner.py \
  --mode review \
  --cwd /absolute/path/to/repo \
  --title "[Review] uncommitted diff" \
  -- --uncommitted

# Lane D：隔离 Worktree 高风险实现 + 外部权威验收
python3 scripts/codex_runner.py \
  --mode exec \
  --require-desktop \
  --cwd /absolute/path/to/repo \
  --worktree fused-rmsnorm-fix \
  --title "[Impl] fused_rmsnorm stride fix" \
  --prompt-file /tmp/codex-jobs/fused-rmsnorm-fix/brief.txt \
  --verify-cmd "pytest -q tests/test_rmsnorm.py"

# Lane D：超时/中断后无重发重挂观察，或 Gemini 减法审查后独立复验
python3 scripts/codex_runner.py --mode attach --cwd /absolute/path/to/repo --worktree fused-rmsnorm-fix
python3 scripts/codex_runner.py --mode verify --cwd /absolute/path/to/repo --worktree fused-rmsnorm-fix
```

---

## 目录结构

```text
codex-copilot/
├── SKILL.md                      # 四车道路由入口、零降级模型锁、宏观编排与全局安全红线
├── README.md                     # 项目架构说明与使用手册
├── scripts/
│   └── codex_runner.py           # 零外部依赖单文件 Python 执行器（Desktop 绑定、Turn 归属、Lane D Worktree 与外部验收）
├── references/
│   ├── lane-review.md            # 车道 A：盲态方案打假、AI Infra P0/P1/P2 盲审模板与 2 轮熔断
│   ├── lane-offload.md           # 车道 B：即弃脚本隔离、GPU/PID 护栏、Benchmark 与远程校验契约
│   ├── lane-computer-use.md      # 车道 C：Desktop 宿主分流、--require-desktop、独立 Chrome 窗口与停手红线
│   └── lane-implement.md         # 车道 D：Worktree 生命周期、4 要素删护栏证明、退出码契约与安全合入清理
├── tests/
│   └── test_codex_runner.py      # 发布门禁回归单测（只读强锁、并发 Turn 回放、新文件 Patch 往返、退出码契约）
└── assets/
    └── architecture.png          # Codex Copilot v2 四车道架构图
```

---

## 安装与测试

### 前置依赖

- 本机已安装并登录 OpenAI Codex CLI / Codex Desktop（macOS 自动优先使用 `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`）
- Python 3.9+（`scripts/codex_runner.py` 仅依赖 Python 标准库）

### 运行回归单测

```bash
python3 tests/test_codex_runner.py
```

### 注册技能

- **Antigravity**：克隆仓库后，在 `~/.gemini/config/skills.json` 的 `entries` 中添加仓库路径：
  ```json
  { "path": "/absolute/path/to/codex-copilot" }
  ```
- **Claude Code**：将本仓库克隆或软链接至 `~/.claude/skills/codex-copilot`
  ```bash
  git clone https://github.com/qq1060/codex-copilot.git ~/.claude/skills/codex-copilot
  ```
  > 注意：请勿将本技能同时安装到 `~/.codex/skills` 中，避免 Codex 递归调用自身。
