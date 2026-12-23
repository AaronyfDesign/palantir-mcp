# 参数契约

> 自 README 迁入。所有 value 均为目标绝对值，不是增量。返回 [README](../README.md)。

## 参数契约

所有 `value` 均为**目标绝对值**，不是增量。比如当前高光为 -20，再压 10，应返回 -30，而不是 -10。

| 参数 | 含义 | 范围 / 单位 |
| --- | --- | --- |
| Exposure2012 | 曝光 | -5…5 EV，步长 0.01 |
| Contrast2012 | 对比度 | -100…100，整数 |
| Highlights2012 | 高光 | -100…100，整数 |
| Shadows2012 | 阴影 | -100…100，整数 |
| Whites2012 | 白色色阶 | -100…100，整数 |
| Blacks2012 | 黑色色阶 | -100…100，整数 |
| Clarity2012 | 清晰度 | -100…100，整数 |
| Sharpness | 锐化量 | 0…150，整数 |
| Temp | 色温 | 2000…50000 K，整数 |
| Tint | 色调 | -150…150，整数 |
| Vibrance | 自然饱和度 | -100…100，整数 |
| Saturation | 饱和度 | -100…100，整数 |
| Texture | 纹理 | -100…100，整数 |

模型响应契约为 `analysis` 字符串、`confidence` 枚举及 `edits` 数组；每项只有 `param` 和 `value`（111 项标量仍为数字；下述四通道曲线为独立的扁平数组）。严格 JSON 解析，不执行模型文本，不使用 `loadstring`。未知字段、越界、非数值、步长不符、重复参数或当前不可读取的编辑项会被丢弃并提示，而不是静默截断到范围。单次模型计划最多 64 项编辑，111 项全字段场景必须分批，不能放大上限绕过预算。JSON 整体非法、结构非法或输出被截断时不应用任何值。

`Temp` 是对话层名称，SDK/XMP 实际写 `Temperature`，**不写 `crs:Temp`**。JPEG 等 RGB 文件的 `IncrementalTemperature/IncrementalTint` 不是绝对开尔文；只提供相对白平衡或无法完整读取绝对白平衡时，禁用 Temp/Tint，不做猜测换算。原片使用 As Shot/Auto 而 SDK 不返回数字时也会禁用。

手工设置 Temp/Tint 会同时固定另一白平衡分量，并写 `WhiteBalance=Custom`，这是明确的辅助字段变化，UI 会提示。已有边车若含 `IncrementalTemperature/IncrementalTint`，绝对白平衡修改会拒绝执行，避免混用；其余参数不受影响。

## params-expand 分批交付与真机逐键清单

**离线交付，待真机逐键复验。** 以下范围是本产品写入策略，不是本轮 Lightroom 实测范围；ToneRelay 仅提供 API 键名和同版本回读事实，不复制或翻译其 AGPL 实现。参考事实位置：`plugins/lightroom/lr-xmp-mimic.lrdevplugin/Commands.lua:40–65`、`NativeMasks.lua:11`。本轮不操作 Lightroom/GUI，不同步安装副本。

### A：45 个新增标量（总数 58）

新增键 SDK 名与 XMP CRS 名一致；除枚举 Style 必须严格整数外，步长均为 1，沿用既有步长容差；请求必须有限、非 bool 数字。XMP/ExifTool 数值文本复用严格 ASCII 十进制（允许指数，不允许空白、单位、Unicode 数字、NaN/Infinity）。读取缺项不补默认；当前值不可读时禁止该项写入。下表每行独立执行，不把其他字段默认化。

| 键 | 写入范围 | 真机目标值 = 期望 SDK 回读 = 期望 XMP 数值 |
| --- | --- | --- |
| Dehaze | -100…100 | 12 |
| HueAdjustmentRed | -100…100 | 11 |
| HueAdjustmentOrange | -100…100 | 12 |
| HueAdjustmentYellow | -100…100 | 13 |
| HueAdjustmentGreen | -100…100 | 14 |
| HueAdjustmentAqua | -100…100 | 15 |
| HueAdjustmentBlue | -100…100 | 16 |
| HueAdjustmentPurple | -100…100 | 17 |
| HueAdjustmentMagenta | -100…100 | 18 |
| SaturationAdjustmentRed | -100…100 | -11 |
| SaturationAdjustmentOrange | -100…100 | -12 |
| SaturationAdjustmentYellow | -100…100 | -13 |
| SaturationAdjustmentGreen | -100…100 | -14 |
| SaturationAdjustmentAqua | -100…100 | -15 |
| SaturationAdjustmentBlue | -100…100 | -16 |
| SaturationAdjustmentPurple | -100…100 | -17 |
| SaturationAdjustmentMagenta | -100…100 | -18 |
| LuminanceAdjustmentRed | -100…100 | 21 |
| LuminanceAdjustmentOrange | -100…100 | 22 |
| LuminanceAdjustmentYellow | -100…100 | 23 |
| LuminanceAdjustmentGreen | -100…100 | 24 |
| LuminanceAdjustmentAqua | -100…100 | 25 |
| LuminanceAdjustmentBlue | -100…100 | 26 |
| LuminanceAdjustmentPurple | -100…100 | 27 |
| LuminanceAdjustmentMagenta | -100…100 | 28 |
| SplitToningShadowHue | 0…360 | 210 |
| SplitToningShadowSaturation | 0…100 | 15 |
| SplitToningHighlightHue | 0…360 | 45 |
| SplitToningHighlightSaturation | 0…100 | 12 |
| SplitToningBalance | -100…100 | -10 |
| ColorGradeMidtoneHue | 0…360 | 180 |
| ColorGradeMidtoneSat | 0…100 | 15 |
| ColorGradeMidtoneLum | -100…100 | 10 |
| ColorGradeShadowLum | -100…100 | -10 |
| ColorGradeHighlightLum | -100…100 | 12 |
| ColorGradeGlobalHue | 0…360 | 220 |
| ColorGradeGlobalSat | 0…100 | 8 |
| ColorGradeGlobalLum | -100…100 | 5 |
| ColorGradeBlending | 0…100 | 60 |
| PostCropVignetteAmount | -100…100 | -20 |
| PostCropVignetteMidpoint | 0…100 | 40 |
| PostCropVignetteFeather | 0…100 | 60 |
| PostCropVignetteRoundness | -100…100 | 10 |
| PostCropVignetteStyle | 整数 0…2 | 1 |
| PostCropVignetteHighlightContrast | 0…100 | 25 |

逐键验收流程：获当次授权后记录宿主版本、照片身份与完整前态；确认目标与现值不同（若相同，先在范围内选择另一合法值并记录）；单键写入 → 完整稳定 SDK 回读 → 授权保存 XMP → 独立解析对照；所有未请求字段必须保持，缺失不得补值。恢复原值单独授权并重复取证。每键补下限/上限、越界、畸形类型、SDK 缺失/忽略/钳位负例；Bridge `converged/readbackFinalize` 严格回读失败必须保留 `readback_mismatch`，不得用重试掩盖失败。RAW 新 VC 的既有控制器禁写仍有效，不绕过以完成验收。

A 主提交：`3c79f97`（验收会话提交）；其定向证据在 `assistant/palantir-gui-prep/accept-params-expand-20261126/evidence/`。原两轮全量被外部 SIGTERM 中止，不能计作通过。后续发现并修复参数摘要过长：完整 `summary` 不截断；意图名超过 1023 字符时保留身份前缀、以完整摘要 SHA-256 缩短名称；短名称兼容。该本地意图名不代表真实 SDK 快照已创建。

## params-expand C：53 个新增标量（总数 111）

本批接入参数曲线、锐化/降噪、镜头校正与去边、颗粒、校准、黑白混色和 7 个手动透视滑杆。SDK 名与 XMP CRS 名均与键名一致。除下表注明外，步长均为 1；标量仍只接受有限、非 bool 数字，逐键校验范围、步长和当前值可读性，未请求字段不写。

**下表范围全部是 Palantír 保守写入契约，不是 Adobe 官方范围，也不证明真机可写。** C 批当前仅完成离线实现与离线测试；字段存在、历史 SDK 回读、XMP 同名、ToneRelay passthrough 或 mock 通过均不能代替真机验收。真机须按上方 A 批同一流程逐键执行：受控 SDK 写入 → 完整稳定 SDK 回读 → LR 保存 XMP → 独立 XML 解析 → 未请求字段保持，并记录宿主实际钳位或拒绝行为。

| 键 | Palantír 写入范围 | 步长 / 说明 |
| --- | --- | --- |
| ParametricShadows | -100…100 | 1 |
| ParametricDarks | -100…100 | 1 |
| ParametricLights | -100…100 | 1 |
| ParametricHighlights | -100…100 | 1 |
| ParametricShadowSplit | 0…255 | 1 |
| ParametricMidtoneSplit | 0…255 | 1 |
| ParametricHighlightSplit | 0…255 | 1 |
| SharpenRadius | 0.5…3 | 0.1 |
| SharpenDetail | 0…100 | 1 |
| SharpenEdgeMasking | 0…100 | 1 |
| LuminanceSmoothing | 0…100 | 1 |
| LuminanceNoiseReductionDetail | 0…100 | 1 |
| LuminanceNoiseReductionContrast | 0…100 | 1 |
| ColorNoiseReduction | 0…100 | 1 |
| ColorNoiseReductionDetail | 0…100 | 1 |
| ColorNoiseReductionSmoothness | 0…100 | 1 |
| LensManualDistortionAmount | -100…100 | 1 |
| VignetteAmount | -100…100 | 1 |
| VignetteMidpoint | 0…100 | 1 |
| DefringePurpleAmount | 0…20 | 1 |
| DefringePurpleHueLo | 0…100 | 1 |
| DefringePurpleHueHi | 0…100 | 1 |
| DefringeGreenAmount | 0…20 | 1 |
| DefringeGreenHueLo | 0…100 | 1 |
| DefringeGreenHueHi | 0…100 | 1 |
| LensProfileDistortionScale | 0…200 | 1 |
| LensProfileVignettingScale | 0…200 | 1 |
| GrainAmount | 0…100 | 1 |
| GrainSize | 0…100 | 1 |
| GrainFrequency | 0…100 | 1 |
| ShadowTint | -100…100 | 1 |
| RedHue | -100…100 | 1 |
| RedSaturation | -100…100 | 1 |
| GreenHue | -100…100 | 1 |
| GreenSaturation | -100…100 | 1 |
| BlueHue | -100…100 | 1 |
| BlueSaturation | -100…100 | 1 |
| GrayMixerRed | -100…100 | 1 |
| GrayMixerOrange | -100…100 | 1 |
| GrayMixerYellow | -100…100 | 1 |
| GrayMixerGreen | -100…100 | 1 |
| GrayMixerAqua | -100…100 | 1 |
| GrayMixerBlue | -100…100 | 1 |
| GrayMixerPurple | -100…100 | 1 |
| GrayMixerMagenta | -100…100 | 1 |
| CurveRefineSaturation | 0…100 | 1 |
| PerspectiveVertical | -100…100 | 1 |
| PerspectiveHorizontal | -100…100 | 1 |
| PerspectiveRotate | -10…10 度 | 0.1 |
| PerspectiveAspect | -100…100 | 1 |
| PerspectiveScale | 85…115 | 1；100 表示原始缩放 |
| PerspectiveX | -100…100 | 1 |
| PerspectiveY | -100…100 | 1 |

手动透视滑杆已属于普通可编辑 NUMERIC 参数，但仍保留严格 reload 比较适配器；这不是 `PerspectiveUpright` 自动模式支持，也不证明自动透视分析可用。P8 的 `LensProfileEnable` 属于独立模式词表，不并入 NUMERIC。Look/PointColors/ColorVariance、裁剪几何、复杂蒙版和结构字段仍未开放写入。

## params-expand B：四通道曲线

独立于 111 项数值 `Parameter`：`ToneCurvePV2012`、`ToneCurvePV2012Red`、`ToneCurvePV2012Green`、`ToneCurvePV2012Blue`。A/C 批的范围、步长、UI 与错误语义不变；P8 相对白平衡与模式仍使用各自独立词表，不加入曲线或数值标量。无效 ColorGrade 键、顶层 Local 字段或裁剪几何继续阻断。

- 写入目标的 SDK / JSON `value` 是完整扁平数组 `[x0,y0,...,xn,yn]`，每通道 2–64 点（4–128 个有限非 bool 数字），坐标 0..255，偶数长度。
- 首末 **X** 严格固定 `x0=0`、`xn=255`；首末 **Y 自由**，只需在 `0..255` 内且整条曲线 y 非递减，x 严格递增。允许抬黑 `[0,24,128,140,255,255]`、压白 `[0,0,128,100,255,230]` 和 RGB 通道减色 `[0,0,128,100,255,230]`；不把端点吸附回默认值。这是 **Palantír 我方保守写入约束，非 LR 官方限制**。不修复、截断或排序模型输出；畸形、空数组、奇数长度、嵌套、字符串、布尔、NaN/Infinity、越界、重复 x、错误 X 端点及超预算均 fail-closed。
- 只读映射与可编辑目标分离：历史曲线可保留用于证据和原字节恢复，但不因恢复而放宽写入校验；缺失通道不补默认。当前/历史曲线只做严格 SDK/XMP 表示读取，不自动修复；只有目标曲线必须满足保守写入约束。模型快照保留表示可读的历史曲线，不要求其端点、范围、单调性或点数预算符合目标策略。显式人工确认后可用合法目标替换可读历史曲线。
- `ToneCurveName2012` 不在模型可写 schema 中，任一曲线写入固定派生 `Custom`；同值曲线且名称已为 Custom 为 no-op，名称非 Custom 时仍同步名称。未请求通道与其他字段不写。
- 无论 confidence，曲线方案必须人工确认。MCP 调用方先展示计划并取得授权，插件曲线确认不能被高置信度跳过。
- SDK 写入后逐通道和名称严格回读；曲线坐标比较容差为 `1e-6`，名称精确比较。该容差只用于 D31 回读比较，不放宽目标 X 端点、坐标范围或单调性约束；自由 Y 也不得静默吸附、排序或截断。未落地、缺失或不一致诚实失败；未知结果只查询原 request_id，不重放，不放宽 Bridge 收敛或最终回读。
- XMP 使用 `crs:ToneCurvePV2012* / rdf:Seq / rdf:li` 的 `"x, y"` 文本点；Python 写入与 D31 同步复用 `curves.py` 的唯一映射，Lua 安全序列化以独立 XML 解析交叉核验。曲线文件写入使用原子替换。SDK 与文件并非跨资源事务，失败不代表自动回滚。

### 真机逐通道复验清单（需要另行授权）

**离线交付，待真机逐通道复验**。没有操作 LR、安装副本或真实 catalog；下面是操作员清单，不是通过记录。使用已备份、明确授权的可丢弃目录，关闭 Auto Sync 和并行编辑；保留写前完整 SDK 与 XMP 证据，逐项确认方案后执行。

| 通道 | 非默认预期 SDK 数组 | 预期 XMP `rdf:li` 点列 |
| --- | --- | --- |
| `ToneCurvePV2012` 抬黑 | `[0,24,128,140,255,255]` | `0, 24` / `128, 140` / `255, 255` |
| `ToneCurvePV2012` 压白 | `[0,0,128,100,255,230]` | `0, 0` / `128, 100` / `255, 230` |
| `ToneCurvePV2012Red` 减色 | `[0,0,128,100,255,230]` | `0, 0` / `128, 100` / `255, 230` |
| `ToneCurvePV2012Green` 减色 | `[0,0,128,110,255,235]` | `0, 0` / `128, 110` / `255, 235` |
| `ToneCurvePV2012Blue` 减色 | `[0,0,128,115,255,240]` | `0, 0` / `128, 115` / `255, 240` |

每次只请求一通道，核对 SDK 数组（1e-6）、SDK/XMP 名称均 `Custom`、独立 XML / ExifTool 点列一致；另外三通道和所有未请求标量相对本次写前完全不变，不存在的通道仍缺失。补测同值但旧名称、已 Custom 的 no-op、拒绝非法数组、名称或曲线未落地时失败。自动同步的目录参数证据不代表 GUI 冲突图标消除，最后另查 Develop 显示与图标；保留原 RAW、新虚拟副本禁写及 ownership 边界，不能为绕过拒绝拆请求。

### 惰性 SDK 探针与离线 XML 验收（说明）

离线参数契约校验与合成 XMP 回归测试不导入真实 Lightroom SDK，不启动 LR、不选图、不切模块、不截图；纯 mock 合成 XMP 不能替代真机宿主证据。

**准备与安全范围：** 操作员另行取得当次授权、备份可丢弃 catalog、关闭 Auto Sync/并行编辑后，在已运行 LR 中仅选中可丢弃 NEF/CR3 **主片副本文件**（不是 virtual copy）。专用根目录末段必须精确为 `palantir-curve-disposable-<request_id>`，catalog、照片、已有 LR 导出的同名 `.xmp` 和证据文件须直接位于根内。拒绝路径组件 `Lightroom`、相对路径、点路径、别名、符号链接、硬链接、非普通文件、受保护名称与非精确单选目标；不允许将日常原片/日常 catalog 移入实验根以绕过保护。路径/身份复查是乐观观察，不是选区锁或文件系统 CAS。探针仅支持 macOS 的 `/bin/test`、`/usr/bin/stat -f %l`；失败即停止。

在**现有 SDK 执行环境的 LrTasks 任务内部**加载文件并显式调用，不要把调用放进插件入口或注册菜单。`package.path` / `require` 必须指向本工作树的 `Params.lua`、`Json.lua`，不要覆盖安装插件。调用配置精确包含：

- `authorized=true`、`disposable=true`、`confirmed=true`：操作者当次授权且确认完整曲线，不可由 agent 自动推断。
- `baseline_host_export_confirmed=true`、`auto_xmp_disabled=true`：操作者确认写前 `.xmp` 确实由 LR 保存且关闭自动 XMP 写入；已有文件不自动等于确认。根目录须归当前用户且权限为 `0700`，一次性 marker 同样检查权限和属主。
- `save_scope` 精确包含 `authorized=true`、相同的 `catalog_id/photo_id/path`、同名 `.xmp` 的 `xmp_path`、`method='saveMetadata'`、`argument_count=0`，仅授权这一个零参原生保存候选。
- `root`、`catalog_id`（完整 `.lrcat` 路径）、`photo_id`（精确 localIdentifier 十进制字符串）、`path`（完整 NEF/CR3 路径）。
- `request_id`：1..80 位 ASCII 字母/数字/下划线/短横线；与根目录后缀完全一致。
- `evidence_path=root .. '/curve-probe.jsonl'`：新文件；`params` 为四曲线的非空子集，至少一个非默认 Y 端点，必须存在实际曲线变化。只传需要测试的通道，禁止直接传 `ToneCurveName2012` 或标量。

`run` 先原子创建 `.curve-probe-once` 一次性目录标记，然后关闭落盘完整前态 SDK 两次观测、原始 XMP 字节、宿主版本、授权范围及写入意图。只在一次 `withWriteAccessDo` 内调用一次 `LrPhoto.applyDevelopSettings`，派生 `ToneCurveName2012=Custom`；迟到/重复回调失效。写后两次完整 SDK 观测（中间仅 yield），请求曲线按 D31 `1e-6` 比较，其余完整设置和名称精确比较。稳定仅指这两次观测，不宣称重启持久化。任何失败均不重试写、不自动回滚；标记和证据不清理，失败后禁止换 ID/删标记重放。SDK 备份不是完整 `.lrcat` 备份；flush/close 不是 fsync 持久化承诺，取证自身失败可能只留下前态/意图，应按未知结果处理。

**saveMetadata 与交接：** 记录实际 `photo.saveMetadata` 成员类型；存在 function 时，仅按显式 `save_scope` 调用一次零参候选，不猜参数、不尝试其他 API 或 GUI。方法缺失返回 `handoff_pending`、`host_verified=false`；调用异常或无可靠宿主导出则失败，不由探针生成/改写 XMP。保存前后均采集原始宿主 XML，检查未请求 SDK/XMP 字段。v2 不接受旧 v1 的人工追加导出记录为验证成功，不自动续跑、回滚或重试。最终 JSONL 关闭成功后，才在 `.curve-probe-once/complete.sha256` 生成排他完成封条；封条只证明文件一致性，不证明真实宿主来源。

独立校验 CLI（只读 JSONL，绝不打开其内提到的 catalog/photo 路径）：

```bash
# 示例：使用独立只读离线校验脚本检查 JSONL 证据（不打开 catalog/photo 路径）
uv run python -m palantir_mcp.xmp --help
```

`host_probe.py` 使用独立 `defusedxml` 解析，不调用产品 XMP 写入器、产品 XML 读取器或 ExifTool：按 namespace URI 识别别名，严格 `curve/rdf:Seq/rdf:li`、有限非 bool SDK 数字、ASCII XMP 数字，拒绝混合文本/重复属性/错误结构/DTD/实体。验证原始目标、SDK 双采样、`Custom`、SDK/XMP 对应值以及所有未请求顶层 XMP 属性（包括其他 namespace）和完整 SDK 字段差异；不忽略时间戳或未知新增/消失字段。多个顶层 RDF Description 暂拒绝，结构无法映射则失败，不猜默认值。未知字段只在各自表示内比较，不臆造 SDK↔XMP 名称映射；XMP 没有 SDK 对应的已知字段也会报不一致。

退出码：`0=verified` 表示完整封条和内部证据校验通过，`2=handoff_pending/consistent_unsealed/unavailable` 表示未具备完整证据，`1=failed/invalid_evidence`。Lua 始终 `host_verified=false`；离线校验器的 `verified` 也不是密码学宿主来源、视觉或重启持久化证明，mock 通过绝不能称为真机通过。CLI 在读前限制 `.jsonl`/`.sha256` 并拒绝 catalog/WAL/SHM 路径，只读明确提供的证据文件，不打开证据内引用的照片或目录库。SDK/XMP 差异必须保留并人工核查，不能删除字段凑通过。

NEF/CR3 读取原生 sidecar；JPG/JPEG 需从标准 APP1 提取宿主保存的嵌入 XMP，不使用伪 `.jpg.xmp`。`ShadowTint` 的 RAW/JPG 行为差异须真机取证，不预填结论。

### 仍不支持

- 相对白平衡与绝对开尔文互换或混写。P8 已开放独立 `IncrementalTemperature/IncrementalTint`，严格整数目标 `-100..100`，不是累加 delta；D26 双套冲突门禁继续生效。
- `ColorGradeShadowHue`、`ColorGradeShadowSat`、`ColorGradeHighlightHue`、`ColorGradeHighlightSat`（参考 LR 15.4.1 回读 nil；没有我方真机证据推翻）。
- `PerspectiveUpright` 自动模式；C 批只开放上表 7 个手动透视滑杆。P8 已独立开放 `ConvertToGrayscale`、`LensProfileEnable`、`AutoLateralCA`、`CameraProfile`，但不代表真机逐键验收已通过。
- 裁剪几何、未分类全局键、Look/PointColors/ColorVariance 等结构写入；不因标量扩容放开整份富边车重读。
- 未经验证的蒙版几何/XMP 合成，不把 Local 调整作为顶层全局标量写入。

