# paper-snowball-no-s2（文献拓展）

[English](README.md) | **简体中文**

[![Claude Code skill](https://img.shields.io/badge/Claude_Code-Skill-6f42c1)](#快速上手)
[![macOS 和 Linux](https://img.shields.io/badge/platform-macOS_%7C_Linux-000000)](#前提)
[![No Semantic Scholar key](https://img.shields.io/badge/Semantic_Scholar_key-not_needed-2da44e)](#和-semantic-scholar-的实测对比)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

> **不用 Semantic Scholar，也能找到一个方向的相关论文。**  
> 一个主题的正面实测：各读自己清单里的 351 篇摘要，paper-snowball 找到 **23** 篇高相关论文，Semantic Scholar 版找到 **14–17** 篇。

支持 macOS 和 Linux。

`paper-snowball` 是一个做文献拓展（滚雪球检索）的 Claude Code skill。给它一个研究问题，或几篇你已经知道的论文，它会沿引文图往外扩一层，在你自己的电脑上给候选排序，让 Claude 按你确认过的标准给摘要打分，最后交给你一份阅读清单。

第一版用的是 Semantic Scholar（下文简称 S2）的 API。现在这一版改用 [OpenAlex](https://openalex.org) 和本地运行的 [SPECTER2](https://huggingface.co/allenai/specter2) 模型。

## 最新版本在 Agensi 和 SkillHQ

以后的新版本和改动都发布在两个平台上。两边都是付费 skill，买其中一个就够：

- **[Agensi 上的 Paper Snowball](https://www.agensi.io/skills/paper-snowball-find-related-papers-for-your-research)**：把 Agensi 账号连接到 Claude Code。之后每次使用，Claude 都会加载当前版本，不用手动更新。
- **[SkillHQ 上的 Paper Snowball](https://skillhq.dev/skills/yangchenghan2515/paper-snowball)**：把文件装到你的电脑上。有新版时，运行 `skillhq update yangchenghan2515/paper-snowball` 更新。

本仓库停在 2026 年 12 月的版本。从这里安装的，不会收到后续改动；仍可按 Apache-2.0 使用。

## 新增：支持 Linux（2026 年 12 月）

除了 macOS，这个 skill 现在也能在 Linux 上运行。

- **API key。** Linux 没有 macOS 钥匙串，所以 key 存在 `~/.config/paper-snowball/` 里，文件只有你自己能打开。存 key 的命令见[快速上手](#快速上手)。
- **安装更小。** 安装脚本装的是 CPU 版 PyTorch，因为这个 skill 不用 GPU。
- **测过的**（Linux 容器，Python 3.12，x86-64）：存 key、读 key、自检、安装本地模型，以及给 1,267 篇论文排序。前 50 名和 macOS 上相同，1,267 个名次里有 1,261 个完全一致。
- **还没在 Linux 上测过的**：真实检索，以及 Claude 打分。

## 近期修复：OpenAlex 限流（2026 年 12 月）

**遇到的问题。** 引文扩展跑到一半，被 429 报错打断，而当天的 OpenAlex 额度大部分还没用。原因多半出在语义检索：它负载高时，OpenAlex 会对免费用户和匿名用户的语义检索限量放行。当时引文查询和标题检索都正常。我抓到的一次回包要求等 39 秒，但脚本没有看这个要求，只按 3、10、30 秒重试，之后就退出了。已做完的部分都存了盘，但要手动重跑。

**怎么改的。**

- 现在至少等够 OpenAlex 要求的时间，最多重试 5 次。负载高时扩展会变慢（下面表格里的约 10 分钟是没被限量时测的），但中断应该会少一些。
- 如果要求等超过 5 分钟，脚本会先存盘再退出，并告诉你几点可以重跑。
- 每日额度不再是 UTC 零点重置：2026 年 12 月 16 日起，每个 OpenAlex 账号有自己的重置时间。脚本改为从响应里读这个时间，不再按零点算。

自检用模拟的响应测过这些情况，新版还没有遇到真实限流。如果你在这次修复之前装过这个 skill，请更新一下。

## 和 Semantic Scholar 的实测对比

我用同一个主题把这个 skill 的两个版本各跑了一遍：同样的 128 篇起始论文、同样的 30 篇锚点论文、同一条关键词规则。然后两版各读各的排序清单。S2 版默认排出来的清单是 351 篇，所以拿它和 paper-snowball 的前 351 名比。起始论文不计入。

![读了多少篇，找到多少篇高相关论文。Semantic Scholar 版读 351 篇，找到 14 到 17 篇；paper-snowball 读 351 篇，找到 23 篇，读完 2,369 篇找到 34 篇。](assets/s2-comparison.zh.svg)

| | S2 版 | paper-snowball，只读前 351 名 | paper-snowball，全部读完 |
|---|---:|---:|---:|
| 候选 | 905 | 2,369 | 2,369 |
| 读的摘要 | 351 | 351 | 2,369 |
| **找到的高相关论文** | **14–17** | **23** | **34** |
| 找到的相关论文 | 74–77 | 121 | 285 |
| 引文扩展用时 | 48 分钟，58 次限流报错 | 约 10 分钟 | 约 10 分钟 |
| 排序用时 | 约 0.5 分钟 | 最多 18 分钟，笔记本 CPU | 最多 18 分钟，笔记本 CPU |

- **结果相同，读得更少。** paper-snowball 排在最前面的 158 篇里就有 17 篇高相关论文，这已经是 S2 版读完 351 篇的上限。
- **S2 版漏掉的，大多在排序之前就漏了。** 34 篇高相关论文里，有 20 篇根本没进它的候选。
- **S2 版也找到了 paper-snowball 漏掉的论文：** 2 篇高相关，另有 3 篇在边界上。其中有些可能是 paper-snowball 那次运行之后才发布的。

「高相关」指直接回答研究问题、值得读全文的论文（满分 3 分里的 3 分）。「相关」指读摘要就够的论文（2 分）。

### 另外两个主题：以 S2 版当时的结果为准

另外两个较早的主题，参考清单就是 S2 版当时找到的论文，所以这项测试对 S2 有利。下表是 paper-snowball 能找回其中多少，起始论文不计入。

| | 主题 A | 主题 B |
|---|---:|---:|
| 高相关，读的摘要和 S2 版一样多 | 124 篇里的 108 篇（87%） | 103 篇里的 91 篇（88%） |
| 高相关，默认设置（前 2,000 名） | 124 篇里的 121 篇（97.6%） | 103 篇里的 100 篇（97.1%） |
| 相关，默认设置（前 2,000 名） | 297 篇里的 260 篇（87.5%） | 214 篇里的 205 篇（95.8%） |

### 这些数字能信到什么程度

- 比的是**同一个 skill 的两个版本**，不是两个数据库。S2 版是我自己以前的代码，有它自己的排序步骤。
- 正面对比只有**一个主题**。排序模型没见过这个主题，但它是用主题 A 和 B 训练的，所以 A、B 的数字偏乐观。默认的 2,000 篇是看过这三个主题之后定的。
- S2 版晚 8 天跑，能找到更新的论文，这一点对 S2 有利。
- **两份清单的打分条件不同，这一点对 paper-snowball 有利。** 它的清单主要由更大的 Claude 模型打分，还复核过几轮。如果用后几轮复核之前的分数，它的前 351 名里是 21 篇高相关论文，不是 23 篇。
- S2 版清单里有 125 篇是 paper-snowball 没找到的。其中有摘要的 122 篇，由较小的 Claude 模型盲打了一遍，里面混了 60 篇已经打过分的论文。这一轮更严：12 篇原来的高相关论文，只有 6 篇仍是最高分。所以 Claude 又复核了 S2 版独有、打了 2 分或 3 分的全部 13 篇。这次复核不是盲的，也没有覆盖 0 分和 1 分的论文。14–17 这个范围包含 3 篇边界论文。
- 另外 3 篇没有摘要，没有打分。就算 3 篇全算上，S2 版也只到 20 篇。
- 另有 410 篇 S2 版独有的候选，没进它自己的清单，也就从没打过分。所以更公平的比较是 23 对 14–17，不是 34 对 14–17。
- 限流是我用一个免费 S2 key 时遇到的。换一个 key 或换个时段，情况可能更好。

## 为什么换掉 Semantic Scholar

| S2 版的问题 | paper-snowball 怎么做 |
|---|---|
| **key 有效也被限流。** 一次 29 篇种子的扩展，我的 key 收到 58 次 429。后来又慢速重测了两轮，带 key 和不带 key 的请求各约 15 秒一次：batch 查询带不带 key 都常失败（带 key 48/80，不带 36/80，看不出稳定差别）；推荐接口带 key 反而更差，50/80，不带 key 80/80。不过这只是一个 IP、慢速发送的结果。 | 用 OpenAlex 和免费 key。偶发的 429 自动重试；中断后从断点接着跑。 |
| **大部分时间在等。** 反复重试让扩展一层用了 48 分钟。 | 同一步约 10 分钟。 |
| **排序也离不开 API。** 每次重排都要重新取论文向量。 | SPECTER2 在本机运行，向量有缓存。 |
| **没有「从共同参考文献找到近期论文」这条路。** | 书目耦合：找近期引用了同一批参考文献的论文。 |

在 paper-snowball 内部，34 篇高相关论文里有 10 篇只靠书目耦合找到。

## 工作流程

```mermaid
flowchart LR
    A["研究问题或<br/>已知论文"] --> B["种子论文<br/>(Exa 检索)"]
    B --> C["往外扩一层<br/>(OpenAlex)"]
    C --> D["本机排序<br/>(SPECTER2)"]
    D --> E["Claude 给摘要<br/>打 0-3 分"]
    E --> F["阅读清单<br/>和报告"]
```

1. **定标准。** Claude 先问你什么算相关，写成 `rubric.md`。你确认之后才开始花检索额度。
2. **找种子。** 你给的论文，加上 [Exa](https://exa.ai) 按一句话描述找到的论文。只有最高分的论文才当种子。
3. **扩展。** 从每篇种子出发，取引用它的论文、至少两篇种子共同引用的参考文献、OpenAlex 的相关论文、语义检索结果和书目耦合结果。只扩一层，避免跑题。
4. **排序。** 一个小的逻辑回归模型，综合 SPECTER2 相似度、关键词和来源信号。
5. **打分。** 子代理读打乱顺序的摘要，看不到名次。每条结果都要照抄摘要的结尾；有一条抄得不对，整批拒收。
6. **交接。** 产出 `handoff.txt`（arXiv 编号）、`report.md` 和一份精读短名单，默认存在 `~/paper-snowball-runs/`；点名了项目就存在项目里。

## 该读多少篇？

默认读前 2,000 名，再从后面随机抽 50 篇检查。你可以让 Claude 少读，例如说「只给前 1,000 名打分」（`lx.py rank` 的 `-n` 参数）。要在第一次排序前定好，因为排序之后就冻结了。

扩展找到的高相关论文占多少（起始论文不计入）：

| 读的摘要 | 主题 A | 主题 B | 主题 C（正面对比的主题） |
|---:|---:|---:|---:|
| 750 | 88.7% | 93.2% | 82.4% |
| 1,000 | 93.5% | 95.1% | 91.2% |
| 1,500 | 96.0% | 97.1% | 94.1% |
| 2,000（默认） | 97.6% | 97.1% | 97.1% |
| 3,000 | 98.4% | 98.1% | 100%（共 2,369 篇） |

A 和 B 的 100% 指 S2 版当时找到的全部论文；C 的 100% 指 paper-snowball 读完整份清单后找到的全部论文。按默认设置打分，大约要用 300 万 token（估）。

## 前提

- macOS 或 Linux 上的 [Claude Code](https://docs.claude.com/en/docs/claude-code)。在 macOS 上，脚本从钥匙串读 API key；在 Linux 上，从只有你能打开的文件读。
- Python 3.9 到 3.12。`lx.py` 只用标准库。安装脚本会把 PyTorch 和本地模型装进单独的环境：在 macOS 上约占 1.8 GB 磁盘，在 Linux 上约占 2.1 GB，其中 0.4 GB 是可以删掉的 Hugging Face 下载缓存。在 Linux 上装的是 CPU 版 PyTorch，因为这个 skill 不用 GPU；pip 还会在 `~/.cache/pip` 里留约 0.3 GB 缓存，也可以删掉。Debian 和 Ubuntu 要先装系统包 `python3-venv`。
- 免费的 [OpenAlex](https://openalex.org) API key。每天有 1 美元免费额度，一次运行约用 0.35 美元（估）。
- 想让 Claude 帮你找种子，还要一个 [Exa](https://exa.ai) API key。每次检索约 0.02 美元，默认每次运行最多 10 次。

## 快速上手

```bash
git clone https://github.com/yangchenghan2515/paper-snowball-no-s2.git ~/.claude/skills/paper-snowball
mkdir -p ~/.claude/agents
cp ~/.claude/skills/paper-snowball/agents/lit-scorer.md ~/.claude/agents/
```

存 key。每条命令运行后会让你输入 key，所以 key 不会留在命令历史里。请一条一条运行：两条一起粘贴时，第二条命令可能被当成 key 存进去。

macOS：

```bash
security add-generic-password -U -a "$USER" -s openalex-api -w
```

```bash
security add-generic-password -U -a "$USER" -s exa-api -w
```

Linux（需要 `bash`）：

```bash
bash -c 'umask 077; mkdir -p ~/.config/paper-snowball; read -rsp "key: " k; echo; printf "%s\n" "$k" > ~/.config/paper-snowball/openalex-api'
```

```bash
bash -c 'umask 077; mkdir -p ~/.config/paper-snowball; read -rsp "key: " k; echo; printf "%s\n" "$k" > ~/.config/paper-snowball/exa-api'
```

在 Linux 上，key 以明文存在 `~/.config/paper-snowball/`。如果机器上别的用户能访问这两个文件，脚本会拒绝读取。

安装本地模型：

```bash
bash ~/.claude/skills/paper-snowball/scripts/setup_specter2.sh
```

默认用 `PATH` 里的 `python3`。如果它是 3.13 或更新，就指定一个旧一点的：

```bash
LX_SPECTER2_BASE_PY=python3.12 bash ~/.claude/skills/paper-snowball/scripts/setup_specter2.sh
```

中途出现「There are adapters available but none are activated」是正常的。最后一行显示「SPECTER2 装好了」就是成功。

新开一个 Claude Code 会话，让它加载打分子代理。然后输入 `/paper-snowball` 加上你的主题，或者直接说，例如：

- 「帮我把 X 方向的论文找全」
- 「从这三篇 arXiv 论文往外扩，找相关工作」
- 「这篇论文被谁引用了，后续有哪些工作」

> [!NOTE]
> `SKILL.md`、代码注释和脚本提示都是中文。用英文提需求也能触发，Claude 会用你的语言回答。

## 隐私

- Exa 会收到检索句原文。有不能外传的词，先告诉 Claude。
- OpenAlex 会收到论文编号和标题，以及每篇种子论文的摘要，包括 Exa 找到、打了最高分的论文。不要拿未发表论文的标题当种子。
- 缺摘要时，arXiv、Crossref 和 PMLR 会收到论文编号、DOI 或页面请求。
- 安装脚本从 PyPI 和 Hugging Face 下载；在 Linux 上还会从 download.pytorch.org 和 download-r2.pytorch.org 下载。
- 向量在本机计算。标题和摘要由 Claude 读。

## 已知局限

- **分数只来自标题和摘要。** 最高分不等于全文真的相关。
- **只扩一层。** 隔着两层引用的论文多半找不到。
- **被引数和 S2 不一样，有高有低。** 我对比的 10 篇近期论文里，有 1 篇在 OpenAlex 是 15、在 S2 是 47；另 1 篇是 33 和 11。
- **没有 TLDR。** S2 有自动生成的一句话摘要，OpenAlex 没有。
- **占磁盘。** 一个运行目录约 100–200 MB。
- **摘要是不可信文本。** `SKILL.md` 要求 Claude 把它当数据，不当指令。打分子代理没有命令行，但它能读写的文件不限于运行目录，所以请保留权限确认。

## 文件结构

```text
paper-snowball-no-s2/
├── SKILL.md                  # Claude 执行的流程
├── agents/lit-scorer.md      # 打分子代理：只能读写文件，没有命令行
├── scripts/
│   ├── lx.py                 # 检索、扩展、去重、排序、交接
│   ├── specter2_embed.py     # 本地 SPECTER2 向量
│   ├── setup_specter2.sh     # 安装本地模型
│   └── rank_model.json       # 排序权重
├── assets/                   # 上面的图
├── LICENSE
├── NOTICE
├── README.md
└── README.zh-CN.md
```

## 测试

```bash
python3 ~/.claude/skills/paper-snowball/scripts/lx.py selftest
```

自检不联网，也不读你的 key。

## 许可证

Copyright 2026 yangchenghan2515。按 Apache License 2.0 授权，见 [LICENSE](LICENSE) 和 [NOTICE](NOTICE)。再分发本项目或修改版时，请保留每个文件里的版权和许可证文件头，并附上 NOTICE 文件。

原始仓库：<https://github.com/yangchenghan2515/paper-snowball-no-s2>

与 Semantic Scholar、Ai2、OpenAlex、Exa、Anthropic 均无隶属关系。
