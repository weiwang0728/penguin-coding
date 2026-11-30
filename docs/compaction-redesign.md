# 压缩总设计方案(Context Compaction Redesign)

> 日期:2026-11-26
> 状态:设计定稿,待遥测裁决后实施
> 涉及代码:`src/compact.py`、`src/agent_loop.py`、`src/_constants.py`、`src/tools/*`

## 0. 设计前提与目标

**前提约束**:endpoint 侧前缀 cache 生效(仓库无显式 `cache_control`,走 implicit cache;`src/observability.py` 已在追踪 `ephemeral_*_input_tokens`)。任何对历史中段的改写都会从改写点击穿 cache,**因此设计目标是:最小化历史改写事件的次数,而不是分层越多越好**。

**量化依据**:

- cache 读 ~0.1x 底价;一次改写事件代价 ≈ `1.15 × 改写后上下文大小`(miss 重读 + 写入溢价),一次性;
- 清掉 D tokens 对剩余 M 次调用的节省 ≈ `0.1 × D × M`;
- 盈亏平衡:M ≈ 10-12 轮后续调用。触发太早或 run 快结束,压缩净亏。

**目标状态**:每 100 轮 run 全程 **2-3 次压缩事件**,每次代价已知、可入账;压缩事件之外历史完全冻结。

## 1. 现状诊断(为什么当前 L1/L2/L3 要重设计)

| 现状组件 | 位置 | 问题 |
|---|---|---|
| L1 per-block 截断(>3K tokens) | `src/compact.py:_compact_oversized_blocks` | 压缩时惰性执行;截断结果与原长无关但按 chars 换算,CJK 下突破自身目标 6 倍 |
| L2 LLM 摘要(触发 70%) | `src/compact.py:llm_compact_messages` | 触发过早(70%);keep_recent=4 条固定;退让阶梯 4→2→0 在 keep_recent=0 时产生不受控 collapse(丢光近期只留 2K 摘要) |
| L3 CONTEXT_COLLAPSE(触发 85%) | `src/compact.py:_context_collapse` | **架构上不可达**:外层触发在 70% 刚过线时执行,此时估值必然 <85%,`allow_collapse` 永远为 False;且 L2 退让阶梯必然收敛,"L2 不够 → defer" 分支走不到。死代码 |
| reactive compact | `src/agent_loop.py` prompt-too-long 路径 | 丢到剩 5 条消息、无摘要、直接丢弃(docstring 自认 teaching implementation),是事实上的最后防线 |

关键触发链:所有调用点(`agent_loop.py` ×3、`agent_teams.py` ×1)均不传 `allow_collapse`,L3 门控在压缩执行瞬间才检查,而触发本身发生在 70%,两者用同一估值 → L3 数学上不可达。

## 2. 事件模型:单一触发线 + 原子合并事件

| 项 | 设计 | 依据 |
|---|---|---|
| 触发线 | **85%**(85K / 100K 预算) | 与 Claude Code ~92%、OpenCode 87.5% 同量级,取保守值 |
| 事件动作 | **原子执行**:三段分级清理(见 §3)→ 结构化摘要 → 落到 ~35-40% | 恰好一次 cache miss;先清再摘同时把摘要 LLM 输入砍掉 60-80% |
| 迟滞 | 事件后记录水位;落点 35-40% + 增长 2-5K/轮 → 下次事件在 40-50 轮后 | 迟滞是唯一的频率控制 |
| 进度守卫 | 事件后释放 < 10% 预算 → 不空转,直接升级摘要 | 防止文本为主会话的清理空转循环 |

被否决的备选:**60% 独立清理层**(初版方案)。在有 cache 的前提下被否决——清@60% + 摘@85% 会在摘要必然发生时产生两次 cache miss(+35K token 等价成本),单次合并事件只 miss 一次。该方案仅在"endpoint 无前缀 cache"分支下重新成立(见 §6)。

同样被否决:**连续滑窗淘汰**(每轮固定淘汰最旧工具结果)——cache 场景下每轮碎一次 cache,是灾难;且改变短会话行为,违背"尽量晚、尽量少"。

## 3. 事件内部:工具输出三段分级

| 带 | 判定 | 形态 | 体量预算 | 理由 |
|---|---|---|---|---|
| recent 窗(在用) | 最近 ~20% 预算(~20K tokens)内的工具输出 | **原文,不动** | ~20K | 是 agent 手上的活,截断有害 |
| 次近带(刚出窗) | 窗外最近的 ~10 块 | **3K 残渣**(head+tail,报错通常在尾部) | ~30K | 保住"回头看报错"的能力;块数 × 常数 = 可预算 |
| 远带 | 其余全部 | **~20 token 占位符** `[cleared: {tool} {args}]`(保留 tool_use_id 满足 API 配对) | → 0 | 真正压总量的力;损失可逆(可重跑工具) |

**分工 invariant**:入口层管单块上界,3K 档管次近带的总量可预算,清理管总和。压缩目标长度与原长**不成比例**是有意的——目标由任务相关性决定,不由输出大小决定;比例映射会让每轮迭代增长失去上界,阈值数学失效。

**层级长度映射(四级级联,各管一件事)**:

| 层 | 位置 | 映射形式 | 常数 |
|---|---|---|---|
| 接口层 | read_file 分页(offset/limit)/ run_command `_truncate_output` | 模型请求时控制 + 上限 | 2000 行 / 30K chars |
| 入口层 | `_truncate_for_context` | 固定天花板 | 110K chars |
| 3K 截断 | `_compact_oversized_blocks`(前移到入栈) | 阶跃:>3K 一律 → 3K | 3K tokens |
| 清理 | 压缩事件内 | 常数占位符 | ~20 tokens |

## 4. 摘要与兜底

- **摘要 prompt**:替换现有 `COMPACT_SYSTEM_PROMPT`,补齐 Claude Code 8 段式核心——任务清单与完成状态、关键决策、文件改动、**下一步动作(next step)**,保证压缩后无缝续做;recent 窗按 token 比例保留(非固定条数)。
- **机械兜底**(替代现 L3 CONTEXT_COLLAPSE):摘要 LLM 调用连续失败时,不换一个 LLM prompt 再试,直接执行"清全部 tool_result + 保留全部对话原文"。**LLM 手段失败退回确定性手段,而不是换一个 LLM 手段**。
- **reactive 路径**(API 报 prompt too long):不再"丢到剩 5 条无摘要",改为清理 + 摘要的强制组合(此时 cache 已碎,无额外代价)。

## 5. 必修的正确性问题(与阈值无关,可先行)

1. **单位不一致 bug**(**已修复**):入口层 110K chars vs 预算 tokens,靠 4 chars/token 换算;CJK 是 1.5 tokens/char(`estimate_tokens`),导致:
   - L1 截到 12K chars 实际 ~18K tokens,突破自身 3K 目标 6 倍;
   - 入口层在 CJK 下根本限不住 token(110K chars 可达 165K tokens)。
   修法(已实施):canonical `estimate_tokens` 移入 `_constants.py`(ASCII 走 `isascii` 快路径),新增 `_truncate_tokens(text, max_tokens)` 按 token 决策与执行截断;`_truncate_output`(7_500 tokens ≡ 旧 30K ASCII chars)、`_truncate_for_context`(60_000 tokens,覆盖最坏情形 CJK 整页 ≈51K tokens,保持"整页不被中段截断"不变量)、compact `_head_tail_truncate`(3K tokens)全部统一走该原语,CJK 回归测试覆盖三层。
2. **reactive_compact 丢弃式实现**:按 §4 替换为清理 + 摘要组合。

## 6. 条件分支(上线前用遥测裁决)

| 待决点 | 数据来源 | 判据 |
|---|---|---|
| **endpoint 是否真有前缀 cache** | verified-030 的 `ephemeral_*_input_tokens` 占比 | 无 cache → 改两段式:60% 独立清理层 + 85% 摘要层(无 cache 时早清纯赚) |
| 85% 是否有收益(压缩到底触不触发) | verified-030 中 `context.compact` 事件数/run | 多数 run 未触发过 → 阈值讨论整体推迟,只做 §5 |
| 工具输出占 context 比例 | 长 run 的 `estimated_tokens_before` 内 tool_result 占比 | <50% → 进度守卫会频繁兜底,考虑上调触发线至 65-70% |
| 次近带是否值得保留(3K 档) | L1 实际截断块的原长分布 | 极少触发 → 简化为两段(原文/占位符) |
| 入口层 110K 是否收紧到 ~50K chars | 同上 | 入口给 110K 只为压缩时砍到 12K 的块占比高 → 收紧 |

## 7. 与现状的差异清单

| 现状 | 新设计 |
|---|---|
| L2 触发 70%,keep_recent=4 条 | 单线 85%,recent 窗按 token 比例(~20K) |
| L3 COLLAPSE(架构上不可达,死代码) | 删除;机械兜底仅在摘要失败时启用 |
| L1 截断在压缩时惰性执行 | 前移到入栈时,之后冻结 |
| 无清理层 | 三段分级(原文 / 3K 残渣 / 占位符) |
| reactive 丢到剩 5 条、无摘要 | 清理 + 摘要强制组合 |
| 压完仍 >70% 会每轮重触发 | 迟滞 + 进度守卫 |

## 8. 测量语义与推迟分支

- **基线断裂**:任何压缩行为变化都会改变长任务上 agent 的实际行为,verified-030(19/30)中触发过压缩的 run 纵向不可比。若遥测显示触发极少,断裂面也很小。
- **推迟分支**:遥测确认压缩几乎不触发 → 只做 §5 正确性修复,§2-4 整体推迟。
- **硬重启条件**:
  1. 单 run 压缩触发 ≥2 次(摘要在压缩已摘要的内容,复利损失已发生);
  2. 任何 run 走到 reactive 丢弃路径;
  3. 打算对比"长迭代任务"跨基线的结果。
- **绑定要求**:实施 §2-4 应与下一轮 benchmark 重跑绑定,新旧数字不入同一张表。

**实施顺序**:§5(正确性)→ 遥测裁决(§6)→ 按裁决实施 §2-4,与重跑绑定。

---

## 9. 实施记录

### 2026-11-26:两级管线 + 机械兜底(替代 §2 的单事件模型)

实施决策采用**两级方案**,触发线先后调整:初版 60%(2026-11-26 上午),同日按显式决策上调为 **85%**(与 §2 单事件模型的触发线一致,但保留"清理→未达标→摘要"的两级结构)。若 serving endpoint 实际有前缀 cache,每次清理会多付一次 cache miss(见 §0 量化),遥测确认 cache 命中后可考虑回调。

已实施(`src/compact.py`、`needs_compaction` 默认阈值、`agent_teams.py`):

| 参数 | 值 |
|---|---|
| 触发线(needs_compaction 默认) | **85%**(`CLEAR_TRIGGER_RATIO`) |
| Stage 1:三段分级清理(无 LLM) | recent 窗 20% 原文 / 次近 10 块 3K 残渣 / 远带占位符(可重跑工具恢复) |
| Stage 1 目标 | **80%**(`CLEAR_TARGET_RATIO`),清理后仍 ≥80% → 显式触发 Stage 2 |
| Stage 2:Claude Code 8 段式结构化摘要 | recent 尾按 token 窗保留,两种窗口大小各试一次,目标 **40%**(`SUMMARY_TARGET_RATIO`);摘要输出预算 **5000 tokens**(压缩比保持 >10:1,8 段可装下精确报错与标识符;2026-11-26 从 2000 上调) |
| Stage 3:机械兜底(LLM 失败 / 摘要被拒) | 清空全部 tool_result 为占位符,保留全部对话文本,零 LLM。"被拒"= 空正文,或按主循环策略重试+续写后仍在 max_tokens 处截断 |
| L3 CONTEXT_COLLAPSE | 删除(架构死代码);`context.compact.fallback` span 替代 |

未实施(留待后续):迟滞水位记录、reactive 路径替换为清理+摘要组合(§4)、可清理工具白名单。

**reactive 丢弃路径的协议修正(2026-11-30,§4 替换前的过渡)**:现有 `reactive_compact` 按条数裁最后 5 条,切点落在 user(tool_results) 上时,保留段的第一条就是没有对应 tool_use 的孤儿结果,原始任务(索引 0)也一起丢掉;主循环把这段历史原样重发,长度错误变成消息协议错误,run 死亡。现已改为**按完整回合裁剪**:切点落在孤儿结果上就推进到下一个 assistant(丢掉那个不完整回合,而不是补全它——这条路是为了缩小,补全会把 finding 里 7 条历史原样保留),原始任务固定放回最前面(首条为 user、agent 仍知道任务是什么)。输出形态恒为 `[msg0] + 自某条 assistant 起的完整回合`,条数 ≤ 1 + keep_recent。§4 的"清理 + 摘要组合"替换仍推迟。

**轮内预算 + 有预算的 Stage 2 守卫(2026-11-26)**

动机:压缩是**轮间机制**。一轮里 5 × 25K 的 `read_file` 并行(125K)会在单轮内溢出,而溢出物**就是被保护的最后一条消息**——
`_graded_clear` 按整条消息划窗且强制纳入最后一条,任何"保护最后一条"的压缩策略都保护了溢出本身。
之前的"尾窗为空就回退到最后一个完整回合"守卫在这个场景下**是错的**:它会把 125K 逐字保留 → 压缩结果超窗 → API 拒绝 → run 死亡;
而现状的空尾窗行为(全部摘要,含新鲜结果)反而是"意外活下来"。结论:**单轮结果质量必须在上游有界,不能指望压缩兜底。**

| 机制 | 位置 | 语义 |
|---|---|---|
| **轮内预算** `MAX_TURN_RESULT_TOKENS = 30_000`(context 的 30%) | `compact.apply_turn_budget`,施加于 `execute_tools_parallel` 返回路径与 `agent_teams` 的组装点 | **背压而非截断**:按 tool_use 顺序先到先得;装不下的结果 (a) `read_file` → 扣留,按**剩余**预算折算给出具体 `limit <= M`(装得下时)或明说"单独重读"(页已自封顶在 `READ_PAGE_TOKENS`,单独读永远装得下;见下文"read 页按 token 封顶");(b) 单次调用且无分页接口 → 截到预算(截断唯一不可避免之处;head+tail 使首行状态存活);(c) 其余 → 扣留(`_withheld_notice`)。扣留结果标 `is_error`,**文本按首行状态契约报告工具的真实结果**(`_outcome`,与 `_cleared_content` 同一处读首行):失败的工具保留退出码与末行、明示"失败是真的、有副作用的命令勿为看输出而重跑";只有真正成功的才写 "ran successfully",并区分"结果未展示"。曾经一律写"执行成功并重试"——同批里 `[exit code 1]` 的命令被改写成成功,模型照做会重复执行已有部分副作用的命令(2026-11-30 修复) |
| **Stage 2 守卫** `_PROTECTED_EXCHANGE_MAX_TOKENS = 32_000` | `_tail_cut` | 最后一条消息超窗时仍保护最后一个完整回合,**但仅当其 ≤ 32K**(= 40K 目标 − 5K 摘要 − ~2K 锚点 − 余量)。尾部超界时**先缩短更早的尾部**:只保留最后一个完整回合,更早的尾部连同旧历史进摘要;连最后一个回合也超界时,**按轮内预算的量纲核算——只量工具结果**:结果 ≤ 30K 说明预算守住了,超出的只是 tool_use 参数(模型输出,预算管不到),该回合仍是手上的活,照常保护;结果本身 > 30K 才是上游失守,只能摘要 |
| Stage 2 单次切分(不重试 divisor) | `llm_compact_messages` | 删除 divisor=8 重试(结果 ≤ 锚点 + 摘要 + 保护尾 < 目标,重试在数学上不可达)。这是**切分点**层面的单次;请求层面的重试见下行 |
| **摘要请求策略 = 主循环策略** | `_create_with_retries` / `_summarize_messages`;常量 `MAX_API_RETRIES` / `RETRY_BASE_DELAY` / `MAX_RECOVERY_RETRIES` 迁入 `_constants.py` 共享 | 瞬时错误(429/503/529、连接错误)指数退避重试;`max_tokens` 截断**不丢弃**:保留部分输出、首次升档(×2,每次续写都要重发全部旧文本,更大的单次上限意味着更少往返)、以"续写、不复述"接续,最多 `MAX_RECOVERY_RETRIES` 次后续写。每次 `create` 独立 generation span |
| **摘要验收** | `_summarize_messages` 末尾 → `_SummaryRejected` → Stage 3 | 替换历史前检查:**正文非空** 且 **最终响应不在 max_tokens 处截断**。任一不满足抛 `_SummaryRejected`(带原因,进 `context.compact.fallback` 的 metadata),`llm_compact_messages` 走机械兜底——旧证据以"清空工具输出、保留全部对话文本"的形态留下。曾接受空文本(只剩 `[Conversation Summary]` 标题)和半截摘要并覆盖有效历史(2026-11-30 修复) |
| **摘要输入 = 结果的证据集** | `_summary_request` / `_summarize_messages`;`is_prompt_too_long_error` 迁入 `_constants` 与主循环共用 | 请求从单一的 `Summarize this conversation:{old}` 改为三段、各标角色:**任务**(锚点,逐字保留在摘要之前)→ **待摘要区间**(old_text,唯一摘要对象)→ **尾部**(逐字保留在摘要之后,"只作上下文,不复述、冲突时为准")。三者恰好是结果的划分 `[0]+[1:split]+[split:]`,摘要器终于对着它摘要将嵌入的证据下笔——此前第 1 段(用户目标在锚点里)和第 8 段(当前状态在尾部里)都是对着它不可能拥有的证据写的。系统提示同步:§1 以任务为准、§8 是"摘要区间末尾的状态,其后逐字消息由此继续"、占位符/残渣"只记事实不补写"。**任务与尾部默认全量;超限时只截尾部**(减半 head+tail → 整个省略,任务和 old_text 永不动)。"超限"的裁判是 API 的 prompt-too-long 拒绝而非常量:代码没有模型真实窗口的来源,`MAX_CONTEXT_TOKENS=100K` 是主循环的输入预算,拿它当摘要预算会在大窗口模型上误截、在小窗口模型上又不够。`_is_prompt_too_long_error` 迁入 `_constants`(status 400 + 多种措辞),主循环 reactive 路径与摘要器共用一个"拒绝"定义。旧证据(Stage 1 已删的原文)**不**在此列——Stage 2 收 `cleared` 是刻意的(预清理质量可超窗口),任务感知的残渣分配是单独设计(推迟,重启条件:摘要后短时间内对已清结果的重读) |

`read_file` 默认 2000 行**保持不变**(显式决策):单页 ≈25K 装进 30K 预算,两页同批第二页被扣留重试——背压对 2000 行页同样有效,500 行只是减少重试次数,不承重。
单结果入口 cap 60K 不变(`read_file` 单页超预算走扣留而非截断,"整页不被中段截断"不变量保持)。

**read 页按 token 封顶 + `char_offset` 续读(2026-11-30,修复长行文件永远读不到)**:行分页的单位(行)可以大于可读单位(预算)——单行 25,000 汉字 ≈ 37.5K tokens,`read_file(limit=1)` 照样超 30K,预算层按"token 随行数线性缩放"算出的 limit 是 0,再被 `max(50, …)` 兜成"limit <= 50",没有任何行数能成功;工具自己的 `MAX_READ_SIZE` 字符截断同病(单行 >102K 字符时提示 offset/limit,limit=1 还是同一切点,行尾永远够不到)。现改为:`read_file` 自己把页封顶在 `READ_PAGE_TOKENS = 0.9 × 轮内预算`(27K,页眉/续读指针留余量),超限时在**字符边界**切片(多行页优先在整行后切),输出 `[chars a-b of n in this range]` 子页眉和 `Range continues at char b: use read_file(path, offset, limit, char_offset=b)` 续读指针,新增 `char_offset` 参数。于是单页**构造上**就装得进一轮预算、也碰不到入口层 cap;预算层的 read_file 扣留只剩"多读同批、剩余预算不够"一种情形,`_readfile_limit_advice` 相应改为按**剩余**预算折算 limit(装得下就给具体值,连一行都装不下就明说"单独重读"),去掉 floor。`MAX_READ_SIZE` 随之删除——它是最后一个没统一到 token 量纲的截断(§ CJK 修正)。

风险:遵从是行为性的——模型若无视扣留提示重复同一批次,每次烧 1 个 iteration(不会撑爆 context)。遥测盯"每 run 扣留提示次数 / 重复批次";若出现重复批次,升级为"第二次强制截断"。

**单一保护边界(2026-11-26)**:Stage 1 与 Stage 2 原各自计算一个 20K 尾窗——在生产中二者本就重合(Stage 2 只在 ≥80K 触发,`min(20K, 总量//4)` 恒取 20K;窗内消息 Stage 1 不碰,清理前后 token 相同,Stage 2 的 20K 走到 Stage 1 边界刚好填满),靠巧合一致。现已统一为 `_recent_window_start` 算出的**一个**索引:Stage 1 清理其外,Stage 2 摘要其外(`_tail_cut`)。窗口 `min(20K, 总量//4)` 只算一次(生产恒 20K,小历史按比例缩以保持可测)。

- 删除 `_split_by_tail_window`;"强制纳入最后一条"的守卫并入 `_recent_window_start`(轮内预算保证其可负担),32K 上限由 `_tail_cut` 承担;
- 落刀方向从**向前 snap** 改为**向后退到开场的 assistant**:原来走到 user(tool_results) 停下时会把刚纳入窗的消息推进摘要,现在 tool_use/tool_result 对完整且窗内消息不丢;
- 残渣带在 Stage 2 时进摘要而非逐字存活——Stage 2 本就是"清无可清"的阶段,残渣正是剩余质量;摘要 LLM 已能看到它们(序列化全量),把报错事实写进第 4 段;
- 压缩后形态恒为:`[msg0] + [summary] + [ack] + 保护窗(从某条 assistant 起逐字)`。

**常数按量纲分类:窗口度量为比例,信息度量为绝对值(2026-11-26)**

分母 `MAX_CONTEXT_TOKENS`(暂为常量 100K;后续来自模型配置,语义是**输入预算** = 窗口 − 输出预留)。

| 窗口度量(随 C 缩放) | 比例 | 派生值 @100K |
|---|---|---|
| 触发线 / Stage 1 目标 / Stage 2 目标 | 0.85 / 0.80 / 0.40 | 85K / 80K / 40K |
| 保护窗 `CLEAR_RECENT_RATIO` | 0.20 | 20K |
| 残渣带质量 `CLEAR_RESIDUE_RATIO` | 0.30 → 块数 = ⌊0.30·C / 3K⌋ | 10 块 |
| 轮内预算 `TURN_BUDGET_RATIO` | 0.30 | 30K |
| read 页上限 `READ_PAGE_TOKENS` | **派生**:0.9 × 轮内预算 | 27K |
| 守卫上限 | **派生**:0.40·C − S − M | 32K |

| 信息度量(绝对,不缩放) | 值 | 理由 |
|---|---|---|
| 残渣尺寸 `MAX_TOOL_RESULT_TOKENS` | 3K | 一段摘录的有用尺寸 |
| 摘要预算 `SUMMARY_MAX_TOKENS` | 5K | 8 段密度上限,放大 = 稀释 |
| 短结果阈值 | 80 | 与占位符成本持平 |
| 命令输出 / 入口 cap / read 默认页 | 7.5K / 60K / 2000 行 | 工具自身的分页与有用尺寸(read 页的 token 上限随预算派生,见上表) |

**一致性约束**:轮内预算必须让守卫永远够格——`0.30·C ≤ 0.40·C − S − M ⟺ C ≥ 80K`。不靠改信息度量去凑,
而是 `MAX_TURN_RESULT_TOKENS = min(0.30·C, 0.40·C − S − M)`,任何窗口下不变量成立,C ≥ 80K 时退化为纯 0.30。
但要注意**两个量纲不同**:预算只量工具结果,32K 守卫量的是整个尾部(结果 + tool_use 参数)。`min` 保证的只是
"一整份预算的结果装得进尾界(留 ~2K 给参数)";参数是模型输出,预算无法约束。因此"守卫永远保护预算放行的回合"
这一条**由 `_tail_cut` 按结果核算来保证**(失守判据与 `apply_turn_budget` 用同一把尺:`_tool_result_tokens` 只量内容),
而不是靠 `预算 ≤ 守卫上限` 这个数值比较——后者曾让一个守规矩的回合(29K 结果 + 4K 写入参数 = 33K)被整回合摘要,刚读回的原文消失(2026-11-30 修复)。
派生值全部在 `compact.py` import 时计算(`_scaled()`),测试 `TestDerivedRatios` 固化:派生值复现原校准绝对值、
预算 ≤ 守卫上限、清理地板 50% 结构成立;`TestTailCut` 固化守卫三段候选(整尾 → 只留最后回合 → 按结果核算)。
`apply_turn_budget` 随之从 `_constants` 迁入 `compact.py`(它因压缩不变量而存在)。

已知边界(显式推迟):按结果核算后,一个参数极大(> ~47K)的回合受保护会让压缩结果越过 85K 触发线、下一轮再次触发压缩
(摘要退化一层,不会致死;下一个正常回合到来即自愈)。重启条件:遥测出现压缩后 `estimated_tokens_after` ≥ 85K,或单 run 内
`context.compact` 间隔 < 5K 的连续事件——届时再加一条由触发线派生的硬上限(`0.85·C − S − M`)。

已知边界:read 页(2000 行 ≈ 25K)是绝对值,C < ~80K 时占窗口比例变大,背压会更频繁触发(显式决策:2000 行不动)。

**L1 预处理移除(2026-11-26,修复保护顺序倒置)**:原管线在分级清理之前对全部消息执行 >3K 截断(`_compact_oversized_blocks`),把 recent 窗内的新鲜超大结果(agent 正在用的东西)也砍成 3K——与"先保护、后截断"的设计直接矛盾。已移除该预处理,其窗外职责(列表 content 的逐子块截断、图片替换)移植进残渣带。结果的生命周期现为纯粹三代:窗内原文(≤60K 入口 cap)→ 出窗 newest 10 → 3K 残渣 → 占位符;3K per-block cap 不再存在于管线中,单块上界由入口层(60K)承担。

**远带不再是"一律占位符"(2026-11-26)**:`_cleared_content` 对被清结果做两件事——(a) **≤80 tokens 的短结果原样保留**(占位符本身 ≈55 tokens,替换更短的结果一个 token 都不省,却毁掉一条确认或单行报错;与 Claude Code 逆向观察到的"只清超过 ~100 字符的结果"同原则);(b) 长结果的占位符**嵌入难以重建的事实**,来源遵循**状态在前契约(status-first)**:命令类工具(`run_command`、后台任务)非零退出时以首行 `[exit code N]` 开头(`_constants.exit_status_header`),其余 7 个工具失败时本就以 `Error: ...` 开头——压缩**读首行**,不解析正文。这是把"消费侧正则提取"回退为"生产者契约"的结果:首行状态在所有 head+tail 截断(入口层 60K、残渣 3K)下自动存活,零特殊逻辑;模型每轮第一行即知成败。失败**类型**(traceback 异常行 / pytest 汇总)工具无法预知、确在末尾,仅在存在失败证据时 lift 末行;`is_error` 语义保持"工具执行失败"(权限/截断),退出码非零不置位(API 语义:命令失败 ≠ 工具失败)。尾部 `Exit code: N` 的 legacy 识别已删除——契约生效后不再支持恢复契约前的旧会话压缩(旧会话的失败结果被清时丢失退出码,仅此一处退化)。机械兜底(Stage 3)走同一函数。

    对清理地板不变量的影响:远带质量从 →0 变为 → Σ(短结果),典型 run(确认类结果 ~20 tokens)≈ 数 K,可忽略;若短结果分布异常(大量接近 80 tokens)地板会抬高,"L>80% ⟺ 文本>30K" 的阈值相应左移——80 为可调常数,遥测看远带实际质量再定。

    **清理幂等(2026-11-30,修复重复清理抹掉首次保留的失败原因)**:占位符带事实时可达 ~80–180 tokens,超过 80 的短结果豁免线;而它的首行是 `[Tool result cleared…`,不是状态头,`_hard_facts` 读不出任何东西。于是再清一次(摘要失败后 Stage 3 机械兜底处理的就是 Stage 1 的输出,**同一次压缩即触发**;下一轮压缩的远带也会再见到上轮占位符)会把退出码和异常类型全部抹成空占位符。现以 `_is_cleared(text)` 按**前缀**识别本模块产出的合成结果——清理占位符 `[Tool result cleared to save context.` 与预算层扣留通知 `[Output withheld:`——`_cleared_content` 对其原样返回(`_graded_clear` 的身份比较随之保持逐字)。它们已经是最小形态、携带其生产者特意保留的事实,再清只会丢信息;代价是每个占位符多占 ≤ ~125 tokens。前缀识别而非块上的结构化标记:块是 API 消息内容,多余键可能被 API 拒绝或在会话持久化时丢失。

**序列化层截断修正(2026-11-26)**:`_serialize_messages` 不再截断 tool_result(500 字符截断是分级清理出现之前的成本边界残留;现在可序列化的工具结果已被 Stage 1 结构性地钳在残渣预算 ≤30K tokens,再截只会二次破坏残渣特意保留的报错尾部)。tool_use 参数的截断保留但改为**按键截断**(`_serialize_tool_args`):短参数(path/command/pattern/offset)全量保留(盲切 JSON 前缀会把排在长值之后的结构信息切掉),仅对超 200 字符的单值(内嵌文件内容的 content、old_string/new_string)截断并标注原长——截断性质为**注意力/成本策展而非安全边界**(tool_use 参数受入口层 cap 与"已进入 context"双重约束,序列化输入上界就是 context 本身):内嵌 payload 在盘上可再观测(P1)且摘要被禁止重现代码、常为后续 edit 取代的过期版本、write-heavy 会话(如 PRDBench DEV)中可占旧上下文 30-50%,全量传递只会按全价重读摘要用不上的字节。若遥测显示第 3 段写不出准确函数名,修法是内容感知的 cap(抽取签名行)而非取消截断。

**进度守卫的替代说明**:§2 表中的边际判据(释放 <10% → 升级)未单独实现;Stage 1→2 的升级由绝对判据(清理后 ≥`CLEAR_TARGET_RATIO`)承担,完全无效的清理(F<5%)已被绝对线兜住。两者仅在"释放 5-10%、落点 75-80%"的窄带行为不同(实现返回不摘要,守卫会升级),该带在当前落点分布下为小概率;若遥测出现单 run 内 `context.compact` 间隔 <5K 的连续事件,再补边际判据。
