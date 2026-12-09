# tianwen-cryptanalysis

一个 **DeepSeek Harness（DSH）插件**，把 [天问 Tianwen Agent](https://github.com/DayanCryptoLab/WishfulCryptanalysis)
封装成可安装、可编排的密码分析技能。

天问是论文 *Do Alice and Bob Dream of the Oracle? Wishful Cryptanalysis*
（IACR ePrint 2026/2965）随附的多智能体密码分析引擎：事件驱动的 `@lead` 协调器派生专职子智能体，
一个 SHA-256 钉死的 oracle 对每个候选解给出接受或拒绝，四层记忆把已验证的知识带过轮次。

这个插件只坚持一件事：**没有 oracle 回执的结论不算结论。**

---

## 它解决什么问题

跑一次密码分析，真正麻烦的从来不是"让模型想个思路"，而是下面这条链路上的每一环：

- 挑战怎么写成机器可执行的验收标准，而不是一段描述；
- oracle 的摘要怎么钉死，避免智能体改验证器给自己放行；
- 开跑之前怎么确认这个目标真的可解，而不是烧掉几百次调用才发现规格和 oracle 对不上；
- 跑起来之后怎么在不消耗上下文的前提下看进度；
- 结论怎么导出成一份能引用的证据，而不是一段自述。

插件把这条链路做成 10 个子命令 + 2 个辅助脚本，全部可脚本化、可用 `--json` 取结果。

## 能力

| 能力 | 怎么用 |
| --- | --- |
| 环境自举 | 在 vendored 引擎上建独立 venv，探测依赖 |
| 挑战编译 | 自动计算 oracle 的 SHA-256、合并安全默认值、校验字段契约 |
| 可解性证明 | 提交已知正确答案，先证明目标可达再花预算 |
| 战役编排 | 前台或后台启动，可覆盖预算与权限 |
| 零成本监控 | 直接读 SQLite ledger，不产生模型调用 |
| 中途干预 | 把操作者指令投到共享看板并唤醒 lead |
| 证据导出 | markdown / JSON 报告，含回执、开销、范围声明 |
| oracle 审计 | 证明每个内置 oracle 都拒绝空 witness |
| 断点续跑 | 补预算后继续，保留记忆与"墓地"文件 |

## 安装

仓库根目录**就是** DeepSeek Harness 插件包。`package.json` 里的 `dsh.bundle.patch` 指向 `cordis.patch.yml`，
该 patch 挂载一行 Cordis 记录，`lib/index.js` 再通过 `ctx.skills.registerProvider` 注册技能。
这与官方 `dsh-skill-badge` 用的是同一套机制，所以不需要额外技能根目录，也不用改配置。

```bash
# 从本地检出安装
dsh plugin --profile web add "file:/absolute/path/to/tianwen-cryptanalysis"

# 或直接从 GitHub 安装
dsh plugin --profile web add "github:zzz828ai/tianwen-cryptanalysis"
```

`dsh plugin add` 会把包写进 `dsh.profile.bundles` 并装到 profile 的 `node_modules`。启动前确认挂载：

```bash
dsh --profile web --dump-config | grep tianwen
```

从本地目录安装时，把 `/absolute/path/to/tianwen-cryptanalysis` 换成实际绝对路径。
`TIANWEN_HOME` 无需手工设置：DSH 加载技能时会注入实际插件根目录，控制脚本也会自行定位 `vendor/`。

## 模型配置

插件不绑定模型供应商。任何兼容 OpenAI Chat Completions 的端点都能用——云端 API、私有网关、
本地 vLLM / Ollama（OpenAI 兼容模式）都一样。复制模板，改三处即可：

```bash
cp skills/tianwen-cryptanalysis/assets/model.template.json model.json
```

```json
{
  "endpoint": "https://your-endpoint/v1/chat/completions",
  "api_model": "your-model-name",
  "api_key_env": "TIANWEN_API_KEY",
  "models": { "default": { "description": "Default model for all roles" } }
}
```

- `endpoint`：完整的 chat-completions 地址。
- `api_model`：供应商侧的模型名。
- `api_key_env`：存放密钥的**环境变量名**，名字由你决定；密钥本身不写进配置文件。
  也可以改用 `api_key_file` 指向一个只存密钥的文件（建议绝对路径）。
- `models`：可选的模型别名表。只用一个模型时保留 `default` 即可；挑战里的 `lead_model` 留空即使用默认模型。

导出密钥，并让后续命令都使用这份配置：

```bash
export TIANWEN_API_KEY='...'
export TIANWEN_MODEL_CONFIG="$PWD/model.json"   # 也可每次传 --model-config model.json
```

本地免密钥端点（例如 Ollama）在配置里加 `"allow_empty_key": true`，`doctor` 就不再要求密钥。
模板里的占位地址和 `your-model-name` 会被 `doctor` 明确拒绝，避免拿未修改的模板误以为可用。
模型配置是**必填项**：插件不会隐式回退到任何供应商；上游自带的 `configs/models/glm.json`
只是一个示例，需要时可以显式传给 `--model-config`。

## 快速开始

以下命令在插件根目录执行，并假定上一节的模型配置已经完成：

```bash
# 1. 建环境（核心依赖）
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py install

# 2. 体检：解释器、依赖、编译器、模型配置与密钥、oracle 清单
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py doctor

# 3. 编译挑战（自动钉住 oracle 摘要）
python skills/tianwen-cryptanalysis/scripts/compile_challenge.py \
    skills/tianwen-cryptanalysis/assets/challenge.template.json -o challenge.json --verify-oracle

# 4. 花预算之前先证明它可解
python skills/tianwen-cryptanalysis/scripts/preflight_challenge.py challenge.json --witness '{"key_hex":"a73d"}'

# 5. 后台开跑并观察
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py run --challenge challenge.json --background
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py status --follow

# 6. 导出证据
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py report <campaign_id> -o results/report.md
```

预算耗尽后继续，而不是重开一个丢掉记忆的战役：

```bash
python skills/tianwen-cryptanalysis/scripts/tianwen_ctl.py resume <campaign_id> --add-calls 200 --background
```

## 命令参考

`tianwen_ctl.py`（操作者控制面）

| 子命令 | 作用 | 常用参数 |
| --- | --- | --- |
| `doctor` | 体检，返回 `ready` 与逐项结论 | `--model-config` `--json` |
| `install` | 建 venv 并安装 vendored 源码 | `--scientific` 加装 numpy/scipy/z3/pysat |
| `run` | 新建并启动战役 | `--challenge` `--model-config` `--background` `--max-calls` `--max-tools` `--parallel` `--guidance` `--allow-shell` `--enable-web` |
| `resume` | 续跑已有战役 | `--add-calls` `--add-tools` `--model-config` `--guidance` `--parallel` `--sync-compute` `--background` |
| `status` | 读 ledger 看进度 | `<campaign_id>` `--follow` `--interval` `--json` |
| `list` | 列出全部战役 | `--json` |
| `post` | 给运行中的战役投递指令 | `<campaign_id> "<message>"` |
| `report` | 导出验证报告 | `<campaign_id>` `-o <path>` `--json` |
| `doctor-oracles` | 证明每个内置 oracle 拒绝空 witness | `--json` |
| `serve` | 起本地 Web Console | `--model-config` `--host` `--port` |

`--json` 和 `--data-dir` 放在子命令前后都有效。数据目录默认 `runs/`，可用 `TIANWEN_DATA_DIR` 覆盖。
模型配置必须显式提供，优先级是 `--model-config` > `TIANWEN_MODEL_CONFIG`。

**平台约束：** 上游的 shell 执行、多种子 solver 验证门和 RSS 资源守卫通过 `/bin/bash` 与 POSIX
进程组实现；这些可选能力请使用 Linux、macOS 或 WSL。Windows 原生环境仍可运行默认的禁 shell
挑战，`doctor` 会把该约束列为 warning，而不会误报整个环境不可用。

另两个脚本：

- `compile_challenge.py`：草稿 JSON → 已钉摘要、已补默认值、已校验的挑战。
- `preflight_challenge.py`：用已知正确 witness 证明规格与 oracle 一致，支持 `--stage` 逐级验证课程梯度。

## 目录结构

```
package.json                      DSH 插件清单：dsh.bundle.patch -> cordis.patch.yml
cordis.patch.yml                  一行 Cordis 记录，挂载本插件
lib/index.js                      通过 ctx.skills.registerProvider 注册技能
skills/tianwen-cryptanalysis/
├── SKILL.md                      技能契约与工作流（模型实际读到的正文）
├── assets/challenge.template.json 可直接跑的挑战模板（已验证可解）
├── assets/model.template.json     供应商无关的模型配置模板
├── references/
│   ├── architecture.md           编排、记忆、隔离、工具面
│   ├── challenge-authoring.md    字段契约与 oracle 线协议
│   ├── research-context.md       方法声称什么、不声称什么
│   └── licensing-and-scope.md    两套许可与合规边界
└── scripts/
    ├── tianwen_ctl.py            10 个子命令的操作面
    ├── compile_challenge.py      草稿 → 钉死、校验过的挑战
    └── preflight_challenge.py    用已知答案证明可解
vendor/tianwen-agent/             逐字节复制的上游引擎（非商业许可）
```

`package.json` 的 `files` 用白名单加否定模式（`!**/__pycache__/`、`!**/*.egg-info/`）排除构建产物，
并显式包含 `vendor` 与 `NOTICE`。少了 `vendor`，装完包脚本解析不到引擎，`doctor` 直接失败。

上游同步基线为 [`bee4c26`](https://github.com/DayanCryptoLab/WishfulCryptanalysis/commit/bee4c26d03bffdb1d2c3588efe36731ef8fda2fe)
（2026-12-08）。本次逐文件核对了引擎源码、模型与挑战配置、oracle、测试和许可证；
副本与上游一致，完整来源记录在 `NOTICE`。

## 两个会白费时间的坑

**换行符会改变摘要。** oracle 的 SHA-256 覆盖它的精确字节，上游以 LF 提交（`33945f92…`）。
Windows 检出若 `core.autocrlf=true` 把它改成 CRLF，摘要变成 `73579a4a…`，之后每次评估都被拒绝——
看起来像上游 bug，其实是本地问题。本仓库把 `vendor/tianwen-agent/**` 标成 `-text` 来阻止这件事。
怀疑时先跑 `git ls-files --eol`。

**oracle 不读你的规格。** 它按自己的内部真值重算期望输出。若规格里的测试向量是独立写的，
智能体会解一个错的实例，所有提交永远被拒，而且没有任何诊断信息。`preflight_challenge.py` 一次调用就能抓到。

## 失败模式对照

| 症状 | 原因 | 处理 |
| --- | --- | --- |
| `Pinned oracle SHA-256 mismatch` | 配置里的摘要过期 | 用 `compile_challenge.py` 重新编译 |
| `Missing API key` | 模型配置里的 `api_key_env` 未设置 | 导出该变量；本地端点可设 `allow_empty_key` |
| `budget_exhausted` | 目标需要更多搜索 | `resume <id> --add-calls N`，或拆成课程梯度 |
| `idle_converged` 且 `oracle_passed=0` | 团队在无解路径上收敛 | `post` 干预，或换框架后 `resume` |
| `network_outage` / `quota_exhausted` | 传输或配额故障 | ledger 保留唤醒队列，稍后 `resume` |
| oracle 一直拒绝 | witness 结构与 oracle 不符 | 读回执里的 `mismatches` |

## 范围

这是一个面向**减轮与参数化**密码分析的研究工具，不是攻击生产系统的工具。所有结果都只对应
oracle 钉死的那个实例与那组参数。上游论文的聚合结果——7 轮 AES-128-MMO 半自由起始碰撞、
6 轮 Keccak-800 碰撞、477 比特的 200 比特 Keccak 原像——都是**减轮**结果，
不是对部署原语的破解，也不构成任何后量子意义上的破解。
详见 `skills/tianwen-cryptanalysis/references/research-context.md`。

## 许可

两套许可并存，不可互换：

- `vendor/tianwen-agent/**` —— **Tianwen-Agent Noncommercial License**，© Tianwen-Agent Contributors。
  允许个人、学术及其他非商业用途；商业用途需事先书面许可。逐字节复制、未修改，`LICENSE` 原样保留。
- 其余部分（插件清单、`skills/`、本文档）—— MIT。

任何商业使用前请读 `skills/tianwen-cryptanalysis/references/licensing-and-scope.md`。
vendored 副本不会授予上游许可拒绝授予的权利。

## 引用

```bibtex
@misc{cryptoeprint:2026/2965,
      author = {Guoxiao Liu and Keting Jia and Hongbo Yu and Zongyue Wang and
                Tianshuo Cong and Junfeng Fan and Anyu Wang and Xiaoyun Wang},
      title = {Do Alice and Bob Dream of the Oracle? Wishful Cryptanalysis},
      howpublished = {Cryptology {ePrint} Archive, Paper 2026/2965},
      year = {2026},
      url = {https://eprint.iacr.org/2026/2965}
}
```

- 项目主页：<https://dayancryptolab.github.io/WishfulCryptanalysis/>
- 上游仓库：<https://github.com/DayanCryptoLab/WishfulCryptanalysis>
- 本插件：<https://github.com/zzz828ai/tianwen-cryptanalysis>
