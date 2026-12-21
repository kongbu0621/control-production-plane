# control-production-plane

可独立复用的生产控制组件，协调目标、计划、执行、验证与恢复，通过明确接口组合执行器和基础能力。

它要解决的问题是：**一项任务交给执行器之后，如何持续推进，知道做到了哪一步，处理失败，并拿到能按原目标验收的成果。**

**当前版本：`0.1.0a6` alpha · Linux / Python 3.12 · [MIT 许可](LICENSE)。** 已有运行记录核心、Local Hand 公共 CLI 适配、证据下载、Ledger 归档与指定版本读回，以及可选 K 知识采用、结果反馈和明确学习候选的可靠投递。适配链路已通过合成验证，并在原部署完成一次真实 README 候选的执行、归档、指定版本读回与明确验收；P/K 已完成一次真实知识采用、候选验收与结果回流；另已通过五个安装态合成组合恢复窗口，以及已有真实试点的只读恢复对账和同机原路径受控切换。切换范围为原 P 记录/回执接续、K 新采用与反馈、Ledger 准确材料和成果读取；恢复后的归档 CLI 已验证旧回执复用与 P 准确读回，并于 2026-10-20 完成一个新真实任务的新成果归档、准确读回与候选 ACCEPT；该任务的后续本地整合发布和知识反馈已分别核对。Ledger A3 已结合原 Code Driver/P 与独立 Generic Agent 的实际消费证据，在所列范围内验收完成，见[Ledger A3 验收记录](https://github.com/kongbu0621/infra-artifact-ledger/blob/5e2c73fbe794b530117c063e45782255f7281141/docs/A3_CODE_DRIVER_CONSUMPTION.md)。P/K 的同一工作流仅计作其中一个消费侧；本仓跨机切换和完整生产资格仍需分别验证，详见[组合恢复范围](docs/COMBINED_RECOVERY.md#真实试点的受控启用)。当前已实现入口见[开始使用](#开始使用)。

**知识库图与说明（本仓保存）：** [九仓组件架构与数据存储](docs/ARCHITECTURE_MAPS.md#architecture) · [知识库组件协作关系图](docs/ARCHITECTURE_MAPS.md#repositories) · [六项技术如何用于各仓库](docs/ARCHITECTURE_MAPS.md#route) · [六项技术逐仓应用表](docs/TECHNICAL_ROADMAP.md#technology-usage-tables) · [数据库关系图与七张表](docs/DATABASE_MAP.md)。图示、图源和配套说明均在本仓；协作图在下方直接展示，包含 7 个 Public 组件与 2 个 Private 仓库。

<!-- knowledge-collaboration:start -->
## 知识库相关仓库协作关系

本知识库由 **7 个 Public 组件仓库 + 2 个 Private 应用／内容仓库**协作。下图与职责表列出这 9 个仓库；私有仓库链接需要相应访问权限，公共组件可由其他宿主独立复用。

实线表示已有接口或机制；虚线按文字标明计划接入或按需组合。箭头表示调用或委托，结果通过对应接口返回。图中包含目标职责，已有组件接口不代表工作台已经完成全部接入或部署。图中阶段保留制图时点，Wiki 和语义组件的[源码候选及适用范围](docs/ARCHITECTURE_MAPS.md)见正文。

[![知识库相关仓库协作关系图：7 个 Public 组件与 2 个 Private 仓库](docs/diagrams/knowledge-repositories.svg)](https://github.com/kongbu0621/control-production-plane/raw/ad77e9f0c220e97ecbd72f6cbba157a2009a50d3/docs/diagrams/knowledge-repositories.png)

[高清原图（点击放大）](https://github.com/kongbu0621/control-production-plane/raw/ad77e9f0c220e97ecbd72f6cbba157a2009a50d3/docs/diagrams/knowledge-repositories.png) · [详细协作说明](docs/ARCHITECTURE_MAPS.md#repositories) · [Mermaid 图源](docs/diagrams/knowledge-repositories.mmd)

打开高清原图后，可点击图片切换适合窗口与原始尺寸，再滚动查看细节；也可保存到本地图片查看器缩放。

### 各仓库的职责和作用

| 类型 | 仓库 | 职责与边界 |
| --- | --- | --- |
| Private | [knowledge-intake-workbench](https://github.com/kongbu0621/knowledge-intake-workbench) | 业务宿主：材料、阅读、搜索、编辑、权限、任务策略、质量验收、采用与发布；提供模型、内容、语义查询及存储适配 |
| Private | [engineering-experience](https://github.com/kongbu0621/engineering-experience) | 保存经验正文、成功与失败案例、适用条件、证据和 Git 修订；经验收录不自动完成 K 准入 |
| Public | [llm-wiki-core](https://github.com/kongbu0621/llm-wiki-core) | 候选版组装带引用的片段，支持绑定基础版本和重放。宿主保存与采用，语义充分性另核 |
| Public | [knowledge-semantics](https://github.com/kongbu0621/knowledge-semantics) | 候选版提供版本化定义、证据核对和给定关系集内的影响查询。具体含义与采用由业务层决定 |
| Public | [domain-operational-knowledge-core（K）](https://github.com/kongbu0621/domain-operational-knowledge-core) | 正式运行知识的审查、生效、采用、反馈、修订与退役；按需接入，不是普通阅读的前置 |
| Public | [control-production-plane（P）](https://github.com/kongbu0621/control-production-plane) | 生产目标、任务尝试、执行协调、验收和接续；已有 K、Local Hand、Ledger 适配，不据此推断工作台生产链已接通 |
| Public | [infra-local-hand](https://github.com/kongbu0621/infra-local-hand) | 获准机器任务的执行、状态、结果与封存证据；可以经 P 或由应用按需直接委托 |
| Public | [infra-model-runtime](https://github.com/kongbu0621/infra-model-runtime) | 模型服务配置、调用身份、协议、用量、预算、取消及恢复；不接管业务质量和发布决定 |
| Public | [infra-artifact-ledger](https://github.com/kongbu0621/infra-artifact-ledger) | 保存准确内容、稳定身份、不可变版本、来源和成功写入记录。读取返回当次结果，知识生效由业务决定 |

经验库保存经验正文，Wiki 核心生成整理候选，K 管理正式运行知识生命周期，三者各有职责。具体业务语义由业务层定义，语义组件提供通用机制；P 与 Local Hand 按需使用，普通阅读与编辑不必经过它们。9 个仓库不意味着 9 个数据库：各组件通过明确接口操作所属记录，并引用准确内容版本。
<!-- knowledge-collaboration:end -->

## 它负责什么

| 使用者的问题 | 本组件的职责 |
| --- | --- |
| 要完成什么，怎样算完成？ | 保存明确目标、约束和验收条件，推进过程中保留原始要求 |
| 交给谁做，使用哪些输入？ | 选择已配置的执行方式，绑定来源版本、输入、验证方式和资源限制 |
| 执行失败后怎么办？ | 根据真实结果协调修复或结束；新尝试关联旧尝试，保留失败记录 |
| 程序退出、连接中断后怎么办？ | 恢复原运行记录，先查询原任务，避免重复执行业务 |
| 最终交付的究竟是什么？ | 按准确版本取回成果、核对内容，关联验证结果和验收决定 |

首版面向软件任务：调用方提供一个明确的单文件修改方案，在已登记项目的任务副本中执行固定验证，保存候选成果，再按指定版本取回供审查和验收。需要修复时，调用方提供修订方案，由控制组件在原目标和预算内继续协调。

## 与其他组件的关系

<a id="与-local-handledger-的关系"></a>

下表说明组件职责。P 已提供 Local Hand 和 Ledger 的静态适配器；实际可执行范围取决于部署开放的项目与验证。P 还可经 K 公共库查询知识、登记准确版本的采用，并回流原任务结果。

| 组件或仓库 | 主要职责 | 与本仓的关系及状态 |
| --- | --- | --- |
| **control-production-plane（P）** | 协调生产目标、任务尝试、执行、验证与接续 | 本仓拥有生产运行与尝试协调，关联原目标、候选成果和验收决定 |
| [infra-local-hand](https://github.com/kongbu0621/infra-local-hand) | 执行获准机器任务，返回原任务状态、结果与封存证据 | 已通过公共入口准备、提交、查询和取消获准任务；机器执行状态归 Local Hand |
| [infra-artifact-ledger](https://github.com/kongbu0621/infra-artifact-ledger) | 保存成果稳定身份、不可变版本、准确内容与来源关系 | 已通过归档适配保存候选成果并按准确版本读回；保存成功不等于生产验收 |
| [domain-operational-knowledge-core（K）](https://github.com/kongbu0621/domain-operational-knowledge-core) | 管理正式运行知识的候选、明确审查、有效版本、采用、反馈及修订退休 | 已有可选知识查询、采用、反馈与候选投递；知识准入和生命周期归 K |
| [infra-model-runtime](https://github.com/kongbu0621/infra-model-runtime) | 管理模型配置、协议、逐调用身份与状态、用量预算、取消和恢复 | 模型任务可按需经适配组合；P 的业务任务/预算与 Runtime 逐调用记录分责，不能据此宣称 P 已接通模型 |
| [llm-wiki-core](https://github.com/kongbu0621/llm-wiki-core) | 整理获准材料，生成带证据的草稿与绑定基础修订的更新提案 | 计划作为应用组织资料和形成候选的能力；不新增第二套生产调度，接入待实现 |
| [knowledge-semantics](https://github.com/kongbu0621/knowledge-semantics) | 提供语义定义版本、概念与关系、证据关联、血缘及查询机制 | 计划按任务需求查询定义、条件和依赖；语义命中不代替验收或执行授权，接入待实现 |

知识接入是可选能力。任务未把知识列为必需输入时，可以独立推进，并记录未配置或降级的原因；任务若明确要求必需知识，未配置、无匹配或查询失败时，应阻止依赖它的新执行。不能伪造知识查询或回流成功。

`control-` 表示生产控制职责；`infra-` 是 infrastructure 的缩写，表示跨项目通用的基础机制。名称按主要职责分类，可独立复用的组件不一定都属于 `infra-`。

例如，一次修改经过以下过程：

1. 调用方给出目标、原文件来源、修改方案和验收条件。
2. 控制组件绑定执行能力，交由 Local Hand 在任务副本中修改和验证。
3. 控制组件查询同一任务，收集结果；满足归档条件的成功封存结果保存到 Ledger。
4. 后续审查按返回的成果 ID 和版本 ID 重新取回内容，核对来源、补丁和验证结果。
5. 验收者依据原目标给出决定，调用方拿到明确版本的候选成果和验收记录，决定下一步如何使用。

固定验证通过是验收依据之一。首版的交付终点是**有明确版本、验证结果和验收决定的候选成果**；应用补丁到目标工作区、提交或合并 Git 属于后续操作，应分别核验和记录。

Wiki 核心直接使用语义组件的轻量接口。这项依赖只发生在这两个包之间，本仓与它们的具体组合需要单独验收。应用负责材料权限、内容修订、术语含义和采用规则。组件分仓无需独立服务、重复数据库或共享可变业务状态。

**知识采用与执行分开。** 查询到一条建议、登记采用、任务实际执行、结果通过验收是不同事实。遇到相反依据，保留各自版本和任务所用条件，由应用决定是否继续。执行回执丢失先核对原任务和尝试。独立核对轮次可能成功，即使原任务已经取消。P 只凭[原任务状态和对应封存证据](docs/ADAPTERS.md#original-job)推进成果归档，验收仍由操作者明确决定。

## 完整设计与实现状态

下图把生产主线、知识回流和后续扩展放在一起。**已实现**指当前 alpha 的代码能力；**待实现·按需扩展**来自既有架构的后续方向，尚无可调用实现，不是首版必需依赖。灰色节点属于调用方或外部组件。箭头按文字表示调用、结果或输入关系，不表示每次任务必须遍历所有分支。

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 240}}}%%
flowchart TD
    A["调用方 / Agent<br/>目标、方案、约束与验收条件"]
    B["已实现 · P 控制核心<br/>目标与计划修订、尝试和预算<br/>持久意图、取消与原身份恢复"]
    C["已实现 · 静态执行适配<br/>准备、提交、查询、取消<br/>核对原任务与封存证据"]
    E["外部 · Local Hand<br/>在任务副本中修改与固定验证"]
    D["已实现 · 成果适配<br/>成功封存后归档<br/>按准确版本读回并核对来源"]
    L["外部 · Artifact Ledger<br/>经 local-hand-archive 保存与读回"]
    K["已实现 · 可选 K 适配<br/>当前知识核对与准确版本采用<br/>反馈、明确学习候选投递与接续"]
    R["已实现 · 验收记录<br/>绑定原目标、候选和证据<br/>接受 / 拒绝 / 需修复"]
    U["调用方使用明确版本的候选<br/>按决定继续、修订或结束<br/>实际应用与发布分别核验"]
    M["待实现 · 按需扩展<br/>模型生成计划、修复与学习候选"]
    X["待实现 · 按需扩展<br/>其他执行器与并行调度<br/>独立运行记录、正式决策服务接入"]
    A --> B
    A -.->|"未来按需请求辅助"| M
    A -.->|"未来按需配置扩展"| X
    B --> C
    C -->|"获准任务"| E
    E -->|"满足成功封存条件的原结果"| D
    E -->|"真实失败、取消或未知：保留事实后接续"| B
    D -->|"保存 / 准确读回"| L
    L -->|"实际内容与引用"| D
    D --> R
    A -->|"明确验收决定"| R
    R --> U
    U -->|"获准修订形成新尝试"| B
    B -->|"采用、反馈或投递"| K
    K -->|"当前检查与原回执"| B
    M -.->|"候选输入仍须核对"| B
    X -.->|"未来按各端口接入"| B
    class B,C,D,K,R built
    class M,X pending
    class A,E,L external
    class U outcome
    classDef built fill:#e8f1fc,stroke:#35689c,color:#102a43
    classDef pending fill:#fff3d6,stroke:#9a6700,color:#493500,stroke-dasharray:5 3
    classDef external fill:#f1f3f5,stroke:#6b7280,color:#202938
    classDef outcome fill:#e6f4ea,stroke:#33734a,color:#173d26
```

K 的接收回执不等于知识准入；未配置知识时能否继续，按原任务是否把知识列为必需条件判断。只有实际成功且完整封存的结果进入成果分支；取消意图与后端实际结果分别记录，竞速中已经成功的结果不能改写为取消。恢复查询不重新执行业务。模型辅助和正式决策服务尚未接入，不把端口或图中的节点当作现成功能。

同机原路径的受控恢复已有所列验证；在线组合快照、路径迁移、自动切换及跨机隔离仍须分别实现或验证。完整生产资格没有因为图中的“已实现”而取得。设计依据：[架构](docs/ARCHITECTURE.md) · [实施计划](docs/IMPLEMENTATION_PLAN.md) · [组合恢复](docs/COMBINED_RECOVERY.md)。

## 首版边界

- 单用户、单机、串行推进一项任务，使用静态配置的适配器。
- 首个执行适配面向 Local Hand 已登记的 `workspace.edit` 能力；不承诺任意项目、任意命令或任意执行器可用。
- 修复方案由调用方提供。模型生成方案、多执行器选择、并行调度和图形界面留待真实需要明确后扩展。
- 控制组件消费执行观察和验收决定；不会把“收到响应”“退出码为零”或“成果已保存”自动等同于目标完成。
- 可选知识适配器支持每次尝试采用一个准确版本，保留采用意图、回执及结果反馈；知识缺席时能否继续，按任务预先确定的条件判断。调用方明确提供学习候选后，可发布原运行材料并投递到 K，保存接收回执；候选形成与准入判断仍由调用方和审查者负责。

## 开始使用

从源码构建并安装 wheel；尚未发布 PyPI 包。完整步骤见[安装与使用](docs/USAGE.md)。

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install setuptools==84.0.0 wheel==0.48.0
.venv/bin/python -m pip wheel --no-build-isolation --no-deps . -w dist
.venv/bin/python -m pip install --no-deps dist/control_production_plane-0.1.0a6-py3-none-any.whl
```

首次体验可运行[本地记录示例](examples/local_records.py)，使用一个不存在的私有目录：

```sh
.venv/bin/python examples/local_records.py /absolute/private/new-production-records
.venv/bin/production-plane --store /absolute/private/new-production-records show --run-id example
.venv/bin/production-plane --store /absolute/private/new-production-records recover --run-id example
```

示例创建合成目标和计划，保存取消意图，再打开同一记录核对接续点；不会提交远程任务。`recover` 返回当前记录和下一步判断依据，本身不启动执行或重放动作。

| 当前公共入口 | 用途 |
| --- | --- |
| `production-plane init` | 在新目录初始化私有运行记录 |
| `production-plane write --request FILE` | 通过带请求 ID 的 JSON 命令保存本地变更 |
| `production-plane show --run-id ID` | 查看当前目标、计划、尝试、取消意图和预算 |
| `production-plane recover --run-id ID` | 读取原任务身份、未决调用和接续建议 |
| `production-plane events --run-id ID` | 分页读取保留的原始命令历史 |
| `production-plane inspect-executor` | 核对配置的 Local Hand 能力与身份 |
| `production-plane execute-action --action-id ID` | 执行已排队的准备、提交、查询或取消动作 |
| `production-plane reconcile-action --action-id ID` | 从保留的完整 CLI 回应补记原动作，不重发 |
| `production-plane collect-evidence --action-id ID` | 按原状态中的可信封存标识完整下载证据 |
| `production-plane archive-result --run-id ID` | 将成功封存的结果交给公共归档入口保存 |
| `production-plane resume-archive --run-id ID` | 核对旧 CLI 停止后，恢复原任务的归档 |
| `production-plane read-artifact --run-id ID` | 按准确成果/版本读回，校验实际内容并记录候选 |
| `write` 的 `candidate` / `decide` 操作 | 保存已核对的候选与逐项验收决定 |
| `production-plane query-knowledge` / `select-knowledge` | 查询匹配知识或核对指定版本的内容、条件与审查引用 |
| `production-plane adopt-knowledge` | 按原尝试登记选定版本，保存原使用回执；新提交还须重新核对知识当前状态 |
| `production-plane knowledge-feedback` / `resume-knowledge` | 保存原任务结果反馈，或沿原请求恢复知识调用 |
| `production-plane show-learning` / `deliver-learning` / `resume-learning` | 读取本地学习候选、投递到 K，或核对原请求并接续；接收不等于准入 |
| Python `initialize` / `open_store` | 显式创建或打开控制存储 |
| Python `ControlStore.perform` | 为受信适配器保留调用意图、互斥和响应；需调用方提供适配器 |

命令均需 `--store DIRECTORY`。已有目录、缺失或损坏的数据库不会被自动初始化覆盖。精确字段、调用闭合责任及错误处理见[公共接口](docs/INTERFACE.md)。

执行和归档适配器需要在独立环境安装所选 Local Hand/Ledger 包，并使用显式的私有配置；配置与操作顺序见[执行、归档与验收](docs/ADAPTERS.md)。本组件按保存的任务方案逐步调用，不自动生成修复方案，也不自动应用补丁或提交 Git。

知识适配器的安装、配置、采用顺序及恢复方法见[接入运行知识](docs/KNOWLEDGE.md)。查询不会登记采用；采用回执也不代表任务已执行。选用知识的任务提交时提供 `--knowledge-adapter`，重新核对原版本仍有效、适用条件和材料内容；已撤回或当前无法核对时停止新提交，实际结果单独记录。

## 文档

- [需求](docs/REQUIREMENTS.md)：为谁做、首版做什么、如何验收。
- [架构](docs/ARCHITECTURE.md)：职责划分、接口方向、持久化与恢复。
- [实施计划](docs/IMPLEMENTATION_PLAN.md)：实现顺序和与风险对应的验证。
- [公共接口](docs/INTERFACE.md)：已有库、CLI、JSON 命令和持久化语义。
- [安装与使用](docs/USAGE.md)：构建、独立安装、本地示例及恢复操作。
- [组合恢复核对](docs/COMBINED_RECOVERY.md)：P/K/Ledger 的恢复点、回执、材料和写入者边界，以及可重复的隔离演练。

开发过程、阶段记录和任务接续见[开发与接续记录](docs/DEVELOPMENT.md)；参与维护从 [AGENTS.md](AGENTS.md) 开始。
