# antigravity-gameloc

面向**游戏程序与二进制资产**的本地化全链路工程工具（探测 → 解包 → 提取 → 校验熔断 → 回封注入），覆盖 **Galgame / ADV** 与 **日系 RPG** 双引擎族。

- **零第三方依赖**：核心层、纯 Python 适配器与 CLI 仅依赖 Python 3 标准库。
- **可独立运行**：`core/`、`adapters/`、`gameloc_cli.py` 不依赖任何 Antigravity / MCP SDK，拷到任意 Python 3 环境即可独立使用。
- **物理隔离**：与纯文本翻译插件 `antigravity-translate-helper` 彻底隔离；对原游戏目录**全程只读**，原资产与译文分线存放，绝不互相覆盖。

---

## 一、目录结构与模块职责速查

```text
antigravity-gameloc/
├── README.md                      # 本文档（架构索引、数据规范与新引擎接入指南）
├── PROJECT_PLAN.txt               # 原始总体方案与 Phase 1~3 路线图
├── plugin.json                    # Antigravity 插件清单
├── mcp_config.json                # MCP App 服务端启动配置（antigravity-gameloc_gameloc）
├── assets/logo.svg                # 插件图标（明暗主题高对比度 SVG）
├── scripts/run_python.cmd         # Windows 真实 Python 3 启动器（跳过 WindowsApps stub）
├── gameloc_cli.py                 # 统一 CLI 入口（detect/extract/validate/inject/status/tools/glossary/pipeline/deploy/rollback）
├── core/                          # 引擎无关核心层（严禁反向依赖 mcp_app/ 或 Antigravity）
│   ├── models.py                  # TextUnit / MarkerEntry / DocumentIR / ProjectManifest / ValidationReport
│   ├── workspace.py               # GameWorkspace 状态机、manifest.json 读写与「谁提取谁回封」后端锁
│   ├── ir_codec.py                # [#0001] 锚点 .txt <-> map.json 双向编解码（免疫空行、只读前缀剥离）
│   ├── token_guard.py             # 控制符守卫（adv / rpg / unity 三套规则，计数级比对）
│   ├── validator.py               # 回封前硬校验熔断器（漏行/重复/未知锚点/空译文/控制符/编码）
│   ├── bin_locator.py             # 自包含外置工具探测器（优先查 bin/<family>/，回退 PATH）
│   ├── glossary.py                # 从 database/ 文档自动导出 02_extracted/glossary.{json,txt}
│   └── deployer.py                # 安全部署 05_patch_output/ 并自动备份到 06_game_backup/ 与一键回滚
├── adapters/                      # 插件式引擎适配器层
│   ├── base.py                    # GameAdapter 抽象基类（detect/unpack/extract/inject/pack）
│   ├── registry.py                # AdapterRegistry（按 priority 与 confidence 自动路由）
│   ├── adv/
│   │   ├── bgi_arc.py             # 纯 Python BURIKO ARC20 读写器 + DSC FORMAT 1.00 解压器
│   │   ├── bgi_bsi.py             # BGI/Ethornell 字节码 + Steam ._bsi（支持 --merge-h 与 .arc 回封）
│   │   ├── tyrano_asar.py         # 纯 Python Electron ASAR 读写/流式重打包 + TyranoScript (.ks)
│   │   ├── msgtool.py             # msg-tool CLI 桥接（Kirikiri/Artemis/CatSystem2/Majiro/WillPlus）
│   │   └── vntextpatch.py         # VNTextPatch CLI 桥接（RealLive/Siglus/AdvHD）
│   └── rpg/
│       ├── rgss3a.py              # 纯 Python RGSSAD v3 (Game.rgss3a) 只读目录扫描与按需解包
│       ├── ruby_marshal.py        # 纯 Python Ruby Marshal 4.8 无损双向编解码器（398/398 逐字节验证）
│       ├── rpgmaker_rgss.py       # RPG Maker VX Ace (RGSS3) 双向适配器（database + scripts）
│       ├── rpgmaker_mv_mz.py      # RPG Maker MV / MZ (JSON) 双向适配器（database + scripts）
│       └── unity_text.py          # Unity (IL2CPP/Mono) + XUnity.AutoTranslator 映射表双向适配器
├── bin/                           # 可选外置 CLI 二进制目录（adv/、rpg/）
├── pipeline/                      # 模式 A/B 编排器（纯 stdlib OpenAI 兼容客户端 + 块级校验重试 + 熔断）
│   ├── api_client.py              # API 配置加载（独立配置 / 环境变量 / 只读回退翻译助手配置）与 HTTP 调用
│   └── runner.py                  # 模式 B 全自动编排（database 优先 + 术语刷新 + 校验熔断转人工）
├── mcp_app/                       # Antigravity MCP App 薄壳与右侧边栏工作台（单向依赖 core/adapters/pipeline）
│   ├── mcp_server.py              # 零依赖 stdio JSON-RPC 2.0 MCP Server（仅暴露 2 个模型工具）
│   └── panel.html                 # 单文件自包含 SEP-1865 侧边栏 UI（明暗主题跟随）
├── skills/gameloc/SKILL.md        # 轻量 Skill 执行协议
└── tests/                         # 自动化往返与实机只读回归测试
    ├── test_phase1_roundtrip.py   # core 单元 + 巧2 散文件/Steam原版 .arc 逐字节往返
    ├── test_rgss3_roundtrip.py    # FALL IN LABYRINTH (370 文件 / 23,539 条) 实机往返
    ├── test_tyrano_and_mvmz.py    # CompanyTrip (99 文件 / 26,177 条) + ASAR + MV/MZ 往返
    ├── test_phase2.py             # Unity/XUnity + msg-tool/VNTextPatch Mock + 术语导出
    └── test_phase3.py             # 模式 B 流水线与熔断 + 06_game_backup 部署回滚 + MCP Server 协议测试
```

---

## 二、统一工作区与数据规范

每个本地化项目都会在指定工作区生成标准 5 阶段隔离目录：

```text
<workspace>/
├── manifest.json                  # 项目元数据、锁定适配器、编码与状态机（initialized->extracted->validated->injected）
├── 01_unpacked/                   # 原始资产只读备份（每次 inject 均从此处重新读取干净原件）
├── 02_extracted/
│   ├── maps/<doc_id>.map.json     # 回封精确坐标索引（包含 source 原文、speaker、field_name、引擎坐标 meta）
│   ├── glossary.json / .txt       # [含 database 时自动生成] 角色/道具/技能/地图术语索引
│   └── <backend_json>/            # 外置后端（msg-tool / VNTextPatch）原始 JSON 中间件
├── 03_to_translate/               # 待译原文本线（永不被译文覆盖）
│   ├── database/                  # 词条表（道具、技能、敌人、角色名、系统菜单）
│   └── scripts/                   # 剧情对话流（Galgame 剧本、RPG 地图/公共事件）
├── 04_translated/                 # 译文定稿线（镜像 03_to_translate/ 目录结构）
└── 05_patch_output/               # 回封产出的补丁文件（不直接改动原游戏目录）
```

### 1. `[#0001]` 锚点纯文本规范（`core/ir_codec.py`）
- 每条可翻译文本以 `[#0001]` 开头，支持多行正文，段落间空行可自由增删。
- 以 `### `、`------`、`======`、`// ` 开头的结构说明/场景跳转标记在回封解析时自动忽略。
- **只读展示前缀**：
  - 剧本带说话人时输出：`[#0001] 【说话人】 台词正文`
  - 数据库带字段名时输出：`[#0001] [name] 回复药水`
  - 回封解析时，**仅当 `map.json` 中记录了对应的 `speaker` 或 `field_name`** 才会剥离前缀，避免误伤正文自带的 `【系统提示】`。

### 2. 控制符硬守卫规范（`core/token_guard.py`）
| Profile | 适用引擎 | 强制守卫（缺失/多余即熔断 `TOKEN_MISMATCH`） |
| :--- | :--- | :--- |
| `adv` | BGI / Tyrano / msg-tool / VNTextPatch | `\n`、`%1`、`%s/%d/%i/%f`、`{var}`（`<r...>` 注音为软标签，翻译可安全省略） |
| `rpg` | RPG Maker VX Ace / MV / MZ | `\V[n]`、`\N[n]`、`\P[n]`、`\C[n]`、`\I[n]`、`\G`、`\.`、`\|`、`\!`、`\^`、`\{`、`\}`、`\$`、`\n`、`%1`、`<NoteTag>` |
| `unity` | Unity / XUnity.AutoTranslator | `<color=...>`、`<size=...>`、`<b>`、`<i>`、`</...>`、`{0}`、`\n`、`%1` |

---

## 三、已注册适配器与外置工具

| Priority | 适配器名 | 引擎族 | 依赖 | 状态与说明 |
| :---: | :--- | :---: | :---: | :--- |
| `10` | `bgi_bsi` | `adv` | 纯 Python | 支持散落 `._bsi` 与 Steam 原版 `BURIKO ARC20` + `DSC 1.00`，支持 `--merge-h` 并自动回封 `.arc` |
| `15` | `rpgmaker_rgss3` | `rpg` | 纯 Python | 支持 `Game.rgss3a` 解包与 `.rvdata2` 双向读写，产出 `05_patch_output/Data/*.rvdata2` |
| `18` | `tyrano_asar` | `adv` | 纯 Python | 支持 Electron `resources/app.asar` 与散落 `.ks`，内置流式 ASAR 重打包 |
| `20` | `rpgmaker_mv_mz` | `rpg` | 纯 Python | 支持 MV (`www/data/*.json`) 与 MZ (`data/*.json`)，含 MZ 101 说话人与 401 多行重排 |
| `30` | `unity_xunity` | `rpg` | 纯 Python | 识别 Unity IL2CPP/Mono，双向读写 `XUnity.AutoTranslator` 映射表 |
| `50` | `msgtool` | `adv` | `bin/adv/msg-tool.exe` | 桥接 Kirikiri / Artemis / CatSystem2 / Majiro / WillPlus |
| `80` | `vntextpatch` | `adv` | `bin/adv/VNTextPatch.exe` | 桥接 RealLive (`SEEN.TXT`) / Siglus (`Scene.pck`) / AdvHD (`.ws2`) |

---

## 四、CLI 命令速查

```bash
# 1. 查看全部已注册适配器与 bin/ 外置工具状态
python gameloc_cli.py tools

# 2. 自动探测游戏目录（全程只读，支持 --json）
python gameloc_cli.py detect "E:\SteamLibrary\steamapps\common\Amairo Chocolate 2"

# 3. 提取到独立工作区（BGI 可选 --merge-h 内联 H 场景；含 database 时自动导出术语表）
python gameloc_cli.py extract "<game_dir>" --workspace "<ws_dir>" [--merge-h]

# 4. 校验 04_translated/（锚点完整性 + 控制符 + 编码，异常返回退出码 1）
python gameloc_cli.py validate --workspace "<ws_dir>"

# 5. 回封生成补丁到 05_patch_output/（内置校验熔断，未通过则拒绝写盘）
python gameloc_cli.py inject --workspace "<ws_dir>"

# 6. 单独导出/刷新术语表、查看工作区状态
python gameloc_cli.py glossary --workspace "<ws_dir>"
python gameloc_cli.py status --workspace "<ws_dir>"

# 7. 模式 B 全自动流水线（提取 -> database 术语沉淀 -> scripts 批翻 -> 校验熔断 -> 回封）
python gameloc_cli.py pipeline --workspace "<ws_dir>" --game-dir "<game_dir>"

# 8. 安全部署到游戏目录（自动备份到 06_game_backup/）与一键回滚
python gameloc_cli.py deploy --workspace "<ws_dir>" --dry-run
python gameloc_cli.py deploy --workspace "<ws_dir>"
python gameloc_cli.py rollback --workspace "<ws_dir>"
```

---

## 五、新引擎适配器对接指南

新增任意 ADV 或 RPG 引擎只需 **5 步**，完全无需改动 `core/`：

1. **新建适配器文件**：放在 `adapters/adv/<engine>.py` 或 `adapters/rpg/<engine>.py`，继承 `adapters.base.GameAdapter`。
2. **声明元信息**：设置唯一的 `name`、`family`（`"adv"` 或 `"rpg"`）和 `priority`（自研纯 Python 建议 `10~40`，外置 CLI 建议 `50~90`）。
3. **实现 `detect(game_dir)`**：仅做轻量文件/头部探测（禁止读取几百 MB 媒体包），命中时返回 `DetectionResult`。
4. **实现 `extract(game_dir, workspace, options)`**：
   - 将原版待修改资产只读备份到 `workspace.unpacked_dir`（绝不修改 `game_dir`）；
   - 按 `doc_kind`（`"database"` 或 `"script"`）构建 `DocumentIR`，每条 `TextUnit` 在 `meta` 中记录精确回写坐标，并调用 `extract_critical_tokens(..., profile=...)`；
   - 依次调用 `workspace.save_document_map(doc)`、写入 `workspace.to_translate_path(doc)`（使用 `format_anchored_text(doc)`），最后保存 `manifest.json`（`new_state="extracted"`）。
5. **实现 `inject(workspace, translated_docs, options)` 并注册**：
   - 首行必须调用 `workspace.assert_adapter_locked(self.name)` 强制后端锁定；
   - 从 `workspace.unpacked_dir` 读取干净原件，按 `map.json` 坐标写回译文（注意避免原地修改共享对象引用），写出到 `workspace.patch_output_dir` 并做一次自检反解析；
   - 在 `adapters/registry.py` 的 `create_default_registry()` 中注册，并在 `tests/` 补充往返验证用例（未修改往返无漂移 + 模拟修改精准落盘 + 控制符熔断触发）。

---

## 六、回归测试与阶段状态

```bash
# 在插件根目录运行全部自动化测试
python -m unittest tests.test_phase1_roundtrip tests.test_tyrano_and_mvmz tests.test_phase2 tests.test_phase3 -v --buffer
python -m unittest tests.test_rgss3_roundtrip -v --buffer
```

- **Phase 1（已完成）**：`core/` 状态机/锚点/守卫/校验 + `bgi_bsi`（含 `ARC20`/`DSC 1.00`）+ 统一 CLI。
- **Phase 2（已完成）**：`rpgmaker_rgss3` + `tyrano_asar` + `rpgmaker_mv_mz` + `unity_xunity` + `msgtool`/`vntextpatch` 桥接 + `bin_locator` + `glossary` 自动导出。
- **Phase 3（已完成）**：`plugin.json`、`mcp_config.json`、`assets/logo.svg`、`skills/gameloc/SKILL.md`、`mcp_app/` 零依赖 MCP App 侧边栏工作台、`pipeline/` 模式 B 自动翻译与校验熔断、`core/deployer.py`（`06_game_backup/` 自动备份与一键回滚）。
