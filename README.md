# antigravity-gameloc

面向**游戏程序与二进制资产**的本地化全链路工程插件（探测 → 解包 → 提取 → 五步自动翻译/校对飞轮 → 校验熔断 → 回封注入 → 安全部署与回滚），覆盖 **Galgame / ADV** 与 **日系 RPG** 双引擎族。

- **零第三方依赖**：核心层、纯 Python 引擎适配器、流水线编排与 MCP Server 均仅依赖 Python 3 标准库。
- **可独立运行**：`core/`、`adapters/`、`pipeline/`、`gameloc_cli.py` 不依赖任何 Antigravity / MCP SDK，脱离 IDE 也能在命令行独立跑通全流程。
- **物理安全隔离**：
  - 原始游戏目录**全程只读**，所有提取与回封均在独立工作区完成，补丁仅输出至 `05_patch_output/`；部署时自动备份原文件至 `06_game_backup/` 并支持一键回滚。
  - 与 `antigravity-translate-helper` 物理隔离，仅按需以**只读方式**导入其全局翻译规范、词库与 API 配置，绝不回写其任何数据。
  - AI 永远只处理带 `[#0001]` 锚点的纯文本，绝不直接触碰原始二进制偏移或 JSON 结构；索引与回填完全由 Python 确定性保管。

---

## 一、已实现的核心功能

### 1. 引擎工程层（`core/` + `adapters/`）
- **自动引擎探测与后端锁定**：按优先级与置信度自动识别游戏引擎，并在 `manifest.json` 锁定「谁提取谁回封」，防止跨适配器误写。
- **`[#0001]` 锚点双线编解码**（`core/ir_codec.py`）：`03_to_translate/`（原文本线）与 `04_translated/`（译文定稿线）分离，支持多行正文、只读说话人/字段展示前缀与安全剥离。
- **回封前硬校验熔断器**（`core/validator.py` + `core/token_guard.py`）：回封前自动检查缺文件、漏锚点、重复/未知锚点、空译文、控制符计数（`adv` / `rpg` / `unity` 三套规则）与目标编码兼容性（内置 `sanitize_for_target_encoding()` 对 `∃`/`♪` 等 CP932 独有符号自动归一与原文兜底），任一硬错误即熔断拦截写盘。
- **双通道中文字体注入**：支持独立配置**主字体（UI，默认思源黑体 `Noto Sans SC`）**与**正文字体（默认思源宋体 `Noto Serif SC`）**，两侧均支持**「不注入（保留游戏原字体）」**（单侧不注入仅替换另一侧；两侧都不注入时自动取消勾选并置灰禁用注入按钮）；工作台对所有引擎常驻展示，未适配引擎自动置灰提示，目前已适配 `rpgmaker_rgss3`（`Main` 脚本前插入）、`rpgmaker_mv_mz`（`gamefont.css`/`game.css`）、双字体 `artemis_pfs`（独立 `.pfs.098` 覆盖包）以及 `bgi_native`（支持在面板直接选择系统字体如微软雅黑/黑体/宋体或自定义字体名写入补丁）。
- **老式 ADV 引擎免转区（免 LE）GBK 补丁**：对硬编码 Shift-JIS 的 Win32 老引擎（Studio Mebius、Lucifen、Eushully AGE/SYS4、TEATIME、BGI 原生等），回封时自动产出修补后的 `.exe` 到 `05_patch_output/`（字符集 `0x80/0x01→0x86`、CRT `setlocale`、`MultiByteToWideChar`/`WideCharToMultiByte` 代码页 `932→936`、中文字体与越界兜底、双字节/半角片假名范围判定放宽、窗口标题局部修补），无需 Locale Emulator 即可原生清晰显示简体中文；其中 `bgi_native` 已同时覆盖 **32 位（PE32）与 64 位（PE32+ x64 RIP-relative IAT）** 日版原生 BGI/Ethornell 引擎，现已支持**老版 BGI v1 无头字节码（含 `0x09` 选项指令）**、PE32 `g_default_codepage` 修补、UTF-8 2 字节检测收紧（`0xC2→0xE0`，消除 GBK 碰撞误判同时保留 3 字节日/中文路径）、`CreateFontW` 字宽 `cWidth` 清零防拉伸、`.rsrc` 对话框保护、`._bp` 全量 UI 标签/复合括号/等待光标原位汉化、`display／internal` 说话人拆分保护，以及基于 `ipl._bp` 倒序挂包的 **4 文件无损双版本共存方案**。
- **纯 Python Kirikiri2 / KrKrZ 支持（`kirikiri_xp3`）**：零依赖实现 XP3 v1/v2 双向读写与增量 `patch.xp3`（自动避让 `patch2.xp3`）打包，兼容引号感知 KAG/KAGEx `.ks` 解析与原编码/换行无损写回；遇加密包自动标识 `needs_krkrextract=True` 并提供 KrkrExtract 引导解包。
- **SoftDenchi 安全 SJIS 隧道 + UIF 目录级字体劫持**（`pjadv`）：针对带加密壳严禁改动主程序的 Shift-JIS 引擎，零第三方依赖纯 Python 生成 CP932 供体隧道字库 `.ttf` 与 `uif_config.json`，并自动随包复制 `assets/uif/winmm.dll`，不碰 `.exe`/`main.bin`、不装系统字体、不改注册表即可正文/LOG/选项全显示简体中文。
- **预览/全量双模式回封与安全部署回滚**（`core/deployer.py`）：支持**生成预览补丁**（仅回封已译文档快速验机）与**生成全量补丁**，KPI 实时标识补丁类型；部署前支持预演（Dry-run），自动备份至 `06_game_backup/`，面板支持**回滚上次**、**还原原版**（回到最初原始备份）以及历史备份列表**按任意快照单独回滚**，并**前后端双重保护最开始的原始备份与当前最新备份不可删除**。

### 2. 五步线性自动翻译与校对飞轮（`pipeline/` + `mcp_app/`）
右侧边栏工作台（Antigravity 原生极简风格）提供完整的 **5 步线性流水线**、**工作区游戏原名识别/手动改名**、**作品规范绑定工作区防呆**、**规范/API 拖拽排序**与**四角色统一模型口（2×2）**：
- **统一模型配置**：顶部集中指定 **领航模型（提炼 · 打样）**、**主力模型（数据库 · 剧情 · 小图）**、**校对挑刺（初校挑刺）**、**校对终审（复核 · 写入，独立角色过滤，可按性价比单独选点）**，停用节点在前端自动隐藏且后端硬拦截，下方 5 个步骤以只读模型胶囊实时联动。
- **4 档总并发动态分池**：支持 `2 / 6 / 10 / 16` 路总并发，后端自动按待翻池规模动态分配大剧情池与小碎片池路数，任一池清空后剩余并发 100% 立即支援另一池。

1. **Stage 0 — 提炼作品规范 & 方案 A 术语分流**：
   - 采用隔离配额抽样（数据库锚点 + 内置图鉴/档案 + 高对话密度剧情，带 ADV `speaker_name` 白名单与 H 场景整窗降权）；
   - 自动解析第四节三列 Markdown 表格（并兼容列表兜底）与人设标题译名，过滤零歧义同形噪点词（`src == dst`），按方案 A 自动分流至术语库，并自动绑定当前工作区防错用。
2. **Stage 1 — 数据库锁词与术语图谱**（`core/term_graph.py`）：
   - 优先翻译 `database/`（角色名/说话人 `speaker_name`、道具、技能、状态、菜单 UI 等），构建动态术语图谱，后续剧情批翻按切片 **1-hop 动态按需注入**，避免词表膨胀；
   - **数据库校对默认开启**：两段式数据库专项校对（第一层 0 Token 代码硬检：前缀/后缀守卫、NFKC 半角假名查漏、占位行跳过；第二层约 100 条大批量 LLM 硬伤挑刺 + 终审复核写回，自动刷新术语表与图谱），且**严格在数据库批量翻译完成后、长剧情正文启动前执行**，杜绝带着错误词库跑正文。
3. **Stage 2 — 领航标杆试翻**：
   - 抽取高密度代表性片段由领航模型试翻，支持在面板内预览与手动微调标杆，锁定整部作品的文风、人称与标点习惯。
4. **Stage 3 — 多泳道剧情飞轮**（`pipeline/flywheel.py`）：
   - 三层 KV Cache 友好架构（固定 Layer 0 规范 + 动态术语 + 纪元滚动记忆），按 `doc_id` 物理隔离 `story_state` 与纪元历史（本篇/FD/多路线互不串戏）；
   - **三池可折叠切片矩阵**（核心数据库 + 长剧情主池 + 小地图/短事件碎片池），实时 5 色状态方块与校对状态图例可视化，支持失败单块重翻、大图切片开关与断点续跑；
     - 长剧情主池支持顶部固定不换行三态互斥视图切换（`全部 | 分栏 | 单文件`，默认 `全部`），小地图碎片池同步支持 `全部 | 单文件`，配合右手热区单文件切换条（下拉框 + 连体 `‹ | ›` 翻页 + 进度/筛选）与 `scrollbar-gutter: stable` 滚动条对齐防折行；
     - 三池矩阵统一提供互斥三态筛选（`全部 | 异常 (N) | 手工 (M)`），切换工作区自动重置矩阵筛选态防串台。
   - **块内手工精修与全阶段防覆盖闭环**：
     - 块详情弹窗支持**行内单句微调**（双击译文或点击「编辑」，`Ctrl+Enter` 保存）与**外部 AI 双语对照导出/导入**（与领航标杆一致的 `原文：[#uid] / 译文：[#uid]` 格式，导入前自动 Diff 预览并校验缺失 UID 与控制符）；
     - 后台采用 UID 级 `manual_overrides` 锁定覆盖层，自动贯穿校对一审扫描、领航终审、断点续跑、重置校对与飞轮自动重试全流程防覆盖，保存即双写 `04_translated/`；
     - 单块重翻含手工修正时弹出三态确认（`保留 | 覆盖 | 取消`）；编辑弹窗禁用点击遮罩层与编辑态误按 `Esc` 关闭。
5. **Stage 4 — 双模型精校与硬伤护栏**（`pipeline/runner.py`）：
   - 支持**数据库校对**（默认开启，先于正文执行）与**正文校对**独立开关与单步重跑；挑刺模型 + 终审模型双阶段复核，精简校对提示词（正文仅注入人设口吻 + 动态术语 + 硬伤规则；数据库剥离文学润色并附跨条对照证据与字段类型）；
   - Python 回写校验闸门拦截控制符损坏、双 `【说话人】` 标签、多行中日混排/重复行、Markdown 链接幻觉、JSON 转义丢失、空转 `before==after` 与术语回退；支持无损回退与审计报告导出，全量自动化单测回归已扩充至 **166 项**。

---

## 二、已适配引擎速查与技术档案

> **完整技术档案、逐引擎适配思路、EXE 补丁细节、避坑总纲与新引擎扩展规范已独立沉淀至 [ENGINES.md](ENGINES.md)**；后续新增引擎请先查阅并同步更新该文档，避免重复踩坑。

| 类别 | 已注册适配器（按优先级） |
| :--- | :--- |
| **纯 Python 原生 ADV** | `bgi_bsi`（BGI/Ethornell Steam `._bsi`）、`bgi_native`（日版原生 BGI/Ethornell 32/64 位，含老版 BGI v1 无头脚本）、`kirikiri_xp3`（Kirikiri2/KrKrZ `.xp3`/`.ks`）、`eushully_sys4`（Eushully AGE/SYS4）、`miris_daf`（Studio Mebius DAF/SNR）、`tyrano_asar`（TyranoScript）、`lucifen_lpk`（Lucifen LPK1/SOB0）、`artemis_pfs`（Artemis Engine `pf8` `.pfs`/`.ast`）、`teatime_lovedeath`（TEATIME 3D ADV）、`pjadv`（PJADV / Pajamas Soft，含 SoftDenchi 安全 + SJIS 隧道 + UIF 自动打包） |
| **纯 Python 原生 RPG** | `rpgmaker_rgss3`（RPG Maker VX Ace）、`avarice_dungeon`（RPG Maker MV + `rr_cs.js` `.x` 表）、`rpgmaker_mv_mz`（RPG Maker MV/MZ）、`unity_assets`（Unity 静态资产直改：UnityFS / TextAsset / UGUI / Mono DLL `#US`）、`unity_xunity`（Unity XUnity） |
| **外置 CLI 桥接** | `msgtool`（Kirikiri/Artemis/CatSystem2/Majiro/WillPlus）、`vntextpatch`（RealLive/Siglus/AdvHD） |

### 在 Antigravity 中扩展新引擎（速览）
1. **只读侦察**：让 Agent 扫描目标目录、封包 Magic Header 与主程序 PE，确认引擎归属；
2. **逆向摸底**：在 `scratch/` 验证封包/脚本读写与控制符，核查 `.exe` 字符集/Locale/半角判定；
3. **实现与自检**：按 [ENGINES.md](ENGINES.md) 的 5 条硬规范新增适配器与往返单测，并在真实封包上自检；
4. **重连与预览试水**：重连 `antigravity-gameloc` MCP 服务，用面板「生成预览补丁」先做开篇实机验收。

---

## 三、目录结构速查

```text
antigravity-gameloc/
├── README.md                      # 项目概览、核心功能与常用命令
├── ENGINES.md                     # 已适配引擎详细技术档案、逆向思路与避坑总结
├── plugin.json                    # Antigravity 插件清单
├── mcp_config.json                # MCP App 服务端配置（antigravity-gameloc_gameloc）
├── scripts/run_python.cmd         # Windows Python 3 启动器
├── gameloc_cli.py                 # 独立 CLI 入口
├── core/                          # 引擎无关核心层（IR/工作区/控制符守卫/熔断器/术语图谱/部署回滚）
├── adapters/
│   ├── base.py & registry.py      # 适配器基类与自动路由注册表
│   ├── adv/                       # bgi_bsi / bgi_native / kirikiri_xp3 / eushully_sys4 / miris_daf / lucifen_lpk / artemis_pfs / teatime_lovedeath / pjadv / tyrano_asar / msgtool / vntextpatch
│   └── rpg/                       # rpgmaker_rgss (+ rgss3a / ruby_marshal) / avarice_dungeon / rpgmaker_mv_mz / unity_assets / unity_text
├── assets/uif/                    # 可选内置 32 位 UIF 代理 DLL（如 winmm.dll，供 pjadv 自动随补丁打包）
├── pipeline/                      # 模式 B 五步流水线（api_client / store / flywheel / runner）
├── mcp_app/                       # 零依赖 MCP Server + 单文件侧边栏工作台（panel.html）
├── skills/gameloc/SKILL.md        # Antigravity Skill 执行协议
└── tests/                         # 全量自动化往返与协议单元测试
```

---

## 四、CLI 常用命令与回归测试

```bash
# 查看已注册适配器与外置工具状态
scripts\run_python.cmd gameloc_cli.py tools

# 探测 / 提取 / 校验 / 回封 / 部署 / 回滚
scripts\run_python.cmd gameloc_cli.py detect "<game_dir>"
scripts\run_python.cmd gameloc_cli.py extract "<game_dir>" --workspace "<ws_dir>"
scripts\run_python.cmd gameloc_cli.py validate --workspace "<ws_dir>"
scripts\run_python.cmd gameloc_cli.py inject --workspace "<ws_dir>"
scripts\run_python.cmd gameloc_cli.py deploy --workspace "<ws_dir>" --dry-run
scripts\run_python.cmd gameloc_cli.py deploy --workspace "<ws_dir>"
scripts\run_python.cmd gameloc_cli.py rollback --workspace "<ws_dir>"

# 运行全量自动化单元测试
scripts\run_python.cmd -m unittest discover -s tests -v
```
