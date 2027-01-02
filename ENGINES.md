# 已适配引擎技术档案与逆向避坑指南（`ENGINES.md`）

本文档记录 `antigravity-gameloc` 截至目前已完成适配的所有游戏引擎的**底层格式、适配思路、回封策略、EXE 中文补丁方案以及实机踩坑总结**，旨在作为后续扩展新引擎的复用手册，避免重复踩坑。

---

## 一、已适配引擎总览

### 1. 纯 Python 原生适配器（零外置依赖，开箱即用）

| Priority | 适配器名 | 引擎族 | 模块路径 | 实机验证代表作 |
| :---: | :--- | :---: | :--- | :--- |
| `10` | `bgi_bsi` | `adv` | `adapters/adv/bgi_bsi.py` | 《巧克甜恋2》（Amairo Chocolate 2） |
| `11` | `bgi_native` | `adv` | `adapters/adv/bgi_native.py` | 《ジュエリー・ハーツ・アカデミア》（32 位）、《恋と魔法のティーパーティー 体験版》（64 位）、《夜明け前より瑠璃色な - Brighter than dawning blue》（老版 BGI v1 / PE32，271 文档 / 78,180 条，双版本共存独立包） |
| `15` | `rpgmaker_rgss3` | `rpg` | `adapters/rpg/rpgmaker_rgss.py` | 《Fall in Labyrinth》《风巢之门》 |
| `17` | `kirikiri_xp3` | `adv` | `adapters/adv/kirikiri_xp3.py` | Kirikiri2 / KrKrZ（未加密 `.xp3` 与 KrkrExtract 解包 `.ks`） |
| `18` | `eushully_sys4` | `adv` | `adapters/adv/eushully_sys4.py` | 《天冥のコンキスタ》（天冥的征服者） |
| `18` | `miris_daf` | `adv` | `adapters/adv/miris_daf.py` | 《月陽炎 DVD Edition》（本篇 + FD） |
| `18` | `tyrano_asar` | `adv` | `adapters/adv/tyrano_asar.py` | 《CompanyTrip》 |
| `19` | `avarice_dungeon` | `rpg` | `adapters/rpg/avarice_dungeon.py` | 《Avarice Dungeon》（RPG Maker MV + `rr_cs.js` `.x` 表） |
| `19` | `lucifen_lpk` | `adv` | `adapters/adv/lucifen_lpk.py` | 《SHUFFLE！Essence＋》 |
| `20` | `artemis_pfs` | `adv` | `adapters/adv/artemis_pfs.py` | 《Princess×Princess》（Navel） |
| `20` | `rpgmaker_mv_mz` | `rpg` | `adapters/rpg/rpgmaker_mv_mz.py` | RPG Maker MV / MZ 标准工程 |
| `22` | `teatime_lovedeath` | `adv` | `adapters/adv/teatime_lovedeath.py` | 《らぶデス５５５！》（LoveDeath 555） |
| `23` | `pjadv` | `adv` | `adapters/adv/pjadv.py` | 《Prism Ark》（プリズム・アーク，SoftDenchi DL 版） |
| `28` | `unity_assets` | `rpg` | `adapters/rpg/unity_assets.py` | 《ぐるぐる痴漢電車》（Unity 3D + Mono） |
| `30` | `unity_xunity` | `rpg` | `adapters/rpg/unity_text.py` | Unity XUnity 工程 |

### 2. 外置 CLI 桥接适配器（按需放入 `bin/<family>/` 或系统 `PATH`）

| Priority | 适配器名 | 引擎族 | 所需工具 | 覆盖引擎 |
| :---: | :--- | :---: | :--- | :--- |
| `50` | `msgtool` | `adv` | `bin/adv/msg-tool.exe` | Kirikiri / Artemis / CatSystem2 / Majiro / WillPlus |
| `80` | `vntextpatch` | `adv` | `bin/adv/VNTextPatch.exe` | RealLive (`SEEN.TXT`) / Siglus (`Scene.pck`) / AdvHD (`.ws2`) |

---

## 二、跨引擎通用适配思路与高危避坑总纲

在动手适配任意新引擎前，先对照本清单逐项核查，可省掉 80% 的实机返工：

### 1. 回封策略优先级（从最稳到次选）
1. **散落文件 / 高编号差分包覆盖优先于重打大包**：如 Eushully SYS4 根目录散落 `.BIN` 优先级高于 `DATA*.ALF` / `APPEND*.ALF`；Artemis Engine 通过高编号增量覆盖包（`.pfs.099` 译文 + `.pfs.098` 独立字体）覆盖原始 `.pfs`；RGSS3 改名禁用 `Game.rgss3a` 后直接读散落 `Data/*.rvdata2`。能散落或差分覆盖就绝不重打几 GB 的资源大包。
2. **指针表末尾追加（零字节码移动）**：如 Lucifen `SOB0`（Subtable 4 重定位）与 Eushully SYS4 `.BIN`（追加到 `code_and_strings` 末尾并仅平移 `tbl1/2/3` 头偏移）。不移动任何字节码指令与跳转目标，支持任意长度译文。
3. **内联变长指令流 + 跳转重定位**：如 Studio Mebius `SNR\x1a`，若文本内联在字节码中，必须同步重定位所有跳转/分支指令的目标偏移。
4. **每次回封必须立即反解析自检**：写出 `05_patch_output/` 前立刻用自己的解析器 `parse_*` 校验一遍，杜绝写出损坏二进制。

### 2. GBK 编码与中日同形汉字铁律
- **严禁因 `tr == unit.source` 跳过回写！**
  - 一旦游戏主程序切换到 GBK（CP936），像 `天使`、`魔族`、`魔王`、`……！`、`悠志郎` 这类中日字形完全一致的词，**CP932 字节与 GBK 字节完全不同**（例如 `天使` 的 CP932 字节在 GBK 下会渲染成 `揤巊`、`魔族` 会变成 `柂懕`）。
  - 正确写法：仅当 `tr.encode("gbk") == unit.source.encode("cp932")`（纯 ASCII）时才可跳过，其余 CJK/全角符号必须强制按 GBK 重编码写回。
- **未进入译文池的纯系统/图鉴脚本不能漏**：
  - 很多图鉴/配置脚本（如 `INFOCH.BIN`/`INFOSK.BIN`/`INFOVO.BIN`/`CHECKCONFIG.BIN`）不含普通日文对白，容易被提取器跳过，但里面藏着 Shift-JIS 全角占位符（`？？？？` 在 GBK 下变 `丠丠丠丠`）或日文字体名（`ＭＳ ゴシック` 变 `俵倣 僑傅憐償`）。回封时应对全量脚本做一次轻量纯符号/字体名转码扫描。

### 3. Win32 老 ADV 引擎免 LE（免转区）中文显示「五件套」
仅改 `CreateFontA` 的字符集远远不够，实机排查下来完整链路包含 5 环：
1. **字符集**：`SHIFTJIS_CHARSET (0x80)` 或 `DEFAULT_CHARSET (0x01)` → `GB2312_CHARSET (0x86)`。
2. **CRT Locale**：若引擎内部调用 `setlocale(LC_CTYPE, "jpn" / "japanese")` 后走 `mbstowcs_s`，GBK 字节会触发 `EILSEQ` 并直接 `__fastfail(0xC0000409)` 闪退，必须同步改为 `"chs"`。
3. **双字节首字节范围 + 全量半角片假名判定**：
   - 将 `(c >= 0x81 && c <= 0x9F) || (c >= 0xE0 && c <= 0xFC)` 放宽至 `0x81..0xFE`；
   - **彻底扫清所有半角片假名 `0xA0..0xDF` 单字节判定**（包括 `lea eax, [reg-0xA0]; cmp ax, 0x3F`、`add al, 0x60; cmp al, 0x3F`、`lea eax, [reg+0x60]; cmp al, 0x3F` 等变体）。漏掉哪怕 1~3 处，不仅会导致正文出 `?`/乱码，更会因为同一函数内按 1 字节/2 字节推进不一致而引发 **`0xC0000374` 堆损坏闪退**。
4. **默认日文字体名 + 字体表越界兜底**：替换 `ＭＳ ゴシック` / `ＭＳ Ｐ明朝` / `IPA Pゴシック` / `IPA P明朝` / `MS UI Gothic` 为中文字体（`黑体`/`宋体`/`SimHei`），并检查字体查表返回 `-1` 时的数组越界崩溃。
5. **窗口标题局部修补**：若索引头（如 `SYS4INI.BIN`）同时参与 DLC/Append 校验与存档/注册表路径拼接，**不要直接改索引头**；直接将 `CreateWindowExA` 的 `lpWindowName` 参数重定向至 `.rdata` 尾部空闲对齐槽中的 GBK 标题，零副作用。

### 4. 实机崩溃与异常的最高效排查套路
- **闪退必抓 CrashDump（`.dmp`）反汇编**：不要盲猜，直接从崩溃寄存器 + 调用栈定位精确 VA 与抛异常源头（例如 `std::out_of_range` 定位到 `FindFontIndexByName` 返回 `-1`）。
- **善用引擎内置日志**：例如 Eushully `SYS4REG.INI` 开启 `OutErrorLog=1` 后，`Error.log` 直接吐出 `MF_MEDIA_ENGINE_EVENT_ERROR , 4` 与缺失字体警告。
- **异常现象先做原版目录二进制对比**：遇到特定界面黑屏/无动画（如天冥整备界面黑背景），先对比两份游戏目录的关键资源包头字节，避免把原游戏脱壳包自带的加密残包（如未解密的 `DATA5.ALF`）当成补丁 Bug 排查。

---

## 三、逐引擎详细技术档案

### 1. `eushully_sys4` — Eushully AGE / System 4（ADV / SLG）
- **实机验证**：《天冥のコンキスタ》（天冥的征服者，含 APPEND01~03/11，605 个 `.BIN`，333 份补丁产出）。
- **底层格式**：
  - 索引文件 `SYS4INI.BIN`（`S4IC482 `）与 `APPEND*.AAI`（`S4AC482 `），头部后接 LZSS 压缩的归档名列表与文件索引表；根目录散落 `.BIN` 优先级高于 `.ALF` 归档内同名文件。
  - 脚本 `.BIN`（`SYS4482 `）：固定头含 `tbl1/2/3` 计数与字偏移，正文区 `code_and_strings` 以 32-bit word 对齐，字符串池采用**按位取反（`^ 0xFF`）**存储的 CP932 串。
- **提取与回封思路**：
  - 仅将含可译文本或含符号/字体修补项的 `.BIN` 缓存至 `01_unpacked/bins/`（避免复制数 GB `.ALF`），按功能域归组为 `db_*` 与 `script_*`。
  - 回封采用**末尾无损追加**：将 GBK 译文按位取反并 4 字节对齐追加到 `code_and_strings` 末尾，仅改写对应字节码 word 的字符串偏移并平移 `tbl1/2/3` 头偏移，零指令移位。
  - 自动处理振假名（Ruby）合并与清空槽位。
- **关键避坑点**：
  1. **操作码碰撞误判**：`[85, 3, var_id, 0, 2]` 后紧跟操作码 `402` 时，通用扫描器会把整数 `2` 与操作码 `402` 误判为 `(type=2, str_off=402)`，覆写后直接报 `FILE=GSINIT.BIN COMMAND=-(786)`。已通过 `_is_false_positive_str_operand()` 在提取与回封双端拦截。
  2. **`AGE.EXE` 8 类原生补丁**（`patch_eushully_exe_gbk`）：
     - `locale_patched=2`（`"jpn"`/`"japanese"` → `"chs"`，根治 `mbstowcs_s` `0xC0000409`）；
     - `logfont_patched=12`（`0x01` → `0x86`）；
     - `sjis_lead_patched=2`（`0xA0` → `0xFF`）；
     - `halfwidth_patched=24`（覆盖 32-bit `lea -0xA0`、8-bit `add al, 0x60`、ADV 打字机 `lea eax, [ecx+0x60]` 全部 24 处，同时根治 `?` 乱码与快点 `0xC0000374` 堆损坏）；
     - `font_fallback_patched=2`（修补 `0x004912C8` / `0x00491A4B`，阻止 `FindFontIndexByName(-1)` 触发 `vector::at(-1)` `std::out_of_range` 启动闪退）；
     - `fonts_patched=7`（`ＭＳ ゴシック`/`ＭＳ Ｐ明朝`/`IPA Pゴシック`/`IPA P明朝`/`MS UI Gothic` → `黑体`/`宋体`/`SimHei`）；
     - `title_patched=1`（通过 `_resolve_sys4_window_title()` 从 `SYS4INI.BIN` + 已译字体预览串自动提取中文标题，仅改 `CreateWindowExA` `lpWindowName`，不碰 `SYS4INI.BIN` 从而保护 `APPEND*.AAI` 校验与存档）；
     - `laa_patched=1`（4GB LAA）。
  3. **未缓存系统脚本**：`INFOCH`/`INFOCL`/`INFOIT`/`INFOSK`/`INFOVO`/`HISTORY`/`SETEROS`/`CHECKCONFIG.BIN` 不含普通对白但含 `？？？？` 与日文字体名，需由 `collect_sys4_symbol_and_font_fixes()` 全量扫描补入。
  4. **存档与视频包注意事项**：不转区直开存档位于 `%LOCALAPPDATA%\Eushully\<ANSI乱码标题>\SAVE`，建议仅复制原版 `SAVE` 内文件（勿覆盖 `SYS4REG.INI` 避免带入旧日文字体）；若整备界面黑背景卡顿且 `Error.log` 报 `MF_MEDIA_ENGINE_EVENT_ERROR , 4`，检查 `DATA5.ALF` 是否为未解密加密包（正常包头应为明文 `ftypmp42`）。

---

### 2. `lucifen_lpk` — Lucifen LPK1 / SOB0+SOB2（ADV）
- **实机验证**：《SHUFFLE！Essence＋》（21 文档 / 42,210 条，回封耗时约 13 秒）。
- **底层格式**：
  - `SCRIPT.LPK`（`LPK1`）：由封包基名派生密钥，`rol4`/`ror` 索引解密 + Trie 目录树 + LZSS 压缩 + nibble-swap/XOR `0x5D` 内容加密。
  - 脚本 `SOB0`（剧情脚本）与 `SOB2`（含二进制配置/列表，需过滤非文本与 `ll_app.inf`）。
- **提取与回封思路**：
  - `SOB0` 通过 **Subtable 4 重定位表**将译文无损追加到数据区末尾，仅更新指针表；说话人/语音/控制标签在提取时剥离展示、回封时原样拼回。
  - 支持增量回封，未改动脚本字节级原样保留。
- **关键避坑点**：
  - `patch_lucifen_exe_gbk()` 需同步修补 `CreateFontA` 字符集（`0x80` → `0x86`）、3 处日文字体名以及 **75 处 Shift-JIS 首字节判定**（放宽至 `0x81..0xFE`），否则大量 GBK 汉字错位乱码。
  - 菜单/环境设置文本多为图片资产，系统弹窗文本在 EXE 资源/字符串中。

---

### 3. `miris_daf` — Studio Mebius DAF / SNR（ADV）
- **实机验证**：《月陽炎 DVD Edition》（本篇 13 文档 + FD 11 文档，共 24 文档 / 36,215 条）。
- **底层格式**：
  - `DAF\x1a` 封包 + `SNR\x1a` 变长指令流脚本（MSB-first CRC-32 + 双层 XOR + zlib 压缩）。
- **提取与回封思路**：
  - 去重提取说话人至 `db_names`（`field_name="speaker_name"`）；按路线/章节合理合并文档，Stage 3 飞轮按 `doc_id` 物理隔离 `story_state`，使混在同一目录的本篇与 FD 互不串戏。
  - 重建 `SNR` 变长记录时同步重定位全部跳转指令目标偏移。
- **关键避坑点**：
  - `patch_miris_exe_gbk()` 必须同步修补字符集、字体与硬编码 UI 字符串，并且**所有回写文本统一按 GBK 编码**（禁止同形词回退 CP932）。
  - 旧日文存档内嵌的章节摘要文本在直开中文版时可能带原 CP932 乱码，新开游戏或重新推进后正常。

---

### 4. `rpgmaker_rgss3` — RPG Maker VX Ace（RPG）
- **实机验证**：《Fall in Labyrinth》（373 文档 / 24,966 条 / 371 份 `.rvdata2`）、《风巢之门》。
- **底层格式**：
  - `Game.rgss3a` 加密封包 + Ruby Marshal 4.8 二进制序列化 `Data/*.rvdata2`（`Map*.rvdata2`、`CommonEvents.rvdata2`、`Actors/Items/Skills/Weapons/Armors/Enemies/States/System.rvdata2`、`Scripts.rvdata2`）。
- **提取与回封思路**：
  - 纯 Python 实现 `rgss3a.py` 与 `ruby_marshal.py`，保留 Ruby 对象图、符号引用与编码标记无损往返。
  - 扩展提取：`Scripts_UI` 通用菜单/战斗/遇敌/结算文本、`<図鑑特徴:...>` 注释、CommonEvents 变量字符串与安全脚本显示文本。
  - **RPG 专属中文字体注入**：自动在 `Main` 脚本前插入（而非脚本列表末尾，防尾部空槽导致不执行），默认注入思源黑体（`Noto Sans SC`）并拦截日文字体回退。
- **关键避坑点**：
  - 保留黑屏居中字幕的前导空行与全角缩进（回写校验与清洗只用 `.rstrip()` 不可 `.strip()`）。
  - 部署时若目标目录存在 `Game.rgss3a`，引擎优先读封包而非散落 `.rvdata2`，需自动解包缺失资源并将 `Game.rgss3a` 改名为 `.gameloc_bak`（回滚时自动还原）。
  - RGSS3 控制符（`\t[79]`、`\c[n]`、`if(s[n])` 等）需在 `core/token_guard.py` 严格计数护栏，防止译文破坏条件显示。

---

### 5. `bgi_bsi` — BGI / Ethornell（ADV）
- **实机验证**：《巧克甜恋2》（Amairo Chocolate 2，14 文档 / 16,696 条）。
- **底层格式**：BGI 字节码脚本、Steam `._bsi`、`BURIKO ARC20` + `DSC 1.00` 压缩封包。
- **特性**：支持 `--merge-h` 合并/拆分模式，支持 `.arc` 无损字节级往返与散落脚本覆盖。

---

### 6. `unity_assets` — Unity 静态资产直改（RPG / 3D）
- **实机验证**：《ぐるぐる痴漢電車》（Unity 3D + Mono，17 文档 / 12,337 条，支持预览补丁与全量补丁）。
- **底层格式**：
  - `*_Data/` 下的 `SerializedFile`（`resources.assets`、`sharedassets*.assets`、`level*`）及 `UnityFS` 块压缩容器；
  - 可译静态资产覆盖 **`TextAsset`**（内嵌文本/CSV/JSON 剧本与词库）、**`UGUI Text`**（场景/预制体静态 UI 文本）以及 Mono **`Assembly-CSharp.dll` `.NET #US` 堆**（UTF-16LE 硬编码界面字符串）。
- **提取与回封思路**：
  - 优先级 `28` 位于 `unity_xunity`（`30`）之前；若游戏目录已安装 `XUnity.AutoTranslator` 配置，优先让位给 `unity_xunity`，否则由 `unity_assets` 接管静态直改，无需额外注入 BepInEx/XUnity。
  - `SerializedFile` 采用无损二进制重建：按新字符串长度重算对象数据区偏移表与 4/8 字节对齐，保持非文本对象与 `UnityFS` 容器字节级透传；支持 `partial=True`（预览补丁）仅回填已译文档。
- **关键避坑点**：
  1. **`.NET #US` 堆原位长度保护**：`Assembly-CSharp.dll` 的 `#US` 用户字符串堆采用固定偏移索引，写回时若译文 UTF-16LE 字节数超过原槽位容量必须安全跳过（严禁越界覆写破坏后续元数据表），已在单测 `test_dotnet_us_overflow_is_skipped_safely` 锁定。
  2. **UI 文本与词库分离**：部分主界面标题/按钮文本来自场景 `UGUI Text` 或 DLL `#US`，而非 `TextAsset` 词库；若改词库未生效需核查对应 `db_ui` / `db_dll` 文档。

---

### 7. `artemis_pfs` — Artemis Engine（`pf8` `.pfs` / Lua `.ast`，ADV）
- **实机验证**：《Princess×Princess》（Navel，Ver1.02，14 文档 / 27,971 条，支持预览补丁、全量补丁与独立双字体补丁）。
- **底层格式**：
  - `pf8` 归档链（`<base>.pfs` + `.pfs.000/.001/.010/.020...`），尾部索引表 + SHA-1 派生 XOR 内容加解密，编号越大的 `.pfs.NNN` 挂载优先级越高；
  - UTF-8 Lua 表格式剧本 `.ast`（`text.ja` 段落数组、振假名 `rt2`、说话人 `name`、选项 `select`、场景/标题名）；
  - 字体映射表 `system/table/list_windows.tbl`（4 个独立字体槽：`font01`/`font02` 负责 UI 菜单/选项/帮助，`font03`/`font04` 负责剧情正文/人名/回顾/弹窗）。
- **提取与回封思路**：
  - 去重提取说话人至 `db_names`（`field_name="speaker_name"`，纳入核心数据库锁词与数据库专项校对），按路线/章节自动归组 `.ast` 脚本；
  - 回封从 `01_unpacked/` 读取原件，按精确字节偏移（`span`）原地替换 Lua 字符串与 `ja` 段落，打包为轻量级高编号增量包 `<base>.pfs.099`（无需重打数 GB 原包），原生支持 `partial=True`（预览补丁）；
  - **独立双字体注入**（`<base>.pfs.098`）：支持 UI（`font01`/`font02` → `font/gameloc_ui.<ext>`）与正文（`font03`/`font04` → `font/gameloc_body.<ext>`）分开配置（同字体自动去重为 `gameloc_cn.<ext>`），并支持单侧选择「不注入」以仅替换 UI 或仅替换正文。
- **关键避坑点**：
  1. **`project_name` 与领航提炼 ID 回退**：创建 `ProjectManifest` 必须填充 `project_name`（同时 `mcp_server.py` 的 `auto_extract` 对空名回退 `game_title` / 工作区目录名），避免多部 Artemis 作品撞车到空 ID `work_`。
  2. **`.pfs.099` 与 `.pfs.098` 覆盖优先级**：高编号 `.pfs.099` 优先级高于 `.pfs.098`；若旧版 `.pfs.099` 曾夹带过 `system/table/list_windows.tbl`，会盖掉 `.pfs.098` 的字体表，需重新生成一份不含 `list_windows.tbl` 的 `.pfs.099`（后续可由字体注入自动剔除旧表）。
  3. **UTF-8 原生引擎无需免转区 EXE 补丁**：Artemis 剧本原生 UTF-8，无需 Shift-JIS/GBK 编码转换，重点解决原包 `GenJyuuGothic` 缺简中字形问题。

---

### 8. `pjadv` — PJADV / Pajamas Soft（`GAMEDAT PAC2` / SoftDenchi 安全，ADV）
- **实机验证**：《Prism Ark》（プリズム・アーク，FANZA SoftDenchi DL 版，32 份脚本全量汉化，正文/LOG/选项/存档全通）。
- **底层格式**：
  - `archive.dat`（`GAMEDAT PAC2` 归档）内含 `textdata.bin` 与 `scenario.dat`；根目录散落同名文件挂载优先级高于 `archive.dat`。
  - `textdata.bin`（`PJADV_TF0001`）：流动密钥异或（`k = 0xC5`，每字节 `k = (k + 0x5C) & 0xFF`），字符串自偏移 `0x10` 起以双空字节（`00 00`）结尾。
  - `scenario.dat`（`PJADV_SF0001`）：32-bit 字节码指令流，通过 `uint32` 字节偏移指向 `textdata.bin` 中的说话人与正文串。
- **提取与回封思路（SoftDenchi 零触碰 + SJIS 隧道 + UIF 自动打包）**：
  - 自动检测 `main.bin` / SoftDenchi 标记，**严禁修改 `p_ark200.exe` 与 `main.bin`**；回封产出散落 `textdata.bin` 与 `scenario.dat`（保持 `scenario.dat` 字节长度不变，仅原地刷新 `textdata.bin` 指针），可选 `repack_archive=True` 重打 `archive.dat`。
  - **SJIS 隧道编码（`SjisTunnelCodec`）**：由于无法改 `.exe` 放宽 Shift-JIS 首字节判定，从 CP932 中精选 **6,728 个安全双字节供体槽位**（避开 `0xA1–0xDF` 半角片假名），将不在原生 CP932 内的简体汉字动态映射到供体槽位，使 `textdata.bin` 100% 保持合法 Shift-JIS 字节流。
  - **零依赖纯 Python TTF 补丁（`build_sjis_tunnel_ttf`）**：不依赖 `fontTools`，直接改写 `cmap` Format 4（超 65,535B 时自动按 CP932 裁剪）、置位 `OS/2` `ulCodePageRange1` 的 CP932 标志（bit 17）、重写 `name` 表为 `PrismArkCN` 并重算校验和与 `head.checkSumAdjustment`。
  - **UIF 目录级私有字体劫持（`write_uif_config` + `find_uif_proxy_dll`）**：`inject()` 自动生成 `uif_config.json`（`font_manager.enable: true`、`resource_files: ["PrismArkCN.ttf"]`、`spoof_creation.override_face: "PrismArkCN"`、`override_charset: 128`），并自动从 `assets/uif/` 随包复制 32 位 `winmm.dll`（兜底 `version.dll` / `dsound.dll`），无需安装系统字体或修改注册表即可同时接管正文（明朝）与 LOG（ゴシック）。
- **关键避坑点**：
  1. **隧道映射与 `.ttf` 必须同批次成套覆盖**：`SjisTunnelCodec.from_texts()` 按文本出现顺序动态分配槽位，每次重新 `inject` 后必须将 `textdata.bin`、`scenario.dat`、`PrismArkCN.ttf` 一起覆盖到游戏目录；若曾装过系统字体（方案 A 注册表映射），必须卸载系统里所有 `PrismArkCN*.ttf` 副本并还原 `FontSubstitutes`，防止系统旧字体覆盖目录私有字体造成错字。
  2. **GBK 符号兼容**：日文原文含 `∃`/`♪`/`♡` 等 CP932 独有符号时，由 `core/validator.py` 的 `sanitize_for_target_encoding()` 自动归一并支持原文透传兜底，避免校对/校验无限重翻 `abnormal`。
  3. **跨版本旧存档 UI 回调偏位**：PJADV `.sav` 为明文二进制，当前屏文字存为 18 字节/字形数组（不存 `textdata.bin` 偏移），但会保存 `SYS_ADV_WIN_BTN1..7` 及右键回调的 `scenario.dat` 跳转地址；若把不同发行版/旧补丁的存档直接迁入新版本，右键可能跳歪进 LOG 或无底图设置界面，对照新旧档 `SYS_ADV_WIN_BTN1` 相对槽位差值（《Prism Ark》2022 旧档与 DLVer 差 `-0x168` = 360 字节）批量平移即可无损迁移。

---

### 9. `bgi_native` — 日版原生 BGI / Ethornell（32 位 & 64 位，ADV）
- **实机验证**：《ジュエリー・ハーツ・アカデミア》（32 位 `jeweha.exe`）、《恋と魔法のティーパーティー 体験版》（64 位 `koitea.exe`）、《夜明け前より瑠璃色な - Brighter than dawning blue》（老版 BGI v1 / PE32，271 文档 / 78,180 条，4 文件无损双版本共存独立包）。
- **底层格式与回封**：
  - 直接解析 `BURIKO ARC20` / `PackFile` + `DSC 1.00` + `BurikoCompiledScriptVer1.00` 及**老版 BGI v1 无头脚本**（无 `BurikoCompiledScriptVer1.00` 魔数头，`code_start = 0`，选项指令为 `OP_STORE_CHOICE_V1 = 0x09` / `OP_SELECT_V1 = 0x164`），探测与索引阶段头部直探，避免将音视频大包读入内存；工作台已接入单字体选择器（支持默认微软雅黑、黑体、宋体及自定义系统字体名，并通过 `BGI_FONT_PRESET_MAP` 映射为真实中文 GDI 字体名）。
  - 脚本回封采用**末尾无损追加**：将 GBK 译文追加到脚本字节流末尾，原地仅重写对应 `OP_PUSH_STR` 的 4 字节偏移并重新打包有改动的 `.arc`（未改动包不输出，支持 `partial=True` 预览补丁）。
  - **PE32（x86）与 PE32+（x64 RIP-relative IAT）双架构免转区 GBK 补丁**：
    - 覆盖 `CreateFontA/W` 字符集（`0x80/0x01 → 0x86`）、字重（`FW_THIN 100 → FW_NORMAL 400`，防止微软雅黑被映射为 Light 细体）与 **PE32 `CreateFontW` 字宽 `cWidth` 清零**（消除 `cHeight / 2` 硬编码导致的字体拉扁）；
    - `MultiByteToWideChar` / `WideCharToMultiByte` 代码页 `932 → 936`：PE32 `WideCharToMultiByte` 扫描窗扩至 `hit - 96` 并同步修补 `g_default_codepage`（`.text` 立即数 + `.data` 初始值）双改 `932 → 936`（根治 `ipl._bp IP=$000007AE` 闪退）；
    - **UTF-8 / GBK 2 字节碰撞误判修复**：保留无分支选择器 `and esi, 0xFA41; add esi, 936`（`= 65001`，保障含日/中文的游戏安装目录经 `GetModuleFileNameW` 转 3 字节 UTF-8 路径正常读取，避免全禁导致 `[ system.chs : ipl._bp ]` 启动报错），同时将整串检测 `detect_encoding`（`0x09ff30`）与逐字检测 `detect_char_utf8`（`0x0a0240`）的首字节下限由 `cmp al, 0xC2` 收紧为 `cmp al, 0xE0`（`utf8_2byte_disabled`），彻底拒掉 2 字节 UTF-8 误判（根治「石头」GBK `CA AF CD B7` 被误解为 UTF-8 `U+02AF`/`U+0377` 显示 `□□`）；
    - Shift-JIS 首字节判定放宽（含 MSVC x64 优化形态）、CP932 与 UTF-16LE 日文字体名原位替换（**严格避开 `.rsrc` 资源段**以保护 Win32 `DLGTEMPLATE` 对话框模板），以及 `system.arc` / `sysprg.arc` 内 `._bp` 字体名、标点与系统 UI 标签原位修补。
- **关键避坑点**：
  1. **`._bp` 字节码保护**：扫描与原位修补 `._bp` 字符串时必须严格跳过字节码区（从末尾逆向定位合法字符串表起点 `str_table_start`，返回前断言字节码区 0 字节改动），否则覆写指令会直接触发 `usdtwnd._bp` `$8A4C` 存档闪退。
  2. **`usdtwnd._bp` 30B Shift-JIS 全角数字表**：偏移表内 `０..９`（`\x82\x4f\x00...\x82\x58\x00`）需同步原位等长替换为 GBK 全角数字表（`\xa3\xb0\x00...\xa3\xb9\x00`）。
  3. **`scrmsg._bp` 单字标点常量**：`\x00\x81\x40\x00`（全角空格，防 Backlog 行首出 `丂`）与 `\x00\x81\x5e\x00`（`／` 说话人分隔符）及常见全角引号需原位替换为 GBK 对应 2 字节串。
  4. **说话人拆分与图形弹窗边界**：`db_speakers` 自动按 `／` 拆分 `显示名／内部名`，仅翻译左侧并在回写时拼回原 CP932 内部后缀，避免出现 `？？？／莉莫涅` 拼接异常或角色索引失效；`SGDialog*` 退出弹窗为 `sysgrp.arc` 内 DSC 压缩图片而非纯文本。
  5. **无头脚本字符串表误判截断**：`_detect_string_table_start()` 必须通过 `_is_valid_bgi_table_string()` 过滤 `< 0x20` 非空白控制符、`0x7F`、私用区及 `1B ASCII + \0\0\0` 形态的 32 位小端指令字（如 `05 00 00 00`、`01 00 00 00`），否则会导致整份脚本漏提（如 `yak01011`）或仅提 1 条后静默截断（如 `yak08150` 丢 568 条）。
  6. **`._bp` 系统 UI 与符号全量原位汉化**：除全角数字/空格外，`_BP_SPEAKER_BRACKET_MAP` 需覆盖 `【`/`】` 与 `《`/`》`（防 `亂米娅鄰` 与履历 `乻慖戰巿乼`）；`scrmsg._bp` 等待光标 `▼`（`81 A5 → A8 8B`）与存档时间单位 `月/日/時/分` 需同步修补；并通过 `patch_bp_ui_labels()` 原地汉化 `logwnd._bp`（`選択肢→选项`、`マップ画面→地图画面`、`《%s》`）、`dstslct._bp`、`usdtwnd._bp`（`TG版01/02`）、`userdata._bp` 及 `title._bp` 弹窗提示。
  7. **无损双版本共存独立补丁模式（4 文件零覆盖）**：`system.arc:ipl._bp` 默认按 `0 → 999` 正序挂载 `data0%01d%03d.arc` 且先匹配胜出，高编号包会被原版 `data01000.arc` 压死。通过将 `BGI.exe` 改名 `BGI_CHS.exe` 并等长替换 `system.arc→system.chs`（`.gdb`/`.hvl` 为硬编码字面量不随 EXE 改名）、在 `system.chs:ipl._bp` 内层循环零偏移原地改为 `999 → 0` 倒序挂包、解压并等长替换 `sysprg.chs` 中 27 个 `._bp` 对 `system.arc`/`sysprg.arc` 的引用，再将汉化脚本打为 `data01999.arc`，即可零覆盖放入干净原版目录实现中/日双开且存档互通。

---

### 10. `kirikiri_xp3` — Kirikiri2 / KrKrZ（`.xp3` / KAG `.ks`，ADV）
- **底层格式与回封**：
  - 零依赖纯 Python 实现 XP3 v1/v2 读包与标准无加密增量 `patch.xp3`（已存在时自动递增避让 `patch2.xp3`）打包。
  - 双模式探测：优先接管 `KrkrExtract_Output/`、`data/`、`scenario/` 下的明文 `.ks`，其次直读未加密 `.xp3`；对 `.tpm` 等加密包做密文可读性校验（如半角片假名密度与 KAG 结构检查），未解密时标记 `needs_krkrextract=True` 引导 KrkrExtract 解包。
- **提取与回封思路**：
  - 引号感知 KAG/KAGEx `.ks` 解析（跳过 `iscript`/注释/label/`@` 指令行，剥离首尾演出标签，提取静态 `glink text`）与精确 span 写回；
  - 保留原文件编码（UTF-16LE BOM / UTF-8 / CP932）与 CRLF/LF 换行，支持 `partial=True` 预览补丁与散落输出（`loose_output`）。

---

### 11. `teatime_lovedeath` — TEATIME 3D ADV（`LoveDeath 555`）
- **实机验证**：《らぶデス５５５！》（LoveDeath 555）。
- **底层格式与回封**：
  - 直接解析 `text/` 下的散落 Shift-JIS 脚本，覆盖 `[TextStart]..[TextEnd]` 对白块与 `[Choices]` 选项块；
  - 去重提取说话人至 `db_names`；写回时执行 GBK 安全符号归一，严格保持原始脚本结构与换行。
- **EXE 补丁**：原生 `.exe` GBK + 4GB LAA 补丁（`CreateFontA` / `D3DXCreateFontIndirectA` 字符集 `0x80 → 0x86`、Shift-JIS 首字节判定放宽至 `0x81..0xFE` 及中文字体名原位替换）。

---

### 12. `avarice_dungeon` — Avarice Dungeon 特化适配（RPG Maker MV + `rr_cs.js` `.x` 表）
- **实机验证**：《Avarice Dungeon》（RPG Maker MV + `rr_cs.js` 自定义表）。
- **底层格式与提取/回封**：
  - 优先级 `19` 位于通用 `rpgmaker_mv_mz`（`20`）之前；除标准 MV 文本外，专门覆盖 `rr_cs.js` 读取的逗号分隔 `.x` 数据表（`c01.x`~`c0x.x`、技能、关键词、Debuff、选择支与 `D_TEXT` 等）并保留原始 BOM 与 CRLF/LF 换行。
  - **关键避坑点**：写回 `.x` 单元格时强制将半角逗号 `,` 转为全角 `，`（并折叠换行符为空格），保护原版 `rr_cs.js` 的裸 `split(',')` 解析不被截断错列；中文字体注入通过 `unicode-range` 补丁 `gamefont.css` 实现，保留原字体负责 ASCII 显示。

---

### 13. `tyrano_asar` / `rpgmaker_mv_mz` / `unity_xunity` & 外置 CLI 桥接
- **`tyrano_asar`**：支持 Electron `resources/app.asar` 流式重打包与散落 `.ks` 剧本（实测《CompanyTrip》）。
- **`rpgmaker_mv_mz`**：支持 MV（`www/data/*.json`）与 MZ（`data/*.json`），含 MZ 事件码 `101` 说话人、`401` 多行对话重排与 `gamefont.css`/`game.css` 中文字体注入。
- **`unity_xunity`**：与 `XUnity.AutoTranslator` 映射表双向对接。
- **`msgtool` / `vntextpatch`**：桥接开源 CLI 工具覆盖 Kirikiri / CatSystem2 / Majiro / WillPlus / RealLive / Siglus / AdvHD。

---

## 四、在 Antigravity 中扩展新引擎的标准流程

遇到尚未适配的新引擎时，按以下 **4 步协作法** + **5 条硬规范** 驱动 Agent 完成逆向与接入：

### 1. 标准 4 步协作法
1. **只读侦察与引擎定性**：
   > `帮我看下 <游戏根目录路径>，识别一下是什么引擎、封包和脚本格式，能不能捞到文本，先别动代码。`
   - 扫描目录结构、封包 Magic Header 与主程序 PE 字符串，确认是否已被现有适配器或开源工具覆盖。
2. **逆向验证与全量摸底**：
   - 在临时 `scratch/` 编写只读探针脚本，逆向封包加密/压缩、脚本结构、控制符清单，并统计全量条目与检查主程序 `.exe` 的字符集/Locale/半角判定。
3. **实现适配器 + 双向单测 + 真实封包自检**：
   - 创建 `adapters/<adv|rpg>/<engine>.py`，注册进 `adapters/registry.py`，补充 `tests/test_<engine>_roundtrip.py`，并对真实游戏跑通「探测 → 提取 → 模拟译文回封 → 反解析校验」。
4. **重连 MCP 服务 + 预览补丁实机试水**：
   - 修改适配器后在插件管理中**重启/重连 `antigravity-gameloc` MCP 服务**；先利用工作台的「生成预览补丁」按钮翻译开篇几十句部署实测，确认字体、换行、存档、图鉴、视频背景均无异常后再全量开跑。

### 2. 适配器开发 5 条硬规范（严禁破坏 `core/` 跨引擎契约）
1. **文件与基类**：新建 `adapters/<adv|rpg>/<engine>.py`，继承 `adapters.base.GameAdapter`。
2. **唯一元信息**：声明 `name`、`family`（`"adv"`/`"rpg"`）与 `priority`（纯 Python 原生 `10~40`，外置 CLI `50~90`）。
3. **轻量只读 `detect(game_dir)`**：只读目录特征与文件头 Magic，严禁在探测阶段读入数百 MB 音视频包。
4. **规范提取 `extract(game_dir, workspace, options)`**：
   - 调用 `workspace.ensure_layout()`，原件只读备份至 `workspace.unpacked_dir`；
   - 合理合并文档（建议 15~40 份，利于飞轮与纪元缓存），`TextUnit.meta` 存精确回写坐标，`tokens` 走 `extract_critical_tokens()`；
   - 保存 document map、写出 `03_to_translate/`、更新 `manifest.json`（`new_state="extracted"`）。
5. **安全回封 `inject(workspace, translated_docs, options)` 与注册**：
   - 首行调用 `workspace.assert_adapter_locked(self.name)`；
   - 从 `workspace.unpacked_dir` 读取干净原件回填并写出到 `workspace.patch_output_dir`，写出前执行反解析自检；
   - **补丁产物三分类规范**：`05_patch_output/` 产物统一按 **译文补丁**（剧本/数据库/资源封包）、**程序补丁**（免转区 `.exe` / `.dll` 等）与 **字体注入补丁**（`gamefont.css` / 字体文件 / `adapter_meta.rpg_font.output_files`）三类口径统计，程序与字体补丁严禁依赖可能已被部署覆盖的 `game_dir` 原文件；
   - 注册到 `adapters/registry.py` 的 `create_default_registry()`，补充双向单测，并**同步把新引擎的适配思路与避坑点追加到本文档**。
