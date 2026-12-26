# Phase 5.7 Plan — Stage 1 分波并发 + Stage 3B 双池动态支援飞轮

> **背景**：《迷宫物语》实机验证显示，全量共 21 块核心数据库 + 50 块数据库描述 + 1,057 块剧情脚本（655 个独立纪元，其中 ~450 块为 `<300` 字小地图/短公共事件）。单线 Stage 1 需 ~13 分钟、4 路静态分桶 Stage 3B 存在长尾拖慢与碎片混排问题。本轮聚焦**分波并发加速**与**双池动态支援（Work-Stealing）**，在不破坏 KV 缓存命中率、术语拓扑与上下文隔离的前提下，将全流程吞吐提升 2~2.5 倍。
> **约束不变**：零第三方依赖（纯 Python 3 stdlib）、单向依赖隔离、不改动 `antigravity-translate-helper`、原游戏目录只读、模型可见 MCP 工具仍严格只有 `open_gameloc_panel` 与 `gameloc_run`。

---

## 一、Stage 1 核心数据库分波并发（`pipeline/runner.py`）

按 RPG 数据库真实依赖拓扑拆为 **3 波次**，替代全串行 10 表循环（已预注册全部 Stage 1 切片，进度条全程平滑）：

1. **Wave 1（严格单线 · 基础实体底座）**：`actors → classes → system → mapinfos`
   - 保持单线串行滚雪球吸词，锁死全作人名、职业、系统属性与地名词根。
   - Wave 1 结束后统一刷新 `glossary_pairs`。
2. **Wave 2（多线并发 · 战斗词根层）**：`skills || states || enemies`
   - 3 张表互不阻塞，按表级分泳道并发执行（并发上限 `min(lead_concurrency, 3)`，每张表内部仍走连续短飞轮吃 KV 缓存，共享 Layer 0 预热分叉）。
   - Wave 2 全部完成后，线程安全合并吸词并刷新 `glossary_pairs`。
3. **Wave 3（多线并发 · 装备与聚合层）**：
   - **Wave 3A（并发 2 路）**：`weapons || armors`（武器与防具无交叉，并行跑完并吸词）；
   - **Wave 3B（收尾）**：`items`（吃满前 9 张表的技能/敌人/换装防具词根后收尾，支持多块并发）。
4. **平滑暂停与断点**：任意波次收到 `pause_event` 均等待当前请求块原子落盘后安全退出，续翻时按 `db_core_translated.json` 与 `flywheel_checkpoint.json` 无缝续接。

---

## 二、Stage 3B 双池动态支援飞轮（`pipeline/flywheel.py` & `pipeline/runner.py`）

将当前 `_assign_batches_to_lanes()` 静态预分桶升级为**双队列按完整纪元动态抢单（Work-Stealing）**：

### 1. 并发分档配额（总并发严格 ≤ 10，稳妥不撞 API 墙）

| 用户档位 (`concurrency`) | 大剧情池泳道 (`L`) | 小碎片池泳道 (`S`) | 总并发 (`L + S`) |
| :---: | :---: | :---: | :---: |
| **1 档** | 1 | 1 | **2 路**（单线场景亦兼容 `small=0`） |
| **2 档** | 2 | 1 | **3 路** |
| **4 档** | 4 | 2 | **6 路** |
| **8 档** | 8 | 2 | **10 路** |

- `MAX_CONCURRENCY` 上限调整为 `8`（代表大池路数；小池自动按 `1 if L <= 2 else 2` 配套，总泳道数封顶 `10`）。

### 2. 双队列动态支援（Work-Stealing）调度规则

- **两套线程安全队列**（元素均为完整、未领取的原子 `EpochBatch`）：
  - `large_queue`：长剧情 / 多块公共事件 / 中大地图纪元（`not batch.is_tiny_shared`）；
  - `small_queue`：小地图区域共享纪元 & 短公共事件共享纪元（`batch.is_tiny_shared`）。
- **泳道拾取与自动支援**：
  - **大池泳道（`1..L`）**：循环优先从 `large_queue` 取下一个空纪元；若 `large_queue` 为空，自动从 `small_queue` 取空纪元支援；双队列皆空则安全退出。
  - **小池泳道（`L+1..L+S`）**：循环优先从 `small_queue` 取下一个空纪元；若 `small_queue` 先扫空，自动从 `large_queue` 取一个全新大剧情纪元支援；双队列皆空则安全退出。
- **三大护栏不变**：
  1. **纪元原子性**：已领取正在运行的纪元绝不被其他泳道拆分，保障单纪元内 KV Cache 连续命中、接缝衔接与 `story_state` 零错乱；
  2. **Layer 0 单路预热分叉**：仍由大池泳道 1 跑完首块触发 `warmup_event`，随后所有大池 + 小池泳道瞬间同时启动共享同一 Layer 0 缓存；
  3. **负载均衡 + 平滑暂停**：彻底消除静态分桶的长尾拖慢；`pause_event` 触发后各泳道落盘当前块即不再领新纪元。

### 3. Checkpoint 池标签扩展
- `flywheel_checkpoint.json` 每个脚本切片补充 `pool: "large" | "small"` 字段（老数据缺省时按 `char_count` / `chunk_total` 兼容回退），供前端精准分池渲染。

---

## 三、前端面板与 MCP 适配（`mcp_app/mcp_server.py` & `mcp_app/panel.html`）

1. **并发档位选择器更新**：
   - Tab 3 并发按钮改为 **`1+1 路` / `2+1 路` / `4+2 路` / `8+2 路`**（悬停提示说明「大剧情池 + 小碎片池，任一池清空自动支援另一池」）。
2. **剧情切片矩阵双池分区显示**：
   - 将原「剧情剧本切片矩阵」拆为两个独立视觉容器（保留「核心数据库切片矩阵」在最上方）：
     - **长剧情主池矩阵**：展示大地图、多块公共事件等核心剧情切片，支持按文档筛选、标杆预览/微调与仅看异常；
     - **小地图 / 短事件碎片池矩阵**：独立展示小碎片切片进度条与方格，刷绿飞快、不淹没主线剧情。
3. **MCP 返回结构扩展**：
   - `app_flywheel_matrix(action="get_matrix")` 在 `script_chunks` 基础上返回 `pool` 标记与 `large_counts` / `small_counts` 汇总统计，保持向后兼容。

---

## 四、测试与实机验证计划

1. **新增单元测试（`tests/test_phase5_audit_fixes.py` 或 `tests/test_phase5_7_dual_pool.py`）**：
   - 验证 Stage 1 分波并发顺序（Wave 1 全部落盘并吸词后才启动 Wave 2；Wave 2 完成后才启动 Wave 3；Wave 3A 完成后才启动 `Items`）；
   - 验证双池并发配额映射（`1→1+1`, `2→2+1`, `4→4+2`, `8→8+2`）；
   - 验证动态支援（Work-Stealing）：小池清空后自动领取 `large_queue` 的未开始纪元，且绝不拆分正在运行的纪元，Layer 0 预热分叉与 `pause_event` 均正常；
   - 验证 `app_flywheel_matrix` 返回 `pool` 标记与双池统计。
2. **全量回归**：跑通 Phase 1～5.7 全部单元测试（0 报错、0 失败）。
3. **《迷宫物语》实机验证**：以 `8+2` 档位实跑 Stage 3A + Stage 3B，核验双池展示、KV 缓存命中率、无 429 异常及成片质量。

---

## 五、后续可选优化（本轮暂不动，按需排入 Phase 5.8）

- 调整 `DEFAULT_CHUNK_CHARS`（`2600 → 3200~3500`）以对齐翻译助手手感；
- 同区域超短小地图 / `<300` 字短公共事件「同请求合并打包」（将 1,057 片进一步压至 ~350~400 片）。
