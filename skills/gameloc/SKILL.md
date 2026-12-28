---
name: gameloc
description: >-
  Game localization engineering workflow for ADV/Galgame and JRPG engines
  (BGI/Ethornell, Miris DAF/SNR, Eushully SYS4, Lucifen LPK, TyranoScript ASAR,
  RPG Maker VX Ace/MV/MZ, UnityFS/SerializedFile static assets, Unity XUnity,
  msg-tool, VNTextPatch). Use when detecting game engines, extracting game
  scripts/databases to [#0001] anchored text, validating control tokens,
  repacking patches, running Mode B automated translation, or deploying/rolling
  back game patches via antigravity-gameloc.
---

# GameLoc — 游戏本地化工程协议

## 工具入口（薄壳单入口，零上下文膨胀）

优先通过 MCP 工具执行（服务器名 `antigravity-gameloc_gameloc`）：
1. **`open_gameloc_panel`**：打开右侧边栏交互式工作台（支持选目录、探测、提取、文档进度、校验熔断、回封、模式 B 与部署回滚）。
2. **`gameloc_run`**：单入口命令行代理，通过 `action` 参数调度：
   - `detect`：探测 `game_dir` 所属引擎与置信度
   - `extract`：提取 `game_dir` 到 `workspace`（生成 `01_unpacked/` ~ `05_patch_output/` + `manifest.json`）
   - `validate`：校验 `04_translated/` 锚点与控制符完整性
   - `inject`：校验通过后回封生成 `05_patch_output/` 补丁
   - `status`：查看工作区阶段与文档进度
   - `tools`：查看 11 大适配器（9 个原生 + 2 个 CLI 桥接）及 `bin/` 外置工具就绪状态
   - `glossary`：从 `database` 导出术语表到 `02_extracted/glossary.{json,txt}`
   - `pipeline_b`：运行模式 B 全自动流水线（提取 → database 优先翻译与术语沉淀 → scripts 翻译 → 校验熔断 → 回封）
   - `deploy` / `rollback`：备份原文件到 `06_game_backup/` 并部署补丁 / 一键回滚

若在纯命令行环境下，也可直接调用 `python gameloc_cli.py <subcommand> --json`。

## 强制安全红线

1. **原始游戏目录严格只读**：`detect` / `extract` / `validate` / `inject` 绝不修改原始游戏目录；仅当用户显式要求执行 `deploy` 时才写入游戏目录，且必须先自动备份到 `06_game_backup/`。
2. **禁止让 AI 直接编辑二进制或原始 JSON**：AI 与人工只读写 `03_to_translate/` 与 `04_translated/` 中的 `[#0001]` 锚点纯文本，回封偏移与结构索引由 `02_extracted/maps/*.map.json` 保管。
3. **谁提取谁回封**：严格遵守 `manifest.json` 锁定的 `adapter_name`，禁止跨后端混用。
4. **校验熔断铁律**：任何漏行、重复/未知锚点、空译文或控制符不一致（`\V[n]`、`%1`、`<color=...>` 等）都会触发熔断拦截；遇到熔断时直接定位到具体 `rel_path` 与 `[#uid]` 修复后再重跑 `validate` / `inject`，绝不跳过校验强行回封。
5. **物理隔离**：本插件面向游戏程序与资产提取/回封，与 `antigravity-translate-helper` 互不修改；模式 A 下可将 `03_to_translate/` 交由翻译助手精修后放回 `04_translated/`。

## 补丁产物三分类规范（`05_patch_output/`）

所有引擎适配器的补丁产出统一按以下三类口径归类与展示（由 `pipeline.runner.classify_patch_files` 统一统计）：
1. **译文补丁（`text`）**：剧情/数据库/文本资产回封文件（如 `.arc`、`.BIN`、`Map*.rvdata2`、`.assets`、`.json`、`app.asar` 等），展示在工作台上方「补丁产出」KPI。
2. **程序补丁（`program`）**：主程序或运行库二进制修补文件（如免转区 GBK `.exe`、Mono `Assembly-CSharp.dll` 等），与译文补丁并列展示在工作台上方「补丁产出」KPI；扩展新引擎时应优先从 `01_unpacked/` 留档的干净原件生成程序补丁，避免二次回封读取已被部署覆盖的游戏目录。
3. **字体注入补丁（`font`）**：字体注入额外产出的补丁文件（如 `fonts/gamefont.css`、`.ttf/.otf/.woff*` 及 `adapter_meta.rpg_font.output_files` 记录的字体注入产物），单独展示在工作台下方「字体注入」卡片的「字体注入补丁」计数中。
