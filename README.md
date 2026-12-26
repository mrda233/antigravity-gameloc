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
- **回封前硬校验熔断器**（`core/validator.py` + `core/token_guard.py`）：回封前自动检查缺文件、漏锚点、重复/未知锚点、空译文、控制符计数（`adv` / `rpg` / `unity` 三套规则）与目标编码兼容性，任一硬错误即熔断拦截写盘。
- **RPG 专属中文字体注入**：仅对 `engine_family == "rpg"` 生效，默认注入**思源黑体（`Noto Sans SC`）**，支持在工作台独立勾选/单独注入；自动定位 `Main` 脚本前插入（避免尾部空脚本槽导致补丁失效），并拦截常见日文字体回退。
- **老式 ADV 引擎免转区（免 LE）GBK 补丁**：对硬编码 `SHIFTJIS_CHARSET (0x80)` 的 Win32 老引擎（如 Studio Mebius、Lucifen），回封时自动产出修补后的 `.exe` 到 `05_patch_output/`（改字符集 `0x80→0x86`、替换中文字体、修补硬编码 CP932 UI 字符串及 Shift-JIS 双字节首字节范围判定 `0x81..0x9F || 0xE0..0xFC → 0x81..0xFE`），无需 Locale Emulator 即可原生清晰显示简体中文。
- **安全部署与一键回滚**（`core/deployer.py`）：支持预演部署（Dry-run）、自动备份覆盖目标到 `06_game_backup/` 以及随时一键无损回滚。

### 2. 五步线性自动翻译与校对飞轮（`pipeline/` + `mcp_app/`）
右侧边栏工作台提供完整的 **5 步线性流水线**与**分阶段模型路由**（每步可独立选择模型及思考等级 `[low]`/`[medium]`/`[high]`）：

1. **Stage 0 — 提炼作品规范 & 方案 A 术语分流**：
   - 采用隔离配额抽样（数据库锚点 + 内置图鉴/档案 + 高对话密度剧情，带 ADV `speaker_name` 白名单与 H 场景整窗降权）；
   - 自动解析第四节三列 Markdown 表格（并兼容列表兜底）与人设标题译名，过滤零歧义同形噪点词（`src == dst`），按方案 A 自动分流至术语库。
2. **Stage 1 — 数据库锁词与术语图谱**（`core/term_graph.py`）：
   - 优先翻译 `database/`（角色名、道具、技能、状态、菜单 UI 等），构建动态术语图谱，后续剧情批翻按切片 **1-hop 动态按需注入**，避免词表膨胀。
3. **Stage 2 — 领航标杆试翻**：
   - 抽取高密度代表性片段由领航模型试翻，支持在面板内预览与手动微调标杆，锁定整部作品的文风、人称与标点习惯。
4. **Stage 3 — 多泳道剧情飞轮**（`pipeline/flywheel.py`）：
   - 三层 KV Cache 友好架构（固定 Layer 0 规范 + 动态术语 + 纪元滚动记忆），按 `doc_id` 物理隔离 `story_state` 与纪元历史（本篇/FD/多路线互不串戏）；
   - **双池切片矩阵**（长剧情主池 + 小地图/短事件碎片池），实时 5 色状态方块可视化，支持失败单块重翻与断点续跑。
5. **Stage 4 — 双模型精校与硬伤护栏**（`pipeline/runner.py`）：
   - 挑错模型 + 复审模型双阶段校对，精简校对提示词（仅注入人设口吻 + 动态术语 + 硬伤规则，杜绝过度润色）；
   - Python 回写校验闸门拦截控制符损坏、双写说话人、JSON 转义丢失、空转 `before==after` 与术语回退；支持无损回退与审计报告导出。

---

## 二、已适配引擎清单

### 纯 Python 原生适配器（零外置依赖，开箱即用）

| Priority | 适配器名 | 引擎族 | 支持格式与特性 | 实机验证代表作 |
| :---: | :--- | :---: | :--- | :--- |
| `10` | `bgi_bsi` | `adv` | BGI / Ethornell 字节码、Steam `._bsi`、`BURIKO ARC20` + `DSC 1.00`，支持 `--merge-h` 与 `.arc` 回封 | 《巧克甜恋2》（Amairo Chocolate 2） |
| `15` | `rpgmaker_rgss3` | `rpg` | RPG Maker VX Ace（`Game.rgss3a` 解包 + Ruby Marshal 4.8 无损读写 `.rvdata2`）、`Scripts_UI` 通用菜单/战斗文本、图鉴注释与变量脚本扩展提取、思源黑体字体注入 | 《Fall in Labyrinth》《风巢之门》 |
| `18` | `miris_daf` | `adv` | Studio Mebius `DAF\x1a` + `SNR\x1a`（双层 XOR + MSB CRC-32 + zlib）、多封包本篇/FD 隔离、说话人去重、跳转重定位、`exe` 免 LE GBK 补丁 | 《月陽炎 DVD Edition》（本篇 + FD） |
| `18` | `tyrano_asar` | `adv` | TyranoScript（Electron `resources/app.asar` 流式重打包 + 散落 `.ks`） | 《CompanyTrip》 |
| `19` | `lucifen_lpk` | `adv` | Lucifen `LPK1`（Trie + LZSS + 双层内容加密）+ `SOB0` 重定位表无损追加回封、说话人/语音/控制标签剥离还原、`exe` 字符集 + 75 处 Shift-JIS 首字节判定 GBK 补丁 | 《SHUFFLE！Essence＋》 |
| `20` | `rpgmaker_mv_mz` | `rpg` | RPG Maker MV (`www/data/*.json`) / MZ (`data/*.json`)，含 MZ 101 说话人与 401 多行重排 | MV / MZ 标准工程 |
| `30` | `unity_xunity` | `rpg` | Unity (IL2CPP / Mono) + `XUnity.AutoTranslator` 映射表双向读写 | Unity XUnity 工程 |

### 外置 CLI 桥接适配器（按需放入 `bin/<family>/` 或系统 `PATH`）

| Priority | 适配器名 | 引擎族 | 所需工具 | 覆盖引擎 |
| :---: | :--- | :---: | :--- | :--- |
| `50` | `msgtool` | `adv` | `bin/adv/msg-tool.exe` | Kirikiri / Artemis / CatSystem2 / Majiro / WillPlus |
| `80` | `vntextpatch` | `adv` | `bin/adv/VNTextPatch.exe` | RealLive (`SEEN.TXT`) / Siglus (`Scene.pck`) / AdvHD (`.ws2`) |

---

## 三、在 Antigravity（反重力）中扩展新引擎支持

遇到尚未适配的新游戏引擎时，**不需要手写底层解析器**——可以直接在 Antigravity 中按以下标准流程驱动 Agent 完成逆向与接入：

### 1. 给 Antigravity 的标准协作流程（4 步法）

1. **只读侦察与引擎定性**
   - 直接发给 Antigravity：
     > `帮我看下 E:\Galgame\<游戏目录>，识别一下是什么引擎、封包和脚本格式，能不能捞到文本，先别动代码。`
   - Agent 会以只读方式扫描目录结构、封包 Magic Header 与主程序 PE 字符串，确认是否已被现有适配器覆盖、或属于可逆向的新引擎。
2. **逆向验证与全量摸底**
   - 确认目标后回复 `开始解析`：
   - Agent 会在临时 `scratch/` 中编写只读探针脚本，逆向封包加密/压缩算法、脚本字节码或字符串表结构、控制符清单，并统计全量文本条目与说话人数量；同时检查主程序 `.exe` 的字体、字符集（`SHIFTJIS_CHARSET 0x80`）与双字节范围判定。
3. **实现适配器 + 双向单测 + 真机端到端自检**
   - 确认可行后回复 `开始实现适配器`：
   - Agent 会按本仓规范创建纯 Python 适配器（`adapters/<adv|rpg>/<engine>.py`），注册进 `adapters/registry.py`，补充 `tests/test_<engine>_roundtrip.py`，并用临时工作区对真实游戏封包跑通「探测 → 提取 → 模拟译文回封 → 反解析校验」。
4. **重连 MCP 服务 + 最小实机试水**
   - **重要**：修改 Python 适配器或服务端代码后，需在 Antigravity 插件/MCP 管理中**重启/重连 `antigravity-gameloc` MCP 服务**，侧边栏面板才会加载新适配器。
   - 建议先翻译开篇几句并部署测试，确认游戏内中文显示、换行、存档与 UI 正常后，再全量开跑。

### 2. 适配器开发硬规范（供 Agent 与开发者遵循）

新增任意 ADV / RPG 引擎只需 **5 步**，**严禁改动 `core/` 破坏跨引擎契约**：

1. **文件位置与基类**：新建 `adapters/adv/<engine>.py` 或 `adapters/rpg/<engine>.py`，继承 `adapters.base.GameAdapter`。
2. **元信息声明**：设置唯一的 `name`、`family`（`"adv"` / `"rpg"`）和 `priority`（纯 Python 原生 `10~40`，外置 CLI `50~90`）。
3. **轻量探测 `detect(game_dir)`**：只读检查目录特征与文件头 Magic（禁止在探测阶段读入数百 MB 音视频包），命中返回 `DetectionResult`。
4. **提取 `extract(game_dir, workspace, options)`**：
   - 调用 `workspace.ensure_layout()`，将待修改的原始封包/脚本只读备份至 `workspace.unpacked_dir`；
   - 按 `doc_kind`（`"database"` / `"script"`）构建 `DocumentIR`：ADV 建议将去重说话人放入 `doc_id="db_names"`（`field_name="speaker_name"`），将数百个零散脚本按路线/章节合理合并为 15~30 份文档（利于 Stage 3 飞轮与纪元缓存）；
   - 每条 `TextUnit` 在 `meta` 中记录精确回写坐标，并通过 `extract_critical_tokens(..., profile=...)` 提取控制符；
   - 依次保存 `workspace.save_document_map(doc)`、写入 `workspace.to_translate_path(doc)`（使用 `format_anchored_text(doc)`）、更新 `manifest.json`（`new_state="extracted"`）。
5. **回封 `inject(workspace, translated_docs, options)` 与注册**：
   - 首行必须调用 `workspace.assert_adapter_locked(self.name)`；
   - 从 `workspace.unpacked_dir` 读取干净原件回填译文，写出至 `workspace.patch_output_dir` 并**立即执行一次反解析自检**；
   - 在 `adapters/registry.py` 的 `create_default_registry()` 中注册，并在 `tests/` 补充双向往返单元测试。

### 3. 常见新引擎逆向与中文显示避坑清单

- **无损回封优先选「指针表末尾追加」或「跳转重定位」**：
  - 若脚本带字符串指针重定位表（如 Lucifen `SOB0`），优先将新译文追加到数据区末尾并改写指针表，零字节码改动、支持任意长度译文；
  - 若脚本为内联变长指令流（如 Studio Mebius `SNR`），必须在重建记录后同步重定位所有跳转指令的目标偏移。
- **GBK 编码必须全量统一，禁止同形词回退 CP932**：
  - 一旦主程序打上 `GB2312_CHARSET (0x86)` 补丁，**所有写回文本（包括与日文原串完全相同的短句如 `……！`、`悠志郎`）都必须统一按 GBK 编码**，否则同形词会被渲染成乱码。
- **老引擎双字节首字节判定检查**：
  - 不少 2000~2010 年代日文引擎会在代码段硬编码 `(c >= 0x81 && c <= 0x9F) || (c >= 0xE0 && c <= 0xFC)` 判断双字节字符；若仅改 `CreateFontA` 字符集而不将其放宽至 `0x81..0xFE`，GBK 中落在 `0xA1..0xDF` 的大量常用汉字会被截断错位。
- **原版打包器多版本密钥**：
  - 同一引擎不同作品（或本篇 vs FD）可能使用不同 XOR 密钥或文件名派生种子，务必从目标游戏的 `.exe` 反汇编核实后再接入。

---

## 四、目录结构速查

```text
antigravity-gameloc/
├── README.md                      # 本文档（功能全景、适配清单与新引擎扩展指南）
├── plugin.json                    # Antigravity 插件清单
├── mcp_config.json                # MCP App 服务端配置（antigravity-gameloc_gameloc）
├── scripts/run_python.cmd         # Windows Python 3 启动器
├── gameloc_cli.py                 # 独立 CLI 入口
├── core/                          # 引擎无关核心层（IR/工作区/控制符守卫/熔断器/术语图谱/部署回滚）
├── adapters/
│   ├── base.py & registry.py      # 适配器基类与自动路由注册表
│   ├── adv/                       # bgi_bsi / miris_daf / lucifen_lpk / tyrano_asar / msgtool / vntextpatch
│   └── rpg/                       # rpgmaker_rgss (+ rgss3a / ruby_marshal) / rpgmaker_mv_mz / unity_text
├── pipeline/                      # 模式 B 五步流水线（api_client / store / flywheel / runner）
├── mcp_app/                       # 零依赖 MCP Server + 单文件侧边栏工作台（panel.html）
├── skills/gameloc/SKILL.md        # Antigravity Skill 执行协议
└── tests/                         # 全量自动化往返与协议单元测试
```

---

## 五、CLI 常用命令与回归测试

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
