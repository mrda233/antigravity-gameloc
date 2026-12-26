# antigravity-gameloc — Phase 4 实施计划（双通道分层翻译 + 1-hop 连锁术语图谱）

更新日期：2026-12-25  
插件路径：`C:\Users\26966\.gemini\config\plugins\antigravity-gameloc`  
参考实机工作区：`E:\Game-test\Fall_in_Labyrinth_gameloc_ws`（RGSS3，370 文件，其中 `database/` 10 文件 / 3,932 条 / 约 25.2 万字符）

---

## 一、背景与要解决的核心问题

1. **领航提炼作品规范抽样失衡**：
   - 现状 `extract_work_style_guide` 按顺序最多取 4,500 字符，在大型 RPG 中全部配额被 `database/` 装备与技能描述吃光，`scripts/` 剧情对话 0 抽样，导致领航模型看不到角色自称、语尾与称谓关系。
2. **大型 RPG `database/` 必须 100% 全量翻译，且需要分层降本增效**：
   - `database/` 包含所有交互菜单、属性、状态、道具/技能说明，绝不能抽样漏翻；
   - 其中核心词名层（`Actors` / `Classes` / `System` / `MapInfos` 与各表 `[name]`）体量小但决定全作译名一致性，海量描述层（`[description]` / `[message1..4]`）占 80% 字数且依赖核心词名。
3. **剧情批翻需要「每块动态扫描 + 1-hop 连锁关联」**：
   - 主力模型在跑剧情块（或每一轮飞轮）时，不仅要把本块直接命中的数据库词条动态注入上下文，还要在触发词条 A（如道具/技能/任务物品）时，自动把 A 关联的词条 B（如合成材料、触发状态、关联地名）一并带入上下文，并在下一块重新匹配，不残留无关词条。

---

## 二、具体实施步骤（按顺序落地）

### Step 1：双配额智能抽样 + 实机导出预览提示词（`pipeline/runner.py`）
- 改造 `extract_work_style_guide`，将发给领航模型的抽样上下文拆为**两块互不挤占的独立配额**：
  1. **设定锚点配额（`database`，上限约 3,500~4,000 字）**：
     - 优先收录 `Actors`（角色名/昵称/简介）、`Classes`、`System`（核心菜单/属性/货币）以及 `MapInfos`/`Items`/`Skills`/`Enemies` 的纯 **`[name]` 短词表**，跳过冗长 `[description]` 数值说明。
  2. **剧情对话配额（`scripts`，独立上限约 5,500~7,000 字）**：
     - 按**对话密度评分**智能筛选（优先含说话人标签、高频引号 `「」` / `『』`、多角色互动的 `CommonEvents` 与主线地图），覆盖多角色出场片段。
- 完成后，用 `E:\Game-test\Fall_in_Labyrinth_gameloc_ws` 重新导出 `extract_guide_prompt_preview.md`（零 API 扣费），交由用户与翻译 AI 审阅并按反馈微调前置提示词模板。

### Step 2：构建轻量级 1-hop 连锁术语图谱（新增 `core/term_graph.py`）
- 纯 Python 3 零依赖实现，在 `database/` 提取或译完锁死术语表后自动生成 `02_extracted/term_graph.json`：
  - **节点**：`glossary.json` 中的数据库核心词条（`Actors` / `Items` / `Weapons` / `Armors` / `Skills` / `States` / `Classes` / `Enemies` / `MapInfos` 的 `[name]`）。
  - **建边规则**：扫描每个数据库实体自身的 `[description]`、`[message1..4]`、`[note]` 等文本字段，若词条 A 的说明中出现词条 B 的原名，则建立有向/关联边 `A -> B`。
  - **3 条防爆上下文护栏**：
    1. **严格 1 跳（`max_hops = 1`）**：触发 A 时只带出直接关联的 B，不做无限传递递归；
    2. **长度与泛词过滤**：仅长度 `>= 2` 字符的专名参与建边与连锁触发，屏蔽单字和通用高频词（如 `HP`/`MP`/`SP`/`LV`/`G` 等）；
    3. **单块硬配额上限**：直接命中最多 `40` 条 + 连锁展开最多 `20` 条（总计 `<= 60` 条），按词长降序优先。
  - 提供查询接口 `match_terms_with_chain(text, glossary, graph, max_direct=40, max_chained=20)`，输出带来源标注的术语列表（例如 `- 秘银矿石 => 秘银矿石（连锁自：圣剑）`）。

### Step 3：`database` 全量分层调度 + 剧情动态连锁注入（`pipeline/runner.py`）
- **`database/` 100% 全量翻译分层**：
  - **核心词名层**：`Actors` / `Classes` / `System` / `MapInfos` 或小体量核心词表由**领航模型**优先翻译，立刻刷新锁死 `glossary.json` 并重建 `term_graph.json`；
  - **海量描述与交互层**：`Skills` / `Items` / `Armors` / `Weapons` / `Enemies` / `States` 中的大批量条目（含全部 `[description]` / `[message]`）带着已锁死的核心术语表 + 作品规范，由**主力模型**按块（支持 1~4 路并发）100% 全量翻译并强制过控制符守卫。
- **`scripts/` 动态 1-hop 连锁注入**：
  - 主力模型翻译每个剧情块（以及每一轮飞轮）前，调用 `match_terms_with_chain` 动态匹配当前块原文，仅注入本块直接命中 + 1-hop 连锁词条，下一块重新扫描；
  - 保留既有防呆机制：领航试翻标杆后默认暂停等待人工批准（`direct_through=False`），批准后各并发路均装载「全局+作品规范 + 领航标杆 + 动态连锁术语」，译后支持「主力挑刺 → 领航带上下文审阅 → 校验写入」。

### Step 4：自动化测试与实机验证（`tests/test_phase4.py` + 回归）
- 覆盖以下验证项：
  1. 双配额抽样测试：在 `Fall_in_Labyrinth`（只读）或大型仿真 RPG 上验证 `database` 与 `scripts` 配额严格隔离，剧情对白必然被抽中；
  2. `term_graph` 建图与 1-hop 连锁测试：模拟「道具 A 说明提到道具 B，道具 B 说明提到道具 C」，验证剧情提到 A 时准确带出 A + B，且绝不递归带出 C，同时过滤单字噪音并遵守 40+20 上限；
  3. 端到端模式 B 测试：`database` 全量翻译 → 自动重建 `glossary.json` & `term_graph.json` → `scripts` 剧情块 Prompt 中验证包含连锁词条标注 → 0 错误回封；
  4. 全量回归测试（Phase 1 ~ Phase 4）与 MCP Server 热刷新。

---

## 三、约束红线（跨压缩必守）
- 原始游戏目录（`E:\...`）严格只读；
- `core/`、`adapters/`、`pipeline/`、`gameloc_cli.py` 保持纯 Python 3 零第三方依赖；
- 绝不修改 `antigravity-translate-helper` 任何文件。
