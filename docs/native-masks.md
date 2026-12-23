# D6 原生蒙版：实现、能力边界与验收

原 D6 记录日期：2026-11-15。当时集成基线为本地 main 的 D5 `f35c1a1`（含 D3 `d3d623e`、D4 `4ae42fb`）。**本项仍为开发中，尚不满足完整验收。** 本文区分源码/公开文档、离线模拟证据与真实 Lightroom 证据；不以 mock 成功替代宿主验证。

**阅读范围：**第 1–7 节保留原 D6 历史说明与安全边界，其中“本轮”、日期、运行计数、提交/推送安排不属于 params-expand C。本批以第 8 节基线及契约、第 9 节待填 T7 模板、第 10 节离线复验记录为准；历史测试与实机记录不迁移为本批结果，D6 不结项。

关联：`assistant/queues/dev-queue.md` D6 ↔ `assistant/queues/gui-test-queue.md` T7；桥前置 T4。桥基础协议见 [sdk-bridge.md](sdk-bridge.md)，工作台见 [virtual-copy-workflow.md](virtual-copy-workflow.md)。

## 1. 开工前的三项结论

### 1.1 D3 写路径未完整通过实机验收：基础复验折入 D6

**选择把 T4 基础连通性/写入验证折进 D6 实机阶段，不另行假定 T4 已通过。** T7 第一关必须先证明当前安装基线的 status、snapshot、工作副本全局写入与 SDK 回读在 JPG/RAW 上成立，失败即停止蒙版探针。T4 的 ≤2s、History、预览、重启重连等完整验收仍独立记账，基础关通过不等于 T4 全项通过。

交付前发现另一轮台前会话已回填 2026-11-15 T4/T5/T6：据队列记录，D3 已有曝光生效/History/重连等部分证据，但暴露 SETTLE=50ms 回读假阴性及成对白平衡问题；D4 富边车范围保护阻塞、D5 后续工作流及错误上报亦有缺陷。证据在 `assistant/palantir-gui-prep/accept-20261115/`，该轮安装基线为 `f35c1a1`。**不能再概括为 T4 完全未跑；也不能据部分通过继续放行 D6。** T7 保留基础复验关，先解决相关桥缺陷，再在包含 D6 的实际安装基线上重验。以上是其他会话的实机记录，不是本轮独立复验结论。

本轮 D6 仅执行后台测试，没有启动/激活 LR、同步 D6 Modules、读取真实 LR 蒙版面板或写真实照片。队列要求当次明确启动台前测试；工作日 10:00–12:00、14:00–18:00、19:30–21:30 禁测，另遵守 HID 空闲及 NT-bench 时间约束。通过 HTTP 触发 SDK 也可能选中副本/打开工具，不是绕过台前门控的后台豁免。绝不自动调用 Computer Use。

### 1.2 Apply 的实际形态：两条链不能混用

- 对话框 `Apply.lua`：`withWriteAccessDo` 内对照片调用 `applyDevelopSettings` → SDK 回读 → `Sidecar.commit` → D4 写后同步。这并非“只写边车”。
- D3/D5 常驻桥：选中工作虚拟副本，通过 SDK 写参数，不写 Sidecar。
- D6 接入第二条链。**创建**是 `LrDevelopController.createNewMask(maskType, maskSubtype)`，作用于当前 Develop 上下文，不包在 catalog 写事务内；**挂接**是持有目标 `LrPhoto`，在 `withWriteAccessDo` 中只提交 `MaskGroupBasedCorrections`。二者是先后阶段，不是二选一。
- 不复用对话框 Apply，不触发 Sidecar.commit、D4、AppleScript reread，不直接写 `.lrcat`。

### 1.3 API 文档面不等于本机能力面

本轮取得 [SDK 14.3 镜像 LrDevelopController](https://mingchuno.github.io/lightroom-classic-sdk/modules/LrDevelopController.html#LrDevelopController.createNewMask)；[镜像 Readme](https://github.com/mingchuno/lightroom-classic-sdk/blob/master/Readme.txt)标明版本 14.3。不是本机 LR 15.4.1 实测，也不是最新版本兼容保证。

| 工具 `mask_type` | 文档候选调用参数 | 本次实现/待探针边界 |
| --- | --- | --- |
| subject / sky / background | aiSelection + 同名 subtype | 仅完整真实 AI 几何才可挂参；本机未探针 |
| objects / people / landscape | aiSelection + 同名 subtype | 可能需要交互或产生多个组；不推断成功，多组拒绝猜选 |
| radial / linear / brush | radialGradient / gradient / brush | 文档只有工具入口，没有中心/半径/端点参数；本版不生成几何 |
| color / luminance / depth | rangeMask + 同名 subtype | 文档没有程序化采样几何契约；本版不生成几何 |

文档没有承诺 `createNewMask` 的返回 ID。实现完全不使用返回值判定成功。SDK 的 [getDevelopSettings](https://mingchuno.github.io/lightroom-classic-sdk/modules/LrPhoto.html#photo:getDevelopSettings) 设置表被标为 experimental；蒙版存储结构及 Local 单位需真实宿主确认。公开 [Adobe CRS 定义](https://developer.adobe.com/xmp/docs/xmp-namespaces/crs/)不能证明未列出的 Local 字段范围，故不套用全局参数范围或 UI 百分比换算。

`mask.inspect` 只报告 API 存在和 `lr_version`，`host_verified=false`。类型状态为 `unprobed`，仅缺失 API 时为 `unsupported` 并附原因。异常、超时、没有几何均不等于“不支持”。**目前不能声称已确认本机任何一种 AI 类型支持或不支持。**

## 2. 紧凑 MCP 接口

新增一个 `mask` 工具，总工具数从 7 变 8；不是每种类型各建工具。

| action | 权限及输入 | 行为 |
| --- | --- | --- |
| inspect | read+；path | 读取当前选区、完整 settings、token、蒙版摘要和能力，不切图/切模块 |
| create | patch/full + allow-root；path、request_id、expected_token、mask_type、params，name 可选 | 一次调用请求创建并等待几何，再挂接 Local；必须已经处于 Develop |
| update | 同上，以 correction_id 代替 mask_type | 在已确认 owned 副本上更新现有 correction，不再创建蒙版 |
| result | read+；path、request_id | 查询该路径绑定的持久结果，不把全局 develop job 伪装为蒙版成功 |
| guide | read+；无额外参数 | 仅文字手动指引，不调用 UI、网络、AppleScript |
| xmp | patch/full + allow-root；path、confirm_xmp_mode=true、source_is_master=true | 仅 NEF/CR3 RAW 显式主片确认入口；当前没有几何模板，明确拒绝生成和写入 |

`params` 必须非空；只接受下列 16 项有限数字，拒绝 bool、字符串、NaN/Inf、全局参数、额外字段与隐式 null。数值为 SDK 存储绝对值，不是增量或 UI 刻度；范围未获宿主证据，不凭空约定。

LocalExposure2012、LocalContrast2012、LocalHighlights2012、LocalShadows2012、LocalWhites2012、LocalBlacks2012、LocalClarity2012、LocalDehaze、LocalTexture、LocalSaturation、LocalTemperature、LocalTint、LocalSharpness、LocalLuminanceNoise、LocalMoire、LocalDefringe。

名称 1..128 UTF-8 字节、非空白、无控制字符；request_id 为 1..80 位字母/数字/下划线/连字符；D6 token 上限 1024 UTF-8 字节。所有写入受 Python 和 Lua 独立校验，既有全局 13 参数契约不变。

首次从 master 创建工作虚拟副本。选中已有 virtual copy 时，create/update 均要求当前 epoch/generation 已成功确认的 D3/D5/D6 所有权；名字相似、fresh inspect、历史成功记录不能重新授权。保护名和 D5 immutable ledger 独立拒写。

失败后新建的副本可能留在 catalog，Lua 已记住而 Python 尚未确认：**这种副本再次 create/update 在入队前返回 ownership_lost**，不先写后拒 ACK，不占用全局槽。由用户核对后选择 master 或已确认工作副本发起新意图，不自动换 ID 重试失败操作。

## 3. 创建与挂接是两个不可自动重放的阶段

1. token 绑定完整 SDK 前态、目录/照片/副本名、generation/epoch，单次使用，TTL 30 秒。inspect 使用 `getTargetPhoto`，主选明确时允许多选但只读取主选；主选为 nil 时仅允许 `getTargetPhotos` singleton fallback，否则拒绝。create/update 必须唯一选中目标。
2. 写前完整状态比较、保护检查和容量预检；完整 SDK 前态备份持久化且 ACK 后才允许副本/蒙版副作用。
3. 创建只调用一次 `createNewMask`。先记录旧 correction ID 集合；从 `getDevelopSettings()` 发现恰好一个新增 `CorrectionSyncID`。多个新组或重复 ID 返回 `mask_ambiguous`。
4. AI 几何必须有非空 `CorrectionMasks`，每个组件均为 `What=Mask/Image`，具有 MaskID、MaskDigest、WholeImageArea，未禁用且没有 ErrorReason。不是空壳 correction，不根据 SDK 返回值猜测。
5. 等待阶段校验每份读取的旧组/全局字段；仅采样内部 revision 更新可短暂重采样，不能吞掉切图、取消、旧组漂移或必需 SDK 调用错误。可选 lastEditTime/editCount 读取失败按字段缺失处理，只是弱观测，不构成可靠 revision 保证。几何需连续稳定样本。
6. 挂参前在 catalog 写闸内重新取完整设置，按 ID 定位，只改请求的 Local 字段及可选 CorrectionName；保留其它组、未知字段、几何及全局设置。回调防重复进入；只提交蒙版数组，不做全局 setValue。
7. 双回读确认目标几何、Local 数值（容差 1e-6）、其它组和未知字段未变；仅忽略 LR 的顶层 HasSettings/UUID bookkeeping。master 完整前后相等，记录实际执行器意图 write_targets。
8. 最终有限采样序列把时钟/守卫移到最后一次 `getDevelopSettings` 之前；最终 SDK 读取后只做纯逻辑检查和 token 登记，不再 yield 后签发旧证据。

所有可能 yield 的 SDK 工作处于 `LrTasks.pcall` 内；普通 pcall 仅用于非 yield 的 namespace import/纯本地操作，不用于跨 yield 调用。

**幂等边界：**同 request_id 同请求返回持久原结果，异参/跨 action 拒绝；Python 统一跨 action ledger，Lua bridge 不再次执行 SDK。创建与挂接各自最多发起一次。已创建但未挂参是有副作用的阶段失败，不算成功、不回滚、不重新创建。`update` 有独立 request_id，可用于已经核实 owned、完整几何存在的 correction；不能拿它自动补偿未知创建。Lua Executor 的额外 maskSeen 只覆盖 mask 写请求，跨所有 action 的幂等由服务端与轮询层提供。

## 4. 超时、证据与恢复

- 认领窗口沿用 D3，默认 3 秒。只有 mask 写操作在 claim 后等待最多 25 秒，BridgeClient 对 mask 调用使用 45 秒 HTTP 超时；不改变全局 apply 的等待语义。
- Lua 创建预算 15 秒，从最终创建前 getter/guard 结束后开始，包含 SDK 创建、轮询、读/守卫、预算检查、等待 catalog 写闸及挂接前守卫。回读及最终采样前的检查点继续校验原 30 秒 token TTL，不是成功返回的硬时限。最终 getter 之后不再读钟/身份，无法补验其内部 yield 期间发生且未反映到返回 settings 的 TTL、身份或 revision 变化。不能强制中断单次 SDK 调用。
- worker 执行期间没有独立 heartbeat，长 AI 操作期间 `status.connected` 可能暂时为 false，不意味着任务取消。
- 已领取任务断连/超时为 unknown，不重新投递。旧 mask claim 未解决时拒绝新实例接管；服务重启也保留阻塞，防止旧 SDK 调用仍在运行却继续新写入。
- **当前没有自动解锁/恢复 API。** 重启后旧 epoch 的 result 不能被当作新 epoch 授权。需要人工停止写入、核对 SDK 状态和备份/journal后制定恢复措施；不能删 journal、换 ID 或不停重启当作恢复。此保守可用性限制是本版明确未解决项。

成功结果的 `snapshot.settings` 是完整 SDK 回读；`mask.correction_id`、`creation`、`adjustment`、`geometry_ready` 是阶段证据。`evidence.master` 含完整前后态，`write_targets` 记录执行器调用对象，不是 Adobe 内部实际写目标探针。`sdk_verified=true` **不证明**面板显示、覆盖质量、History 或预览；panel_verified/coverage_verified/history_verified/preview_verified 保持 false。

失败保留 `may_have_written`、已知阶段、correction ID、能力说明、备份路径。不透传 SDK 原始异常敏感文本。新错误包括 mask_unsupported、mask_geometry_pending、mask_ambiguous、mask_not_found、mask_readback_mismatch。pending 不是 unsupported；读回不匹配不返回成功。

F2 错误边界修复：以 `python -m palantir_mcp.bridge` 启动也必须共享规范模块的 `Failure` 类型。mask 请求/worker 回执的已知校验失败保留 HTTP status 与机器码，不再逃成 Starlette 默认 500；MCP 的 `structuredContent.code` 保留已知失败码。只有连接/断流等 transport 故障才是 `bridge_unavailable`，超时为 `bridge_timeout`，无效 HTTP/JSON/协议响应为 `bridge_invalid_response`；未知内部故障固定为 `bridge_internal_error`（HTTP 500 JSON），不泄漏 SDK 异常字符串。所有权、geometry、claim、`may_have_written` 和不自动回放的保护不放宽，取消仍传播。完整契约见 [SDK 桥失败边界](sdk-bridge.md#f2http--mcp-失败边界)。`test_bridge_tcp.py` 使用真实 bridge 子进程、随机 TCP 端口和既有合成 fixtures 覆盖 mask validator/owned-copy budget 拒绝及 MCP 结果；不连接已安装插件，不代表 T7 真机验证。

沿用 D3 同机可信进程模型：client header 不是鉴权；状态 token 不是原子 CAS、选择锁或未观察 ABA 保证。SDK 内部 yield/重定向及最终采样之后的外部编辑仍有竞态。**不得宣称任意并发切图下 master 绝对零写。** 串行、隔离样张、关闭 Auto Sync 是实测前置。

## 5. ToneRelay 设计借鉴及 XMP 降级

依据 [tonerelay-study.md §2.5](../docs/tonerelay-study.md)及本地 AGPL-3.0 克隆的 NativeMasks/Safety/服务契约，只提取设计事实，未复制其实现代码。可复核位置：参考 NativeMasks.lua 的状态 token、异步几何判据、单次创建、catalog 数组挂接与回读；参考服务 native_mask.py 的输入契约。

`native-mask-md5-v1` 是参考实现对目录身份、照片 UUID、副本名、完整 Develop 设置规范化后计算 MD5 的状态指纹；不是鉴权，也不能保证未观察 ABA。本版沿用 D3 的 opaque expected_token + 单次消费/TTL/完整状态比较，**不伪造同名前缀、不声称协议互通**。身份与保护名同样参与检查。

三路优先级明确且不自动越级：

1. **SDK 原生为主。** JPG/RAW 使用同一 catalog 路径；本版成功几何判据仅覆盖 AI Mask/Image，非 AI 仍待真实几何设计。
2. **XMP 仅显式授权 RAW master。** 目前 xmp action 是受限拒绝入口，不是已完成的蒙版文件 writer：没有接受/验证完整几何模板，没有合成 AI 字节，不写文件。返回 `xmp_mask_generation_unavailable`，`file_written=false`、`catalog_applied=false`，并明确 **File write is not Catalog application**。DNG/JPG 被格式门拒绝，接口契约禁止用于虚拟副本；source_is_master 当前仅是调用方显式声明，不是 SDK master 证明，因为没有实际写入。未来开放文件写入前必须补齐可核验身份、模板与独立文件回读，不能复用声明当授权证据。
3. **界面引导为最后手段。** guide 只给步骤，不调用 Computer Use、菜单派发或自动点 UI。用户自行选择，运行时不自动降级。

**尚未完成的功能不是测试通过即可抹平：**径向/线性/范围蒙版几何、实际 XMP 模板写入、逐类型真实能力、重启 unknown 人工恢复闭环均需后续。D6 不以本次阶段交付结项。

## 6. 实机探针与验收关卡（T7）

本版 action 自身就是探针入口，不增加任意执行 Lua 的后门，不运行参考插件代码。

1. 当次授权后，备份可丢弃 catalog；JPG、RAW 各一张，停止其它写入/Auto Sync。由用户同步并加载本次完整插件基线，记录版本/hash；当前 Modules 未同步。
2. **先跑 T4 基础关**：status、唯一选区 snapshot；一次全局小调整只写工作副本，SDK 回读，确认 master 未变。验证 JPG/RAW、备份及 query result。任一失败停止 D6；T4 其它项目另行取证。
3. 由用户进入 Develop；逐张 `mask.inspect` 保存完整 settings、lr_version、capabilities、token。不能使用不同照片 token 或自己生成 token。
4. 每个候选 type 从可丢弃样张 master 发起，由 create 新建工作副本；或使用当前 epoch/instance 已成功确认 owned、非保护且非 immutable 的独立工作副本。手工新建副本或失败遗留副本不能仅凭 inspect 获得所有权。选定基线后重新 inspect，再立即使用该次新意图 ID 执行一次 `mask.create`（必须有非空 Local 目标，以宿主样本确认原生单位）。保存耗时、原始 SDK 设置、阶段、correction ID、几何与对应 Local 值、备份、JSONL。同一未知请求仅 result 查询。
5. subject/sky/background 优先，再 objects/people/landscape。如需用户交互、产生多组、缺 API、缺几何或异常，分别记录，不把任一情况泛化成“不支持”。没有正式类型拒绝证据则记“待确认/未完成”。
6. radial/linear/brush/color/luminance/depth：当前仅验证候选入口行为，不能判为自动创建成功。记录是否只打开交互工具、是否创建空壳及 SDK 结构；无真实几何契约前不向其中挂参。此项是实现阻塞，而非已支持功能的验收。
7. 面板由用户检查/取证：同一个 correction 对应的命名蒙版显示，Local 值与预览一致；JPG 与 RAW 分别截图，不能用 SDK 标志代替面板证据。检查新增组没有覆盖旧组，主图设置不变。覆盖质量另单列，不从分割字节推断。
8. 仅已成功确认 owned 的副本做 update、重复 ID、ACK 查询。安全故障实验只在副本上；失败创建遗留副本不得自动续写。重启 unknown 若阻塞，留存并报告，不删除记录解锁。

只有原始验收所需的单次创建挂参、SDK 证据、面板显示、JPG+RAW、真实不支持能力说明全部满足，且未完成类型明确解决后，才能把 D6 改为已完成。

## 7. 离线复验与交付范围（原 D6 历史记录，非本批）

- 纯命令层：`NativeMasks.lua` 无 require-time SDK 副作用；`tests/test_native_masks.lua` 覆盖异步/nil 返回、revision瞬态、漂移/保护/取消、截止时间、读回钳制、两阶段不重放、容量与 polling 指纹冲突。
- Python：`test_masks.py`、`test_masks_bridge.py`、`test_masks_server.py` 覆盖双端校验、能力投影、所有权、持久化、失败 ACK、权限/schema、只读指引及 XMP 拒写。
- `test_masks_lua_integration.py`：16 项 NEF/JPG 参数化真实 MCP→TCP→Lua→模拟 SDK 闭环；包含创建/更新、旧组保留、真实 mock 写目标与 JSONL 对账、ACK 丢失、API 缺失、radial pending、clamp 与失败遗留副本前置拒绝。不是实际 LR。

2026-11-15 最终工作区全量：**6317 passed，0 failed，0 skipped，471.03 秒**，启用 `--require-local-fixtures`；9 套独立 Lua **1165 项通过**（含 NativeMasks 300 项）。Ruff、锁文件一致性和 diff 检查通过。旧 HTTP 七工具断言已同步为精确八工具/actions；上述数值来自修复后的完整运行，不是分批相加。纯暂存提交树复验：**同样 6317 passed，0 failed，0 skipped，479.94 秒**；通过 `git checkout-index` 导出，`uv sync --locked` 建独立虚拟环境，stdio 子进程也使用隔离安装，未借用原目录 editable 包。独立 Lua 1165 项、Ruff、锁一致性再次通过；提交内 Info.lua 与 HEAD 的 0.1 版本逐字一致。测试完成后只补本节计数/文档澄清，生产代码及测试文件与隔离树比较一致。

Lua 分项：Bridge 179、BridgeCommands 258、Core 22、LR contracts 36、NativeMasks 300、Sidecar sync 222、UI 37、Workflow 104、XMP 7。隔离临时目录复验后清理，不是新的交付项目。

```bash
# 仓库根目录；不启动 Lightroom
uv run --project mcp --locked pytest mcp/tests -q --require-local-fixtures
for f in tests/test_*.lua; do luajit "$f" || exit 1; done
uv run --project mcp --locked ruff check mcp/src mcp/tests
uv lock --project mcp --check
git diff --check
```

历史交付说明：当时提交范围仅包含 D6 代码/测试/设计/里程碑；用户原有 Info.lua 版本、README/README_zh、0.1 ZIP 删除/0.2 ZIP 新增均不纳入。当时使用纯暂存树复验提交内 Info.lua 0.1，避免重现 D3 的版本断言不自洽；队列位于另一非 Git 目录，原位保存、不混入项目提交。原文“常规推送现有 origin/main，包含尚未推送的 D4/D5”仅保留为历史交付安排，不是本批操作或授权，也不在此补作已推送事实断言。本批仅提交并推送 `palantir/params-expand-c`，不推 main，不操作队列。

## 8. params-expand C：基线与本批离线契约

**本批基线：`3c79f9798cbe863eb30e072d15fa0dc1615b7880`；工作分支仅为 `palantir/params-expand-c`。状态：离线交付，待 T7，不作 D6 结项。** 以下记录 C 工作树已实现的契约及后续取证要求，不表示基线提交本身已含本批改动，测试结果见第 10 节，不代表真机验收。本批修改限于隔离工作树的蒙版摘要、契约测试和本文档；不修改写入状态机，不同步 Modules，不操作 LR、GUI 或队列。

### 8.1 16 个既有 SDK 原生键与合成离线目标

已只读核对基线的 `LRDevelopAgent.lrplugin/NativeMasks.lua` 中 `localKeys` 与 `mcp/src/palantir_mcp/masks.py` 中 `LOCAL_PARAMS`：**Lua/Python 原来都已包含这 16 个键，不是新增第 17 个参数**。下表按 `masks.LOCAL_PARAMS` 顺序，恰好 16 条数据行；记录本批合成离线 create/update 目标，不记录真实运行结果。

**`0.125` 与 `-0.0625` 仅是合成离线目标，分别表示 create/update 的绝对目标，不是增量；不是 Adobe 官方范围、步长、UI 值、UI 换算或真机建议。** 不因模拟 SDK 能回读而声称真实 LR 接受这些数值；T7 必须在当次授权及宿主单位证据下另填请求目标。

| SDK 原生键 | create 离线目标 | update 离线目标 | T7 |
| --- | --- | --- | --- |
| LocalExposure2012 | 0.125 | -0.0625 | 未验证 |
| LocalContrast2012 | 0.125 | -0.0625 | 未验证 |
| LocalHighlights2012 | 0.125 | -0.0625 | 未验证 |
| LocalShadows2012 | 0.125 | -0.0625 | 未验证 |
| LocalWhites2012 | 0.125 | -0.0625 | 未验证 |
| LocalBlacks2012 | 0.125 | -0.0625 | 未验证 |
| LocalClarity2012 | 0.125 | -0.0625 | 未验证 |
| LocalDehaze | 0.125 | -0.0625 | 未验证 |
| LocalTexture | 0.125 | -0.0625 | 未验证 |
| LocalSaturation | 0.125 | -0.0625 | 未验证 |
| LocalTemperature | 0.125 | -0.0625 | 未验证 |
| LocalTint | 0.125 | -0.0625 | 未验证 |
| LocalSharpness | 0.125 | -0.0625 | 未验证 |
| LocalLuminanceNoise | 0.125 | -0.0625 | 未验证 |
| LocalMoire | 0.125 | -0.0625 | 未验证 |
| LocalDefringe | 0.125 | -0.0625 | 未验证 |

### 8.2 已实现的 summary 组件观察投影

Lua `NativeMasks.summary` 与 Python `masks.summary` 的旧四字段 **`correction_id` / `name` / `geometry_ready` / `params` 不变**；每行新增 `components` 数组和 `components_status`，后者仅为 `ok` / `absent` / `invalid` / `limited`。投影来源为该 correction 的 `CorrectionMasks`，只是有界观察证据，不是另一套几何模型。

仅保留源组件中实际存在且符合下表契约的字段。所有文字均须为有效 UTF-8、非 blank、无控制字符，长度按 UTF-8 **字节**计，不按字符数；不强制转换或补默认。组件证据的数字统一使用共享保守 wire 域：**finite、非 bool，且 `abs(value) <= 9007199254740991`（`2^53 - 1`）**，同时约束 Python int/float 与 Lua number。不接受字符串数字、NaN/Inf 或 bool 冒充数字。

这是**我方跨端证据完整性限制，不是 LR 官方字段范围、UI 范围或步长**。Lua JSON 解码为 double 后不保留原始 int/float 词法；例如原始整数 `9007199254740993` 会舍入为 `9007199254740992`。仅检查 Python int 无损性无法保证双端同判，因此连可精确表示的 `2^53` 及有限大 float（如 `1e100`）也在组件投影中双端拒绝，不能强制转 float、夹值或凭舍入后的值接受。域内小数和有限次正规数仍保留原数值；`1` / `1.0`、正负零沿用既有数值等价，不要求 JSON 字面拼写相同。限制**只应用于下面三个数值投影位置**；16 个 Local 参数仍按原 native finite 非 bool 域校验，完整 `snapshot.settings`、旧 `params`、原几何判据和写入闸门均不改。

| SDK 源字段 | components 字段 | 本批观察契约 |
| --- | --- | --- |
| `What` | `what` | 1..128 bytes 文字；记录原值，不据投影值另造几何判据 |
| `MaskID` | `mask_id` | 1..256 bytes 文字 |
| `MaskDigest` | `mask_digest` | 1..256 bytes 文字 |
| `WholeImageArea` | `whole_image_area` | 1..256 bytes 文字，或含 1..16 个共享证据数值域内数字的数组；保留数组顺序，不解析坐标，不从任意字典投影 |
| `MaskSubType` | `mask_subtype` | 1..128 bytes 文字，或一个共享证据数值域内数字；只观察，不猜测 mask type、枚举意义或几何类型 |
| `MaskActive` | `active` | 严格 bool；不能把 0/1 转成布尔值 |
| `ErrorReason` | `error_reason` | 一个共享证据数值域内数字；不推导未获证实的错误枚举 |

源字段缺失则输出字段缺失，不补 `active=true`、`error_reason=0`、空串、空数组或猜测的 subtype。存在但类型/文字/长度不合法，不等于缺失，按整组 `invalid` 处理；只含未知字段的合法组件对象可投影为 `{}`，不因此捏造身份。

本轮对参考仓库**只用 `git grep` 核实 `MaskSubType` 字段名**，命中 ToneRelay `plugins/lightroom/lr-xmp-mimic.lrdevplugin/NativeMasks.lua:78`；其余字段我方现有 D6 已有，不声称本轮重新取得 Adobe 定义或真机证据。该行仅证明参考代码使用了此字段名，不证明取值语义、范围或宿主支持。**不复制、翻译或移植 ToneRelay 的 AGPL 实现**；本批投影沿用我方 D6 数据及校验边界。

### 8.3 投影状态、顺序与保守资源护栏

以下全部是**我方保守资源护栏，不是 LR 语义范围、宿主最大组件数或合法蒙版大小**：

- 每个 correction 组最多 **32** 个组件；整次 `summary` 中成功投影累计最多 **256** 个组件。
- 整次 `summary` 的成功组件投影数组累计最多 **32768 conservative JSON cost bytes**。这是保守 JSON 成本预算，不是完整响应字节上限，也不是对真实 JSON 长度的宣称。
- 成本函数：每字符串为 `2 + 2 * UTF8字节数`，每数字为 `312`（保留此前固定保守预留；数值域收紧后不趁机放大投影预算，不表示当前允许 310 位整数），每 bool 为 `5`；数组为 `2 + Σ(1 + cost(value))`，对象为 `2 + Σ(2 + cost(key) + cost(value))`，计入容器边界、键名及分隔费。每个成功组的整个 `components` 数组计费，成功空数组也有边界成本。
- 先按 `correction_id` 排序，再依序为各组分配累计数量与成本预算；**组内组件始终保持 `CorrectionMasks` 原始顺序**，`whole_image_area` 数字数组也不重排。失败组不消耗成功投影累计预算。

| components_status | 含义与 components 输出 |
| --- | --- |
| `ok` | 存在合法组件序列且整组可纳入预算；输出完整白名单投影。合法空序列也可为 `[]`，不证明存在几何 |
| `absent` | 没有 `CorrectionMasks` 字段；输出 `[]`，不补默认组件 |
| `invalid` | 容器/组件畸形，或任一实际存在的白名单字段违反契约；整组输出 `[]` |
| `limited` | 超过每组上限、剩余累计组件预算或剩余成本预算；整组输出 `[]` |

不先返回前 32 个、不截短字符串、不丢掉某个坏组件后保留其余组件；**畸形或超限均整组 `components=[]` 并标状态，无部分截断**。数量预算先于逐项字段检查；字段长度、数值数组长度或共享证据数值域违反契约属于 `invalid`，不是可静默裁剪的数据。低预算用例明确覆盖三个数值投影位置在 `±(2^53 - 1)` 的接受、`±2^53` / `±(2^53 + 1)` / 有限大 float 的拒绝；均在数量及字节预算充足时判定，不以 `limited` 丢弃值来掩盖精度差异。

未知字段、segmentation 数据及私有元数据**不进入 `components` 投影**。完整 `snapshot.settings` 仍按原 D6 全部保留，在既有总体 `MAX_BODY` 与完整 wire 校验约束内传递；不因投影受限而裁剪、归一化或替换完整 settings。因此**不能声称整个响应已脱敏**，也不能拿 `components_status` 或投影内容替代原 D6 几何判据/写入闸门；投影 `ok` 不等于 `geometry_ready`，投影受限也不能反推宿主没有几何。

### 8.4 旧 summary 兼容与写入/失败边界不变

- 旧 worker/durable summary 可兼容接受，但必须是**所有行均只有旧四字段**，且与完整 settings 独立重算所得旧四字段一致；不是无条件信任旧回执。
- 混版本兼容方向为**新 Python 接受旧 Lua/持久 summary**；不保证旧 Python 接受新 Lua 扩展。部署时使用同一交付基线，或先升级 Python；本轮不执行部署。
- 任意一行出现 `components` 或 `components_status` 后，整个 summary 必须与完整 `snapshot.settings` **独立重算的新 summary 严格相等**，包括两项新字段、全部行、顺序、状态及预算结果。不接受新旧混合、缺一项新字段、额外字段或伪造投影。布尔与数字不能混同，有限数字沿用 Lua 数值等价规则。
- write 成功的 `mask` 对象及成功/失败 envelope、错误码均未改变；不往 write 的 `mask` 对象偷偷加组件。组件证据从成功 `snapshot.settings` 用同一 `summary` 提取，或在明确允许的后续 fresh inspect 中作为**新时点观察**取得，不把后者冒充原写入当刻的回读。
- 失败不伪造 `snapshot`，不把 fresh inspect 拼成失败请求的成功结果。保留实际错误码、阶段和 `may_have_written`；对 unknown **只按原 path/request_id query result**，不能自动重放、换新 ID 续写或自动 update 补偿。

### 8.5 能力状态与验收维度不升级

非 AI 的 radial/linear/brush/color/luminance/depth 仍沿用现有 `unprobed`/status 契约及 `host_verified=false`；实现尚未生成真实几何，不等于宿主不支持。仅已有 API 缺失证据对应既有 `unsupported` 规则；`mask_geometry_pending`、交互未完成、畸形/受限投影、异常或超时均不能改写成 unsupported。`MaskSubType` 出现在观察中也不授予类型支持结论。

**`sdk_verified != geometry_ready != coverage_verified != panel_verified`**：SDK 读回符合请求、已有几何判据满足、覆盖质量符合意图、面板显示经人工核对是不同证据，不能相互替代；History 和 preview 另行记录。本文档不升级任何一项真机状态，D6 保持未结项。

## 9. 本批 T7 授权真机取证模板（未执行）

**这是待填模板，不是真实测试结果，也不是本次台前授权。** 所有待填项为 `null` 或“未验证”，不得预设成功、零改动、正确身份或恢复完成。模板中的 `null` 只表示尚无证据，不表示 SDK 原字段为 null/缺失；后续应明确区分“未观察”“源字段缺失”和真实返回值。以下记录字段不扩展 wire schema，不往实际请求或 envelope 塞入模板字段。

### 9.1 当次授权与基础关

只有用户**另行明确授权当次 T7** 后，才可按第 6 节门控安排宿主探针。HTTP/SDK 调用也可能改变选区或工具，不是后台豁免；本次不调用 GUI，不启动/激活 LR，不同步插件或操作队列。后续需进入 Develop、面板截图或 History 检查时由用户人工完成，不把本模板当作 Computer Use、菜单派发或自动 UI 操作的授权。

| 前置取证项 | JPG | RAW |
| --- | --- | --- |
| 当次授权人、授权时间、授权原文/凭据位置 | null | null |
| 授权范围：样张、catalog、允许的 action/type、目标值及停止条件 | null | null |
| 当次允许测试窗口、HID/NT-bench 门控证据 | null | null |
| 可丢弃 catalog 备份位置、备份时间、摘要、可恢复性证据 | null | null |
| 隔离样张位置、实际格式/RAW 扩展名及样张摘要 | null | null |
| 已停止其它写入、Auto Sync 关闭的人工确认 | 未验证 | 未验证 |
| 用户加载的插件版本/hash、bridge 基线、LR 版本 | null | null |
| T4 基础关：status、唯一选区、工作副本写入与 SDK 回读证据 | null | null |
| T4 基础关：master 未变、备份与 result 查询证据 | null | null |
| T4 基础关结论；失败即停止 T7 后续写入 | 未验证 | 未验证 |
| 用户进入 Develop、当前选区与授权目标一致的证据 | null | null |

JPG 与 RAW 分开取证、分开结论，不互相代替。RAW 的 SDK catalog 路径不自动转为 XMP 写入授权。T4 基础关通过仍不代表 T4 完整验收或 D6 结项。

### 9.2 master / working 身份与所有权账

下表在写前及两次回读分别记录，后续证据用独立记录关联；不得以路径相同、副本名相似或 fresh inspect 代替完整身份及所有权。下表预置的对象名称只是取证角色，VC/owned 状态一律待证。

| 样张/对象 | catalog_id | photo_id | path | is_virtual_copy / copy_name | generation | server_epoch | instance_id | owned 确认及证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| JPG master | null | null | null | null | null | null | null | null |
| JPG working | null | null | null | null | null | null | null | null |
| RAW master | null | null | null | null | null | null | null | null |
| RAW working | null | null | null | null | null | null | null | null |

须保存 master/working 关联、完整 settings 前后态、保护名/immutable 检查和 owned 确认来源。create 从 master 创建时，新 working 的身份只能在实际创建后记录，不能事先填造；update 必须绑定当前 generation/epoch/instance 已成功确认 owned 的 working 及既有 `correction_id`。失败遗留副本、手工副本、旧 epoch 的成功记录均不能自动续权。

### 9.3 每个请求的时间、回执与原件索引

下面 9.3–9.6 为**每个实际请求独立填一套**的记录。至少区分 JPG/create、JPG/update、RAW/create、RAW/update；每组均需覆盖 16 键。若逐键发起多个独立意图，每个意图也要独立记录 request_id、目标键集合、回读及身份，不能合并成一次请求的结果。

| 请求记录项 | 待填值 |
| --- | --- |
| 样张格式及本次 create/update action | null |
| 本次身份账记录、catalog/photo/path/VC、generation/epoch/instance 关联 | null |
| mask_type / correction_id / 请求名称（如实际请求） | null |
| 实际请求键集合、请求目标及原生单位证据 | null |
| request_id；原 path/request_id 查询关联 | null |
| 写前 inspect 时间、完整前态证据及摘要 | null |
| expected_token 的不可复用摘要、取得时间、绑定身份/前态摘要 | null |
| 请求发出时间、token 年龄、原 TTL/单次消费核对证据 | null |
| claim 时间、write 返回时间、阶段时间/耗时证据 | null |
| 回读 1 时间、完整 SDK settings 证据索引及摘要 | null |
| 回读 2 时间、完整 SDK settings 证据索引及摘要 | null |
| 可用时的 fresh inspect 时间、独立请求关联与观察来源 | null |
| 原始成功/失败 envelope、HTTP/MCP 状态及证据索引 | null |
| errors / code / phase / readback_mismatches | null |
| may_have_written 的实际返回值；缺失/未知不得填 false | null |
| result 查询时间、原请求状态和持久结果证据 | null |
| 写前 SDK 完整备份路径、摘要、持久化及 ACK 证据 | null |
| bridge journal / JSONL / 插件日志的位置、时间片段及摘要 | null |
| evidence.master 前后态、write_targets 及身份关联 | null |
| 本请求 T7 结论 | 未验证 |

文档、截图和共享摘录**不得包含可用 expected_token 或其它可用 token**；这里只登记不可复用摘要、时间与绑定信息，不填写原 token、可复用片段或携带 token 的请求原文。原始 settings/日志按受控证据保存，分享前检查其实际内容；组件白名单不能替代整份响应/日志的敏感信息检查。只有成功返回实际提供的 snapshot 才能作为该成功的证据；失败不补造 snapshot。

两个回读必须来自两次可辨识的 SDK 观察，分别记录时点和来源，不能把同一 snapshot 复制两次。若当前结果只提供一个可核验快照，另一读数保持 `null`，不预设双回读通过；后续经授权的 fresh inspect 必须标为新时点，而非冒充执行器内部的第二次读数。unknown 未决时只查询原请求，不为补表而启动 fresh inspect 或新的写操作。

### 9.4 逐键请求目标、双回读及 abs diff

对每个请求按下表逐键记录；实际请求目标重新确认，**不预填 8.1 的合成离线数值**。对于请求键，`abs diff 1/2 = abs(回读 1/2 - 请求目标)`，分别按原 D6 SDK 容差 `1e-6` 判断，不拿 UI 值代算。对于未请求键，两个差值分别对照其挂参前 SDK 值，要求**零改动**，不能用容差宽免；字段存在性及非数值差异另存原件。

| SDK 原生键 | 本次是否请求 | 挂参前 SDK 值 | 请求目标 | 回读 1 | abs diff 1 | 回读 2 | abs diff 2 | T7 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| LocalExposure2012 | null | null | null | null | null | null | null | 未验证 |
| LocalContrast2012 | null | null | null | null | null | null | null | 未验证 |
| LocalHighlights2012 | null | null | null | null | null | null | null | 未验证 |
| LocalShadows2012 | null | null | null | null | null | null | null | 未验证 |
| LocalWhites2012 | null | null | null | null | null | null | null | 未验证 |
| LocalBlacks2012 | null | null | null | null | null | null | null | 未验证 |
| LocalClarity2012 | null | null | null | null | null | null | null | 未验证 |
| LocalDehaze | null | null | null | null | null | null | null | 未验证 |
| LocalTexture | null | null | null | null | null | null | null | 未验证 |
| LocalSaturation | null | null | null | null | null | null | null | 未验证 |
| LocalTemperature | null | null | null | null | null | null | null | 未验证 |
| LocalTint | null | null | null | null | null | null | null | 未验证 |
| LocalSharpness | null | null | null | null | null | null | null | 未验证 |
| LocalLuminanceNoise | null | null | null | null | null | null | null | 未验证 |
| LocalMoire | null | null | null | null | null | null | null | 未验证 |
| LocalDefringe | null | null | null | null | null | null | null | 未验证 |

create 新组的未请求键以**创建几何后、挂参前**的实际 SDK 组为参照，不能用“请求前尚无此组”冒充全零基线。若拿不到该参照，结论保持未验证；update 以实际写前同一 correction 为参照。缺失字段不补 0；非数值字段不强算 abs diff，记录存在性与完整值比较证据。

| 零改动/完整性核对项 | 参照及证据 | 回读 1 差异证据 | 回读 2 差异证据 | 结论 |
| --- | --- | --- | --- | --- |
| 目标 correction 全部未请求 Local 键、字段存在性 | null | null | null | 未验证 |
| 未请求名称、未知字段、几何及私有元数据 | null | null | null | 未验证 |
| 其它 correction 的 ID 集合、完整设置及顺序 | null | null | null | 未验证 |
| working 的非蒙版全局设置（沿用原 D6 bookkeeping 例外） | null | null | null | 未验证 |
| master 完整 settings、身份及实际执行器 write_targets | null | null | null | 未验证 |

实际零改动必须有覆盖全部未请求键的差异证据，不能只截取几项；原 D6 对顶层 `HasSettings` / `UUID` 的 bookkeeping 例外不扩大到 Local、未知字段或 master。若同一请求恰好请求全部 16 键，也不能把“无未请求 Local 键”代填为验证成功；保留真实请求键集合，并在授权范围内取得可检验未请求键零改动的独立证据，不能为补证自动加发请求。

### 9.5 correction_id 与有序组件身份

每个观察时点分别从完整 settings 用同一 `summary` 提取，记录该次所有相关组的预算顺序；不能只对目标组单独重算而忽略整次 summary 的累计预算。表内为记录占位，不是实际 `components` 返回对象；实际缺失字段仍不补默认。

| 组件观察记录 | 待填值 |
| --- | --- |
| 来源：成功 snapshot.settings / 后续 fresh inspect，观察时间及原件摘要 | null |
| 与 9.3 回读 1/回读 2 的关联 | null |
| summary 按 correction_id 排序的组序列及累计预算证据 | null |
| 本组 correction_id / name / geometry_ready / params | null |
| components_status、实际组件数及 conservative JSON cost | null |
| 本组 CorrectionMasks 的原始有序身份清单索引 | null |
| 原始 settings 全量保留与投影白名单核对证据 | null |
| 前态/回读 1/回读 2 的 correction 与有序组件身份比较结论 | 未验证 |

下表每个原始组件按其原始位置展开一行，在每个观察时点独立记录；不得根据 subtype 猜身份、按 ID 重排、从任意字典拆坐标，或让摘要被裁剪掩盖原件变化。

| 观察时点 | correction_id | 原始组件序号 | what | mask_id | mask_digest | whole_image_area | mask_subtype | active | error_reason |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| null | null | null | null | null | null | null | null | null | null |

`absent` / `invalid` / `limited` 时实际投影为 `[]`，据实记录状态与原件索引，不填写不存在的组件证据，不解释为“没有蒙版”或几何失败。前后组件身份比较必须结合完整 settings；投影不覆盖的 segmentation/私有数据不能据此宣称未变。

### 9.6 分维度结果账（全待证）

| 取证维度 | JPG/create | JPG/update | RAW/create | RAW/update |
| --- | --- | --- | --- | --- |
| sdk_verified：逐键目标与双回读 | 未验证 | 未验证 | 未验证 | 未验证 |
| geometry_ready：原 D6 几何判据证据 | 未验证 | 未验证 | 未验证 | 未验证 |
| correction_id 与有序组件身份 | 未验证 | 未验证 | 未验证 | 未验证 |
| 未请求键、旧组与 master 零改动 | 未验证 | 未验证 | 未验证 | 未验证 |
| panel_verified：用户人工面板检查/截图 | 未验证 | 未验证 | 未验证 | 未验证 |
| coverage_verified：用户人工覆盖质量检查 | 未验证 | 未验证 | 未验证 | 未验证 |
| history_verified：用户人工 History 证据 | 未验证 | 未验证 | 未验证 | 未验证 |
| preview_verified：用户人工预览证据 | 未验证 | 未验证 | 未验证 | 未验证 |
| 能力 unprobed/status 与原因原文证据 | null | null | null | null |
| 各维度对应的备份/日志/截图索引及摘要 | null | null | null | null |
| 该格式/action 的 T7 结论 | 未验证 | 未验证 | 未验证 | 未验证 |

SDK 返回的 `panel_verified=false` / `coverage_verified=false` 及既有 History/preview 标志不因人工记录而改写；人工取证放在独立证据账。缺少任一维度证据就保留未验证，不以 SDK 值代替可视化结果，也不以 JPG 结论填 RAW。

### 9.7 失败红线与人工恢复 F5 不变

- 未取得当次授权、备份/ACK 不成立、T4 基础关失败、身份/选区/token 漂移、owned 丢失、保护名或 immutable 命中，立即停止后续写入；不能靠 fresh inspect、改名或换 ID 获得继续权限。
- 原 D6 几何未就绪、多个新增组/重复 ID、Local 双回读不匹配、未请求字段或 master 出现不允许的变化，保留实际 errors、阶段、`may_have_written`、备份和日志，停止后续写入，不伪造成功或 snapshot。投影状态本身不是新增几何/写入判据。
- 已创建但未挂参仍是可能有副作用的失败。unknown/已领取未决请求只用**原 path/request_id** query result；不自动重放、换 ID、自动 update 补偿、重建蒙版、回滚或删除副本，不删 journal、不重启碰运气或自动接管所有权。
- 沿用 [虚拟副本工作台 F5](virtual-copy-workflow.md#f5人工核对后解除终态失败阻塞) 的既有人工恢复范围和拒绝条件：**queued/claimed/unknown 永不通过 F5 解锁；mask/低层写失败不在其可解除范围内**。全桥未决副作用阻塞不因本批参数/投影变化而豁免；不增加强制恢复入口，不把 F5 核对说成回滚、几何通过或失败变成功。人工核对/恢复须另行授权；本次不调用 `resolve_inspect` / `resolve`。

| 失败/人工处置记录项 | 待填值 |
| --- | --- |
| 触发红线、停止时间、原 path/request_id 与失败阶段 | null |
| errors/code、may_have_written、原结果与 query 证据 | null |
| catalog/SDK 备份、journal/JSONL、身份及 settings 证据索引 | null |
| 未知/阻塞状态及现有 F5 适用性核对 | 未验证 |
| 后续人工处置的明确授权人、时间、范围与方案 | null |
| 实际人工处置记录与复核证据 | null |
| 恢复状态；无证据不得填已恢复 | 未验证 |

## 10. 本批离线交付与复验记录

本批在独立离线工作树完成。生产改动只有 `NativeMasks.lua` / `masks.py` 的摘要投影及兼容校验；不改 `server.py`、manifest、写入状态机或公共错误码。新增逐键契约、跨语言投影/ACK/MCP 回归、本文取证模板。

| 本批记录项 | 实际结果 |
| --- | --- |
| 14 个受影响 Python 测试文件（最终单次完整运行） | **4290 passed，3 failed**，397.96 秒；失败及定向复验分开记账，不能宣称全绿 |
| 数值奇偶/ACK（81 项）＋最终失败测试族（22 项）单次定向复验 | **103 passed**，5.99 秒；不抵消或拼接大套失败 |
| 11 套 Lua 全量 | **4630 passed**，0 failed，30.971 秒 |
| 其中 `test_native_masks.lua` | **1047 passed**（已计入 Lua 总数，不再相加） |
| 全量 Ruff：`mcp/src` + `mcp/tests` | 通过 |
| 编辑文件诊断、`git diff --check`、暂存 diff-check | 通过 |
| T7 真机、面板与覆盖 | **未执行、未验证** |

Lua 分项为 Bridge 258、BridgeCommands 1523、Core 208、LR contracts 486、NativeMasks 1047、Sidecar sync 222、SnapshotTimingProbe 241、SnapshotWriteProbe 162、UI 138、Workflow 203、XMP 142。上述仅是本 worktree 的离线模拟结果。

首轮 Python 大套曾出现 3 个 stdio prompt 对比失败：清洁子进程环境未继承父进程 `PYTHONPATH`，读到主仓库 editable 包的不同 manifest。修复 `test_prompt_contract.py` 的子进程环境为本 checkout 的 `mcp/src` 后，prompt 定向 **171 passed**；最终大套重新完整运行，不将修复前的 4161 passed 与定向计数拼接充作全绿。不修改主仓库、不同步其 manifest、不放宽断言。

数值补强新增 **72 个 below-budget 双端 accepted/rejected 用例**（三个数值位置各 12 个域内、12 个域外）及 **9 个 ACK/重启查询用例**；Lua 新增同样的 **72 个 JSON token 用例**，同时逐例核对全部 16 个 Local 键仍接受有限大数。旧预算用例改用域内数字，继续独立验证真正的 `limited`；不以超限替代数值完整性拒绝。以上用例均已包含在各套总数内，不重复累加。

数值修复后的第一次 14 文件大套为 **4291 passed / 2 failed**：失败分别在旧 ownership 与 F5 测试的 `claim` 阶段，150ms 测试等待窗内收到 `unknown_outcome` / `expired`，尚未进入各自业务断言；同时复跑桥文件曾出现另一旧 readback 测试在同一阶段 `expired`。这三个测试族随后定向 **35 passed / 2.36 秒**。未修改生产或测试超时、没有跳过/放宽断言。

第二次完整运行（本会话不并行启动其它测试）为上表的 **4290 passed / 3 failed**，失败均发生在前置 `claim`，不是数值域或证据断言失败：

| 最终大套失败用例 | 测试等待窗 | 实际结果 |
| --- | --- | --- |
| `test_masks_bridge.py::test_failure_phase_capabilities_backup_and_write_risk_survive_ack_query_restart[geometry_ready-mask_update]` | 150ms | `claim` 前收到 `expired` |
| `test_bridge.py::test_error_and_unknown_keep_backup_and_audit_correctly[False]` | 25ms | seed snapshot 在 `claim` 前收到 `expired` |
| `test_workbench_resolve.py::test_low_level_alias_unknown_survives_restart_blocks_resolution[master-repeated_separator]` | 50ms | seed snapshot 在 `claim` 前收到 `unknown_outcome` |

这些结果提示短 wall-clock fixture 窗口存在时序不稳定，但本批没有独立证明具体系统负载原因，不将失败抹去或解释成通过。未改通用 `test_bridge.py` / `test_workbench_resolve.py`、桥生产逻辑及超时；不继续重复大套求绿，完整运行结论保持**非全绿**，定向结果不与大套拼接。**大套受时序敏感旧用例影响，待主会话无并发集成复验。** 主会话在最终集成后独占运行完整测试，未通过不会合入最终结论；本分支提交/推送不代表集成验收通过。

复现命令（在隔离 worktree 根；仅依赖主仓库已有 Python 解释器，不安装或改写其环境）：

```bash
cd /path/to/palantir-mcp
uv run pytest tests/test_masks.py tests/test_masks_bridge.py tests/test_masks_server.py tests/test_masks_lua_integration.py -q
for f in tests/lua/test_*.lua; do luajit "$f" || exit 1; done
uv run ruff check src tests
```

这不是整个 Python 仓库的全量测试声明。所选范围包括 mask create/update/readback、桥/真实 loopback TCP→Lua 模拟 SDK、server/manifest/prompt、F5 恢复与 ownership；覆盖旧组/未知字段保留、重复 correction、非有限数、未请求键零改动、取消/失败及保护红线。真实 `CorrectionMasks={{1}}` Lua 未标记数组也被判为投影 invalid 且可以 ACK；三个数值投影位置使用共享保守 wire 域，低预算大整数与有限大 float 双端明确 invalid，域内数值才进入原预算计费；超限不返回部分组件，16 个 Local 参数的 native finite 域不收紧。以上均不调用真实 LR、GUI、模型服务或 catalog。

2026-11-15 的 6317/1165 等计数及历史耗时仅留在原 D6 历史记录中，**不沿用、不累加、不换标签作为本批结果**；也不借用其它批次的测试数字或宿主结论。仅提交并推送 `palantir/params-expand-c`，不操作队列、main、LR、GUI 或 Modules。**离线交付，待 T7 授权真机复验；不宣称 D6/T7 结项或真机面板通过。**
