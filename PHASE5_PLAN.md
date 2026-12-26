# antigravity-gameloc — Phase 5 实施计划（多泳道 KV 缓存飞轮 + 严格连续段无损续翻）

更新日期：2026-12-25  
插件路径：`C:\Users\26966\.gemini\config\plugins\antigravity-gameloc`  
参考实机工作区：`E:\Game-test\Fall_in_Labyrinth_gameloc_ws`（RGSS3，370 文件：`database/` 10 文件 / 3,932 条；`scripts/` 360 文件 / 77.2 万字，其中 `CommonEvents` 占 38.4 万字 / 236 块，257 张地图 `< 1,000` 字）

---

## 一、已完成基线（Phase 1 ~ Phase 4.5）

- Phase 1~4 全量落地并通过回归：多引擎提取/回封、`core/deployer.py` 备份回滚、5-Tab 弹窗 UI、`antigravity-translate-helper` 只读迁移（含全局 52 条 + 作品词库）、`50/100/200` 分页词库与 RPG 工作区数据库单行编辑/批量覆盖、双配额提炼规范 + 方案 A 精准分流 + 领航原始文本留档（`lead_guide_raw.md` + 查看弹窗）、`core/term_graph.py` 1-hop 连锁术语图谱、领航提炼状态胶囊与批量翻译进度条。
- 实机测得待解决的核心瓶颈：
  1. **Stage 1 领航数据库切块偏碎且未跳过已锁条目**：18,333 字核心词名被切成 39 块，且方案 A 已锁定的 167 条 / 220 处条目会被重复发给领航；
  2. **Stage 2 领航标杆抽样 Bug**：当前直接取 `script_docs[0].units[:12]`，在《迷宫物语》里抽到的是 `CommonEvents` 开头 `<PICEX>` 状态界面代码而非剧情对话；
  3. **Stage 3A/3B 为单块无状态调用**：未利用多轮 `messages` 前缀 KV Cache，190 张 `<300` 字小地图每次都要冷启动带 4,500 tok 头部，长剧情跨块缺乏上下文连贯性；
  4. **续翻粒度停留在整文件级**：`CommonEvents`（236 块）中途断线/暂停会重跑已完成块。

---

## 二、核心架构设计（本轮只做后端核心逻辑，前端切片矩阵留 Phase 5.5）

### 1. 三层 KV 缓存前缀架构（支持多线程分叉命中）
- **Layer 0：全局静态共享前缀（全任务、全泳道、全纪元一字不改）**
  - `system`：锚点/控制符硬规则 + 术语唯一权威铁律 + 精简后的全局规范 & 作品规范（已剥离冗余静态双语大表）。
  - `user` + `assistant`（1 组 few-shot）：Stage 2 高对话密度精选的**领航标杆原文 + 标杆译文**。
- **单路预热 → 并发分叉（Warmup-then-Fork）**
  - 当 `concurrency > 1` 时，由 **Lane 1 先发送第 1 块请求**，待首块返回（Upstream 完成 `Layer 0` KV Cache 写入）瞬间触发 `warmup_event`，再放行 Lane 2~N 并行起跑，让所有并发泳道从第 1 轮就能分叉命中同一份 `Layer 0` 前缀缓存。
- **Layer 1：纪元头部（Epoch Header — 纪元级一次预扫，本纪元内冻结不动）**
  - 每个纪元启动前，合并该纪元内已切好的全部块原文，运行 **一次** `match_terms_with_chain()`（纪元上限放宽至 `max_direct=80, max_chained=35`，总计 `<= 115` 条），将结果写入本纪元 `[user 1]` 顶部；
  - 若为非首纪元或非首泳道，在 `[user 1]` 一并附带**时间线剧情记忆（`story_state`）**与**前一块末尾 5 行冷启动接缝上文**。
- **Layer 2：纪元纯追加滚动（Epoch Turns 2..K）**
  - 本纪元后续块只向 `messages` 末尾纯追加 `[user k]`（仅待译正文，不再重复塞词表）和 `[asst k]`，绝不修改任何历史轮次，最大化吃满 Prefix Cache；
  - 达到纪元上限后封箱：长剧情执行 **fail-open 轻量级剧情总结**（失败时自动回退为仅携带末尾 5~8 行，绝不卡死主流程），清空 `epoch_history`，对下一纪元重新预扫一遍 1-hop 词表。

### 2. 防上下文错位铁律（多线程断线 / 暂停 / 留空洞 / 改并发数重启）
1. **严格连续段切分（Contiguous-Run Invariant）**：
   - 任何启动或续翻前，扫描全部未完成切片（`pending` / `abnormal`），**严格按 `doc_id` 分组并按 `chunk_index` 连续性切段**——只要出现 `chunk_index != prev + 1`，立刻强制拆成新的独立连续段。
   - 空洞切片（如 `#15` 失败而 `#1..#14`、`#16..#20` 已完成）单独作为 1 块独立小段补翻，**绝不**与 `#21` 拼入同一飞轮；重启时即便用户修改了 `concurrency`（如 4 路改 2 路），也严格按连续段分配泳道，绝不跨段跳接。
2. **纪元内遇错即封箱**：
   - 块 `k` 经重试与双向路由兜底后仍失败时，**绝不**将未译/失败块塞入 `epoch_history`，也**绝不**跳过 `k` 让 `k-1` 直接接 `k+1`；立刻封箱当前纪元，块 `k+1` 开启新纪元并取块 `k` 原文末尾 5 行作为冷启动接缝。
3. **时间线锚定 `story_state`（防剧透 / 防串台）**：
   - 每份剧情记忆绑定 `(doc_id, up_to_chunk_index)`；任意连续段从 `start_idx` 启动时，只读取满足 `up_to_chunk_index < start_idx` 的最近一份 `story_state`，并取紧邻前块 `start_idx - 1` 的末尾 5 行（已译优先，未译回退原文）。
4. **平滑协作暂停（`pause_event`）**：
   - 支持传入 `threading.Event` 暂停信号；各并发泳道完成手中正在请求的当前块、原子落盘断点后安全退出。

### 3. 切片矩阵就绪的断点 Schema（`02_extracted/flywheel_checkpoint.json`）
提前按未来 Phase 5.5 前端「切片矩阵 UI」（类似翻译助手 5 色方阵）的直接消费格式设计并原子落盘：
```json
{
  "schema_version": "1.0",
  "pilot_chunk_key": "script_Map005#0001",
  "chunks": {
    "script_CommonEvents#0001": {
      "chunk_key": "script_CommonEvents#0001",
      "doc_id": "script_CommonEvents",
      "doc_kind": "script",
      "chunk_index": 1,
      "chunk_total": 236,
      "status": "pending | running | done | pilot | abnormal",
      "lane_id": 1,
      "epoch_id": 1,
      "uids": ["0001", "0002"],
      "char_count": 2480,
      "model": "",
      "error": "",
      "translations": {},
      "updated_at": ""
    }
  },
  "story_states": [
    {
      "doc_id": "script_CommonEvents",
      "up_to_chunk_index": 10,
      "summary": "...",
      "updated_at": ""
    }
  ]
}
```

### 4. 按文本类型分层的纪元策略
- **Stage 1（领航核心数据库）**：跳过已在 `db_core_translated.json` 中锁定的条目；纯 `[name]` 短词表密排（`3,600` 字/块，降低每条固定冗余估算），走短飞轮（约 `12,000` 字换片），把《迷宫物语》Stage 1 从 39 次压到约 10~14 次。
- **Stage 2（领航标杆精选）**：复用对话密度评分筛出 Top-2 真正的多角色对话候选块（彻底避开 `<PICEX>` 界面代码），领航试翻过校验即锁定（第 1 块失败自动顺延第 2 块），并记录 `pilot_chunk_key`。
- **Stage 3A（主力数据库剩余描述全量）**：短飞轮（约 `12,000` 字 / 5 块换片）+ 纪元级 1-hop 预扫 + 预热分叉并发，不做剧情总结。
- **Stage 3B（主力剧情全量）**：
  - **大文件（`CommonEvents` / 大地图 / Galgame 路线）**：按约 `24,000` 字或 `8` 块一个纪元，支持单个巨型文件跨泳道并发（严格连续段 + 冷启动接缝 + fail-open 剧情记忆）；
  - **零碎小地图（`< 1,000` 字，如《迷宫物语》257 张）**：同一泳道内多张小地图共享一个 KV 缓存纪元（满 `16,000` 字换片重扫词表），每轮开头标 `【场景切换：MapXXX】`，译完立刻独立写入各自 `04_translated/scripts/MapXXX.txt`，不合并文件、不影响回封。
- **双向异常路由与退避重试**：
  - 网络/超时指数退避重试（`1s / 2s / 4s`）；
  - 主力校验失败 → 重试修正 → 路由 **领航兜底**；
  - 领航疑似拒答（H-Scene 审查拦截）→ 反向路由 **主力模型** 接手。

---

## 三、具体实施步骤（按顺序落地）

### Step 1：升级 `pipeline/api_client.py`
- 新增 `ChatFn = Callable[[List[Dict[str, str]]], str]` 多轮对话回调类型与 `make_api_chat_client(cfg: ApiConfig) -> ChatFn`（复用同一套零依赖 `urllib` + 指数退避重试 `1s / 2s / 4s`）。
- 提供适配封装 `wrap_translator_as_chat_fn(translator_fn: TranslatorFn) -> ChatFn`，保证单测和旧版双参 `TranslatorFn` 100% 无缝兼容。
- 新增轻量拒答检测 `is_likely_refusal(text: str) -> bool`（用于领航/主力双向路由）。

### Step 2：新增 `pipeline/flywheel.py`
- 实现完整多泳道 KV 缓存飞轮引擎：
  - `FlywheelCheckpoint`：线程安全原子读写 `02_extracted/flywheel_checkpoint.json`（含 `chunks` 状态、`translations` 持久缓存、`story_states` 时间线与 `pilot_chunk_key`）。
  - `split_contiguous_runs(pending_chunks)`：严格按 `(doc_id, chunk_index)` 切分连续段，保证断线/暂停/留空洞/改并发数重启绝不跨块错位。
  - `build_epoch_batches(...)`：大文件按 `epoch_max_chars` / `epoch_max_chunks` 切纪元；零碎小地图支持共享 KV 纪元打包（独立落盘）。
  - `FlywheelExecutor`：
    - Layer 0 固定静态前缀 + 单路 `warmup_event` 预热分叉；
    - 纪元头部一次 `match_terms_with_chain(..., max_direct=80, max_chained=35)` 预扫；
    - 纪元内遇错即封箱 + 冷启动前块尾 5 行接缝 + 时间线 `story_state` 严格 `< start_idx` 检索；
    - fail-open 纪元总结 + 双向异常路由（校验失败主→领、拒答领→主）+ 协作暂停 `pause_event`。

### Step 3：接入 `pipeline/runner.py`
- Stage 1 领航数据库：跳过 `db_core_translated.json` 已锁条目 + 纯 `[name]` 密排切块 + 走短飞轮执行。
- Stage 2 领航标杆：改为高对话密度评分精选 Top-2 候选块（避开 `<PICEX>` 界面代码），第 1 块失败顺延第 2 块，写入 `pilot_exemplar.json` 与 `pilot_chunk_key`。
- Stage 3A & Stage 3B：全面接入 `FlywheelExecutor`（支持传入 `pause_event`、`chat_fn` / `lead_chat_fn`，同时保持 `run_mode_b` 既有所有参数与防呆暂停语义 100% 向后兼容）。

### Step 4：新增 `tests/test_phase5_flywheel.py` 并全量回归
- 覆盖 6 项核心测试：
  1. **单路预热分叉 & KV 前缀锁定测试**：验证并发 3 路时 Lane 1 首块完成后才放行 Lane 2/3，且所有泳道 `Layer 0`（`system` + 标杆 few-shot）逐字一致、纪元内历史只追加不改写；
  2. **纪元级一次 1-hop 预扫测试**：验证 1 个纪元 4 块只在 Turn 1 注入 1 次预扫词表（含 1-hop 连锁），Turn 2~4 不重复塞词表；换纪元后重扫出清旧词；
  3. **断线/暂停 + 留空洞 + 改并发数重启防错位测试**：模拟 4 路跑大文件，中途 `#3` 失败留空洞并在半程触发 `pause_event`，随后以 `concurrency=2` 重启，验证 `#3` 独立补洞、`#5..` 严格连续续跑、绝不跨块拼接，且 `#3` 拿到的 `story_state` 严格 `< 3`（无剧透）；
  4. **Stage 2 高对话密度标杆精选测试**：模拟首份脚本前 20 条全为 `<PICEX>` UI 代码、另一地图为真实角色对话，验证标杆精准跳过 UI 代码选中真实对话；
  5. **Stage 1 跳过已锁核心词名 + 双向异常路由测试**：验证已锁条目不重发领航，主力校验失败路由领航兜底、领航拒答路由主力接手；
  6. **全量回归**：`test_phase1_roundtrip` + `test_phase2` + `test_phase3` + `test_phase4` + `test_phase5_flywheel` 全部通过。

---

## 四、后续规划（Phase 5.5，本轮暂不开发）
- 在 `mcp_app/panel.html` 新增「切片矩阵」视图（按文件切换下拉、5 色方阵：`待翻 / 翻译中 / 已完成 / 标杆 / 异常`、`仅看异常` 筛选、暂停/继续按钮、点格查看/单块重翻、标杆预览与微调），直接消费 Phase 5 已落盘的 `flywheel_checkpoint.json`。

---

## 五、约束红线（跨压缩必守）
- 原始游戏目录（`E:\...`）严格只读；
- `core/`、`adapters/`、`pipeline/`、`gameloc_cli.py` 保持纯 Python 3 零第三方依赖；
- 绝不修改 `antigravity-translate-helper` 任何文件。
