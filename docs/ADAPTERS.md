# 执行、归档与验收

适用当前版本 `0.1.0a6`。这些操作使用已安装的公共 CLI；运行记录、配置、调用原件和证据放在私有本地目录。不要用本页的示例身份替代真实部署信息。

## 安装与绑定

先按[使用说明](USAGE.md)安装 P。需要执行适配时，在同一个独立环境中安装核对过的 `infra-local-hand` wheel；需要归档时再安装 `infra-artifact-ledger` wheel。当前兼容所验证的 `0.2.0a1` 包，版本名相同也须核对实际源码或 wheel 摘要；不自动从包索引下载同名包。

核心使用标准库，执行适配依赖 Local Hand 的公共 `contract`、`evidence_client` 和 CLI，归档通过 `local-hand-archive` 使用 Ledger。没有配置这些适配器时，本地记录功能仍可独立使用。

执行配置 JSON 恰含：

| 字段 | 内容 |
| --- | --- |
| `schema` | `production-plane-local-hand-v1` |
| `binding` | 与运行 create.binding 完全相同的 executor_id、authority_id、principal_id、profile_ref、tool_schema_digest、archive_id、producer |
| `command` | 安装的 CLI argv，例如 `["/absolute/runtime/bin/python", "-I", "-B", "-m", "local_hand_jobs.cli"]` |
| `socket` | 既有 Local Hand Unix socket 的绝对路径 |
| `server_uid` | 实际服务进程和 socket 所有者 UID（整数） |
| `policy_digest`、`catalog_version` | 当前授权主体调用 `lh_capabilities` 返回并核对过的准确值 |

配置文件权限为 `0600`，适配器数据目录为 `0700`。P 必须以服务已映射的普通用户身份运行；principal_id 来自该映射的核验，不能随意改名字获得另一主体的权限。命令是显式 argv，不经过 shell，也不继承凭据环境；首个程序须是绝对路径。适配器连接前后核对 socket 身份，并以 SO_PEERCRED 核对服务 UID；配置与首次控制存储绑定后不能原地替换。

先用 `inspect-executor --adapter FILE --data DIRECTORY` 核对能力。真实来源可以通过 Python `LocalHandAdapter.workspace_read(plan)` 核对；准备和提交前也会自动读取源文件，验证来源提交、路径、大小与 SHA-256。源码中有功能不等于服务已开放；目标没有登记时，应先明确必要配置，不能随意选旧来源完成无关任务。

归档配置恰含：

```json
{
  "command": ["/absolute/runtime/bin/python", "-I", "-B", "-m", "local_hand_jobs.artifact_archive"],
  "archive_store": "/absolute/private/artifact-store"
}
```

归档数据目录独立于执行数据目录，首次绑定到同一个 P 控制存储。archive_id 和 producer 来自创建运行时确定的归档身份；所选实际 archive_store 此后固定，不能把另一目录冒充原归档实例。当前不支持跨主机或多用户共享适配器数据。

## 从原计划推进

所有命令先指定 `production-plane --store CONTROL_DIRECTORY`，下面列出子命令。create、queue、cancel、decide 等请求格式见[公共接口](INTERFACE.md)。每一步返回后检查真实状态，不把命令列表当作无条件批处理。

1. `write --request CREATE_JSON`：保存实际目标、验收条件、输入、绑定及预算。随后用 queue 排队 `prepare`，保存返回动作 ID。
2. `execute-action --adapter EXECUTOR_JSON --data EXECUTOR_DATA --action-id ID`：执行该准备动作。PREPARING 沿同一任务及原参数排队新的 prepare 轮询；修正可重试 FAILED 的原因后，显式传 `retry_failed=true`。READY 的完整请求保存在原动作中。
3. READY 有效且仍允许执行时，排队 `submit` 并 execute-action。提交意图落账后只查询原任务，不再次调用同一个动作或新建任务来绕过未知结果。
4. 排队 `query` 并 execute-action，保存新的状态。需要取消时先写 cancel 意图，再排队 cancel 动作；取消回执不能代替退出证明。
5. 已确认退出、成功且封存时，`collect-evidence --adapter EXECUTOR_JSON --data EXECUTOR_DATA --action-id STATUS_ACTION_ID --output NEW_EVIDENCE_DIRECTORY`。STATUS_ACTION_ID 必须是该尝试成功状态对应的原动作。返回 `data` 含 directory、operation_id、status_sha256 和可信 seal。
6. 将上一步 JSON 信封的 **data 对象**保存为私有 EVIDENCE_JSON，调用 `archive-result --adapter ARCHIVE_JSON --data ARCHIVE_DATA --run-id RUN_ID --evidence EVIDENCE_JSON`。保存返回的 artifact_id / version_id。
7. `read-artifact --adapter ARCHIVE_JSON --data ARCHIVE_DATA --run-id RUN_ID --artifact-id ARTIFACT_ID --version-id VERSION_ID --output NEW_READ_DIRECTORY`。适配器核对真实文件、原状态与 seal、任务和输入、前后内容、补丁与验证结果，随后记录候选及本次使用。输出目录必须不存在。
8. 审查读回内容，按原验收条件写 `decide` 请求。候选摘要可用 `control_production_plane.model.digest(store.get_run(run_id)["attempt"]["candidate"])` 计算。只有操作者明确接受才记录 ACCEPT；REJECT 保留拒绝依据，允许在预算内提供修订方案。

各 CLI 成功响应都是 `{status: "OK", data: ...}`；传入下一步骤时使用所需的 data 字段，不能把整个信封当成业务对象。比如把 collect-evidence 的 stdout 保存为私有响应文件后，可在受信本地脚本中 `json.load(...)["data"]` 取得证据描述。

归档证据描述恰含 `directory`、`operation_id`、`status_sha256` 和 `seal`；directory 是绝对路径，seal 恰含 `seal_id` 与 `seal_sha256`。首次保存归档输入前，适配器检查这些字段，并读取原 status.json 核对摘要、任务、请求、成功封存状态、seal 与退出证明。缺项、错路径、摘要或状态不符时，不保存不可变归档输入，也不启动归档 CLI；修正描述或本地可读性后可以继续。该核对不能代替来源认证，摘要和 seal 仍须来自前述 collect-evidence 的可信结果。

首次保存归档输入和每次实际启动归档写入前，保留下载目录中的 `binding.json` 和 `status.json`。适配器核对下载记录中的原动作 ID、状态摘要和封存引用，再从 P 核对该运行、尝试、任务及已闭合调用的成功响应。即使自行重算的文件摘要与描述一致，仍须与原动作记录的响应摘要一致。较晚的回执若与退出或成功封存结论冲突，先查询原任务。当前结果确认后仍可选择同一任务早先的有效下载。

已有归档输入继续绑定原描述。成功归档回执可直接复用，resume 从公共归档存储核对恢复。这两条路径和准确版本读回都不要求原下载目录仍然存在。已有回执或归档调用而 `archive.json` 丢失时，保留现场并核对原件。调用序列有缺口或已有回执时，不能把缺失的调用当作新写入机会。恢复原记录后沿原版本接续。

同一任务再次查询时，状态时间戳及文件摘要可能变化；公共归档接口会保留首次归档的状态快照和原成果版本。P 保存该接口确认的 `artifact_id`、`version_id` 和五个文件的大小、摘要，形成不可替换的 `receipt.json`。读回须与这份回执逐项一致，并继续核对原任务、请求、可信 seal、计划及实际成果内容。当前观察的摘要与归档快照的摘要可以不同；原观察和首次归档均保留，不覆盖成同一份状态。

**同一任务可能有不同的封存包。** 公共 `resume` 按 producer 和 operation_id 查找已有归档。P 在确认首次回执、显式重试归档、接续和读回时，还要求回执中 `evidence.seal` 的 SHA-256 与原下载的 `seal_sha256` 一致。若两者不同，保留各自记录，先核对原封存和归档版本。此时外部写入可能已经完成，不能改写原回执或重新下发业务。

旧记录没有 receipt.json 时，仍按原证据描述的状态摘要核对；需要接续已复用的早期快照时，先调用 `resume-archive`，由公共接口核实原版本并补存回执。回执保存中断时，可以从已保留的成功 archive-result 响应补存，或按原任务 resume；不能手工修改回执中的版本或摘要。

读回前先打开并校验既有回执。只有明确的文件不存在才使用旧记录兼容逻辑；失效或循环符号链接、其他非普通文件、权限错误、损坏内容和无效字段均拒绝，不能当作没有回执跳过。请求的 Artifact/Version 与已确认回执不符时也在启动 CLI 前拒绝，不生成读回目录或候选记录。修复本地读取问题后，仍沿原版本继续。

归档接续、恢复与读回都会核对原 archive.json：字段完整，run_id、attempt_id、producer、archive_id 和证据 operation_id 均须与当前运行匹配，证据描述也须符合约定格式。原记录身份错位或损坏时在启动 CLI 前拒绝，不能因为回执或成果内容看似正确就忽略。此检查只读取保留元数据，不要求原下载目录或文件仍然存在；已有归档仍可沿原版本接续。

新归档调用在 `intent.json` 的 binding 中保存归档请求摘要，涵盖证据目录、状态摘要和封存引用。旧调用的 binding 为空时，仍核对保留的调用 ID 和完整命令参数。读回后再核对输入与回执。若期间发生变化，保留本次输出目录，暂停登记候选。核实原件后，按同一版本在新目录读回。

归档、恢复和读回都按原调用、第一次重试至最后一次重试的顺序检查记录。编号须连续，每次调用都须绑定原请求。后续重试必须有前一次未启动的证明，或有完整的错误响应。确认错误时核对退出码 1、调用闭合、无超时或输出超限、双流大小和摘要，以及 `ERROR`、错误码和提交状态。只有错误标签时不能重发。即使提交状态为 `committed`，重试也沿原请求核对已有写入。

保存确认回执前，同一次写入的结果须与保留响应一致。独立恢复的 `reused` 标志可以不同，已有成功响应中的成果、版本、记录时间和五个文件的大小与摘要必须一致。恢复期间原回执丢失或变化时，保留现场并核对原件。调用未返回完整结果时，仍可在确认原进程停止后通过公共恢复入口查询原任务。

候选只表示任务副本中的成果已经读回核对。要应用到开发工作区，仍须核对当前目标文件与基线；本适配器不自动应用、提交或合并 Git。

<a id="original-job"></a>
## 如何确认原任务的结果

独立核对轮次与原任务共用 `operation_id` 和 `request_digest`。例如原任务在启动前已取消，后续核对仍能成功。执行适配器拒绝顶层带 `reconcile_id` 的状态，保留调用原件。用原任务的 `query` 查询实际结果。原状态中的 `reconciliations` 历史可以保留，`reconcile-action` 只核对 P 已收集的本地响应。

成功封存要求原任务已退出、有完整的停止证明和唯一封存引用。状态中的退出码如有提供，必须是整数零，它对应封存发布。下载只选原任务的三个文件。首次固定归档输入前和按版本读回时，P 通过 Local Hand 公共接口核对封存包，排除核对轮次，并检查清单中的请求摘要和状态事件序号（如有）。状态事件必须晚于封存所依据的执行事件。业务执行及验证细节仍由[归档 CLI](https://github.com/kongbu0621/infra-local-hand/blob/5057ca2ebda484819e5e7daa44c97a1f05e4032d/docs/USAGE.md)核验。

首次核对未通过时，保留原件，查明原因后可用正确的原任务证据继续。已有归档输入仍按原身份接续，既有记录不会自动改写。旧记录如有矛盾，先核对原任务、原调用和归档版本，暂停使用有争议的结论。

## 中断与失败接续

提前取消后，单独查询原任务。仅有取消请求或提前取消的调用回执时，继续保留执行占用。查询须确认原任务为 `TERMINAL`、`CANCELLED`，已请求取消、业务未启动、证据仍为 `STAGING`，且没有封存引用或输出。退出证明须确认已禁止后续启动、进程树已退出并已检查副作用。

- `CANCELLED_BEFORE_START` 要求辅助进程未启动，副作用为 `NONE`，写入者、采集器的停止字段和退出码均显式为 null。
- `CANCELLED_BEFORE_BUSINESS` 要求预检辅助进程已启动，写入者和采集器均已停止，退出码为整数零，副作用字段保持 `UNOBSERVED`。

旧查询已保存的 `exited=false` 在补记时保持原值。用新查询确认退出后，其他运行可以继续。原任务保留取消结果和已用额度。

| 已知事实 | 接续方式 |
| --- | --- |
| 能力、来源或本地端点预检失败 | 留档、修正原因，再执行原 QUEUED 动作；没有消耗远端执行额度 |
| 已证明 CLI 没有启动 | 保留 not-started 记录，沿原尝试重新排队；不把超时当未启动 |
| 完整 CLI 响应已保存、P 响应落账失败 | `reconcile-action` 从原始 bytes 和端点核验记录补记原动作；不再调用 CLI |
| 控制进程被杀，原 CLI 或双流情况不明 | 保留原动作与缺口；沿原任务排队 query，必要时 cancel，不重提业务 |
| submit 返回 IO_UNCERTAIN 或查询 NOT_FOUND | 核对原任务；不能据此退还业务额度或生成新任务 |
| 原提交已完整返回错误，另有独立的原任务未接纳证明 | 用公共 `confirm_not_accepted` 保存绑定证明，保留原错误及调用额度；释放业务预留后，沿同一 operation ID 显式排队新提交。仅有错误或 NOT_FOUND 不满足条件，详见[接口](INTERFACE.md#调用与恢复语义) |
| 首次归档的证据描述或原状态预检失败 | 修正输入后再调用 archive-result；未固定错误描述，未启动归档 CLI |
| archive 完整返回 ERROR，且 CLI 已退出、双流 EOF 齐全 | 修正原因后可显式重调同输入的 `archive-result`；公共归档接口核对原 producer/operation 并复用已有写入，保留旧错误，不重跑业务 |
| archive 超时、输出超限、丢响应或收集不完整 | 先确认旧 CLI 已停止，再 `resume-archive` 恢复原 producer/operation；不能把未知结果当成未执行 |
| 归档 CLI 启动前失败 | 同原 archive-result 输入继续，保留每次未启动记录；未启动与完整 ERROR 共用最多 100 次接续额度 |
| 归档已成功，但 P 保存确认回执前中断 | 原成功 CLI 响应完整时，同输入 archive-result 复用原响应补存回执；也可按原任务 resume，不能改换版本或覆盖旧回执 |
| read 输出目录已发布但后续响应处理失败 | 保留原目录；确认旧 CLI 已停止后，按同一准确版本读到另一个新目录 |
| 输出摘要、来源或候选不符 | 保留原件，拒绝候选；不能手改收据使它变成成功 |

补记旧提交或查询响应时，即使计划已修订、新尝试已开始，也按该动作所属的历史尝试核对任务和请求摘要。补记只完善原动作，不替换当前运行观察，也不改写修订时保存的历史快照；错误任务或请求仍拒绝。

若旧任务的迟到回执影响新下发，按错误中指明的运行执行 `recover`，查看[历史冲突](INTERFACE.md#调用与恢复语义)列表。选取 `query_allowed=true` 的原尝试，用同一运行、该 `attempt_id` 和新的动作 ID 排队 `query`，再执行 `execute-action`。适配器查询原任务并核对原请求摘要。再次运行 `recover` 检查是否仍有冲突。查不到任务、响应错位或调用未闭合，都不能充当新的退出证明。查询期间已经消除冲突的待发动作不会再次下发，可用 `abandon` 保留为未发送。

查询返回的 `NOT_FOUND` 不含远端请求摘要。适配器按本地下发事件的先后判断它能否用于当前提交。查询下发之后若已有新的提交或观察，保留查询响应，跳过补记当前观察。即使新旧提交的任务 ID 和请求摘要相同，这项检查也生效。排队早、实际下发晚的查询仍可核对下发时的提交。

查询返回运行或终态时，按查询下发前最近一次实际提交的请求核对摘要。若当时尚未提交，只能核对当时有效的准备结果。重新准备得到新的 `READY`、准备失败或计划修订，都不会改变原提交的摘要。补记早于本次提交的查询只保留原响应。下载和发起归档时也要选用本次提交或其后下发的状态调用，即使两次响应字节相同。

原提交已证明未启动或未接纳，后来却从原查询补记到运行或终态时，检查原动作和证据，继续查询原任务。此时不能重提或换计划绕过冲突。确认原任务退出前，其他运行也不能下发新的准备或提交。取得匹配的完整退出回执后，其他运行可继续，原任务的证明、额度与验收记录保持。

同一任务可以多次查询。即使命令和响应字节完全相同，每次调用也有独立的动作 ID。补记和下载前，适配器核对原动作、完整命令、配置、端点记录、退出结果与输出摘要。下载还要求状态与原动作已确认的响应一致。新端点和进程记录带调用 ID；旧记录缺少该字段时，仍核对原有字段，不能用当前连接补造历史端点证明。

恢复时，执行和归档都要求 `not-started.json` 绑定原调用并记录失败原因。同一调用若还留有进程、任一输出流、退出结果、端点或停止观察记录，先保留现场并核对原件。矛盾记录不能用于退还调用额度或再次启动归档。子进程身份字段损坏时，也不能据此认定进程已经停止。

执行调用保留 intent、进程身份、原始 stdout/stderr、完整性摘要与退出结果。Local Hand 状态中的有限小数时间戳保存在原始响应中；核心仅保存绑定信息与规范化状态，原始响应 SHA-256 可定位原件。result 中的 `call_closed` 要求子进程退出和双流 EOF；它不表示远端业务退出。

归档操作使用独立进程锁，并检查旧 CLI 的进程身份。控制器锁释放而子进程仍在时拒绝重叠调用；确认 PID/启动身份已结束后，可以恢复原归档或在新目录读回。此时留下 `exit-observed`，明确 `output_complete=false`，不伪造丢失的输出或 EOF。若在启动与进程身份保存之间中断，自动核对仍不足，须保留缺口并核对原进程，不凭超时直接重发。

首次归档在形成公共恢复材料前失败时，resume 可能明确报错。已保存完整 ERROR 和 CLI 退出/双流 EOF 时，可以修正输入的可访问性后显式重调 archive-result；命令参数与原证据描述必须一致。每次调用最多启动一次 CLI，成功回执后再次调用只返回保留结果。公共归档接口先核对原任务与已提交记录，既有写入复用原版本；身份冲突或恢复材料损坏仍拒绝，不能通过换任务或归档目录绕开。

没有完整响应或进程停止证明时，仍保留未知状态，先沿原任务恢复；适配器不会自动重发或重建缺失的存储。首次归档与恢复归档都要求正确的 producer、operation_id、有效的 artifact_id/version_id 和 content_verified=true，之后仍需指定版本读回核对。

读取不存在的调用记录不会创建调用目录；保留文件若不是普通文件会立即拒绝，不等待命名管道的写入端。修正本地读取问题后可继续，不能把读取失败当作业务成功或旧调用的退出证明。

## 限额与验证范围

动作额度由核心持久预算控制；每次普通 CLI 默认 15 秒，归档 CLI 60 秒，双流各最多 512 KiB；超时和超限均保留原返回。证据清单最多 16 页，每次下载最多 1024 次分块调用，单个文件上限 16 MiB，workspace 核对成员上限 512 KiB。这些是单次上限；适配器不会自动删除调用日志或旧输出，操作者需为选定任务预留磁盘空间并有界重试。

合成服务下的集成测试实际启动所选 CLI、下载并校验封存文件、调用 Ledger 保存和读回，再核对候选/验收。它覆盖故障与协议边界；现场生产任务、原业务应用和 Ledger A3 的完整采纳仍需各自真实证据。

任务已停止但旧执行端观察仍未知时，可由维护者按[公共接口](INTERFACE.md#调用与恢复语义)记录 confirm_stopped。必须保留并核对独立退出证明和任务副本边界；不把旧状态改报 TERMINAL 或成功，也不通过换存储目录绕过原运行。新的获准运行仍在原 P 控制目录内推进。

## 恢复后的归档消费者

Ledger 快照恢复后，物理文件身份会变化。先按 Local Hand 的[归档恢复说明](https://github.com/kongbu0621/infra-local-hand/blob/main/docs/USAGE.md#resume-an-archive-after-database-restoration)保留原实例、生成可信检查点并显式绑定恢复库；不能修改旧标记或把新空库当原库。本轮已验证的恢复实现来自 Local Hand `dcf5113`，同为 `0.2.0a1` 的更早 wheel 不含此入口。

运行命令位置变化时，保留旧适配器目录与调用原件，使用独立新目录登记新命令和原归档路径；不要改写旧 `adapter.json` 或未决调用的 argv。若原调用可能已写入，先核对它的退出和原任务归档状态。完整的原可信证据仍可用时，新适配器可按原运行调用 archive：公共归档 CLI 复用原 producer/operation 对应的成果和回执，随后 read 按准确版本核对并记录本次使用。证据不完整时保留原适配器记录，依原恢复合同处理，不能伪造归档输入。

既有成果再次读回只追加使用事件，不改变原候选与验收决定；新任务的归档和验收仍独立记录。`test_restored_archive_reuses_old_receipt_and_accepts_new_task` 使用真实快照、实际归档 CLI 和 P 校验，覆盖恢复后旧请求复用及独立新合成任务，不连接真实服务。
