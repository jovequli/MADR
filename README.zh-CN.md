# MADR：用于分布式水文模型率定的多智能体诊断推理框架

**用 LLM 驱动的率定循环，面向嵌套流域上的分布式水文模型：一个全局的 Leader 查看所有站点的实测结果，每个子流域一个 Worker 提出参数取值，跑模型、验收和保存记录都由代码完成。**

![release v0.3.1](https://img.shields.io/badge/release-v0.3.1-245a96)
![5 hydrological model combinations](https://img.shields.io/badge/hydrological_model_combinations-5-6f42c1)
![Python 3.12](https://img.shields.io/badge/python-3.12-2f855a)
![MIT License](https://img.shields.io/badge/license-MIT-d97706)

[English](README.md) · [预印本](https://doi.org/10.21203/rs.3.rs-10106384/v1) · [数据集](https://doi.org/10.5281/zenodo.24047339) · [快速开始](#快速开始) · [水文模型](#水文模型) · [v0.3.1 改了什么](#v031-版本说明)

<p align="center">
  <img src="MADR/docs/workflow.png" width="100%" alt="(a) 一个 Leader 和源头、中间、出口各站的 Worker 之间交换指导和运行记录，Worker 按从上游到下游的顺序工作。(b) 一轮之内：Worker 拿到本地上下文并提出参数，模型模拟，验收环节把结果和参考值比较，运行记录交给 Leader 作全流域的评估，Leader 给出下一轮的指导。(c) 率定日程：探索、只调 VIC、只调汇流、联合。" />
</p>

<p align="center"><em>MADR 框架：一个 Leader 加每个子流域一个 Worker（a），率定循环（b），率定日程（c）。图取自稿件。这一版里初始探索是可选的，默认的验收要求 NSE 高于参考值，图中所说的"诊断"是默认关闭的可选内容。</em></p>

> 这是 **v0.3.1** 版（[改了什么](#v031-版本说明)）。它的推荐配置不是稿件里用的配置（见[推荐配置](#推荐配置)）。

## MADR 是什么

在嵌套流域上率定分布式水文模型，要给每个子流域选参数，而每个站的流量又受它上游各子流域的影响。MADR 把这件事里需要推理的部分交给 LLM，能测量、能核对的部分全部交给代码：

| 组成 | 拿到什么 | 给出什么 |
| --- | --- | --- |
| **Leader**：全局的一次 LLM 调用，每轮结束后进行 | 所有站点的实测结果、各轮历史、已接受的参数、流域拓扑和阶段状态 | 对全流域的评估，以及给每个站点下一轮的指导 |
| **Worker**：每个子流域一个 LLM，按从上游到下游的顺序调用 | Leader 给本站的指导、本站的历史记录，以及在当前已接受的上游参数下测得的参考值 | 本子流域的参数取值，限于当前阶段允许改动的范围 |
| **代码** | 各个候选 | 模拟、和参考值比较的验收、各项记录。代码不会把实测值变成标签、诊断或者参数建议 |

Leader 和 Worker 都是无状态的调用，提示词固定，输出是有格式约定的 JSON。它们的上下文由代码从保存的记录里拼出来：静态的参数知识和流域拓扑，加上各轮的历史、已接受的参数和阶段状态。水文模型和 LLM 都可以更换：一个模型就是一个模型文件加一种运行方式，LLM 可以走 API，也可以走隔离的本地 CLI。

<p align="center">
  <img src="MADR/docs/llm_sockets.png" width="100%" alt="Worker 和 Leader 是输入、输出都为 JSON 的 LLM 插槽，可以接 Claude、Gemini 或其他 LLM。上一轮的指导进入 Worker 插槽，它的输出交给模型模拟和评估，Leader 插槽给出下一轮的指导。两个插槽都读取静态上下文（参数知识、探索摘要、流域拓扑）和动态上下文（各轮历史、已接受的参数、阶段状态）。" />
</p>

<p align="center"><em>Leader 和 Worker 是可替换的 LLM 插槽，读取静态上下文和运行记录。图取自稿件；这一版里探索摘要是可选的。</em></p>

## 一次率定怎么进行

- **阶段。** 模型文件把率定分成几个阶段，每个阶段只允许改动一部分参数。VIC 加 Lohmann 汇流有只调 VIC、只调汇流、联合三个阶段。
- **一轮。** Worker 按从上游到下游的顺序工作，依据上一轮 Leader 的指导、本站的历史记录和实测的参考值提出一个候选；多候选轮里每种策略各提一个。
- **验收。** 代码把每个候选都跑一遍，取 NSE 最高的那个，和同一上游参数下的参考值比较。改了参数的候选，NSE 高于参考值才被接受。
- **评估。** 被接受的参数和这一轮的实测结果交给 Leader，它的指导用于下一轮。
- **结果。** 最后一个阶段结束后，再用一轮确认选出的参数。结果是一整套全流域参数，取自各站平均 NSE 最高的那一轮。

```text
Leader 对第 r-1 轮的评估 ──► 给每个站点的指导
        │
        ▼
第 r 轮，从上游到下游，每个站都在上游已接受的参数下评估：
  ├─ Worker 1（最上游） ──► 候选 ──► 跑模型 ──► 验收
  ├─ Worker 2 ──► 候选 ──► 跑模型 ──► 验收
  ├─ ...
  └─ Worker N（出口） ──► 候选 ──► 跑模型 ──► 验收
        │
        ▼
所有站点的实测结果 ──► Leader ──► 第 r+1 轮的指导
```

## 这个仓库里有什么

1. **所有模型共用的一套率定循环**（[MADR/scripts/](MADR/scripts/)）：上面的逐站流程，用 LangGraph 实现，可以从某一轮开头恢复运行。
2. **五个模型的定义和适配层**（[MADR/prompts/models/](MADR/prompts/models/)、[MADR/scripts/models/](MADR/scripts/models/)），其他模型可以通过外部命令接入。
3. **LLM 可以走 API，也可以走隔离的本地 CLI**（Claude Code、Codex），每次调用的用量都有记录。
4. **结果所依据的全部记录**：每一次 LLM 请求和回复、每一次评估、代码、提示词、配置和输入的指纹、运行结束时的审计、收敛图和归档工具。
5. **稿件里的对照**：SADR，以及包含 19 个配置的消融目录。
6. **离线测试**：用模拟的水文过程和替身 CLI 跑真实的流程图，不需要水文模型、流域数据和 LLM。

## 水文模型

下面这几个水文模型，MADR 都在真实流域上测试过。团队配置用 `model_combination` 选模型（模型文件放在别处时用 `model_file`）：

| `model_combination` | 模型 | 阶段 | 参数个数 |
| --- | --- | --- | ---: |
| `vic_routing`（默认） | 三层 VIC，ARNO 基流，Lohmann 汇流 | 只调 VIC、只调汇流、联合 | 8 |
| `swat` | SWAT+ | 一个 | 15 |
| `wflow` | wflow_sbm | 一个 | 8 |
| `wrf_hydro` | WRF-Hydro，National Water Model 配置 | 一个 | 10 |
| `vic_cama_flood` | 三层 VIC 加 CaMa-Flood 汇流 | 只调 VIC、只调 CaMa-Flood、联合 | 10 |
| …… | 其他模型 | …… | …… |

VIC 加 Lohmann 汇流以外的模型，率定之前先跑一次 `tools/check_model.py`：它只运行一次模型、不调用 LLM，缺输入文件、模型跑不起来、输出没有覆盖评估期时会报错。VIC 加 CaMa-Flood 的运行会往 CaMa-Flood 安装目录里写文件（河道参数脚本、河道地图、`out/<站点>/`），也会写 `forcing_dir`；每次运行用一份单独的 CaMa-Flood 目录。

### 接入一个模型需要什么

循环里没有针对某个模型的代码。一个模型由这些东西定义：

```text
MADR/prompts/models/<名字>.md        # 模型文件
├── model_spec                       # JSON：参数（范围、默认值、尺度）、阶段、模型怎么运行
├── refined_worker_system            # 告诉 Worker 的参数知识
└── refined_leader_system            # 告诉 Leader 的参数知识
MADR/configs/<团队配置>.json         # 站点和拓扑、时段、实测文件、各阶段的轮数
<你的包装命令>                       # 只在没有内置适配时需要：把参数写进模型输入、
                                     # 运行模型、返回逐日流量
```

模型文件的写法、整流域模型的一次评估怎么定义、知识文本的出处、怎么加新模型，见 [MADR/docs/models.md](MADR/docs/models.md)。

## 快速开始

需要 Linux、Python 3.12 和 [requirements.txt](requirements.txt) 里的包；离线的那种用法在 macOS 上也能跑。在 Linux x86_64、Python 3.12.3 和 [MADR/tools/requirements-linux.txt](MADR/tools/requirements-linux.txt) 固定的版本上测试过。

三种用法，按你要做的事选。

### 1. 离线：不需要水文模型，也不需要 LLM

测试和一次模拟率定用模拟的水文过程、按输出格式应答的替身 `claude` / `codex` 命令和替身模型程序，跑真实的流程图：

```bash
bash tests/run_local_checks.sh                  # 单元测试，加上对已安装 CLI 的抓包审计
bash tests/run_local_checks.sh --real claude    # 再加一次通过真实 CLI 的模拟短跑

cd MADR
python -B tools/local_test.py --out /tmp/madr_offline --dry-run    # 两个站的模拟率定，不调用 LLM
```

第一条命令不调用任何模型。见 [tests/README.md](tests/README.md)。

### 2. VIC 加 Lohmann 汇流：带输入准备和指纹的启动器

需要可用的 VIC 和汇流可执行文件；汇流程序 `rout` 可以从 [routing/](routing/README.md) 编译。

1. 参照 [MADR/configs/input_binding.example.json](MADR/configs/input_binding.example.json) 准备输入绑定文件：模型输入和可执行文件的路径。
2. 修改 [MADR/configs/settings.json](MADR/configs/settings.json)：绑定文件和输出目录。`key_file` 可选，是一个每行 `名字=值` 的 API 密钥文件；密钥从环境变量来时删掉这一项。
3. 修改启动文件 [MADR/configs/MADR_run.json](MADR/configs/MADR_run.json)。每次独立运行用不同的 `run_name`，并在它指向的团队配置里用不同的 `random_seed`。
4. 通过环境变量或密钥文件提供所选档案的 API 密钥（默认档案是 `ANTHROPIC_API_KEY`）。不要把密钥写进受版本管理的文件。CLI 档案不需要 API 密钥（见 [LLM](#llm)）。

在 `MADR/` 目录下：

```bash
python -B tools/run_madr.py --config configs/MADR_run.json --action validate
python -B tools/run_madr.py --config configs/MADR_run.json --action prepare
python -B tools/run_madr.py --config configs/MADR_run.json --action run
python -B tools/run_madr.py --config configs/MADR_run.json --action summarize
```

`validate` 检查配置和预算。`prepare` 检查物理输入，建立隔离的工作目录和源码快照。这两步都不跑模型、不调用 LLM。`run` 从准备好的快照开始率定；已有的运行目录不会被覆盖。改了已准备的配置以后要换一个运行名。

5 个站的配置是淮河的例子。换流域时，站点编号、物理输入绑定、产流文件前缀、无环且单出口的拓扑、各个时段要一起改。

### 3. 其他模型：wflow_sbm、SWAT+、WRF-Hydro、VIC 加 CaMa-Flood，或者你自己的模型

```bash
python -B tools/check_model.py --team-config /path/to/team.json                  # 只跑一次模型，不调用 LLM
python -B tools/run_model.py --team-config /path/to/team.json \
  --profile claude_cli --output-root /new/output/dir
```

从 [MADR/configs/](MADR/configs/) 里对应模型的 `*_example.json` 改起。这些模型的真实运行还需要几个额外的包（[MADR/tools/requirements-models.txt](MADR/tools/requirements-models.txt)）。各个适配层和怎么加新模型，见 [MADR/docs/models.md](MADR/docs/models.md)。

## 推荐配置

`MADR_run.json` 指向的 [MADR/configs/MADR_recommended.json](MADR/configs/MADR_recommended.json) 和各个 `*_example.json` 用的是：

- 不跑初始探索：第 1 轮从起始值开始；
- 三项辅助信息，都与水文模型无关：`stagnation_count`（每个站连续没有改进的轮数）、`coverage_directions`（每个站每个参数，调大、调小各试过几轮、被接受几轮、被接受的改动带来多少 NSE）、`step_rule`（一句话：改动被接受后继续同一方向并加大步长，直到被拒绝或到达边界）；见 [MADR/docs/auxiliary_information.md](MADR/docs/auxiliary_information.md)；
- 验收规则 `higher`；
- VIC 加 Lohmann 汇流是 90 轮：只调 VIC 50 轮、只调汇流 30 轮、联合 10 轮。其中 15 轮每站评估 3 个候选，其余 75 轮评估 1 个，**每个站 120 次评估**，包含起始值的那一次评估和最后的确认。

下游站的候选是和本站已接受的参数在"同一组已接受的上游参数"下比较的。有经过核对的相同输入的结果时直接复用；没有就加一次参考评估并单独计数，所以 120 是基础预算，不是模型运行次数的保证值。只调汇流的评估复用固定的 VIC 产流；候选评估次数和可执行文件启动次数分开报告。

**初始探索是可选的。** `"initial_exploration": {"enabled": true, "n_near": 10, "n_random": 40}` 会在第 1 轮之前给每个站评估 50 个样本（见 [MADR/configs/MADR_90round.json](MADR/configs/MADR_90round.json)；它的启动文件里还要写 `"exploration": {"mode": "fresh"}`，或者指定一个要复用的探索包）。agent 看到样本的形式有两种，二选一：`exploration_samples`，每个站 NSE 最高的 10 个样本和它们用的参数值；`exploration_directions`，每个参数一个 "higher" 或 "lower" 的标签，和稿件相同（只适用于 VIC 加 Lohmann 汇流）。

**验收。** `"acceptance_rule": "higher"` 下，改了参数但 NSE 没有提高的候选会被拒绝。`"not_lower"` 是稿件用的规则，平局也接受，所以一个对计分流量完全没有影响的参数可以被一步一步推到取值范围的边界（[MADR/docs/models.md](MADR/docs/models.md) 的 "How an evaluation is defined"）。

**阶段提前结束。** 在 `phase_config.pipeline` 里给某个阶段设 `patience_rounds`（可选 `patience_min_delta`）：各站平均 NSE 连续这么多轮没有比本阶段的最好值高出 `patience_min_delta` 以上，就进入下一阶段，最后一个阶段之后进入最终确认。多候选轮和有评估失败的轮不计数。VIC 加 Lohmann 汇流的配置里 `patience_rounds` 是 `null`。`tools/run_madr.py` 只接受固定预算；提前结束要通过 `tools/run_model.py`。

**多候选轮。** 每种策略向 Worker 要一个候选。定义了三种策略（保守、适中、大胆），所以 `mc_candidates` 是 1 到 3。[MADR/prompts/framework.md](MADR/prompts/framework.md) 里每个 `graph_mc_<名字>` 小节是一种策略。每个候选都会评估，几种策略给出相同参数时也一样；`"reuse_identical_candidates": true` 让这样的一组只跑一次模型。

**稿件用的配置**是 `MADR_90round.json`，把 `exploration_samples` 换成六个组件 `stagnation`、`exploration_directions`、`rule_text`、`rule_hints`、`cross_station`、`global_score`，再加上 `"acceptance_rule": "not_lower"`（[MADR/docs/auxiliary_information.md](MADR/docs/auxiliary_information.md)）。

## LLM

MADR 不依赖某一个 LLM。只要能按要求返回 JSON，提示词、日程、验收和预算对所有 LLM 都一样。模型是第三方的产品，MADR 只是调用它们来完成任务：有哪些模型、能不能调用，以各厂家实际提供的为准，模型名请填你的厂家当前可用的。

调用 LLM 有五种接口。启动器的档案（启动文件里的 `api_profile`，命令行的 `--profile`）选定接口，以及它的地址和请求设置：

| 接口 | 档案 | 凭据 |
| --- | --- | --- |
| Anthropic Messages API 格式 | `anthropic_cached`（默认，缓存系统提示词）、`anthropic_default` | `ANTHROPIC_API_KEY` |
| OpenAI Chat Completions API 格式 | `ds_default`（DeepSeek 的地址） | `DEEPSEEK_API_KEY` |
| Google Gemini API | `gemini_default` | `GEMINI_API_KEY` |
| Claude Code CLI | `claude_cli`、`claude_cli_login` | `CLAUDE_CODE_OAUTH_TOKEN` 里的令牌，或已保存的登录 |
| Codex CLI | `codex_cli` | CLI 已保存的登录 |

要换的时候改什么：

- **换模型。** 在启动文件里加 `"model": "<模型名>"`（`tools/run_model.py`、`tools/local_test.py`、`ablations/make_batch.py` 用 `--model`）。档案里写的模型名只是默认值。
- **换厂家。** 很多厂家都为自己的模型提供 Anthropic 格式或 OpenAI 格式的接口。在 [MADR/tools/linux_common.py](MADR/tools/linux_common.py) 的 `API_PROFILES` 里加一项：格式（`"provider": "anthropic"` 或 `"openai"`）、地址、存放密钥的环境变量名、模型（例子见下）。
- **换 CLI。** 每个 CLI 的隔离方式不同，需要在 [MADR/scripts/llm_cli.py](MADR/scripts/llm_cli.py) 里单独写适配。

给另一个厂家加的档案是这样一项：

```python
'my_profile': {'provider': 'openai', 'model': '<模型名>', 'api_key_env': 'MY_PROVIDER_API_KEY',
               'base_url': 'https://<地址>/v1',
               'extra_params': {'retry_max_tokens': 32768, 'temperature_policy': 'omit'}},
```

新档案正式使用前，先用它跑一次模拟的短率定（不需要水文模型，大约 20 次 LLM 调用）：在 `MADR/` 下执行 `python -B tools/local_test.py --out <新目录> --profile my_profile`。

密钥从环境变量或密钥文件读取，不要写进受版本管理的文件。回复只有正常结束并且符合输出格式约定才会被接受。失败或不合格的回复会重试，默认最多尝试 5 次（`llm_failure_policy.max_attempts`）。始终拿不到可用回复时，该站这一次保持已接受的参数；代码不会自己编一个方向。记录里区分 Leader 的保持、由代码保持的 Worker 候选位，以及受影响的轮次。

这些档案用厂家默认的思考设置，不传 temperature。请求会用环境里的代理设置；DeepSeek 的子进程不走代理。token 汇总对每种接口都统计 token 数；其中的费用参考用的是默认地址的固定价格，换了厂家就不适用。

### CLI 调用

CLI 档案把每个请求作为一次不带工具、只有一轮的调用发给本地 CLI（[MADR/scripts/llm_cli.py](MADR/scripts/llm_cli.py)）。`claude_cli` 还给 Claude Code 一个空的配置目录，因为已保存的登录会让它在每个请求里加上账号邮箱；这个档案需要先用 `claude setup-token` 生成一次令牌，放进 `CLAUDE_CODE_OAUTH_TOKEN`。

用量：`llm_calls.jsonl` 里每次尝试都带 CLI 自己报告的用量和隔离记录；CLI 外壳还会往请求里加的内容，每次运行开始时测一次，存在 `provenance/cli_harness_overhead.json`；token 汇总（`tools/run_madr.py --action summarize`，或 `tools/summarize_token_usage.py <运行目录>`）按角色、阶段、轮次统计两个 CLI 的用量，并给出这部分开销的单次数值和整次运行的估计；`final_summary.json` 列出应答过的 CLI 版本。每一项设置、和直接调 API 相比还剩哪些差别、以及审计命令，见 [MADR/docs/cli_isolation.md](MADR/docs/cli_isolation.md)：

```bash
python -B tools/cli_harness_audit.py --legacy          # 在 MADR/ 下运行；不调用模型
```

## 消融和 SADR

[消融目录](ablations/README.md)里除参考配置外有 **19 个配置**：

- 结构、信息、流程：**S1–S3、I1、I4、I5、I6、P1–P4**；
- 预算和阶段长度：**H1–H5**；
- SADR 的对照：**SADR-E、SADR-D、SADR-ED**。

其中 18 个通过 `ablations/run_ablation.py` 在共用的运行时上跑；[S3](ablations/S3_single_global_agent/README.md)（用一个全局 agent 代替 Leader 加 Worker）有自己的入口。各臂是相对 `MADR_90round.json` 和 `SADR_90round.json` 定义的，不是相对推荐配置。[协议标识](ablations/PROTOCOL_VERSIONS.md)把每个标签绑定到一个实现。可选组件是团队配置里的一项设置，不是消融目录里的臂；稿件的消融 I3 和 I2 用这种方式选定（[MADR/docs/auxiliary_information.md](MADR/docs/auxiliary_information.md)）。

SADR 是稿件里的对照：保留 Leader，把每个 Worker 的 LLM 换成基于规则的执行器（按 Leader 给的方向和幅度走步，步长逐轮衰减，连续 10 轮没有改进后进入逃逸流程）。它在共用代码上用 [MADR/configs/SADR_run.json](MADR/configs/SADR_run.json) 运行，只适用于 VIC 加 Lohmann 汇流；见 [SADR/README.md](SADR/README.md)。

## 输出

`tools/run_madr.py` 的结果在 `settings.work_root/run_name/runs/run_name/` 下；`tools/run_model.py` 写到 `--output-root`。主要输出是 `final_summary.json`、`representative_result/`、各轮记录、`native_audit/` 和 `llm_calls.jsonl`。代表性结果是**一整套全流域参数，取自各站平均 NSE 最高的那一轮**；不是把各站分别选出的最优拼在一起。

运行结束时会在运行目录里写一张收敛图 `convergence.png`：各站每一轮的 NSE、各站平均 NSE、被拒绝的候选。它需要 `matplotlib`（`pip install matplotlib`）；没有装时跳过画图，运行不受影响。给已有的运行画图：在 `MADR/` 下执行 `python -m scripts.plot_convergence --run-dir <运行目录>`。

每次运行保存一个 LangGraph 检查点数据库 `langgraph_checkpoints.db`，用来在某一轮开头恢复运行。90 轮的运行里它可能超过 10 GB。归档工具把跑完的运行目录缩小，并保留所有无法重新生成的内容（LLM 调用记录、来源信息、各站台账、各轮记录、审计和导出的结果）：检查点数据库换成一份压缩的精简副本，每轮保存的逐日汇流序列用 gzip 压缩，工作目录和缓存删除。它默认只打印计划，加 `--apply` 才执行；没有跑完的运行会被拒绝。在 `MADR/` 下：

```bash
python -m scripts.archive_run --run-dir <运行目录>            # 只打印计划
python -m scripts.archive_run --run-dir <运行目录> --apply
```

归档以后的运行不能再恢复。

## 可复现性

`prepare` 记录这次运行的源码、提示词、配置和输入的指纹，并冻结一份源码快照（它的清单里写着发布标识 `MADR_v0.3.1`）；每次运行的 `run_manifest.json` 记录验收规则和有没有跑初始探索。正式运行用的是 Linux x86_64、Python 3.12.3、numpy 2.3.5 和 [MADR/tools/requirements-linux.txt](MADR/tools/requirements-linux.txt) 里固定的版本；启动器设置 `PYTHONHASHSEED=0`。

探索包里记录了 Python 和 numpy 的版本以及数值代码的哈希，这些都一致时才允许复用。v0.3.1 改了 `MADR/scripts/vic_runner.py`，它在这个哈希的范围里，所以以前的代码生成的探索包不能在 v0.3.1 上复用，需要重新跑探索。

实验结果要和运行记录、实际评估次数、token 用量、冻结的源码快照一起保存。

## 仓库结构

```text
.
├── README.md, README.zh-CN.md
├── LICENSE
├── requirements.txt
├── MADR/
│   ├── configs/                 # 启动设置、时段、站点拓扑、参数范围和预算
│   ├── prompts/
│   │   ├── framework.md         # 所有模型共用的提示词；不出现任何模型、参数或阶段的名字
│   │   └── models/              # 每个水文模型一个文件：参数、阶段、专家知识
│   ├── schemas/                 # Leader 和 Worker 的输出格式约定
│   ├── scripts/                 # 率定循环、运行归档工具和收敛图
│   │   ├── models/              # 各模型的适配层和运行脚本
│   │   └── auxiliary/           # 可选组件
│   ├── tools/                   # run_madr.py（VIC 加 Lohmann 汇流）、run_model.py（其他模型）、check_model.py、
│   │                            # local_test.py、cli_harness_audit.py、summarize_token_usage.py
│   └── docs/                    # models.md、auxiliary_information.md、cli_isolation.md、图
├── SADR/                        # SADR 怎样在共用代码上运行
├── ablations/                   # 消融目录
├── routing/                     # Lohmann 汇流源码，用来编译 rout
└── tests/                       # 离线测试、替身 CLI、替身 LLM 接口、玩具模型
```

## v0.3.1 版本说明

相对 v0.3.0 的变化。

**所有模型共用一套循环**

- 每个模型都按同一个逐站流程率定：在上游各站已接受的参数下评估一个站，和同一上游参数下的参考值比较后决定是否接受。v0.3.0 里 SWAT+ 和 wflow_sbm 是一次全流域运行评估所有站的候选，再按一个全流域目标整包接受或拒绝。
- 全流域只有一个数：各站 NSE 的不加权平均。综合得分 J_total 不再参与循环，只作为可以给 Leader 看的可选项保留。
- 一个模型对应一个文件 `MADR/prompts/models/<名字>.md`（参数、阶段、专家知识），不再是六个提示词文件加一个执行器类。没有内置适配的模型通过一条外部命令运行，不用改本仓库的代码；WRF-Hydro 就是这样加进来的。
- 所有模型的指标出自同一个函数。有缺测日的站点，四项过程线指标（峰现时间、洪峰高度、退水、基流指数）在有实测的日子上照常计算。

**agent 能看到什么**

- 代码只传实测值。诊断规则表、趋势和停滞标签、参数提示、跨站假设、J_total 都是默认关闭的可选组件（[MADR/docs/auxiliary_information.md](MADR/docs/auxiliary_information.md)）。
- 推荐配置加了三个与水文模型无关的组件：连续没有改进的轮数、按参数和方向统计的搜索情况、步长规则。

**三处默认值的变化**

| 设置 | v0.3.1 | v0.3.0 |
| --- | --- | --- |
| 初始探索 | 默认不跑，可选 | 每个站 50 个样本 |
| 改了参数的候选怎样才被接受 | NSE 高于参考值（`"acceptance_rule": "higher"`） | NSE 不低于参考值（`"not_lower"`） |
| 一次 LLM 调用最多尝试几次（都失败时该站保持原参数） | 5 | 3 |

**LLM 调用**

- 对 Claude Code 和 Codex 两个 CLI 的调用隔离得更严。v0.3.0 已经替换了系统提示词并关掉了工具；v0.3.1 另外把记忆文件、项目说明、用户设置、MCP 服务、技能、钩子和会话历史都挡在外面，每次调用在一个空目录里运行，环境变量只放行白名单里的（Claude Code 还用一个空的配置目录），Codex 自带的 agent 提示词是被替换而不是在它后面追加，用了工具或超过一轮的回复会被拒绝。
- CLI 的消耗有统计：每次尝试都保存 CLI 自己报告的用量和应答的 CLI 版本；每次运行开始时测一次 CLI 外壳还会往请求里加多少内容；token 汇总按角色、阶段、轮次统计 CLI 的用量，并给出这部分开销（[MADR/docs/cli_isolation.md](MADR/docs/cli_isolation.md)）。
- 按请求格式选厂家：提供 Anthropic 格式或 OpenAI 格式的其他厂家，加一项档案就能用（见 [LLM](#llm)）。

**其他**

- SADR 是共用代码里的一种模式（`"method": "SADR"`），原来 `SADR/` 下单独的一份脚本没有了。v0.3.1 是最后一个提供完整 SADR 代码的版本；以后的版本如果没有明确说明，SADR 保持不变，直接沿用这一版即可。
- 运行归档工具和收敛图适用于这一版的运行目录（见[输出](#输出)）。
- VIC 运行结束后立刻进入下一步（以前要等到下一次 20 秒的轮询）。
- 离线测试用模拟的水文过程、替身 CLI、替身 LLM 接口和替身模型程序跑真实的流程图。

**v0.3.0 里有、这一版没有带过来的**

- 配置文件 `vic_routing_bengbu.json`、`vic_cama_flood_songhua.json`、`swat_yellow.json`、`wflow_nested.json`、`_template.json`（换成了各个 `*_example.json` 和 `MADR_recommended.json`）；
- CaMa-Flood 配置里的 `reuse_runoff` 和 `converter_script`；
- 其他几家厂家的启动档案（现在换厂家是加一项档案，见 [LLM](#llm)）。

## 相关资源

- **预印本（第 1 版）：** [LLM-Driven Diagnostic Reasoning for Distributed Hydrological Model Calibration](https://doi.org/10.21203/rs.3.rs-10106384/v1)，Research Square
- **数据集（Zenodo，最新版）：** [10.5281/zenodo.24047339](https://doi.org/10.5281/zenodo.24047339)
- **仓库里的文档（英文）：** [水文模型](MADR/docs/models.md) · [给 agent 的可选信息](MADR/docs/auxiliary_information.md) · [CLI 隔离](MADR/docs/cli_isolation.md) · [消融](ablations/README.md) · [SADR](SADR/README.md) · [测试](tests/README.md)

## 引用

使用 MADR 请引用预印本：

> Yichen Zhao, Ziwei Li, Liujun Zhu, Junliang Jin, Jianyun Zhang. *LLM-Driven Diagnostic Reasoning for Distributed Hydrological Model Calibration*. Research Square, Preprint (Version 1), 22 June 2026. https://doi.org/10.21203/rs.3.rs-10106384/v1

```bibtex
@misc{zhao2026madr,
  title     = {LLM-Driven Diagnostic Reasoning for Distributed Hydrological Model Calibration},
  author    = {Zhao, Yichen and Li, Ziwei and Zhu, Liujun and Jin, Junliang and Zhang, Jianyun},
  year      = {2026},
  publisher = {Research Square},
  note      = {Preprint, Version 1},
  doi       = {10.21203/rs.3.rs-10106384/v1},
  url       = {https://doi.org/10.21203/rs.3.rs-10106384/v1}
}
```

## 许可

框架按 [MIT License](LICENSE) 发布。[`routing/`](routing/README.md) 里的 Fortran 代码是华盛顿大学 VIC 组最初发布的 Lohmann 汇流模型，本研究的改动记录在该目录下；这部分按它上游的来源对待。
