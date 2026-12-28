# paper-snowball-no-s2

**English** | [简体中文](README.zh-CN.md)

[![Claude Code skill](https://img.shields.io/badge/Claude_Code-Skill-6f42c1)](#quick-start)
[![macOS and Linux](https://img.shields.io/badge/platform-macOS_%7C_Linux-000000)](#requirements)
[![No Semantic Scholar key](https://img.shields.io/badge/Semantic_Scholar_key-not_needed-2da44e)](#measured-against-semantic-scholar)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

> **Find the papers around a research direction, without Semantic Scholar.**  
> In a head-to-head run on one topic, 351 abstracts from paper-snowball's list gave **23** highly relevant papers.
> 351 abstracts from the Semantic Scholar version's list gave **14–17**.

Works on macOS and Linux.

`paper-snowball` is a Claude Code skill for literature expansion (citation snowballing). Give it a research
question or a few papers you already know. It follows the citation graph one step out, ranks the candidates on your own machine, lets Claude
score the abstracts against criteria that you approve, and hands you a reading list.

The first version ran on the Semantic Scholar (S2) API. This version runs on
[OpenAlex](https://openalex.org) and a local [SPECTER2](https://huggingface.co/allenai/specter2) model.

## Latest version: on Agensi and SkillHQ

New versions and later changes are published on two marketplaces. The skill is paid on both, and you only need one of them:

- **[Paper Snowball on Agensi](https://www.agensi.io/skills/paper-snowball-find-related-papers-for-your-research)**: connect an Agensi account to Claude Code. Claude then loads the current version each time you use the skill, so there is nothing to update by hand.
- **[Paper Snowball on SkillHQ](https://skillhq.dev/skills/yangchenghan2515/paper-snowball)**: installs the files on your computer. Run `skillhq update yangchenghan2515/paper-snowball` to get a new version.

This repository stays at the December 2026 version. If you install from here, you will not get later changes. You can still use it under Apache-2.0.

## New: Linux support (December 2026)

The skill now runs on Linux as well as macOS.

- **API keys.** Linux has no macOS keychain, so the keys are stored in `~/.config/paper-snowball/`, in files that only
  you can open. The commands are in [Quick start](#quick-start).
- **Smaller install.** Setup installs the CPU build of PyTorch, because the skill does not use a GPU.
- **Tested** in a Linux container (Python 3.12, x86-64): storing and reading the keys, the self-test, installing the
  local model, and ranking 1,267 papers. The top 50 were the same as on macOS, and 1,261 of the 1,267 ranks were
  identical.
- **Not tested on Linux yet:** a live search and the Claude scoring step.

## Recent fix: OpenAlex rate limits (December 2026)

**What went wrong.** Citation expansion stopped partway with 429 errors while most of the daily OpenAlex budget
was still unused. The likely cause was semantic search: when it is under heavy load, OpenAlex rations semantic
searches from free and anonymous users. Citation lookups and title searches still worked at the time. In the
response I captured, OpenAlex asked for a 39-second wait. The script ignored that: it retried after 3, 10 and
30 seconds, then gave up. Finished work was saved, but the run had to be restarted by hand.

**What changed.**

- The script now waits at least as long as OpenAlex asks, and retries up to 5 times. Expansion gets slower under
  heavy load (the 10 minutes in the table below were measured without rationing), but should stop less often.
- If the requested wait is longer than 5 minutes, it saves its progress, exits, and tells you when to run it again.
- The daily budget no longer resets at midnight UTC: since 16 December 2026, each OpenAlex account has its own
  reset time. The script now reads that time from the response instead of assuming midnight.

The self-test covers these cases with simulated responses. The new version has not hit a real rate limit yet.
If you installed the skill before this fix, update your copy.

## Measured against Semantic Scholar

I ran both versions of this skill on the same topic: the same 128 starting papers, the same 30 anchor
papers, the same keyword filter. Each version then read its own ranked list. The S2 version's default list
had 351 papers, so I compare it with the top 351 of paper-snowball. Starting papers are not counted.

![Highly relevant papers found versus papers read. Semantic Scholar version: 351 read, 14 to 17 found. paper-snowball: 351 read, 23 found; all 2,369 read, 34 found.](assets/s2-comparison.en.svg)

| | S2 version | paper-snowball, top 351 | paper-snowball, full list |
|---|---:|---:|---:|
| Candidates | 905 | 2,369 | 2,369 |
| Abstracts read | 351 | 351 | 2,369 |
| **Highly relevant papers found** | **14–17** | **23** | **34** |
| Related papers found | 74–77 | 121 | 285 |
| Citation expansion | 48 min, 58 rate-limit errors | about 10 min | about 10 min |
| Ranking | about 0.5 min | up to 18 min, on a laptop CPU | up to 18 min, on a laptop CPU |

- **Less reading for the same result.** The top 158 abstracts in paper-snowball's ranking already hold 17 highly
  relevant papers. That is the upper end for the S2 version's full list of 351.
- **The S2 version mostly missed them before ranking.** Of the 34 highly relevant papers, 20 never appeared
  among its candidates.
- **The S2 version also found papers that paper-snowball missed:** 2 highly relevant ones, plus 3 borderline.
  Some of them may be newer than the paper-snowball run.

"Highly relevant" means that the paper directly answers the research question and is worth reading in
full (score 3 of 3). "Related" means that the abstract is enough (score 2).

### Two more topics, graded on the S2 version's own finds

On two earlier topics, the reference list is what the S2 version had found, so this test favors S2.
The table shows how much of that list paper-snowball recovers. Starting papers are not counted.

| | Topic A | Topic B |
|---|---:|---:|
| Highly relevant, reading as many abstracts as the S2 version | 108 of 124 (87%) | 91 of 103 (88%) |
| Highly relevant, default settings (top 2,000) | 121 of 124 (97.6%) | 100 of 103 (97.1%) |
| Related, default settings (top 2,000) | 260 of 297 (87.5%) | 205 of 214 (95.8%) |

### How far to trust these numbers

- This compares **two versions of one skill**, not two databases. The S2 version is my own earlier code,
  with its own ranking step.
- The head-to-head covers **one topic**. The ranking model never saw that topic, but it was trained on
  topics A and B, so their numbers are optimistic. The default of 2,000 was chosen after looking at all
  three topics.
- The S2 version ran 8 days later, so it could also find newer papers. That favors S2.
- **The two lists were not scored in the same way, and this favors paper-snowball.** Its list was scored mostly
  by a larger Claude model and reviewed in several passes. With the scores from before the later passes, its
  top 351 hold 21 highly relevant papers, not 23.
- The S2 version's list had 125 papers that paper-snowball had not found. The 122 with an abstract were scored
  once, blind, by a smaller Claude model, mixed with 60 papers that already had scores. This round was
  stricter: it gave the top score to only 6 of 12 papers that had it before. Claude therefore re-checked all 13 S2-only papers scored 2 or 3. That check was
  not blind, and it did not cover papers scored 0 or 1. The range 14–17 includes 3 borderline papers.
- The other three had no abstract and were not scored. Even if all three count, the S2 version reaches 20.
- Another 410 S2-only candidates fell below the S2 version's own cut and were never scored. So 23 against
  14–17 is the fairer comparison, not 34 against 14–17.
- The rate-limit errors are what I saw with one free S2 key. Your key or time of day may do better.

## Why I replaced Semantic Scholar

| Problem with the S2 version | What paper-snowball does |
|---|---|
| **Rate limits, even with a valid key.** One 29-seed expansion got 58 rate-limit errors (429) on my key. In two slower retests, with keyed and keyless requests each about 15 seconds apart, batch lookups often failed either way (48/80 with the key, 36/80 without, no clear difference). Recommendations did worse with the key: 50/80, versus 80/80 without. That's one IP at a slow pace, though. | OpenAlex with a free key. Short 429s are retried; an interrupted run continues where it stopped. |
| **Most of the run is waiting.** Retries made a one-step expansion take 48 minutes. | The same step took about 10 minutes. |
| **Ranking needs the API too.** Every re-rank fetched the paper vectors again. | SPECTER2 runs locally, and the vectors are cached. |
| **No route from shared references to recent papers.** | Bibliographic coupling finds recent papers that cite the same work as your seeds. |

Within paper-snowball, bibliographic coupling was the only route to 10 of the 34 highly relevant papers.

## How it works

```mermaid
flowchart LR
    A["Question or<br/>known papers"] --> B["Seeds<br/>(Exa search)"]
    B --> C["One step out<br/>(OpenAlex)"]
    C --> D["Local ranking<br/>(SPECTER2)"]
    D --> E["Claude scores<br/>abstracts 0-3"]
    E --> F["Reading list<br/>and report"]
```

1. **Criteria.** Claude asks what counts as relevant and writes `rubric.md`. You approve it before any
   search credit is spent.
2. **Seeds.** Your papers, plus papers that [Exa](https://exa.ai) finds from a one-sentence description.
   Only papers with the top score become seeds.
3. **Expansion.** From each seed: papers that cite it, references shared by two or more seeds, OpenAlex
   related works, semantic search, and bibliographic coupling. One step only, to stay on topic.
4. **Ranking.** A small logistic regression combines SPECTER2 similarity, keywords and the source signals.
5. **Scoring.** Subagents read the abstracts in shuffled order, without seeing the rank. Each result must
   quote the end of the abstract; a batch with a wrong quote is rejected.
6. **Hand-off.** `handoff.txt` (arXiv IDs), `report.md`, and a shortlist. They are saved in
   `~/paper-snowball-runs/`, or inside your project if you name one.

## How many papers should it read?

The default is the top 2,000, plus a random sample of 50 from the rest.
You can ask Claude for less, for example "score only the top 1,000" (the `-n` option of `lx.py rank`). Decide
before the first ranking, because the ranking is then frozen.

Share of highly relevant papers found by the expansion, starting papers not counted:

| Abstracts read | Topic A | Topic B | Topic C (head-to-head) |
|---:|---:|---:|---:|
| 750 | 88.7% | 93.2% | 82.4% |
| 1,000 | 93.5% | 95.1% | 91.2% |
| 1,500 | 96.0% | 97.1% | 94.1% |
| 2,000 (default) | 97.6% | 97.1% | 97.1% |
| 3,000 | 98.4% | 98.1% | 100% (2,369 papers) |

For A and B, 100% is what the S2 version had found. For C, it is what paper-snowball found when Claude read
the whole list. Scoring at the default setting uses roughly 3 million tokens (estimate).

## Requirements

- [Claude Code](https://docs.claude.com/en/docs/claude-code) on macOS or Linux. On macOS the script reads
  API keys from the keychain; on Linux it reads them from files that only you can open.
- Python 3.9 to 3.12. `lx.py` uses only the standard library. The setup
  script puts PyTorch and the local model in their own environment: about 1.8 GB of disk space on macOS and 2.1 GB on
  Linux, of which 0.4 GB is a Hugging Face download cache that you can delete. On Linux it installs the CPU build of
  PyTorch, because the skill does not use a GPU, and pip keeps about 0.3 GB more in `~/.cache/pip`, which you can also
  delete. On Debian and Ubuntu, install the system package `python3-venv` first.
- A free [OpenAlex](https://openalex.org) API key. A run costs about $0.35 (estimate) of the $1 free
  daily budget.
- An [Exa](https://exa.ai) API key, if you want Claude to search for seeds. A search costs about $0.02,
  with at most 10 searches per run by default.

## Quick start

```bash
git clone https://github.com/yangchenghan2515/paper-snowball-no-s2.git ~/.claude/skills/paper-snowball
mkdir -p ~/.claude/agents
cp ~/.claude/skills/paper-snowball/agents/lit-scorer.md ~/.claude/agents/
```

Store the keys. Each command asks for the key, so it stays out of your shell history. Run them one at a time: if you
paste two at once, the second command can be saved as the key.

On macOS:

```bash
security add-generic-password -U -a "$USER" -s openalex-api -w
```

```bash
security add-generic-password -U -a "$USER" -s exa-api -w
```

On Linux (needs `bash`):

```bash
bash -c 'umask 077; mkdir -p ~/.config/paper-snowball; read -rsp "key: " k; echo; printf "%s\n" "$k" > ~/.config/paper-snowball/openalex-api'
```

```bash
bash -c 'umask 077; mkdir -p ~/.config/paper-snowball; read -rsp "key: " k; echo; printf "%s\n" "$k" > ~/.config/paper-snowball/exa-api'
```

On Linux the keys are stored as plain text in `~/.config/paper-snowball/`. The script refuses to read these
files if other users on the machine can access them.

Install the local model:

```bash
bash ~/.claude/skills/paper-snowball/scripts/setup_specter2.sh
```

It uses the `python3` on your `PATH`. If that is Python 3.13 or newer, name an older one:

```bash
LX_SPECTER2_BASE_PY=python3.12 bash ~/.claude/skills/paper-snowball/scripts/setup_specter2.sh
```

The message "There are adapters available but none are activated" is normal. The last line says
`SPECTER2 装好了` (installed) when everything works.

Start a new Claude Code session, so that it loads the scoring subagent. Then type `/paper-snowball` with
your topic, or just ask, for example:

- "Expand the literature on X."
- "Start from these three arXiv papers and find related work."
- "Who cites this paper, and what came after it?"

> [!NOTE]
> `SKILL.md`, the code comments and the script messages are written in Chinese. Claude reads them fine,
> answers in your language, and the skill also triggers on English requests.

## Privacy

- Exa receives the search sentences. Tell Claude which words must not appear in them.
- OpenAlex receives paper IDs and titles. It also receives the abstract of every seed, including papers from
  Exa that got the top score. Do not use an unpublished title as a seed.
- arXiv, Crossref and PMLR receive paper IDs, DOIs or page requests when an abstract is missing.
- The setup script downloads from PyPI and Hugging Face and, on Linux, from download.pytorch.org and
  download-r2.pytorch.org.
- Vectors are computed on your machine. Claude reads the titles and abstracts.

## Known limitations

- **Scores come from titles and abstracts.** A top score does not prove that the full paper is relevant.
- **One step only.** Papers that are two citations away are usually missed.
- **Citation counts differ from S2, in both directions.** Among 10 recent papers that I compared, one had
  15 citations in OpenAlex and 47 in S2; another had 33 and 11.
- **No TLDR field.** S2 has generated one-line summaries; OpenAlex does not.
- **It needs disk space.** A run folder takes about 100 to 200 MB.
- **Abstracts are untrusted text.** `SKILL.md` tells Claude to treat them as data, not as instructions. The
  scoring subagent has no shell, but its file access is not limited to the run folder. Keep permission
  prompts on.

## File layout

```text
paper-snowball-no-s2/
├── SKILL.md                  # the workflow that Claude follows
├── agents/lit-scorer.md      # the scoring subagent: read and write only, no shell
├── scripts/
│   ├── lx.py                 # search, expansion, deduplication, ranking, hand-off
│   ├── specter2_embed.py     # local SPECTER2 vectors
│   ├── setup_specter2.sh     # installs the local model
│   └── rank_model.json       # ranking weights
├── assets/                   # the chart above
├── LICENSE
├── NOTICE
├── README.md
└── README.zh-CN.md
```

## Tests

```bash
python3 ~/.claude/skills/paper-snowball/scripts/lx.py selftest
```

The self-test runs offline and does not read your keys.

## License

Copyright 2026 yangchenghan2515. Licensed under the Apache License, Version 2.0: see
[LICENSE](LICENSE) and [NOTICE](NOTICE). If you redistribute this work or a modified version, keep the
copyright and license headers in each file and include the NOTICE file.

Original repository: <https://github.com/yangchenghan2515/paper-snowball-no-s2>

Not affiliated with Semantic Scholar, Ai2, OpenAlex, Exa or Anthropic.
