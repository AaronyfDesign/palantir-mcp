# palantir-mcp

面向 **Adobe Lightroom Classic**、**Adobe Photoshop** 与 **Nikon NX Studio** 的**开源、纯本地、非破坏性**摄影后期 MCP Server 与三宿主 Bridge 底座。

采用 **Apache-2.0** 协议开源。仓库内**零模型密钥、零外网模型请求、零闭源提示词/技能包**，可直接接入 **Claude Desktop**、**Cursor**、**Codex** 等标准 MCP 客户端。

## 核心能力

- **10 个纯本地 MCP 工具**：
  - `image`：EXIF、显影参数读取、缩略图、直方图、定量视觉诊断（`analyze`）、本地像素/ROI 取样（`sample_region`）与传感器污点检测（`detect_dust`）。
  - `xmp`：`.xmp` 侧载安全读写、111 项标量与 4 条点曲线校验（`plan_check`）、Recipe IR 编译导出、预设对比、备份写入（`.palantir.bak`）与恢复。
  - `catalog`：Lightroom 目录只读检索与受控重读协调。
  - `develop`：Lightroom Classic 本地环回 Bridge（`127.0.0.1:8766`），支持状态/选图/快照/预览导出及非破坏性显影应用。
  - `mask`：Lightroom 原生蒙版检查、创建与更新。
  - `workbench`：虚拟副本多方案对照工作台、回放、差异比对与归档。
  - `lr_ops`：Lightroom 裁剪、配置文件、预设、白平衡、HDR、几何蒙版、导出等 19 项原生动作。
  - `photoshop`：Adobe Photoshop 本地 UXP Bridge（`127.0.0.1:8770`），支持图层树、11 类非破坏性调整图层（含 `gradient_map`）、`set_blend_if` 混合颜色带拆分、`select_color_range` 色彩范围选区、`spot_heal_spots` 非破坏性独立图层污点清除、智能对象、Camera Raw 滤镜、蒙版与历史快照回退。
  - `nx_studio`：Nikon NX Studio 本地 Bridge（`127.0.0.1:8769`）与 `.nksc` 侧载双通道读写，完整覆盖 11 项原生滑块。
  - `config`：查看当前运行权限等级、允许根目录与开放动作清单。
- **开源可审计的本地预脱敏闸门（`palantir_mcp.privacy`）**：
  - 确定性 `Tier 0 / Tier 1 / Tier 2` 隐私状态机，强制执行长边 ≤ 1536px、8-bit sRGB JPEG、≤ 800 KiB、二进制剥离 APP1–APP15/COM 段、EXIF 白名单与 UUIDv4 `photo_token`。
- **三宿主插件与桥接（`plugins/`）**：
  - `plugins/LRDevelopAgent.lrplugin`：纯本地 Lightroom Classic Bridge 插件（无任何内置模型密钥或直连外网逻辑）。
  - `plugins/PalantirPS.uxp`：非破坏性 Adobe Photoshop UXP 插件。

## 快速开始

```bash
uv sync
uv run palantir-mcp --level read --allow-root /path/to/photos
```

### MCP 客户端接入示例（`Claude Desktop`、`Cursor`、`Codex`）

```json
{
  "mcpServers": {
    "palantir": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/path/to/palantir-mcp",
        "palantir-mcp",
        "--level",
        "patch",
        "--allow-root",
        "/path/to/photos"
      ]
    }
  }
}
```

## 离线测试与检查

```bash
uv run ruff check src tests
uv run pytest -q
node --test tests/test_ps_uxp.mjs
```

## 公开协议文档

- [架构说明](docs/architecture.md)
- [MCP 工具契约](docs/mcp-server.md)
- [显影参数表](docs/parameters.md)
- [Lightroom SDK Bridge 协议](docs/sdk-bridge.md)
- [原生蒙版协议](docs/native-masks.md)
- [安全策略](SECURITY.md)

## 后续规划（TODO）

- **Photoshop 真机验收（待授权真机窗口）**：在真实 Adobe Photoshop 中逐项回归 `gradient_map` 调整层、`set_blend_if` 混合颜色带拆分、`select_color_range` 色彩范围选区与 `spot_heal_spots` 独立非破坏性污点清除图层的 `batchPlay` 写后回读。
- **Photoshop Action 上层能力封装**：在保持非破坏性与白名单安全门禁的前提下，后续扩展受控的 `.atn` 动作枚举与执行（如传感器污点检查层、高低频无损建组、三尺度 USM 金字塔、自引导双曲线 D&B 脚手架）。
