# Codex Copilot

**主控大脑执笔代码与汇报，Codex CLI 退居纯幕后承担审查、跑数与界面操作。**

`codex-copilot` 是一套面向 Antigravity 与 Claude Code 的协同工作流技能（Skill）。它通过清晰的读写边界解决跨 Agent 协作中的两个常见痛点：
1. **代码过度设计**：防止外部 Agent 往主代码库塞入多余的抽象层、泛化接口与防御性兜底逻辑。
2. **交付物噪音污染**：防止实验报告、图表与表格混入冗长的校验哈希、临时文件路径与难以理解的内部代号。

![Codex Copilot 设计架构图](assets/architecture.png)

---

## 核心分工原则

| 职责归属 | 负责内容 | 约束边界 |
| :--- | :--- | :--- |
| **主控 Agent（大脑与唯一作者）** | 需求拆解、架构决策、**编写全部生产代码**、**生成报告 / 图表 / 对比表**、最终采纳裁决 | 始终掌握代码仓库写权限与人类阅读层的表达品味 |
| **Codex CLI（纯幕后引擎）** | 只读逻辑挑刺、一次性评测与数据处理脚本执行、独立窗口界面操作 | **不改主仓源码，不写人类报告，不画汇报图表**，仅回传结构化机器数据 |

---

## 三条隔离工作车道

根据任务类型按需加载对应细则，互不干扰：

1. **车道 A · 只读代码与方案挑刺**（[`references/lane-review.md`](references/lane-review.md)）
   - 锁定只读沙箱审查代码变更或设计方案，仅允许报告可复现的逻辑、并发、契约破坏与热路径性能退化（附具体触发场景与最小改法）。
   - 主控 Agent 对每条意见独立核实并做三档裁决：**采纳（Accept）**、**简化采纳（Simplify）**、**驳回过度设计（Reject）**。
2. **车道 B · 一次性脚本与评测跑数**（[`references/lane-offload.md`](references/lane-offload.md)）
   - 所有即弃脚本与中间产物隔离在 `/tmp/codex-jobs/`，不触碰共享源码目录；驱动共享 GPU 机器时显式绑定分配卡号、按精确 PID 停进程（禁用 `pkill -f` 宽匹配）。
   - 强制 **Fail-Fast** 契约（禁止静默吞错或兜底造假数据），交付终点止步于 `metrics.json`、实际生效的服务参数与原始输出样本；主控 Agent 抽检无误后亲自绘制图表与结论。
3. **车道 C · 桌面与浏览器操作**（[`references/lane-computer-use.md`](references/lane-computer-use.md)）
   - 首次访问网页强制新建并复用专属浏览器窗口，严禁触碰或覆盖用户正在使用的个人浏览器窗口与标签页。
   - 遇到账号登录、验证码、支付、对外发布或删除资源等不可逆节点时立即停手回报。

---

## 宏观任务省流编排机制

每次新建 `codex exec` 会话均带有插件与工具描述的固定冷启动开销，技能内置四道成本阀门：

- **小事本地直办**：3 步以内可通过本地检索或轻量编辑完成的事项由主控 Agent 直接闭环，不拉起外部进程。
- **同类粗粒合单**：同一实验的多档参数扫描、日志解析与指标汇总合并为 **1 张封闭工单**，在单会话内复用上下文缓存连续跑完。
- **并发封顶与互斥**：最多并行运行 **2 个** 独立长耗时任务，且强制隔离临时目录与 GPU 卡号；前置关卡一旦证伪假设，立即裁剪后续待派工单。
- **分级推理与限次续接**：仅深度代码审查启用高推理档位，评测跑数与界面操作默认使用中等档位；单工单最多通过 `resume` 续接 **2 轮**。

---

## 目录结构

```text
codex-copilot/
├── SKILL.md                      # 技能路由入口、模型预检、省流编排阀门与全局安全红线
├── scripts/
│   └── codex_runner.py           # 零依赖 Python 流式执行器（stdin 管道、JSONL 监控、心跳与进程组回收）
├── references/
│   ├── lane-review.md            # 车道 A：反过度设计审查提示词与三档裁决规范
│   ├── lane-offload.md           # 车道 B：即弃脚本隔离、GPU/PID 护栏与原始数据交差契约
│   └── lane-computer-use.md      # 车道 C：独立浏览器窗口规则与敏感操作停手红线
└── assets/
    └── architecture.png          # 系统架构图
```

---

## 安装与使用

### 前置依赖

- 本机已安装并登录 OpenAI Codex CLI（`codex --version`）
- Python 3.10+（`scripts/codex_runner.py` 仅使用标准库，无需额外安装依赖）

### 注册技能

- **Claude Code**：将本仓库克隆或软链接至 `~/.claude/skills/codex-copilot`
  ```bash
  git clone https://github.com/qq1060/codex-copilot.git ~/.claude/skills/codex-copilot
  ```
- **Antigravity**：克隆仓库后，在 `~/.gemini/config/skills.json` 的 `entries` 中添加仓库路径：
  ```json
  { "path": "/absolute/path/to/codex-copilot" }
  ```
  > 注意：请勿将本技能同时安装到 `~/.codex/skills` 中，避免 Codex 递归调用自身。

### 对话触发示例

在主控 Agent 对话中按需点名即可唤起对应车道：
- **审查变更**：「改完后用 codex review 一下，你来把关是否采纳」
- **外包跑数**：「把这几档并发的 SGLang 评测丢给 codex 去跑，拿到原始数据后你来出对比图和结论」
- **宏观协同**：「配合 codex 一起排查并优化这个模型的解码延迟」
