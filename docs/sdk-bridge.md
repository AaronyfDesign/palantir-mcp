# D3 / M5：Develop SDK 常驻桥

实现日期：2026-11-13。**代码与后台合约验证不等于真实 Lightroom 验收**；五项台前验收登记在 `assistant/queues/gui-test-queue.md` T4，与 `dev-queue.md` D3 互引。本轮不安装到 Modules、不启动或操作真实 LR、不改 NTBench、不做 D2 SQL 直写。

## 通道决策与原有双通道边界

| 方案 | 取舍 |
| --- | --- |
| Python 独立任务队列 + 插件出站 HTTP | 采用；LR 不监听端口，不依赖 LuaSocket；空闲健康轮询 0.5 秒，服务与 LR 可任意先后启动 |
| LrSocket | 不采用；没有本机独立稳定性/重启验证，不能将 LuaSocket 不可用等同于 LrSocket 不可用 |
| 文件指令轮询 | 未实现的备选；需要额外文件发布、领取、结果确认语义，不混入当前产品协议 |
| AppleScript 菜单 | 原 M3 `catalog.reread` 原样保留，不是新桥的隐式降级路径 |
| `.lrcat` SQL | 不在 D3 范围；无数据库文件解析或 SQL 写入 |

调用链：MCP 客户端 → `develop` 工具 → `BridgeClient` → `127.0.0.1:8766` 独立服务 → 插件 `Bridge.lua` 领取 → `BridgeCommands.lua` → `LrDevelopController` → SDK 双快照 → 服务持久结果 → MCP。

[原双通道](architecture.md)继续用于插件对话面板：目录 `applyDevelopSettings` 与边车备份/合并；其行为没有被 D3 替换。**D3 只修改 LR 目录中的工作虚拟副本，不写 XMP、嵌入元数据或原始图像字节**。JPEG 不认附加边车的问题不靠重读绕过。LR 自己的自动 XMP 行为仍由 LR 管理，本桥不改变全局设置。

插件仍是一个纯 Lua 文件夹。原直连对话功能不依赖 Python；使用外部实时桥时才需要用户单独运行 Python 服务。MCP 进程与队列服务分离，STDIO 客户端退出不销毁桥的任务记录。没有自动安装后台守护进程或登录项。

## 启动与使用

下面的路径须替换成专门授权的可丢弃测试照片目录。执行真实写入前需获得台前测试授权；本轮未执行这些生产启动命令。

1. 在 `mcp/` 中启动独立队列服务（终端保持运行，或由用户自己的进程管理器管理）：

```bash
uv run --locked python -m palantir_mcp.bridge --level patch \
  --allow-root /absolute/test-photos --port 8766
```

2. MCP 客户端仍使用原 STDIO 或 HTTP 入口；追加 `--bridge-port`，两端级别与 roots 必须均允许写入：

```bash
uv run --locked palantir-mcp --level patch \
  --allow-root /absolute/test-photos --bridge-port 8766
```

MCP 的 `--transport http --port 8765` 是可选 MCP/M4 HTTP 端口；**不是** LR 轮询桥端口。独立桥的 `--port`、MCP 的 `--bridge-port`、插件的 `bridgePort` 三者必须一致。

3. 用户加载更新后的整个插件文件夹，首次更新/安装需重新加载或重启 LR；之后每次启动由 `LrInitPlugin` / `LrForceInitPlugin=true` 启动桥，无需点菜单。`LrShutdownPlugin` 使旧 generation 失效。实际自动初始化行为仍待 T4 验证。
4. 插件 `LrPrefs` 中 `bridgePort` 缺省为 8766，`bridgeEnabled` 缺省启用，显式 `false` 停止；不绑定 `localMode`，不需要模型 Key，不新增设置面板控件。端口只在桥启动时读取；关闭后要重新加载插件才能重新启动。未修改任何用户偏好文件。
5. 在 LR 选择测试照片，然后依次调用 `develop.status`、`develop.snapshot`、`develop.apply`。`path` 是当前照片绑定，不是让插件按路径搜索或切换到任意照片。

| action | 最低级别 | 必需字段 | 行为 |
| --- | --- | --- | --- |
| `status` | read | `action` | 连接、忙闲、服务 epoch、存储健康；无照片详情 |
| `snapshot` | read | `action, path` | 当前主选双快照及一次性 `expected_token` |
| `result` | read | `action, path, request_id` | 只查询绑定该路径的任务，允许查询故障前已完成结果 |
| `apply` | patch | `action, path, request_id, expected_token, params` | 绝对目标参数；强制备份后写工作副本 |

full 不扩大 D3 写入范围，不提供批量/原片写入。read schema 不含 `apply/params/expected_token`。启动权限冻结，经 MCP 调用时两端权限取交集，不能在请求中提权；write roots 为空拒绝。直接调用独立桥的可信本机进程只受桥自身权限门控；把 MCP 设为 read 不会全局关闭独立桥的写权限。空 roots 默认允许本地读取，不是禁止读。

`request_id` 仅接受 1–80 位 ASCII 字母、数字、下划线或连字符。`params` 必须为非空字典，值是有限数字，禁止 bool、相对增量和静默截断；必须符合白名单范围与步长。可绑定的文件扩展名限 NEF/CR3/JPG/JPEG/DNG/TIF/TIFF（不区分大小写），路径应为规范化绝对路径且照片在线可读，不接受文件软链接/硬链接。`result` 同样校验原照片存在：移动、删除或卷离线后，不能仅靠 ID 取回持久结果，须恢复原路径或在停机状态下人工只读核对 journal，不能据查询拒绝宣称旧任务未写。

| 参数 | 范围 | 步长 |
| --- | --- | --- |
| Exposure2012 | -5…5 EV | 0.01 |
| Contrast2012 | -100…100 | 1 |
| Highlights2012 | -100…100 | 1 |
| Shadows2012 | -100…100 | 1 |
| Whites2012 | -100…100 | 1 |
| Blacks2012 | -100…100 | 1 |
| Clarity2012 | -100…100 | 1 |
| Sharpness | 0…150 | 1 |
| Temp | 2000…50000 K（绝对值，不允许归零） | 1 |
| Tint | -150…150 | 1 |
| Vibrance | -100…100 | 1 |
| Saturation | -100…100 | 1 |
| Texture | -100…100 | 1 |

```json
{"action":"snapshot","path":"/absolute/test-photos/photo.NEF"}
```

从响应的 `snapshot.expected_token` 取真实令牌，再发一次写调用（示例令牌不可直接使用）：

```json
{"action":"apply","path":"/absolute/test-photos/photo.NEF","request_id":"trial-001","expected_token":"TOKEN_FROM_SNAPSHOT","params":{"Exposure2012":0.3}}
```

恢复成对操作时，先取最新快照，再用新 ID 把工作副本曝光改回**之前读到的值**，不是盲目置零。不得对温度归零。状态未知时只查询，不自动换 ID 重放。

## 协议 1

所有端点仅 POST JSON、严格字段校验，响应 `Cache-Control: no-store`；不提供 CORS。拒绝非回环 peer、错误 Host/port、Origin、`Sec-Fetch-*`、查询串、重复关键头、重复 JSON key、非有限数字或非对象正文。

- `/bridge/call`：`X-Palantir-Client: mcp`；字段与上表一致。队列等待上限 3 秒，不是写入延迟承诺。
- `/bridge/poll`：`X-Palantir-Client: lightroom`。

```json
{"protocol":1,"instance_id":"LR_PROCESS_GENERATION","ready":true}
```

返回 `protocol=1, server_epoch, job`；无任务时 `job=false`。`ready=false` 仅刷新心跳，不领取任务，避免上次结果 ACK 丢失时消费下一任务。

job 字段为 `protocol, server_epoch, instance_id, request_id, action, path`；apply 另含 `expected_token, params, target`，其中 `target={catalog_id,photo_id,path}` 由服务缓存的快照生成，不接受客户端伪造。

- `/bridge/prepare`：`X-Palantir-Client: lightroom`；`{protocol, server_epoch, instance_id, request_id, before}`。`before` 必须等于服务记录的完整基线（含原 token、SDK settings、可读 revision）。完整 SDK 快照备份、prepared 审计、job 持久化成功后才返回 `{ok:true,backup_path}`。未收到 ACK 不创建副本、不写参数。
- `/bridge/result`：`X-Palantir-Client: lightroom`；`{protocol, server_epoch, instance_id, request_id, result}`。绑定已领取 job；审计和结果持久化后才 ACK `{ok:true}`。重复同一结果可确认，异结果拒绝。

snapshot 固定字段：`catalog_id`（SDK 返回的目录路径，不读文件）、`photo_id`、`path`、`is_virtual_copy`、`copy_name`、完整 `settings`、规范化 `params`、`expected_token`、`instance_id`，可含 `lastEditTime/editCount`。

成功 apply（有变化）包含 `ok=true, code=ok, changed=true, snapshot, source, backup_path, sdk_verified=true, history_verified=false, preview_verified=false`。无变化时为 `ok=true,code=ok,changed=false,snapshot`，不建副本、不备份、不写参。MCP 任务回复另含 `request_id/path`；已备份的错误/未知结果也保留 `backup_path`。缺字段、错误 ID/路径、矛盾成功码、缺少回读证据不得成为 MCP 成功。

`readback_mismatches` 仅用于 apply/work_apply 的 `readback_mismatch`，保留 13 项 SDK 映射键及 WhiteBalance 的 expected/actual；桥 ACK 将 expected 绑定真实 job goals，拒绝任意键、额外字段和嵌套异常对象。actual 不存在时可能缺该字段，不用 0 补齐；真实标量（包括非数值字符串、null、bool）不强制转换。MCP 独立校验结构，非法附加诊断被丢弃但保留已知业务原码和不确定性；历史非法诊断不再返回/重记审计，也不改写原 journal。此为字段/来源合同，不是任意字符串关键词过滤。多参数不保证一条合并 History 步骤，不伪造 History 名称或完成标志。

## 目标、安全与恢复语义

- 读主选 `getTargetPhoto()`；nil 时仅接受 `getTargetPhotos()` 的唯一一项，不猜多选主选。snapshot 可读取明确的多选主选；apply 要求单选以避免 Auto Sync 波及其他照片，不清理图库过滤条件。
- 首次写创建 `Palantir Work <request_id>` 虚拟副本，仅修改通过返回值、身份、源路径和副本集合检查的唯一新副本。会话内后续修改可续用自己记录的副本；进程/服务 epoch 重启后不猜所有权，会再次创建工作副本。代码不以 master 为写入目标；但 SDK 没有选区锁，不能将本条解释为并行手工切图时的绝对保护保证，见下方竞态限制。候选版本与回放现由 [D5 工作台](virtual-copy-workflow.md) 扩展；D5 的 continue 在重启丢失 ownership 时明确拒绝，不沿用 D3 再创建副本的隐式行为。
- 保护名含「保护/锁定/勿改/只读/留档/protected/locked/readonly/do-not-edit」则拒写。保护名参与状态比较，副本创建前后均检查。
- 使用现有 13 项 Params 白名单，整组非法则拒绝。缺失/非数值当前值不补零。`Temp` 映射 `Temperature`；绝对白平衡变化固定另一分量，回读需为 Custom。JPEG/RGB 相对白平衡不换算 K，禁用 Temp/Tint，其他参数仍可写。
- `expected_token` 在插件端单次消费，最长 30 秒，绑定 generation、server epoch、照片身份、完整 settings 和可读 revision。刷新 snapshot 使旧 token 失效。**不是原子 CAS，也不保证检测未观察到的外部 ABA**：SDK 的 editCount/lastEditTime 不是严格 revision。
- 每次 yield 后复核 generation/选区，最后一轮可 yield 守卫之后重新读当前参数，随后不再插入元数据调用便执行 setValue。SDK 的 getValue/setValue 内部若让出，仍有极小的选区/手工编辑竞态，不能宣称持有 LR 选择锁。验收和实际自动修图时应暂停手工并行编辑、其他插件写入及 Auto Sync。
- setValue 之前确认 Develop 模块就绪，可能调用 `switchToModule('develop')` 和选中工作副本；这是真实 UI 可见变化，不能以“HTTP 后台”名义绕过台前测试门控。
- 双快照一致只证明 SDK 回读稳定，不证明 History UI 或渲染完成。局部写入失败不自动回滚，也不重放。`may_have_written=true` 包括“可能已创建副本”。
- F1 写后回读使用 **1.75 秒观测时间窗口、50ms 小步长、最多 36 轮只读采样**，要求连续两个完整快照满足 `sameState` 且所有 goal 匹配。写前双快照、参数校验和 setter 保持原样，不重试 setter、不回滚、不续原 token 的 30s TTL；普通 snapshot、无变化 apply 与 D6 不采用 F1 收敛/最终见证。
- F1 非 goal 背景取自**首份写后观测**，不是写前 `workingBefore`：`3433e13` 的写后 `stable()` 比较两份写后快照，本来就允许 setter 后已稳定的 SDK 成长（例如 `settings.Full`）。首样本即使出现弱 revisionRace 也固定背景；其后每份脱离 SDK 共享表的样本都先检查非 goal 字段的新增、删除、嵌套内容及 JSON 形态，任何变化立即 `snapshot_unstable`，不能重试到恢复后成功。因此首样本 99、第二样本 7 必须第二次即失败；首样本已有且以后不变的 Full 继续通过旧语义，再接受原有完整响应大小/深度校验。只有 goal（含 WB 的 Temperature/Tint/Custom 联动）及弱 revision 可在窗口内传播；revisionRace 会打断连续稳定样本，但不会重置背景。
- F1 每次时间检查只取**一个最新时钟样本**，共同校验原 token TTL、时钟倒退及读回 deadline。观测到 TTL 到期/倒退保留 `token_expired`；只耗尽读回窗口为 `readback_mismatch`，保留已有 mismatch 值与 `may_have_written`；guard、取消、SDK 错误按原码传播，不改为可重试传播延迟。慢 guard 或采样读取返回后重新检查，不在已经观测到到期后继续发起下一次 settings/revision 读取。
- F1 有变化 apply 在 D5 封存/主片证据之后执行**固定长度最终见证**：完整状态复核、保守签票时间、关闭阶段 guard/revision、最后完整 `getDevelopSettings`。settings 脱离 SDK 共享表并比较后，必须再执行**唯一一次 `readbackTime()`**，用同一个最新时间样本复查原来的 1.75s deadline、30s token TTL 和时钟倒退；即使 settings 匹配，慢 final getter 或返回最新时间的慢 final clock 使期限到达/超出也拒绝成功（`readback_mismatch` / `token_expired`），不签发 token。此后只有非 yield 的取消检查和纯 token 记账，没有 setter、metadata、module、guard、再次 settings 读取或 `issue()` 的另一时钟；保留较早的保守 `issuedAt`，不续期。最终复核漂移直接失败，不重新进入收敛循环；轮数上限之外只有这段固定尾部。
- **优先保证观测时间 deadline，不是严格 CAS 或硬实时保证。** SDK getters、guard 和时钟本身均可 yield，已进入的调用无法抢占，可能超时后才返回失败；不能因 final getter 已获准入而接受其耗时跨过期限的匹配数据。最后 settings 后的唯一时钟负责时间复查，不再递归追加 guard/read/clock。仍无法排除最终时钟内部先捕获旧时间再 yield、最终 SDK/时钟内部的编辑/选区竞态与未观察到的 ABA，也不声称快照和宿主原子一致；这些是非 CAS 边界，不是跳过慢 final getter 检查的理由。应暂停并行手工编辑/其他插件写入。1.75s 不是完整调用 ≤2s 保证，T4 仍须按调用→滑块真实计时。

### F3：WB 丢失的未定性边界

2026-11-15 旧安装副本 f35c1a1 的 `call_develop_022930.json` 记录 Temp 6000/Tint 20 请求最终回读 5450/16/As Shot；后续 `022936/023036/023219` 同一新 VC（23819）仍为旧值。证据根目录为 `assistant/palantir-gui-prep/accept-20261115/evidence/`，不使用已失效 `/tmp`。

当前未获得 controller 实际目标身份 API 的确证。catalog 的 photo_id、controller getValue 相等或 module=develop **都不是控制器目标身份锁**；新副本与旧目标初值相同尤其不能排除过期 controller。已有扫描还包含 target_mismatch 与文件目录列表，不能将「未找到」提升成已证明所有 LR 照片从未被写。故本轮不靠盲目 sleep/setter 重试声称 F3 已修复。

D30（2026-11-25）：已复用在途 `retargetWindow(w, 4/1)` 模型，先验 11 套 Lua 2021 全绿。SDK controller 只操作隐式 current photo；fresh VC 与旧目标同值时，读值一致不能证明目标已就绪，因此不新增写前就绪拒绝屏障，不采用固定 sleep/setter 重试。WIP 的三次 SETTLE 与 lag 边界是**确定性 mock 调度**，不是宿主时序证明；“切换事务丢弃”是与目标 VC 未落库相容的模型，不提升为全库零误写证明。原件实际位于首轮 `accept-20261115/evidence/call_develop_022930.json`，值为 5450/16/As Shot；原合成 TIFF 夹具为 5500/10，不能声称逐字段吻合。现已单独对齐 D30 初值并保留默认 controller 路由的诚实失败覆盖。

路线决策与直接执行计划见 [D30 WB 持久化](../docs/d30-wb-persist.md)。**离线交付，待真机复验**：交付精确 scope、一次性 `BridgeCommands.newWbProbe` 候选适配与 `tests/d30_wb_host_probe.lua` 授权窗口采集器；一份 Temperature/Tint/Custom 补丁通过工作 VC 的 `applyDevelopSettings` 提交，事务返回后复用原严格回读。首个 WIP 场景仅在候选路由下翻转成功；默认路由丢失与候选整组/部分丢失仍 `readback_mismatch + may_have_written=true`。普通桥未启用候选，不新增线上 action、不改 Python、不放宽现有 RAW 首写策略、JPG/其他参数行为或回读判定；当前源码的 4s/81 轮只读预算保持不变。VC 实际持久化、master 隔离、History/预览与切图/重启后保持均须真机证据，本轮未操作 Lightroom、未同步安装副本，T7 继续锁定。

待当次授权窗口：先同步并核对修复后完整插件，在 F1 后重跑 T4 时以可丢弃 RAW/JPG、master/VC 的精确 catalog/photo 身份记录选图前后及每次控制器读值、完整 SDK 双快照、原始返回与 GUI。需要验证 warm-up 或目标能力的真实行为后才能采用；若身份不可确认或 WB 仍未落库，保留拒绝/mismatch，停止该项，F3 不结项。

持久状态默认在 `~/.local/state/palantir-mcp/bridge`，可用 `--state-dir` 改；CLI 默认审计独立固定为 `~/.local/state/palantir-mcp/bridge/logs`，可用 `--log-dir` 改。只改 `--state-dir` 不会迁移默认审计目录；需要同时指定两个参数。目录 0700、文件 0600，拒绝链接/被替换的受管文件。文件名使用 **request_id UTF-8 的 SHA-256 小写摘要**，避免 macOS 大小写名称冲突；内存仍区分大小写 ID。

- `jobs/<id摘要>.json`：含原始请求指纹、基线、状态、结果、校验摘要的持久幂等记录。
- `backups/<id摘要>.json`：写入前完整 SDK settings 及身份，不是 `.lrcat` 完整目录备份，也不是可交给 M2 restore 的 XMP。
- `audit-日期.jsonl`：started/prepared/committed/noop/failed/unknown，时间、源照片、参数 before/after、备份及 request_id；有可靠结果 snapshot 时还记录实际工作副本和验证标志。部分失败/unknown 可能只有源身份，没有实际副本 ID，需人工核对 LR，不能据当前 request_id 猜续修副本名。MCP 外层审计还记录自己的调用 ID 和用户 operation_id，不记录 token。
- `LRDevelopAgent.lrplugin/bridge.log`：固定 `PALANTIR_BRIDGE <Unix毫秒> <action> <id> <code>`，不记原始错误正文或 Key，写失败不弹窗。LrDate 的 2001 epoch 经 `timeToPosixDate` 或固定偏移转换为 Unix，不能直接当 1970 epoch。

服务领取前先持久 claimed，**最多投递一次，不保证恰好执行一次**。未领取任务过期后不迟到派发；已领取后超时/取消为 unknown，保留槽位直到结果或新实例接管。LR 重启后新 generation 在旧会话超过 5 秒无心跳时接管，旧任务不会重放。服务重启换 epoch，未终态任务变 unknown，不重新排队。健康轮询 0.5 秒；断连按 0.5/1/2/5 秒退避持续恢复。ACK 丢失只重发原结果字节，不执行 job。

存储故障关闭新执行，仍允许路径授权后的 status/result 查询。已完成可靠结果可读；新收到但未落盘的 SDK 结果只作未持久观察（`durable=false`），不 ACK，不当成功；MCP 不透传嵌套 `observed_result`，但保留绑定备份和“结果未知”提示。网络错误、未绑定旧 job 的查询拒绝（包括路径不匹配/not_found/原照片不可用）均不能据此宣称先前没有写入，保守标 `may_have_written=true`。只有成功绑定的持久安全失败/未投递 expired 结果才可保留 false。

恢复流程：先 `result(path,request_id)`（要求原照片仍在授权路径可读），核对日志、备份、SDK 当前状态与实际工作副本；部分完成在 LR 人工撤销/恢复。遵守单写者约束时，master 原调整由副本隔离保留；续修工作副本的备份仅保存 SDK 前态，D3 不提供自动 restore 工具。失败可能缺少实际副本 ID，核对不清时停止操作，不根据源身份或本次请求名臆测恢复目标。不要删除幂等记录后重发旧 ID，不要在未知状态下自动执行反向参数。

## 错误码与限额

| 类型 | code（代表项） | 处理 |
| --- | --- | --- |
| 输入/权限 | invalid_request / invalid_params / invalid_path / level_denied / root_required | 修正输入或启动配置；不可工具内提权 |
| 目标/并发 | stale_token / token_expired / stale_snapshot / target_mismatch / protected_photo / multiple_selection / snapshot_unstable | 停止旧计划；核对状态后取得新快照，不能自动重放旧写请求 |
| 身份/队列 | request_id_conflict / session_busy / session_mismatch / busy / expired / queue_capacity | 相同 ID 不允许异参；等待或维护容量；expired 未投递 |
| SDK | sdk_unavailable / param_unavailable / virtual_copy_failed / module_not_ready / readback_mismatch / sdk_error | 不猜测降级，不弹窗；可能部分完成，核对备份与副本 |
| 传输/持久化 | bridge_timeout / bridge_unavailable / unknown_outcome / storage_failed | 只查询/诊断，不自动换 ID 重试 |
| 响应证据 | bridge_invalid_response / bridge_target_mismatch | MCP 拒绝成功，保守提示可能写入，不透传不可信照片证据 |
| 内部故障 | bridge_internal_error | 固定安全码，不披露异常文本；不当作断网，不自动重放 |

### F2：HTTP / MCP 失败边界

`/bridge/call`、`/bridge/poll`、`/bridge/prepare`、`/bridge/result` 的已知 `Failure` 以 JSON 返回 `ok=false, code, may_have_written`，保留其 HTTP status，并沿用 `Cache-Control: no-store`。例如 `version_not_found` 为 404，`session_blocked` / `source_drift` / `version_drift` / `mask_not_found` / `mask_geometry_pending` 为 409，`storage_failed` 为 503；MCP 在 `CallToolResult.structuredContent.code` 保留这些机器码，`isError=true`，文本内容与结构化结果一致。worker 正常 ACK 的 HTTP 200 只代表结果接收，不把其中的业务失败提升为成功。

- 仅明确枚举的协议码可出界；未知 code（即使看起来是 snake_case）、异常 message、SDK 原始异常和 traceback 不作为失败码或消息返回。已知 `Failure` 只投影受支持的上下文/持久化字段；绑定后的备份、既有回读诊断与 mask 阶段契约不变。
- HTTP 服务的未知内部异常返回 **500 + `bridge_internal_error` JSON**，不交给 Starlette 默认 500 文本/traceback；MCP 也使用此固定码。内部异常不是已知业务拒绝，不能据此断言没有写入。
- 客户端超时仍为 `bridge_timeout`；连接失败、断流等 `httpx.TransportError` 才映射 `bridge_unavailable`。收到非 JSON、无效结构、超限、重定向、未知协议码等响应为 `bridge_invalid_response`，不是 bridge 不可达；客户端其他未知内部异常为 `bridge_internal_error`。
- 取消继续传播；不重试、不换 request_id、不更改队列状态来掩盖失败。`may_have_written` 沿用原绑定/持久证据语义：新请求的明确 preflight 拒绝可为 false，未绑定旧 job 的 result 查询不能据此证明历史零写。

根因是 `python -m palantir_mcp.bridge` 将该文件加载为 `__main__`，而 workbench / masks 从 `palantir_mcp.bridge` 导入另一份 `Failure`，导致 HTTP 的 `except Failure` 匹配不到。模块启动入口现在转交规范模块的 `main`，使服务和依赖共享异常类型；不以类名匹配、任意异常属性或放宽业务保护来绕过问题。仅导入 `create_app` 的 ASGI 测试不能复现该启动差异。

Python：单 HTTP 请求 1 MiB/深度 40；存储单记录 4 MiB/深度 64；最多 4096 个任务、jobs+backups+残留临时文件总计 256 MiB，入队预留 9 MiB，容量不足拒绝新任务。只保留一个执行槽位；历史任务仍在内存但受配额约束。记录不自动清理。审计和 Lua 日志另行追加、没有自动轮转；用户应监控磁盘。容量维护必须先停服务、核对并妥善保管恢复数据，不能通过清空记录来实现“自动恢复”。

Lua：每 generation 最多执行 2048 个不同 job（含 snapshot），达到上限停止领取、只心跳，记一次 replay_limit；需维护后重载插件。暂不提供热维护工具。1 MiB 响应限制在 SDK 收完数据之后检查，不是流式内存上限。

## 安全模型与明确限制

- 沿用 M4 的**同机可信进程**边界；client header 是调用方标识，不是鉴权 token。历史方案中的“回环令牌”本版未实现；不能声称抵御恶意本机进程，不可公网暴露。state/日志权限不等于传输鉴权。系统代理在 Python 客户端关闭。
- Lua 固定 127.0.0.1，不自行跟随 Location，拒可见重定向。公开 LrHttp 文档无关闭自动重定向参数，**未排除 SDK 内部跨主机重定向**；只连接可信本地桥服务，不声称严格防外泄沙箱。
- `timeout=2` 是 LrHttp 各阶段上限，Python 15 秒也是阶段超时；0.5 秒轮询不是 ≤2 秒 SLA。备份 fsync、模块切换、副本创建、LR 调度及读回均有成本，真实端到端必须实测。
- 沿用户提供的本机已验证 `Exposure2012/Highlights2012` 等控制器调用，不据旧文档的无 2012 键名盲改；各键、Texture、Temperature 白平衡仍须在 LR 15.x 验收。无 API 时固定 code 退出。
- 新桥原生纯 Lua，可打包到同一插件；Python 持久化使用 POSIX flock 等，当前仅承诺 macOS 开发测试，不声称 Windows 已支持。
- D3 原范围不含 D2、D4 自动菜单重读、D5 完整候选版本流、D6 蒙版、D7 manifest/display；后续 D4 已在独立同步链落地，D5 扩展见 [虚拟副本工作台](virtual-copy-workflow.md)。均不引入 ToneRelay AGPL 实现代码。

## 后台证据与台前验收

后台：纯 Lua、mock SDK、ASGI 故障注入、官方 MCP 会话、真实随机回环 TCP + curl + Lua 桥闭环。集成使用临时假 NEF/JPG，不解析用户图像；worker 重启保留模拟 catalog 状态，并推进测试会话时钟核对 5 秒会话保护。该证据不证明真实 LR 行为。

本轮集成契约同步保留精确断言：工作台可写 action 集合仅新增 resolve/resolve_inspect，旧 action 全部保留，read 级仍精确为 get/diff/result；正常 apply 的旧稳定双读+50ms 间隔保留，再强制两次最终见证（共四次目标读取），各次完整 settings/revision 都必须一致，不用放宽成“至少一次”来凑绿。`tests/test_workflow.lua` 与 `3433e13` 完全一致，包括 bounded/oversize/depth 的既有保护断言。

F2 专项 `mcp/tests/test_bridge_tcp.py` 直接启动真实 `python -m palantir_mcp.bridge` 子进程，通过随机回环 TCP 和官方 MCP memory 会话验证自然产生的 Failure。复用合成照片/worker fixtures，正常 poll/prepare/result 建立持久会话，再触发版本缺失、阻塞、源/版本漂移、mask 校验及存储拒绝；没有 ASGITransport/mock HTTP，没有 Lightroom、Lua worker、插件安装、真实照片读写或外部队列修改。另有 HTTP 全路由异常脱敏/取消、MCP 三工具错误分类单元测试。可单独运行 `cd mcp && .venv/bin/python -m pytest tests/test_bridge_tcp.py -q`；这不构成真机验收。

复验（开发机需 LuaJIT 运行跨语言夹具，已有 core/UI 条件测试可通过 PALANTIR_LUA 选择解释器）：

```bash
# 仓库根目录
luajit tests/test_xmp.lua
luajit tests/test_core.lua
luajit tests/test_lr.lua
luajit tests/test_ui.lua
luajit tests/test_bridge.lua
luajit tests/test_bridge_commands.lua
cd mcp
PALANTIR_LUA=/opt/homebrew/bin/luajit uv run --locked pytest -q
uv run --locked ruff check src tests
uv lock --check
```

2026-11-15 修复轮最终隔离回归：纯 `3433e13` 为 **6278 passed / 39 skipped**（457.66s）、九套 Lua **1165**；最终修复树为 **6770 passed / 同 39 skipped**（485.44s）、九套 Lua **1260**，Ruff、锁文件一致性与补丁检查通过。39 项均为原有本地 viewCloud 样张/ExifTool 条件测试，无新增跳过；既有 Workflow 104 项断言未改。独立 venv 使用提交内 Info.lua 0.1，未混入用户 0.2/README/ZIP 发行补丁。F1/F2/F5 的离线通过不代表 F3/WB 已定性、F4 富边车字段已获真机映射证据或 T4/T6 已通过；Modules 未同步，T7 继续锁定。旧 D3 计数见 [开发验证记录](development.md#d3m5-后台验证2026-11-13)，不以历史安装/真机验收替代本次修复基线证据。

| D3 验收项 | 当前证据 | 真实宿主结论 |
| --- | --- | --- |
| 一次 apply → ≤2s 滑杆变化 | 旧安装基线真实 OCR 0.7–0.9s；F1 离线延迟收敛测试不替代实测 | 修复基线待 T4 全项重跑 |
| History 对应步骤 | 旧安装基线有创建副本+三条曝光步骤截图 | 修复基线待 T4 |
| 预览自动更新 | 不能用 SDK 结果或滑块时间代替独立预览证据 | 待 T4 独立取证 |
| LR 重启自动重连 | 旧安装基线新 instance/旧 token 拒绝/跨重启同 ID 不重放证据 | 修复基线待 T4 |
| JPG + RAW | 旧安装基线曝光生效、WB 仍失败 | 修复基线双格式及 WB 待 T4 |

公开 SDK 参考（接口依据，不是本机验收）：[LrCatalog](https://mingchuno.github.io/lightroom-classic-sdk/modules/LrCatalog.html)、[LrPhoto](https://mingchuno.github.io/lightroom-classic-sdk/modules/LrPhoto.html)、[LrDevelopController](https://mingchuno.github.io/lightroom-classic-sdk/modules/LrDevelopController.html)、[LrDate](https://mingchuno.github.io/lightroom-classic-sdk/modules/LrDate.html)、[LrApplicationView](https://mingchuno.github.io/lightroom-classic-sdk/modules/LrApplicationView.html)。

## D9 只读能力探针（2026-11-16）

本阶段基于 D7 `bd13b79`，仅增加独立桥命令 `snapshot_probe`，不增加 MCP 工具或 action，不挂接 Apply、不创建/删除/回滚 Lightroom 显影快照、不实现 D5 版本集成。这里的 Lightroom 显影快照指 Snapshots 面板条目，与既有 `develop.snapshot` 返回的参数观察及一次性 token 不同。

探针默认关闭。独立桥须显式指定 `--snapshot-probe-catalog /absolute/disposable/catalog.lrcat`，并通过 `--allow-root` 授权该 catalog 和测试照片所在根目录；可在 `--level read` 下运行。未启用返回 `snapshot_probe_disabled`。请求固定为 `action,path,request_id,target`，其中 `target` 必须完整包含 `catalog_id,photo_id,path`，与当前唯一选中照片及配置的 catalog 精确一致。catalog 和照片必须为规范绝对路径的普通文件，不接受软/硬链接；拒绝用户 `~/Pictures/Lightroom/` 下的路径。不自动打开 LR、切换 catalog、检索或选中照片，不调用 prepare，不产生新的 Apply token，并使旧缓存失效。

Lua 逐一观察 `createDevelopSnapshot`、`getDevelopSnapshots`、`applyDevelopSnapshot`、`deleteDevelopSnapshot`、`copySettingsForSnapshot`、`snapshotName` 的成员类型，只对可调用的 `getDevelopSnapshots` 执行一次无额外参数的调用。调用时使用已观察的函数及接收对象，不重复成员查找、不猜参数重试。返回值数量与每项类型、值分别记录，保留无返回值、nil、false 与空 table 的区别。getter 结果在任何后续可 yield 的守卫前做严格 JSON 复制；不透明代理、不可序列化值及超出数量/大小/深度预算均拒绝，不裁剪证据。

**A2 版本化门禁（gate_version=2，2026-11-22 版本化审查获用户批准）**：依据官方 SDK 文档（LrPhoto 公开快照方法恰为四个）与 15.4.1 静态逆向（copySettingsForSnapshot 为内部查询名、snapshotName 为创建参数键），旧六成员门禁在任何健康宿主必然失败，已由 A2 取代：门禁仅由四个公开方法成员决定；copySettingsForSnapshot/snapshotName 降级为纯类型观察，任何 type（含 lookup_error）不导致失败。members 仍保持六键 wire 形状；v1 旧回执（无 gate_version）语义冻结，不改写历史记录，不拿旧失败当成功。

响应中的 `probe` 包含 `phase=capability`、`gate_version=2`、精确 `target`、六项 `members`、`listing`、完整 `settings`，以及固定的 `mutation_performed=false`、`content_verified=false`。A2 下四个门禁成员全为 function 且 getter 返回才可得到 `ok`，但这仍不是真实签名或快照内容验证。门禁成员任一非 function 返回 `snapshot_api_unavailable`；门禁成员访问抛错或 getter 抛错优先返回 `snapshot_probe_failed`，观察成员任何 type 不改变结果。原始 SDK 异常不出界，普通守卫或结果预算错误沿用已有固定码。无 `gate_version` 的历史回执按冻结的 v1 六成员语义重验。

结果经既有 durable journal 和 JSONL `observed` 记录留存；ACK、结果查询、重启加载、`BridgeClient` 均校验结构及身份。使用原 `path/request_id` 查询桥 `result`，不重放探针。已有 MCP `develop.result` 保留已知失败码与 `may_have_written=false`，不将整个 `probe` 投影为业务成功或新增工具输出。D7 manifest 的 workflow/evidence/failure-recovery 及动态枚举契约同步覆盖命令、六成员和三个 D9 失败码。

本阶段不能验证缺陷⑧相关的快照捕获时序、创建/覆盖行为、名称边界、回滚参数可见性或 Snapshots 面板。目录只读查询即使证明探针前后表内容未变，也只能作为本轮观察证据，不能替代创建后 SDK 与 catalog 快照内容一致性的双证据。按既有边界，显影快照是 catalog 内数据，不进 XMP 边车，M2 离线路线不覆盖；本只读探针不把这一边界冒充已执行写入/XMP 往返实验。

后续必须先完成候选 API 的可调性与签名定案。若不可调，停止写探针并先回报内部 API 调研方案；不得硬编私有接口。确认可用后再单独验证任务内、任务结束后及延迟可见时机，不能凭约 2 秒经验直接 sleep 后宣称一致。集成设计须另经用户确认，沿用 D5 `session_id/candidate_id/version` 与 `work_name()` 文法、现有审计 `request_id`，不另建版本模型；D5 后续语义变化时随之调整。清理须同时遵守 `PLNT|` 范围与保护词，不误删手工快照；这些均尚未实现。

本轮证据位于 `assistant/palantir-gui-prep/accept-d9-20261116/evidence/`。用户于 2026-11-16 最新指令暂停台前测试；临时桥已经停止，`snapshot_probe` 从未派发，jobs 与桥审计目录为空。此前的安装同步、新 LR instance、测试 catalog 单选和 sqlite 只读采样仅是环境准备，不是 SDK 探针或快照内容证据；`probe-request.json` 只是准备好的请求，不是执行记录。当前不再启动/重启 LR、派发任务或执行目录核验。恢复需新的当次授权并重新核对版本、测试目标与窗口；D9 在真实 API、写入内容、审计反查、清理和回滚验收完成前不结项。

最终离线全量为 **7351 pytest passed / 0 failed / 0 skipped（527.75s）**，相对本轮开工基线 7072 增加 279；九套 Lua **1304 全通过**，相对基线 1260 增加 44，Ruff、`uv lock --check`、补丁检查及编辑器诊断通过。定向 F5/D9/F2/manifest 回归为 **572 passed（35.05s）**。本轮暂停台前后的修改仅涉及 tests 与记录，没有再同步 Modules、重启 LR 或执行 SDK 探针。

保留两次先前全量各 7350 通过、1 失败的日志。失败均发生于 F5 测试构造前置任务时，分别在默认 150ms 和显式 50ms 的队列等待预算内因落盘/调度耗时而未能领取，返回 expired 或 unknown_outcome，并非损坏证据/只读阻塞断言失败。仅将对应两个测试的 fixture 等待设为生产默认 3 秒；保留真实 fsync、故意不回复任务后的 unknown_outcome、严格 30 秒时效、损坏证据/重启拒绝等全部断言，无重试、无 skip、无生产时限变更。`pytest-prior-expired.log`、`pytest-prior-unknown.log`、`pytest-targeted-final.log`、`pytest-final.log`、`lua-ruff-lock-final.log` 均在上述证据目录。

用户 `Info.lua`、README/README_zh、新 ZIP 的指纹与开工记录一致，旧 ZIP 保持删除状态；这些发行变更不属于 D9。本阶段未创建 Git 提交或推送，未将只读探针离线通过记作台前验收通过，也未登记虚假的 GUI 通过项。

## D9 B1 独立签名写探针（2026-11-18）

基于 `71d6a1f` 新增 `snapshot_write_probe`，仅是签名实验基础框架，不是 B 全段完成。A 的 `snapshot_probe` 请求、只读结果与 getter-only 行为不变。B1 仅经独立桥 `/bridge/call` 调用，不增加 MCP 工具或修改八工具 schema，不挂接 C Apply、不复用 `/prepare`、token 或 D5 ownership，不创建虚拟副本、不写 XMP 侧载、不选图、不切模块。测试 catalog 必须由用户预先备份；本探针不自动生成 catalog 备份。

### 授权与安全适配器

默认关闭。须同时显式指定 `--snapshot-probe-catalog`、patch/full、测试 `--allow-root`，并分别授权 `--snapshot-write-probe-allow=create`、`rollback` 或 `delete`；full/A 成功都不隐式授权操作。Python 准入和 claim 均验证同 epoch/instance/target 的 A **成功持久回执**，以及启动策略生成的 permit。历史查询不续期授权。Lua 另维护本 executor 的 A 能力和 origin 记录。目录/照片身份、保护词、D5 持久 immutable 身份均继续拒绝越权；留档改普通名、插件或桥重启、新 A 成功不能解除不可变保护。

Python 逐级安全路径检查与 Lua 的 SDK 路径标准化/别名解析及只读 `/bin/test ! -L` 逐组件检查均保留；shell 参数按字面值引用，不接受路径作为命令。拒绝日常 Lightroom 目录、越界及符号链接；Python 还检查普通文件与链接数。检查是乐观观察，不是跨 yield 的文件系统 CAS 或真机沙箱可用性证明。

请求精确包含 `action,path,request_id,target,capability_request_id,operation,name,call,selector,origin_request_id`，不得自填 permit、任意 method、params 或 expected_token。operation 固定映射到 createDevelopSnapshot/applyDevelopSnapshot/deleteDevelopSnapshot。调用方仅显式选择 `task` 或 `catalog_write` 及一个候选向量，不自动重试或切换签名/context：

- create：最多八项，恰有一个 `kind=name`，其余 literal 只接受 null、bool 或 safe number；selector 为 null。保留 nil 位置和 false。
- rollback/delete：**只接受一个 `kind=snapshot`**，任何额外 literal 都拒绝，防止未知签名消费其他参数作为用户快照 ID。复杂签名不支持，不靠删参执行或自动 fallback。
- name 使用 `PLNT|probe-<capability_request_id>|<非空白后缀>`；保护词优先于前缀。4096 字符仅为协议预算，不是 SDK 实测名称上限。
- 首次 create 的 before listing 不得包含完整 name。同名再实验及 rollback/delete 必须引用成功 create origin；returned/false/nil 本身都不证明效果。独立 before/after getter 须支持唯一命名对象的推导，链根 before 不含该 name，实际 before 对象完整匹配 origin after。
- selector 的 `return_index/entry_path` 按 Lua 1-based 定位唯一对象；`name_path/value_path` 各为一个不同的直接字符串字段。只传递有界字符串或数值标识，不传任意表。标识不得出现在链根 before，也不得出现在当前所有 getter 返回的所选唯一对象子树之外；扫描对象键和值，不把数组下标当数据。

以上是保守安全适配器，**不是已验证的 SDK 签名/返回结构声明**。真实结果不满足适配器时 fail-closed，须回开发审阅，不扩大选择范围猜 ID。safe number 的绝对值不超过 9007199254740991；回显采用递归 wire equality，数值 `1.0/1` 等价，但 bool/number、null、数组/对象严格区分。原请求 fingerprint 仍按原 JSON，异参复用 request_id 仍冲突。

### 证据、失败与恢复

`write_probe.phase=signature` 回显意图；before/after 包含完整 settings/listing，invocation 保留返回数量、类型、值和调用错误。`ok=true` 仅表示三个调用观察均 returned，不代表真实创建、覆盖、删除、回滚或内容一致。带证据的结果固定 `may_have_written=true`、`content_verified=false`、`catalog_verified=false`、`task_completed_at=null`、`catalog_first_visible_at=null`。

`LrDate.currentTime` 三个时间只记录调用开始、调用返回、观察结束。时钟回退或不可表示值降为可 ACK 的 `result_invalid` 并保留可能已写入，不钳制时间伪造证据、不登记新 origin、不重试。服务接受 ACK 前交叉核对持久 origin；不合法回执不改 journal/audit、不释放槽位。原码透传，包括保护/路径/SDK gate 的真实失败；不把所有异常概括为断网或签名失败。`snapshot_api_unavailable` 即止损，不自动换方法。

写前同步记录 replay/written 状态。ACK 丢失只重发原结果字节；同 ID 不再执行，异参冲突。claimed unknown 在断连/重启/新 generation 后仍占槽，仅按原 path/request_id 查 result；不得换 ID 重试、删 journal、自动 rollback/delete。storage_failed/durable=false 不授予新权限，裸 result 失败也必须携带严格 bool 的写入状态。F5 动态副作用契约覆盖 B1，不借别名或恢复流程解锁未知写入。

### 未解锁事项

本轮未操作 LR、未同步 Modules、未派发安装插件任务、未读取测试或主 catalog。T8-A 真机首关仍未执行，六成员真实可调性与签名未证实。B 核心 Apply 任务内/任务后捕获旧态或新态、RAW master/working 归属、SDK/catalog/面板一致性、真实命名边界与 sqlite 双证据均未完成；快照为 catalog 内数据、不进 XMP 侧载是待真机核对边界，M2 不覆盖，不把 mock 当往返证据。顺序仍为 A 授权实测 → B 实测 → 用户确认集成设计 → C 实现与验收，D9 不结项。离线日志及失败记录保留于 `assistant/palantir-gui-prep/accept-d9-20261118-b1/evidence/`；测试实数见本轮变更记录。
