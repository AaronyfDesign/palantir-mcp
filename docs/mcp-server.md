# MCP Server（M1–M4 完成记录）

> 自 README 迁入。宿主外独立 Python/uv 工程（mcp/），分级工具面与验收证据。返回 [README](../README.md)。

## 当前增量：v1.2 Oklab 连续性诊断

`image(action="analyze")` 的确定性诊断使用 **`schema_version="miril-diag-v1.2"`**，保持 10 个纯本地 MCP 工具、111 项数字标量、4 个独立曲线通道、每批最多 64 项及既有 RAW/路径/权限保护不变。`tone_profile / channel_bias / clipping_and_meltdown / hsb_order / skin_vitals / reference_delta` 的字段、float32 运算、线性百分位和舍入语义保持兼容。

新增顶层 `oklab_continuity`，在编码 RGB8 样本上先经标准 sRGB EOTF 转线性 RGB，再使用 Björn Ottosson (2020) 的线性 sRGB → LMS → Oklab 矩阵，纯 NumPy 计算，不新增依赖：

- `midtone_mean_chroma / highlight_mean_chroma / highlight_to_midtone_chroma_ratio`：中间调与高光平均色度及滚降比例。
- `highlight_high_chroma_piling_ratio / srgb_boundary_chromatic_piling_ratio`：高光高色度与紧贴编码 sRGB 0/255 边界的色度堆积。
- `highlight_hue_drift_by_sector / max_highlight_hue_drift_deg`：6 个感知色相区的中间调/高光平均色相、带符号与绝对漂移角及最大漂移。
- `shadow_L_le_028_pixel_ratio / shadow_local_chroma_noise_mad / shadow_local_chroma_noise_p90`：`L <= 0.28` 暗部占比与 3×3 局部 Oklab a,b 色度偏差统计；小于 3×3 的图像没有内部邻域，噪声统计确定性为 0。

`diagnostic_alerts` 在既有告警之后按固定顺序追加三类条件告警：色域边界色度堆积比例 **>= 0.015**；最大高光色相漂移 **>= 12.0°**；暗部占比 **>= 0.10** 且局部色度噪声 p90 **>= 0.025**。全黑、纯白、低饱和、单色及 1×1/2×2 输入必须产生可 JSON 序列化的有限结果，不输出 NaN/Infinity。

本轮仅完成离线算法、契约与合成像素差分验证；不启动 Lightroom、不访问用户真实目录，不将 Oklab 诊断或告警解释为写入许可、显影成功或任何 `host_verified` 证据。

## 当前增量：P8 相对白平衡与模式/配置契约（2026-12-03）

保持 **8 个 MCP 工具**；既有 **111 项数字标量词表与 4 个独立曲线通道不变**，另外独立增加 **2 项相对白平衡**与 **4 项模式/配置**。新增类型不并入 `parameters` 数字标量列表，不扩大权限，不把参数支持声明当作 Lightroom 真机验证。下文 P6/P7a 的参数说明按本节更新；M1–M5/D3 的历史记录不代表当前完整词表。

### 类型、分组与数量

| `list_params` 返回列表 | 数量 | 参数 | 严格类型 / 约束 | group |
| --- | --- | --- | --- | --- |
| `parameters` | 111 | 既有 A/C 数字标量，含绝对 `Temp/Tint` | 既有有限数字、范围、步长不变；拒绝 bool | 既有分组不变 |
| `curve_parameters` | 4 | `ToneCurvePV2012` 及 Red/Green/Blue | 既有完整扁平数组与保守目标约束不变；必须人工确认 | `tone_curve` |
| `relative_wb_parameters` | 2 | `IncrementalTemperature / IncrementalTint` | strict int，**-100..100**；拒绝 bool、非整数、字符串，不强转 | `basic` |
| `mode_parameters` | 1 | `ConvertToGrayscale` | strict bool；仅 true/false，拒绝 0/1、字符串 | `bw` |
| `mode_parameters` | 2 | `LensProfileEnable / AutoLateralCA` | strict int；仅 **0/1**，拒绝 bool、非整数、字符串 | `lens` |
| `mode_parameters` | 1 | `CameraProfile` | strict str，**1..200 字符**；无前后空白、control（U+0000..U+001F）或 DEL（U+007F）；不 trim、不强转 | `calibration` |

`mode_parameters` 共 4 项，四份列表独立。`group` 过滤覆盖四份列表，`groups` 摘要统计全部类型：`basic=16 / lens=13 / calibration=8 / bw=1`，其余分组数量不变，共 17 组、121 个参数定义；这不是一次计划可写 121 项。**所有类型合计每个写入/模型方案最多 64 项**，不按类型分别计额；`plan_check` 的每批最多 64 项仅是建议，不执行分批或绕过互斥校验。

所有输入均为对应坐标中的**目标值**，不是对当前值累加 delta。模式/配置无默认，仅当前字段合法存在时才允许变化；缺失或非法必须 fail-closed，同值不写，未请求字段保持。`CameraProfile` 是严格字符串目标，不代表已证明该 profile 在真实 Lightroom 中可用；不得猜测、替换或默默回退 profile。

### 两套白平衡的读写互斥

- 相对 WB 用于 **非 RAW**，不把 JPEG/RGB 相对值换算成绝对开尔文。绝对公开名 `Temp` 仍映射 raw/XMP `Temperature`，`Tint` 不变；两项 `Incremental*` 同名映射。
- **同一请求**只要同时含绝对 `Temp/Tint` 中任一项和相对 `IncrementalTemperature/IncrementalTint` 中任一项，整组拒绝，即使值不变也不例外。不能拆请求、删键或强转来绕过依赖与目标检查。
- **当前读取**若 raw 同时出现绝对 `Temperature/Tint` 与相对 `IncrementalTemperature/IncrementalTint` 两套任意键，两套 WB 均 fail-closed；不能保留“优先”的一套，也不能把缺失、非法值补为零。
- 相对 WB 必须已有完整合法的两分量；任一分量实际变化时，配对固定另一分量并派生 `WhiteBalance=Custom`。两分量不变时不写边车、不切换模式。
- 绝对 WB 的 **D26** 完整配对、范围、步长及同值不写规则不变。sidecar 在两向都拦截冲突：存在相对键时拒绝绝对 WB 编辑，存在绝对键时拒绝相对 WB 编辑；不删原键、不换算、不靠切换 `WhiteBalance` 模式避开。
- `WhiteBalance` 仍不是可直接请求的参数；与曲线的 `ToneCurveName2012` 一样，只能按受支持写动作的既有规则派生。WB fail-closed 不应被表述为整张照片所有无关参数均不可读。

### 预设识别与只读依赖提示

`get_preset/compare_preset` 识别新增 6 项的合法值，仍不补默认、不修复非法值，也不执行预设应用。以下顶层 CRS 字段仍为 **unsupported**：`Look / WhiteBalance / ToneCurveName2012 / PointColors / ColorVariance / LensProfileSetup / LensProfileName`；蒙版、裁剪几何及其他非白名单结构也未开放。`CameraProfile` 可同时保留元信息投影，但其参数值仍须通过独立严格校验；读到 Look 名称不等于支持 Look 写入。提取子集不等于 Lightroom 完整应用预设。

`plan_check` 的非阻断 advisories 更新为：

- `GrayMixer*` 依赖黑白模式，未开启时建议 `ConvertToGrayscale=true`。
- `LensProfile*Scale` 依赖镜头配置，未开启时建议 `LensProfileEnable=1`。
- 当前已合法开启，或同请求合法开启时，不误报缺少依赖；非法开关值不能算作已开启，也不能借 advisory 自动补写。

上述只读操作继续不调用 bridge/LR；`plan_check/get_preset/compare_preset` 保持**零磁盘写入，包括失败审计**。READ 仍拒绝 `diff/patch/restore`。预检不是确认、写入授权或成功证据，曲线人工确认、token、路径门控、备份、严格回读、未知结果查询与不重放规则均不变。

### D4 与真机待验

**D4 `SPECIAL_METADATA` 未经 F4 逐字段核验仍 fail-closed。** P8 参数可读可写不代表已进入整份侧载重读白名单，也不扩大 reload-scope。`manual_sync_required / unverifiable_reload_scope` 仍保留文件成功与备份，禁止强行派发、重新应用或自动 restore。

继续明示不含 `ColorGradeShadowHue / ColorGradeShadowSat / ColorGradeHighlightHue / ColorGradeHighlightSat`、`Look` 与裁剪几何；原有 RAW⑨、F5/T7、ownership、确认、只读及回读恢复边界不变。D9 B2/C 的逐字覆盖保持；B2 默认关闭与当次独立授权、C 本地计划不自动集成 Apply 的边界不受 P8 扩展影响。

**本轮仅更新 prompt、文档与离线契约测试，未验证 Lightroom 15.4.1 写回。** 相对 WB 与四项模式/配置的真实 SDK setter、回读、面板、History 与视觉效果仍待真机验证；字段存在、合成 XMP、mock 和测试通过均不能证明真实 LR 支持。本轮不启动主进程真实配置、不操作 GUI/Lightroom、不访问真实照片目录。

## 当前增量：P7b 当前选区与 Lightroom 显影预览（2026-12-03）

保持 **8 个工具**，在既有 `develop` 上提供 `selection` 与 `export_preview` 两项只读 action，**read / patch / full 全部支持**，不要求写权限。当前对外 action 顺序为：

| 启动级别 | develop actions |
| --- | --- |
| `read` | `status / snapshot / result / selection / export_preview` |
| `patch / full` | `status / snapshot / result / selection / export_preview / apply` |

既有 `status / snapshot / result` 动作全部保留，P7b 仅在其后新增 `selection / export_preview`；patch/full 再在末尾追加 `apply`。`tools/list` 与 `config.get.actions.develop` 均遵循上表的完整顺序。本文后面的 M1–M5/D3 章节保留历史记录；新增只读动作不改变既有 apply 的权限、确认、token、持久 request_id 去重、备份、审计和未知结果不重放约束。

### `develop(action="selection")`：观察实际选区，不选图

**输入只允许 `action`**，无其他参数。`path / request_id / expected_token / params / confirmed / max_edge / display` 均不接受；无关字段即使显式为 `null` 或 `false` 也拒绝，而不是先丢弃后继续调用。示例：

```json
{"action":"selection"}
```

输出为 Lightroom 当前主照片（primary）、实际选中照片及当前来源的只读观察，结果标明 `read_only=true / may_have_written=false`。选中照片最多 **100 张**、来源最多 **20 项**；不能以此接口获取无限胶片带列表或自动遍历全目录。主照片与选区必须来自真实宿主状态：**没有 primary 时，不得把胶片带或当前来源中的全部照片当成选区**，也不能补造主照片、搜索或代用户选中一张。

本动作**无需配置 `--allow-root`** 即可观察选区；这不等于获得读取照片内容或导出权限。返回的照片路径与 folder 来源路径均须按路径策略处理：

- 未配置 allow-roots 时没有许可根范围限制；配置后仅可公开许可根内的合法路径。
- 配置 allow-roots 后，越界或符号链接路径（包括路径链中的 symlink）必须脱敏为 `path:null / within_allowed_roots:false`，不回传链接原串或链接目标；合法路径返回实际路径与 `within_allowed_roots:true`。先词法判断范围，再从祖先到叶逐段检查链接；越界路径不做磁盘 stat。未配置 roots 时保留 SDK 返回的绝对路径，不做文件存在性检查。
- 脱敏不是忽略限制，也不是把该照片移出真实选区来伪造“唯一选中”。照片与 folder 来源使用相同的路径隐私边界。

响应信封为 `{ok, code, request_id, may_have_written, selection}`；内层 `selection` 包含 `catalog_id / instance_id / has_primary / primary / selection_count / truncated / selected_photos / active_sources / read_only`。照片记录含 `photo_id / path / file_format / is_virtual_copy / copy_name`，选区数组另含 `is_primary`；来源记录含 `name / kind / path`，公开路径增加 `within_allowed_roots`。格式不可读时为 `unknown`，来源 SDK 缺失或单项异常被隔离。

无 primary 时 `primary=null`、选区为空；有效 primary 但 SDK 稳定返回空列表时也保留空数组，不补造选中项。选区计数有界，最多计至 10000，超过 100 即 `truncated=true`；截断计数不是全目录精确总数。目录、primary 或受观察选区发生漂移返回 `snapshot_unstable`；这不是选区锁或 CAS，不保证捕获未观察到的 ABA。

`selection` 不生成、替换、刷新、失效或消费 apply token，不改变原有 token 的有效期；不能用一次选区观察代替 `snapshot` 或写入授权。

### `develop(action="export_preview", path=..., max_edge=1024, display=false)`

#### 输入与前置条件

| 字段 | 契约 |
| --- | --- |
| `action` | 固定 `export_preview` |
| `path` | 必填、非空且无 NUL 的本地绝对照片路径；必须是已有合法 `PHOTO_TYPES` 普通文件，位于显式配置的 allow-root 内，无符号链接（含路径链）或硬链接 |
| `max_edge` | 可省略，默认 **1024**；只接受 **256..1280 的整数**，拒绝 null、bool、字符串、小数及 `1024.0`，不强制转换或截断 |
| `display` | 可省略，默认 **false**；只接受 boolean，不以 null、数字或字符串代替 |

`PHOTO_TYPES` 沿用 bridge 定义：NEF / CR3 / JPG / JPEG / DNG / TIF / TIFF，扩展名大小写不敏感；不接受 XMP 或任意输出路径。仅允许 `action/path/max_edge/display`，`request_id / expected_token / params / confirmed` 及其他无关字段即使为 null/false 也拒绝。read 级可调用，但**未配置 allow-root 仍拒绝导出**；selection 的无根只读观察例外不能被借用到这里。

宿主必须已经有**真实、当前、唯一选中的一张照片**，且身份与 `path` 绑定；无选区、多选、路径不一致或身份不可验证均失败关闭。`path` 是核验条件，不是搜索、切换或选择照片的命令；不得通过调用选择 API 将环境“修正”为可导出状态。

```json
{"action":"export_preview","path":"/absolute/allowed/photo.NEF"}
```

需要将预览展示给用户时才显式请求图片：

```json
{"action":"export_preview","path":"/absolute/allowed/photo.NEF","max_edge":1280,"display":true}
```

#### 输出与图片预算

成功结果含 `ok=true / code="ok" / path / request_id / read_only=true / may_have_written=false`。`preview` 字段为 `catalog_id / photo_id / path / is_virtual_copy / copy_name / mime_type / width / height / size_bytes / max_edge / sha256 / rendered_by / xmp_applied`，其中 `mime_type="image/jpeg"`，并明确包含：

- `xmp_applied=true`：预览体现 Lightroom 当前照片的显影状态，不是相机内嵌预览；不表示本动作读入、写入或重读了磁盘 XMP。
- `rendered_by="lightroom_export_session"`：由 Lightroom export session 真正渲染，不以文件缩略图、内嵌 JPEG 或 mock 图片冒充。
- `sha256` 校验本次最终 JPEG 字节；显式展示时，结构化 base64 与 `ImageContent` 对应同一份 JPEG。

| display | `content` | `structuredContent` |
| --- | --- | --- |
| 省略或 `false` | 仅精简文本，不含图片或 base64 | 仅结果与 `preview` 元数据，不含 base64、图片或图片资源链接 |
| `true` | 精简文本仍不含 base64，另追加一份 JPEG `ImageContent` | 保留结果与元数据，并在 `preview.base64` 中提供 JPEG base64 |

导出长边不超过 `max_edge`，**不放大**；固定 **JPEG、sRGB、quality=0.8**，最终 JPEG 字节上限 **512 KiB**（不是 base64 字符数上限）。移除定位 metadata，不因 `display=false` 跳过渲染或安全校验；超预算、格式/摘要/身份不一致的输出不能当作成功预览公开。文本与审计不得塞入图片 base64，默认响应也不得用资源链接或临时图片路径绕过 display 门控。

对照 `image(action="thumbnail")`：后者读取原 JPEG 或 RAW 内嵌 JPEG，固定 **`xmp_applied=false`**，不反映 Lightroom 当前显影；`develop.export_preview` 的 **`xmp_applied=true / rendered_by="lightroom_export_session"`** 才标识本接口的 LR 渲染来源。两者默认都不公开图片载荷，但来源与显影语义不能混用。

#### 临时文件、失败与安全红线

- 导出只在独立临时目录进行，**不写原图、边车、用户照片目录或 Lightroom catalog，不重导入目录**；不接受用户指定输出位置。`read_only` 指照片/目录状态只读，不意味着导出过程中从不创建临时文件，也不取消既有审计。
- 成功或异常都必须在 `finally` 清理本次临时目录；清理失败明确返回 **`export_cleanup_failed`**，不得吞错或报告成功。临时文件残留不等于写过原图，但仍须报告真实失败；不能为了掩盖失败删除其他目录或用户文件。目录名采用 SDK UUID 与序号，创建前复查不存在，仅确认本次私有目录后获得清理权；标准 SDK 的 `createAllDirectories` 不是原子排他 mkdir，UUID 隔离不等于能防御外部恶意路径替换。
- 两个只读作业不写入磁盘 tombstone，不把 base64 放入审计；它们与 durable job journal 分离。进程内最多保留 32 个只读作业，完成后缓存 60 秒以支持丢失 ACK，重复 ACK 不续期，重启不恢复或重放。等候中的响应不被提前淘汰；只读容量不占用持久写作业配额。预览客户端超时为 45 秒。
- 导出失败、字节超过 512 KiB、清理失败分别返回 `export_failed / export_too_large / export_cleanup_failed`。无选区、多选、路径不匹配、原文件不可用及选区漂移分别返回 `no_selection / multiple_selection / target_mismatch / file_unavailable / snapshot_unstable`，仍保持 `may_have_written=false`。
- 不切换选区、不启动/激活 Lightroom、不切模块、不点击 GUI、不写显影参数、不创建副本、不直接读写 `.lrcat` 数据库或执行 SQL；不回退到 XMP、菜单重读或文件缩略图来伪造成功。
- 不生成、替换、刷新或消费 apply token，不延长 token 的原有有效期；导出所需内部调用标识不能充当写入 `request_id` 或授权。预览与选区观察都不放宽 apply 的人工确认、双端权限或 fail-closed 校验。
- 保留原有安全、权限及审计失败关闭行为；`display=true` 仅控制图片是否公开，不授予写权限或绕过路径/身份/预算/清理校验。畸形响应、身份不一致、bridge/SDK 失败不能伪装为成功，也不能触发自动重试写入。

以上为 P7b 接口契约。本节不声称 Lightroom 真机、GUI、面板、History 或视觉一致性已验证，离线/mock 测试也不能替代宿主验收。

## 当前增量：P7a 预设发现、提取与比较（2026-12-03）

保持 **8 个工具**，只在既有 `catalog` / `xmp` 上增加三项 action；`read / patch / full` 均可用，不要求写权限，不提供“应用预设”动作。路径与读取、解析、计划检查由 `Presets(settings)` 统一执行，server 不复制解析器或绕开 `FilePolicy`。

| 工具 / action | 必填参数（除 action） | 可选参数 | 行为 |
| --- | --- | --- | --- |
| `catalog.list_presets` | `directory` | `query / limit / offset` | 从明确指定的根目录发现 XMP 预设 |
| `xmp.get_preset` | `path` | 无 | 提取预设中的受支持参数与元信息，不应用 |
| `xmp.compare_preset` | `path / target_path` | 无 | 将预设与目标已有边车比较，并给出计划预检 |

新动作使用独立的严格 JSON Schema 条件分支：必填字段不能省略或为 null；路径为非空白、无 NUL、最多 4096 字符的字符串，随后还须通过真实路径策略。`query` 可省略或为 null，字符串须非空白、无 NUL、1..255 字符；分页只接受整数，`limit=1..500`（默认 100）、`offset=0..10000`（默认 0），不将 bool、字符串或 `1.0` 自动转成整数。`limit/offset` 不能显式为 null；无关字段即使为 null 也拒绝。

- `list_presets` 不接受 `path / dry_run / confirmed_selected_path` 或其他无关字段，显式 null/false 也拒绝。
- `get_preset` 只接受 `action/path`；`compare_preset` 只接受 `action/path/target_path`。两者不接受 `params / confirmed / backup_path / paths / group` 等写入或其他动作参数。
- 新的 `target_path` 不被旧 XMP 动作接受；catalog 原有 list/find/reread 校验保持原样。READ 继续拒绝 `diff / patch / restore`，不会因为可以提取预设而得到写权限。

### 显式根目录扫描与资源边界

`directory` 是本次扫描的显式 root，不自动搜索用户目录、Adobe 全局预设目录、真实照片目录或 `.lrcat`。它与启动 `--allow-root` 是不同概念：未配置 allow-roots 时仍可按现有策略只读访问显式本地路径，配置后必须在许可根内。

根目录记为深度 0，扫描至深度 **4**（包含该层文件，不进入深度 5）、累计检查最多 **10000 条目录项**（目录、非 XMP、链接也计入）；超过扫描预算显式报错，分页和过滤不能绕过。只发现 XMP，不跟随文件或目录符号链接；调用入口的完整路径链也拒绝符号链接，即使链接仍指向允许根内。坏文件隔离，不因单份坏 XMP 丢弃其余正常候选；错误详情最多 **50 条**，不是把坏文件算作有效预设。响应按 UTF-8 字节限制为 **2 MiB**，超限须缩小请求范围或分页，不静默截断受支持参数。扫描不是跨请求快照，也不读取 Lightroom 当前目录状态。

列表返回 `directory/source/recursive=true/max_depth=4/query/preset_count/total/offset/limit/returned/next_offset/skipped_symlinks/invalid_count/invalid_files/presets`。`preset_count` 是过滤前合法 XMP 数，`total` 是过滤后数，`next_offset` 无下一页时为 null。按 `(group.casefold(), name.casefold(), path)` 稳定排序；query 按 name、group 或文件名的 casefold 子串匹配。每条摘要包含 `path/name/group/uuid/preset_type/supported_param_count/supported_curve_count/unsupported_crs_count/has_curves/size_bytes/mtime/mtime_ns`；支持计数仅统计静态校验通过的字段，mtime 为 UTC ISO 字符串。

### 参数提取而非 Lightroom 预设应用

`get_preset` 只从已有 XMP 提取当前契约的 **111 项数字标量 + 4 个独立点曲线通道 + 2 项相对 WB + 4 项模式/配置**；缺失项不补默认，`Temperature` 映射为公开参数 `Temp`。读取历史曲线与合法写入目标是两个不同判断，不能为通过写入校验而修复历史值。

`metadata` 包含 `name/group/uuid/preset_type/supports_amount/supports_color/supports_monochrome/process_version/camera_profile/look_name`。元信息保留原串，不猜布尔或数字；缺失为 null（name/group 除外）。Name/Group 优先取 `rdf:Alt/rdf:li` 的 `x-default`，没有则首个非空翻译；Name 缺失回退文件 stem，列表的 Group 缺失回退相对扫描 root 的父目录路径，get/compare 无扫描 root 时回退 `""`。Look 内嵌的 Name 可读，但不会因此把 Look 当作可写参数。

返回的 `meta_fields` 是本文件实际出现的纯元信息键的排序列表，以下键不计入 unsupported：

- `Name / Group / UUID / PresetType / SortName / ShortName / Description / Cluster / HasSettings`。
- `ProcessVersion / Version / CompatibleVersion`。
- `SupportsAmount / SupportsColor / SupportsMonochrome / SupportsHighDynamicRange / SupportsNormalDynamicRange / SupportsSceneReferred / SupportsOutputReferred / CameraModelRestriction`。

`WhiteBalance / ToneCurveName2012` 是辅助显影字段而非纯预设元信息，会列入 `unsupported_crs_fields`；它们不是可直接请求写入的公开参数，实际写动作只能按既有规则派生。P8 已独立支持 `IncrementalTemperature / IncrementalTint / CameraProfile / ConvertToGrayscale / AutoLateralCA / LensProfileEnable`；`Look / PointColors / ColorVariance / LensProfileSetup / LensProfileName / MaskGroupBasedCorrections` 等其他非白名单顶层 CRS 键仍明确列为 unsupported。

`supported_params` 与 `supported_curves` 只含合法值；数字标量沿用 `+0.50`、`-12` 等既有 ASCII 数值语法，新增相对 WB、bool/int/string 模式值按各自严格契约解析，不以数字规则混淆 bool 或 profile 字符串。范围、步长和曲线策略完全复用参数契约，不截断或修复。支持键的非法值逐项进入 `invalid_supported_fields=[{name,raw_value,reason}]`，不让单项错误中止整个预设。两类合法字段合并为 `applicable_params` 并直接传给静态 `params.plan_check`，保留其 <=64 分批、曲线人工确认门及依赖 advisories。

get/compare 固定 `read_only=true/writes_performed=false/source="preset xmp file (read-only; not applied to Lightroom or any photo)"`。元字段不能当作编辑目标或写入授权。`unsupported` 表示预设还含本次参数契约不能表达的设置，例如 Look、蒙版/局部编辑或其他未支持结构字段；**提取出的参数子集不等价于在 Lightroom 中完整应用原预设**。不得静默忽略 unsupported 后宣称效果等价，也不得把未知字段猜成支持字段。具体元信息投影及 unsupported 明细由预设解析结果提供，不补造缺失元信息。

### 比较状态、applicable 与 raw 白平衡

`changes` 逐非曲线参数返回 `{name,label,group,current,preset,delta,status}`；`curve_changes` 逐曲线返回 `{name,label,group,current,preset,status}`。五态如下：

- `changed`：当前有效但不同；数值参数 `delta=round(preset-current, 6)`，bool/string 模式值不作数值差，不把 bool 当作整数。
- `unchanged`：当前有效且相同，不进入候选字典（曲线数值相同也不因名称改变而加入）。
- `current_missing`：目标缺字段，`current=null`，非曲线参数 `delta=null`。
- `current_invalid`：目标不可解析、数值越界/off-step、模式/配置类型非法或任一套白平衡不完整/两套冲突，保留 `current_raw` 和 `reason`，不猜默认值。当前历史曲线仅要求严格可读，不套用目标端点/单调性约束。
- `preset_invalid`：预设字段不满足静态目标契约，保留预设原始值和 `reason`，不进入候选字典。

`summary` 的 `changed_count/unchanged_count/current_missing_count/current_invalid_count/preset_invalid_count` 合计数字标量、相对 WB、模式/配置及曲线通道；另有 `unsupported_crs_count/applicable_count`。`applicable_params` 只含合法预设的 `changed/current_missing/current_invalid` 项，绝不包含 unchanged 或 preset_invalid；候选并不代表可写授权或通过全部目标依赖校验。空差异返回 `{}`，其原样 `plan_check` 返回 `ok=false`、空 valid/rejected/batches（表示没有计划，不表示失败写入）。

比较中的 `plan_check` 必须基于目标 **raw CRS 字段**，不能只传经过筛选的数值快照：完整绝对 `Temperature/Tint` 配对、完整相对 `IncrementalTemperature/IncrementalTint` 配对与两向冲突、曲线名称等依赖都需要原始字段才能判断。不得把相对白平衡换算或猜成绝对开尔文。曲线人工确认、每批最多 64 项等既有预检约束不变；本动作不执行分批或应用。

### 零磁盘写与审计边界

三项预设 action 在审计包装**之前**分流，仍先执行同一份发现 Schema 和权限校验。正常、缺参数、无关参数、越界路径、符号链接、解析错误等路径都**不创建任何文件，不追加 audit**；不创建锁、备份、临时文件，不调用 writer、同步器、ExifTool 或 bridge/LR。不能为了记录失败而产生一次审计写。

MCP SDK 在首个 `tools/call` 前会以空请求内部补取工具定义；使用 SDK 的 request-aware `list_tools` 注册方式区分这种缓存填充与真实发现 RPC，内部补取仅返回内存定义、不写审计，冷启动的首次预设调用也满足零写入。这不是关闭全局审计：显式 `tools/list` 和旧动作仍保持原审计契约，旧写路径仍 fail-closed。客户端若为了缓存输出 Schema 自动执行 `tools/list`，该独立 RPC 仍会被审计；验证单个预设 action 的零写入时需与发现请求区分。

回归代码位于 `mcp/tests/test_presets.py`、`mcp/tests/test_server.py` 与 `mcp/tests/test_stdio.py`，仅在临时目录生成合成 XMP，覆盖解析、遍历预算、五态、三等级枚举/Schema、必填与无关参数、符号链接链、READ 写门禁及全树快照/审计失败哨兵。测试通过情况以独立验证日志为准，不代表 LR/GUI 验证。

## 当前增量：P6 只读数值感知与计划预检（2026-12-03）

### `image(action="histogram", path=..., size=1024)`

所有权限级别可用，路径使用现有 `FilePolicy.image` 读取策略。只分析原 JPEG 或 NEF 中按 `JpgFromRaw / PreviewImage / ThumbnailImage` 顺序选出的安全 JPEG；不执行 RAW 显影、不读取或应用 XMP、不代表 Lightroom 当前显影效果。复用方向校正、ICC→sRGB、8000 万源像素上限及 Pillow 解压炸弹保护。`size` 限于 `1..settings.max_thumbnail_size`，默认 1024（配置上限更小时受该上限约束），按长边有界缩小、不放大；`display=true` 仍**仅适用于 thumbnail**。

返回 JSON：`path / analyzed_width / analyzed_height / pixel_count / requested_long_edge / source / color_space / xmp_applied=false / warning`；`source` 为 `original_jpeg` 或 `embedded:<tag>`。无 ICC 时保留原有 EXIF/unknown 色彩标记，不伪称已转换。`histograms` 含 `luma/r/g/b` 四组各 256 个非负整数，每组总数均为 `pixel_count`。在缩小并转换后的 RGB 像素上统计，**不先重新 JPEG 编码**。

- `luma`：8-bit RGB 上的 Rec.709 加权值 `0.2126*R + 0.7152*G + 0.0722*B`，四舍五入（半值向上）并钳制到 0..255；不是线性光亮度。
- `luma_stats`：均值 `mean`、总体标准差 `std`、nearest-rank 百分位 `p1/p5/p25/p50/p75/p95/p99`（从 1 开始的秩为向上取整的百分比×像素数）；`shadow_clip_ratio` 计入 0/1，`highlight_clip_ratio` 计入 254/255，`dynamic_range_p99_p1=p99-p1`。
- `channel_means`：`r/g/b` 均值及 `r_minus_g/b_minus_g`。不输出图片、base64 或文件；沿用 image 工具既有调用审计。

### `xmp(action="list_params", group=None)`

保留既有 `source / parameters / curve_parameters / writes_enabled / semantics`；`parameters` 仍为 **111 数字标量**、`curve_parameters` 仍为 **4 曲线**，不改变原有名称、范围、步长或 SDK/XMP 映射。P8 独立新增 `relative_wb_parameters`（2）与 `mode_parameters`（4）。每项包含 `group / group_label`，`groups=[{id,label,count},...]` 始终包含全部分组摘要；传组名过滤四份参数列表，未知组抛出带完整合法组名的 `ValueError`。下表为包含 P8 独立类型的当前数量。

| group | 中文分组 | 数量 |
| --- | --- | --- |
| `basic` | 基础（含 2 项相对 WB） | 16 |
| `hsl_hue` | HSL · 色相 | 8 |
| `hsl_saturation` | HSL · 饱和度 | 8 |
| `hsl_luminance` | HSL · 明亮度 | 8 |
| `split_toning` | 分离色调 | 5 |
| `color_grade` | 调色 | 9 |
| `vignette` | 裁剪后暗角 | 6 |
| `parametric_curve` | 参数曲线 | 7 |
| `detail` | 细节与降噪 | 9 |
| `lens` | 镜头与去边（含 2 项模式） | 13 |
| `grain` | 颗粒 | 3 |
| `calibration` | 校准（含 CameraProfile） | 8 |
| `gray_mixer` | 黑白混色 | 8 |
| `curve_refine` | 曲线微调 | 1 |
| `perspective` | 透视 | 7 |
| `tone_curve` | 四通道曲线 | 4 |
| `bw` | 黑白模式 | 1 |

与 `App.lua`/参数契约对应：UI 的曝光、对比与质感、色彩三段合并为 `basic`（含 `Sharpness`），`Sharpen*` 留在细节与降噪；曲线单列，不混入 111 项标量。

### `xmp(action="plan_check", params=..., path=None)`

`read / patch / full` 均可用，**不要求 `writes_enabled=true`**。必需 `params` 字典；可选 `path` 通过只读 `policy.sidecar + read_xmp` 读取已有边车，不提供则仅静态契约检查、不访问文件。拒绝 `backup_path / paths / confirmed / group`，即使显式传 null 也拒绝。这是零文件写入的特殊路由，**连调用审计也不落盘**；不创建锁、备份或临时文件，不调用 writer、同步器或桥/LR。其他 action 的审计不变。

逐项复用数字标量、相对 WB、模式/配置与 `curves.py` 权威校验，单条错误不丢失其余诊断；不截断、修复或忽略非法请求。返回：

- `ok` 仅当 `rejected` 为空且 `valid` 非空；固定 `read_only=true / writes_performed=false`。
- `valid` 每项为 `param/group/kind/target`；有路径时还含 `current/changed`，并要求当前参数可安全读取（互斥的完整绝对/相对白平衡、合法模式值、曲线及曲线名称等），不补默认。曲线同值但名称不是 Custom 时，`changed=true`，与既有写契约一致。
- `rejected=[{param,reason},...]`：未知/辅助字段直接写、数字标量的 bool/非有限值、相对 WB 的非整数、模式类型错误、非法 profile 字符串、越界、off-step、畸形曲线、当前值不可读及两套 WB 同请求/当前值冲突均诊断。`WhiteBalance/ToneCurveName2012` 只能由真实写动作派生。
- 任何有效曲线必有 `requires_human_confirmation=true`，`confirmation_reasons` 列出通道名及点数；**预检不会代替或自动授予人工确认**。
- `max_plan_items=64`，`needs_batching=len(valid)>64`；`batches` 按输入参数顺序拆分有效参数名，每批最多 64。不是提高模型计划上限，也不执行分批写入。
- `advisories` 非阻断提醒：黑白混色建议 `ConvertToGrayscale=true`，镜头缩放建议 `LensProfileEnable=1`；当前已开或同请求合法开启时不误报缺少依赖，不自动补写。参数曲线与点曲线叠加、单独 WB 分量的联动配对仍须核对；无路径时明确提示未验证当前状态。

示例：

```json
{"action":"plan_check","params":{"Exposure2012":0.75,"ToneCurvePV2012":[0,0,128,144,255,255]}}
```

预检结果不是写入授权、快照锁、目录状态或显影成功证据；后续实际写入仍须重新验证、遵守权限与确认。read 级仍不开放 `diff/patch/restore`，新增 params 仅供 `plan_check`，不能用于 read/list_params 写入。以下 M1–M5 章节为历史记录，以本节的新 action 与分组契约为准。

## 当前增量：D7 提示词与工具契约（2026-11-15）

运行 instructions 的唯一正文源是包资源 `mcp/src/palantir_mcp/prompts/manifest.json`，由 `prompt.compile_instructions` 在 initialize 前加载。采用 `core / safety / workflow / evidence / failure-recovery` 五节和逐节 `required_fragments`；权限行由启动级别注入，其余正文逐字编译。缺资源、非法结构、缺安全节或必需片段均拒绝启动，不回退到另一份内嵌说明。放在 Python 包内是为了源码运行与 wheel 安装共享同一产物，不需要访问仓库根目录。

实况是 **七个业务工具 + `config`，共八个**，不删除配置工具来凑数量。所有 `tools/list` 描述统一为 `Routing / Preconditions / Failures / Limits` 四节，保留真实 action schema 和保护机制。特别注意：

- 默认全局参数编辑走 `develop`；同照片多轮用 `workbench` session；XMP 是显式文件路线，不是未知 SDK 写入的自动兜底。
- 单次 30s `expected_token` 与持久 `request_id` 去重是不同机制；未知写结果先用原路径/ID 查询，不换 ID 重放。`session_blocked` fail-closed，人工 `resolve` 仅能处理已有严格契约允许的终态 working-continue 失败，不能解除 unknown/start/clone 或 D6 未决 claim。
- `xmp.restore` 恢复完整备份字节，不受“仅 13 项 patch”说明覆盖。`manual_sync_required` 保留文件写入结果；`unverifiable_reload_scope` 不得绕过。`xmp/catalog` 没有 `result` 查询入口。
- `catalog.list_photos/find_photo` 只读，但 patch/full 的 `reread` 可覆盖 LR 目录编辑，不能把整个工具标成只读。`bridge_unavailable` 只指传输故障，业务失败原码保留。

四项 `ToolAnnotations` 均显式赋值，按实际暴露的 action 能力聚合，不是授权机制：

| 工具 | readOnlyHint | destructiveHint | idempotentHint | openWorldHint |
| --- | --- | --- | --- | --- |
| `image / config` | true | false | true | false |
| `xmp / develop / mask` | read 为 true | patch/full 为 true | true | false |
| `catalog / workbench` | read 为 true | patch/full 为 true | 仅 read 为 true | false |
| `model` | false | false | false | true |

`workbench` 可写级别含会生成观察 job/token、选择副本的 inspect/probe，故工具级 `idempotentHint=false`；这不取消带 request_id mutation 的持久去重。`model` 只分析不改照片，但会出网和计费，不能标为无副作用的本地只读工具。

### 图片预算与兼容变化

`image` 新增严格 boolean `display`，默认 **false**。thumbnail 的省略/false 返回尺寸、来源、`xmp_applied=false` 等元数据与文字，**公开 content/structuredContent 不包含图片、base64、资源链接或输出图片文件**。显式 true 才附一份 `ImageContent` 并保留原结构化 base64；EXIF/develop_params 接受 false 或省略，拒绝 true。原来依赖 thumbnail 默认图片的调用方须显式加 `display=true`。

`model` 返回文字方案，故不新增无意义的 display 参数。内部仍经已审计的 `image` 调用（明确 false），私有请求级 `ContextVar` 将缩略图交给模型请求；只有审计成功才消费，异常/取消均清理，任务间隔离。它仍向配置的云端模型上传缩略图：**display=false 不是禁网或禁止模型上传**。NEF 使用内嵌 JPEG，不是 LR/XMP 渲染；两种开关都不能证明显影生效。

### 测试与事实来源

`test_prompt_manifest.py` 校验每节片段、逐段编译、坏资源 fail-closed、字面花括号及 zip 包资源加载；`test_prompt_contract.py` 在各权限下动态遍历 `list_tools`（无工具白名单），强制新工具也补齐契约、前置、失败恢复及 annotations；通过不合规新工具/删节反例防止空断言。display 使用生成 JPEG、mock NEF 内嵌预览、真实 stdio 和 mock 模型，覆盖审计失败、并发隔离及无图片产物。独立 wheel 构建检查确保 manifest 随包分发。

事实对照入口：`server.py` 的 action schema、审计和响应检查；`bridge.py` 的 token、持久 job 和 F2 错误映射；`workbench.py` 的 session/resolve；`writes.py` 的全字节 restore；`sidecar_sync.py` 的 D4 拒绝范围；`masks.py` 的 MaskGroupBasedCorrections/几何校验；`images.py` 的来源标记和 `model.py` 的 analyze-only。协议细节仍见 [SDK 桥](sdk-bridge.md)、[工作台](virtual-copy-workflow.md)、[原生蒙版](native-masks.md)。

本项不改 Lua、失败码、token/幂等/保护逻辑，不操作 LR 或 Modules。D6/T7 仍锁定；离线契约测试不证明蒙版面板、覆盖区域、History 或预览通过。最终回归数字见 [变更记录](changelog.md)。

## 当前增量：M5 / D3（2026-11-13）

新增第六个 action-based 工具 `develop`，`config.get.milestone=M5`。read 开放 `status/snapshot/result`，patch/full 增加 `apply`（两端显式 allow-root 门控）；独立桥默认 `127.0.0.1:8766`，MCP 用 `--bridge-port` 指定。插件常驻出站轮询，经 SDK 写工作虚拟副本，强制完整快照备份/审计、request_id 幂等、双快照回读；不写 XMP、不自动菜单重读、不做 SQL。

完整启动示例、协议、错误码、限额、恢复与未验收边界见 [SDK 常驻桥](sdk-bridge.md)。原 M1–M4 记录为历史阶段，不据其工具数量或未联动描述否定 M5；D3 真机五项验收尚待 T4，不能引用旧插件验收替代。


## MCP Server M1 完成记录（2026-11-04）

`mcp/` 是宿主外的独立 Python/uv 工程，服务版本 `0.1.0`，使用官方 MCP SDK 的 FastMCP 和 stdio 传输。插件仍按原方式安装，不依赖此服务。M1 阶段不修改插件、不启动 Lightroom、不写照片或边车；唯一业务落盘为追加式审计日志。以下保留 M1 历史验收记录；M2 的 patch/备份/恢复现已实现，见本文末尾。直方图、LR 目录状态与实时通道仍未实现。

### 启动与客户端配置

本机验收环境：macOS、Python 3.14.7、uv 0.12.15、MCP SDK 1.30.0、Pillow 12.3.0、ExifTool 13.55。依赖由 `mcp/pyproject.toml` 声明，`mcp/uv.lock` 锁定；当前审计文件锁和子进程流实现面向 macOS/POSIX，不承诺 Windows 可运行。

安装项目依赖后由 MCP 客户端启动服务，不需要启动 Lightroom：

```bash
cd /path/to/palantir-mcp
uv sync
uv run palantir-mcp --level read --exiftool /opt/homebrew/bin/exiftool
```

支持 `mcpServers` 配置的公开 MCP 客户端示例（Claude Desktop / Cursor / Codex，按本机路径调整）：

```json
{
  "mcpServers": {
    "palantir": {
      "command": "uv",
      "args": [
        "run", "--directory", "/path/to/palantir-mcp",
        "--no-dev", "palantir-mcp", "--level", "read",
        "--exiftool", "/opt/homebrew/bin/exiftool",
        "--log-dir", "/path/to/palantir-mcp/logs",
        "--allow-root", "/path/to/your/photos"
      ]
    }
  }
}
```

`--level read/patch/full` 仅在启动时设置；M1 历史版本启动 `patch/full` 会以 exit 2 报「M2 未实现」，M2 已拆除此限制。工具不能更改级别，schema 不暴露写 action，额外参数也会拒绝。`--allow-root` 可重复指定，省略时允许读取任意本地绝对路径；推荐限制为照片目录。它不是对抗其他本地进程并发替换文件的操作系统沙箱。`--exiftool` 未提供时从 PATH 查找。开发安装默认日志目录为 `mcp/logs/`，独立安装请显式指定 `--log-dir`。

### 工具与返回约定

仅暴露三个工具，均带 `action`：

| 工具 | action | 输入 / 返回 |
| --- | --- | --- |
| `image` | `exif` | `path` 为 NEF/JPEG；ExifTool 数值模式拍摄参数，保留 `ExifIFD:ISO` 等组名前缀 |
| `image` | `develop_params` | `path` 为边车或 NEF/JPEG；返回顶层 CRS 参数，缺失项不补默认值 |
| `image` | `thumbnail` | `path`、可选 `size`（长边上限，默认 1024，1…4096，不放大）；返回 JPEG base64、尺寸和来源，同时提供 MCP `ImageContent` |
| `xmp` | `read` | `path`；返回命名空间、RDF Description 属性和完整 XML 数据树 |
| `xmp` | `list_params` | 无路径；13 项白名单及名称、SDK/XMP 映射、范围、单位和步长 |
| `config` | `get` | 无路径；服务/ExifTool 版本、启动配置、权限及可用 action |

- XMP 标量保留字符串（如 `"0.00"`、`"11.0"`），避免版本号、标识符被误转为数字；复合字段、曲线、语言属性和未知命名空间保留结构。返回的是 XML 数据模型，不是保留注释/处理指令的字节级往返格式。同一明确 RDF 主体的非重叠参数可以合并；重复字段或不同主体不会被静默覆盖。
- NEF 自动找同名 `.xmp/.XMP`；JPEG 找保留原扩展名的 `.jpg.xmp/.jpeg.xmp`，不借用 RAW 同名边车，也不读取 JPEG 的嵌入 XMP。找不到时明确报错。可直接传预设 `.xmp` 的绝对路径。
- `list_params` 来源为 `XmpEdit.lua` 引用的 `Params.lua`，逐项对照测试防止漂移，不扩展为 recipe-upstream 全量参数。`Temp` 映射 `Temperature`；Temp/Tint 配对固定与 `WhiteBalance=Custom` 仅描述已有语义，M1 不执行写入或推测相对白平衡。
- NEF 小图依次尝试 `JpgFromRaw`、`PreviewImage`、`ThumbnailImage`；是相机内嵌预览，**不是当前 Lightroom/XMP 的显影结果**。输出校正方向、移除 EXIF/XMP/IPTC/COM；有 ICC 时转 sRGB，无 ICC 且无法确定色彩空间则明确标记 unknown，不承诺颜色精确匹配。
- ExifTool 13.55 对样张 `AYF_6663.NEF` 报告类型 `NRW`：本机 `Exif.pm` 的 IFD0 JPEG 压缩判别规则可触发该分类。服务对 `.nef` 接受 NEF/NRW 两种 Nikon RAW 类型并保留原报告，不接受伪装成图像的 TXT 等格式。
- 资源限制：XMP 16 MiB、10000 节点、64 层、结构化响应 8 MiB；图像文件 512 MiB，JPEG 8000 万像素；ExifTool 单进程 30 秒，预览输出 64 MiB，元数据输出 2 MiB；图像任务最多并发 2 个。XML DTD/实体拒绝，ExifTool 不经 shell、不加载用户配置、不接受调用方追加命令参数。

### 审计与离线验收证据

`mcp/logs/audit-YYYY-MM-DD.jsonl` 按 UTC 日期追加。工具调用记录 `started` 与 `ok/error`、request_id、时间、耗时和安全参数；`tools/list` 也记录。使用 `O_APPEND`、文件锁和 `fsync`，新文件权限 0600；意图记录无法写入时不读取输入文件。日志不含图片 base64、完整 EXIF 或响应正文，但正常运行会记录本地文件路径，应妥善保管。日志不会自动清理；样例之外的运行日志被 Git 忽略。

2026-11-04 全部离线验收通过：

- **53 项 pytest 通过，0 跳过**；Ruff 检查、锁文件检查通过。隔离环境 `uv run --isolated --no-dev --locked --offline palantir-mcp --version` 返回 `0.1.0`。
- 读取 `viewCloud/color_cloud_xmp/` 下 **93 份预设**；`54_Negative T 01a.xmp` 的 **66 个 CRS 字段**与独立 `exiftool -X -n` 输出逐项一致。
- `AYF_6663.NEF`：NIKON Z6_3、ISO 200、1/250 s、f/4、73 mm、NIKKOR Z 24-120mm f/4 S 断言通过；请求长边 640 得到 **640×427 JPEG**，base64 严格解码及 Pillow 完整加载成功，原片 SHA-256 前后不变。
- 官方 MCP SDK `stdio_client` 实际初始化服务、调用 `tools/list` 和全部六个只读 action；拒绝 patch、工具内提权和无效文件调用。额外覆盖白名单逐项一致、XML 安全/资源上限、边车命名、方向/ICC、超时、审计追加与失败阻断。
- `mcp/logs/m1-acceptance.jsonl` 是本轮真实 stdio 日志的脱敏副本（路径根替换为 `${FIXTURE_ROOT}`），共 **19 条**：1 次列工具、9 次调用的开始/结束，其中 6 成功、3 预期拒绝。
- 保留用户确认的 `00fbc1b` 提交；本 M1 工作不修改插件目录，不触发 Lightroom 台前或后台测试，不执行 Git 提交。

复验（不会调用 Lightroom）：

```bash
cd /path/to/palantir-mcp
uv run pytest -q
uv run ruff check src tests
```

默认真实测试集为仓库同级 `viewCloud/`，ExifTool 为 `/opt/homebrew/bin/exiftool`；可用 `PALANTIR_FIXTURE_ROOT`、`PALANTIR_EXIFTOOL` 覆盖。普通 pytest 在样张缺失时跳过集成测试，**验收必须加 `--require-local-fixtures`**。如需重新追加 M1 脱敏审计样例，设置 `PALANTIR_RECORD_ACCEPTANCE=1` 后只运行 `tests/test_stdio.py -k all_read_actions`。

## MCP Server M2 完成记录（2026-11-04）

本阶段仅实现宿主外 **离线 XMP diff / patch / restore / 批量 patch**，仍为三个 action-based 工具；服务包版本保持 `0.1.0`，`config.get.milestone` 为 `M2`。未改 `LRDevelopAgent.lrplugin/`、未启动或台前测试 Lightroom，也没有替换用户原样张。M1 工作区改动被保留；本轮未执行 git 提交。

### 分级工具面与写权限

| 启动级别 | xmp action | 写能力 |
| --- | --- | --- |
| `read`（默认） | `read / list_params` | 无；schema 中也没有 `params / backup_path / paths` |
| `patch` | `read / list_params / diff / patch / restore` | 单边车写入与恢复；schema 不含 `paths` |
| `full` | 同 patch | 额外接受 `paths` 批量 patch，1…100 个文件 |

`image` 和 `config` 保持 M1 只读行为。action 的 `Literal` 在创建服务时由冻结的 `Settings.level` 生成，运行时参数不能改级别；未知字段在 JSON Schema 校验层拒绝。

- **任何实际写入（含 restore/full）必须设置 `--allow-root`**；默认空值直接拒绝，提示「需 --allow-root 指定可写目录」。`diff` 是只读预览，可在无可写根时调用，但只有 patch/full 级可见。
- 非空 roots 同时限制读写；先解析真实路径，再检查目录身份，支持本机大小写别名，阻断 symlink 越界。写目标必须是已有、无硬链接的普通边车；不创建缺失边车，不改 NEF/JPEG 嵌入元数据，不提供删除动作。
- 启动示例（可写目录必须真实存在；建议只授权可丢弃的测试副本目录）：

```bash
cd /path/to/palantir-mcp
uv run palantir-mcp --level patch \
  --allow-root /absolute/path/to/test-copies \
  --exiftool /opt/homebrew/bin/exiftool
```

`--allow-root` 可重复，不能通过工具设置；需要批量时仅将启动级别改为 `full`。

### 调用契约与 Lua 校验语义

| action | 输入 | 结果 |
| --- | --- | --- |
| `diff` | `path`, `params` 目标字典 | `current/target`（公共参数名）、`before/after`（XMP 字段名）、`changes` 显式写入及来源、`differences` 值不同项、文件 `revision` |
| `patch` | `path`, `params` | 同 diff，并返回 `changed`、`backup_path`、`before_revision/after_revision` |
| `restore` | `path`, 显式 `backup_path` | `restored_from`、恢复前后值与摘要、恢复前状态的 `backup_path` |
| full `patch` | `paths`, `params`，不传 `path` | 同一组目标逐文件执行；`results`、`succeeded/failed`，不是跨文件事务 |

单文件示例：

```json
{"action":"diff","path":"/absolute/path/to/test-copies/photo.xmp","params":{"Exposure2012":0.75,"Highlights2012":-25}}
```

确认预览后将 `action` 改成 `patch`；恢复时传该次结果中的完整 `backup_path`。`diff.revision` 仅供展示，不是锁定承诺；patch 在文件锁内重新读当前值、重新校验，**不会使用旧 diff 快照**。full 按输入顺序处理，普通失败不阻止其他文件；重复路径再次作用于最新状态，同值成为 no-op。请逐项检查结果而非只看 RPC 成功。

参数唯一来源是 `PARAMETERS` 的 13 项快照，与 `Params.lua` 每个字段回归对照：

- 全部值为有限 JSON 数字（拒绝 bool/字符串/NaN/Inf），绝对目标，范围与步长包括 Lua 的 `1e-6` 步长比例容差，既不截断也不擅自四舍五入。
- 不接受 `Temperature / WhiteBalance / ToneCurve` 等非公开白名单键；错误提示包含完整可用参数清单。当前边车中缺失、非数值或复合参数不补默认值。
- MCP 输入为字典，不接受插件模型的 `analysis/confidence/edits` 结构；不同于插件逐项丢弃，**字典任何一项非法便拒绝整组**，不偷偷执行部分参数。
- `Temp` 写 `crs:Temperature`。只有 Temp/Tint **实际变化**才显式固定另一项，并写 `WhiteBalance=Custom`（包括原值 As Shot/Auto）；两项目标均不变则不切换模式、不写边车。
- 当前 Temperature/Tint 必须同时可读且位于 Lua 范围；只要存在 `IncrementalTemperature/IncrementalTint`，禁用两个绝对白平衡参数，不作换算。非白平衡编辑仍可执行。

### XML、原子写与备份选型

写入采用已有 `defusedxml` 加标准库 DOM：安全解析原始快照 → 内存修改顶层 CRS 属性或简单元素 → 再解析验证 → 强制备份 → 审计 prepared → 同目录临时文件写完、flush/fsync → 最后一次原文件校验 → `os.replace` → 目录 fsync → committed 审计。**绝不就地覆写边车。** 选择 DOM 而非全量 ExifTool 写入，是为了直接修改命名空间结构、复用 M1 安全解析与 Lua 白名单，不新增依赖，并保留未知命名空间（含 QName 值）、曲线/嵌套设置、注释及处理指令。

DOM 可能规范化 XML 声明、引号、空元素写法与换行；patch **不承诺未改 XML 的逐字节最小 diff**，但保留其解析语义，特殊字符引用、未知字段与结构有专项回归。restore 直接使用备份字节，不重新序列化，保证恢复后的内容逐字节一致。POSIX mode 随替换保留；不承诺保留 inode、mtime、ACL、扩展属性。原始图像文件不受影响。

备份布局（与目标在同一父目录，不与插件 `.bak` 混用）：

```text
photo-directory/
  photo.xmp
  .palantir-backups/
    photo.xmp/
      write.lock
      <SHA-256-of-original-bytes>.bak
```

- **保留所有不同内容的版本，不限份数、不自动清理**；相同内容复用同一备份，已有备份先校验，损坏则拒绝写入，绝不覆盖损坏记录。备份先暂存并原子 rename 发布，避免硬链接发布在崩溃时留下双链接状态。
- 目录默认 0700、备份和锁文件默认 0600；拒绝 symlink 备份目录/文件、硬链接备份与锁。备份目录禁止作为 patch 目标。备份内容必须与文件名摘要一致，且只允许从该边车专属目录恢复，不能借 restore 导入任意 XMP。
- restore 自身会备份被替换的当前内容，所以也能撤销一次恢复；可恢复当前已损坏但仍存在的普通边车。重复恢复同一个显式备份：`changed=false`、`backup_path=null`，不再替换或制造版本。恢复是整个备份快照，而非只反向修改 13 项。
- 空参数/同值 patch 不生成备份、不替换文件（可建立稳定锁目录，并记 no-op 审计）。成功和一般异常路径清理临时文件；SIGKILL 可能留下 `.palantir-*.tmp`，但不会产生半写边车。请停掉所有写入进程并核对审计/备份后人工清理残留临时文件和不再需要的历史备份；服务不自动删用户恢复数据。

### 并发策略与 LR 边界

采用 **稳定锁文件上的 `fcntl.flock(LOCK_EX)`**，从读取到备份、替换及完成审计均持锁。同文件并发串行处理，后来的操作读到前次提交后的完整值；不同文件互不占用文件锁。macOS 大小写别名共享同一锁目录。锁文件不会随请求删除，因为“删除锁”或“锁边车 inode”都可能在 `os.replace` 后让其他进程锁住不同 inode，失去互斥。线程、spawn 多进程、大小写别名及进程 SIGKILL 后锁释放均有离线测试。

额外在替换前比较原内容、inode 与 mtime，发现未遵守锁的写入便拒绝覆盖；该校验仍有检查到替换的竞态窗口，**不是与 Lightroom 的事务或操作系统沙箱**。不宣称防御恶意本地进程并发改目录/锁/备份。本机磁盘的离线验收不代表网络文件系统锁/持久化行为。

Adobe 已知 LR 对活动图像的 XMP 自动写入有约 10 秒节流，编辑期间会改写边车；LR 不保证遵守本服务的 advisory lock。M2 能保证的是自身写入的原子替换、强制备份和合作进程串行化，不能保证 LR 不覆盖结果、LR 面板刷新或目录与边车一致。**与 LR 并发的实机验证明确排除在 M2 外，本轮完全未启动 LR。**

### 写审计与故障恢复

与 M1 使用同一 `audit-YYYY-MM-DD.jsonl`：每次 RPC 的 `started/ok/error` 外，逐文件记录 `xmp/write` 的 `prepared/committed/noop/failed/error`，用相同 `request_id` 关联。正常写记录包含白名单 before/after、显式辅助字段、参数来源、备份路径和前后 SHA-256；恢复来源标为备份全量快照，不记录原始 XMP/图片正文。调用参数仅记录白名单目标，未知键只记数量。

写入意图或 prepared 审计不可用则不替换；审计短写留下半行后，后续追加会失败关闭，保留证据供人工处理，不自动截断日志。替换后发生 fsync/审计故障会明确报告“已原子替换”及备份路径；批量审计不可用即停止剩余文件。外层完成日志失败时返回错误标志与已有逐项结果，而不是把已提交写入伪装为回滚。若仅存在 prepared（如被杀进程），请以 before/after 摘要核对边车，再决定是否用显式备份恢复；不要盲目重试。

### M2 离线验收与复验

- M1 开工基线 **53/53** 通过；原用例保留，仅两项“patch/full 未实现”断言随里程碑改为启动成功。Lua 参数专项 **640 项**（含原 catalog 对照）通过。
- `54_Negative T 01a.xmp` 的副本在 patch/full 真实 stdio 中均完成：**10 项参数 diff → patch → xmp.read / image.develop_params 双回读 → ExifTool `-s -j -n` 独立核对 → restore 原字节一致**。原预设缺 Temperature/Texture，没有为凑数补默认值。
- 白平衡合成夹具额外验证 Temp 写入、Tint 固定、WhiteBalance 切换及恢复；ExifTool 的 `crs:Temperature` 短标签实际名为 **`ColorTemperature`**，三项独立核对通过。
- 原子性覆盖临时文件与最终目标路径断言、备份/审计/replace 故障注入、**两个 spawn 子进程 SIGKILL 时点**（备份发布后、边车 replace 前）。原边车保持完整，备份可恢复，锁可再次获取。
- **最终验收：`uv run pytest -q` 与 `uv run pytest -q --require-local-fixtures` 均为 849 passed、0 skipped；Ruff、`uv lock --check` 全通过。** schema 与路径闸门、非法参数/步长、WB 联动、未知 XML、同文件线程/进程并发、批量混合结果及审计故障均已覆盖。
- `mcp/logs/m2-acceptance.jsonl`：真实 M2 stdio 验收的脱敏追加式样例，**522 条**（13 次 tools/list、189 次调用的 started 和结束记录、131 条逐文件写事件）；73 次调用成功、116 次预期错误，包含 12 次 prepared、12 次 committed、103 次 no-op、4 次批量失败。M1 样例保持不变。样例的 `${M2_TEMP_ROOT}` 为验收临时副本根，不能直接拿来执行恢复。

```bash
cd /path/to/palantir-mcp
uv run pytest -q
uv run ruff check src tests
```

保留既有 `anyio>=4.15.1,<5` 与 `[tool.uv] environments = ["sys_platform == 'darwin'"]`，本轮未改 pyproject/依赖锁、未增加运行时依赖。

## MCP Server M3（2026-11-04）

M3 新增与 `image/xmp/config` 并列的 **`catalog` action-based 工具**。`config.get.milestone=M3`，包版本仍为 `0.1.0`。M1/M2 记录以上方历史章节为准；当前工具总数为四个。不修改插件及安装副本，不触碰已稳定的浮窗/滑杆，不新增运行时依赖，不执行 Git 提交。

### 通道选型

采用 **AppleScript 菜单通道**，不是常驻 socket。MIDI2LR 已核实为双向本地 TCP（58763/58764，`command value\n`），但它没有解决稳定的元数据 reread 契约；历史 `photo:readMetadata()` 是未公开接口用法，当前宿主可靠性未实测。详见 [MIDI2LR 源码证据与决策](../mcp/docs/midi2lr-channel-notes.md)。

### catalog 调用契约

| action | 级别 | 参数与行为 |
| --- | --- | --- |
| `list_photos` | READ/PATCH/FULL | `directory` 绝对目录；可选 `limit` 默认 100、1…500，`offset` 默认 0；只扫描直接子文件 |
| `find_photo` | READ/PATCH/FULL | 同上，另需 `query`（1…255 字符、非空白）；按文件名 casefold 子串匹配，不执行 glob/正则 |
| `reread` | PATCH/FULL | `path` 为 NEF/CR3 原片，显式 allow-root；默认 `dry_run=true`，仅编译/读菜单树；不接受 directory/query/分页参数 |

清单包含 `photo_count/total/returned/next_offset/photos`；逐照片包含 `path/name/size_bytes/mtime/mtime_ns`，及 `sidecar.path/exists/mtime/mtime_ns/relative_to_photo`。时间采用 UTC ISO 字符串与整数纳秒。`newer/older/same/missing` **仅表示与原片文件 mtime 比较，不代表 LR catalog 是否已更新**。缺失边车仍返回预期路径，但不会创建它。

扫描 NEF/CR3/JPG/JPEG/DNG/TIF/TIFF（扩展名大小写不敏感）。NEF/CR3 使用 `stem.xmp`；其余格式沿用插件附加边车 `filename.ext.xmp`，不借用 RAW 同名边车、不读嵌入 XMP。`lightroom_reads_sidecar=false` 的附加边车不能用于此次 reread。CR3 可列目录和菜单重读，但 M1 的 EXIF/缩略图/按原片定位 XMP 类型支持不扩大；可将清单返回的显式 XMP 路径交给既有 `xmp` 工具。

目录最多 10000 项（含非照片），响应最多 2 MiB；无递归，分页不保证跨请求快照。跳过照片符号链接；边车链接、非普通边车和歧义边车拒绝。全部路径复用 FilePolicy；有 allow-roots 时读写均受根限制，无 roots 时仍允许只读扫描，但 reread 连 dry-run 也拒绝。扫描只按扩展名/stat 判定，不验证图像内容。

示例（传给 `catalog`）：

```json
{"action":"list_photos","directory":"/absolute/path/to/photos"}
```

```json
{"action":"find_photo","directory":"/absolute/path/to/photos","query":"sample_001"}
```

```json
{"action":"reread","path":"/absolute/path/to/photos/SAMPLE_001.NEF","dry_run":true}
```

### reread 的前台与安全限制

**本轮没有真实触发 LR。菜单重读不是精确按路径操作，而是对当前宿主选区操作。** `selection_verified=false`、`completed=false` 始终明确返回；工具无法读取 `.lrcat` 或核对选区身份，不会搜索/选择照片、启动/激活 LR、切换模块、发送快捷键或自动确认弹窗。

将来需要实际重读时，由用户先：

1. 使用可丢弃的 NEF/CR3 原片与完整可信的 XMP，备份 LR 目录中的未落盘编辑，并关闭自动写 XMP。M2 边车备份不能备份目录内状态；重读可能覆盖其他显影和元数据，不限于本次 13 项增量。
2. 自行启动 LR，切到具有读取元数据菜单的模块，只选中该一张原片（不是虚拟副本），保持 LR 前台，期间不要换选区或并行修改同一边车。
3. 为运行 MCP 的客户端授予必要的 macOS 自动化/辅助功能权限；服务不会代为授权。dry-run 的 `ready` 只说明读到了菜单，不是选图、XMP 完整性或运行环境全部就绪证明。
4. 明确同意后传 `dry_run=false`，同时传 `confirmed_selected_path` 等于 `path`；这是**人工声明，不是程序验证的选区绑定**。不要让模型依据路径存在而自动填确认。
5. 返回 `dispatched` 仅表示菜单点击已发送，若 LR 弹出确认由用户处理；核对面板后才能认定完成。`unknown_outcome` 或调用取消/超时后切勿自动重试。

实际调用要求已有安全可解析的 XMP，拒绝硬链接原片/边车及备份目录目标。复用 M2 的 `XmpWriter.locked`（仅 reread 使用非阻塞选项；写锁忙即拒绝，不排队迟到点击）、`read_snapshot/revision` 和 XML 校验；不修改边车、不另建备份机制。调用方取消在读取和编译后的 checkpoint 阻止未发送请求；编译与 osascript 共用 30 秒预算。进入 Apple Event 发送后不能保证撤销，取消也不能视为未发生操作。锁只协调本服务，不锁 LR，发送后也不能证明 LR 已读到该摘要的文件。

READ schema 不含 reread 和触发参数；PATCH/FULL 的 catalog 标注可能破坏状态、非幂等。`config.get.reread.permission_granted` 只反映级别+root，不证明 LR 可用。审计继续为追加 JSONL；catalog 参数进入白名单，实际重读另有 `catalog/reread` 的 `prepared/dispatched/blocked/unknown_outcome/not_dispatched` 事件，dry-run 记 `dry_run`，共享 request_id。意图/准备审计失败不触发，发送后审计失败明确提示核对而不是假装回滚。

### M3 离线验收与剩余项

- M1/M2 开工基线 **849/849** 通过，原测试全部保留，仅工具总数/里程碑/新工具注解断言随 M3 更新。最终 `uv run pytest -q` 与 `uv run pytest -q --require-local-fixtures` 均 **1431 passed，0 skipped**（新增 582 项）；Ruff 与 `uv lock --check` 通过。
- M3 真实 stdio 专项 **20/20**；`mcp/logs/m3-acceptance.jsonl` 为 **352 条**脱敏真实协议审计（20 次列工具，166 次调用的开始/结束；37 成功、129 预期拒绝），不含 mock 响应或实际菜单触发。
- 真 stdio 客户端对 `standard/` 逐项核对磁盘照片集合、mtime 和边车信息；当前实况是 **10 照片（8 NEF、2 JPG），0 XMP 边车**，不是交接描述中的已有文件对。三例抽检据实验证 `exists=false`，没有写入真实目录凑样本。`ayf_6663` 命中 `AYF_6663.NEF`；`color_cloud_xmp/` 的 93 份 XMP 返回零照片。
- 合成临时目录补足已有边车、大小写、时间新旧、分页、越界/符号链接/硬链接与读取后不变验证；触发分支、取消、非阻塞锁和审计故障全部 mock，不调用真实 LR。
- 固定 AppleScript 已由本机 `osacompile` 编译通过；首次真实 `osascript` **只读 probe 返回 `blocked/not_running`，syntax_valid=true**。后续 11:29 UTC 真实 stdio 验收开始前 LR 已在运行（非本轮启动，PID 前后未变），`reread(dry_run=true)` 返回 **`blocked/accessibility_unavailable`，syntax_valid=true**；没有申请授权、激活窗口或点击菜单。
- 本机安装资源确认 bundle ID `com.adobe.LightroomClassicCC7`，中文标题包括“修改照片设置”和“从文件中读取元数据”。**资源文本不是 System Events 当前菜单树证据**；用户要求的菜单树存在性断言先因 LR 未运行、后因辅助功能不可用受阻，本轮没有假报通过。后续由用户自行准备 LR 和必要权限后执行同一个 dry-run，观察 `menu_path/develop_settings_present` 再验收，不能把 `not_running` 当菜单存在。
- 本 M3 工作没有编辑插件或安装副本，没有新增 Lua 模块，因此无需安装同步。11:29 UTC 验收时插件无差异；最后工作树核对发现其他并行工作已修改 `App.lua`、`Settings.lua`、`tests/test_ui.lua`，原样保留，不归入 M3 修改或验证范围。未真实点击重读菜单、未核对面板参数，宿主闭环留给用户台前验收。

复验（默认 pytest 不运行真实宿主通道）：

```bash
cd /path/to/palantir-mcp
uv run pytest -q
uv run ruff check src tests
```

审计样例：`mcp/logs/m3-acceptance.jsonl`，路径根脱敏，M1/M2 样例保持原状。本轮不改 `pyproject.toml` 或 `uv.lock`，特别保留 anyio 和 darwin-only 的原约束。

