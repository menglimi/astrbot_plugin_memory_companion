## 2.6.11 - 2026-11-30

### 使用反馈整改：回退兜底、向量召回与槽位平衡

- 请求钩子默认等待预算从 1 秒调整为 2 秒，硬上限从 8 秒收紧为 3 秒；性能预设、配置页和已保存的覆盖值一并按新上限校准。等待时间仍不含向量/重排 Provider 的模型调用。超时后只复用 30 秒内、Bot/人格/用户/场景完全一致的人物卡热缓存，不查数据库、不重试检索；同一会话的重复超时警告按 60 秒汇总，失败或取消时记录阶段耗时。
- 向量相似度默认门槛从 0.34 调整为 0.30。使用记录显示词面门槛挡掉了大量已有向量的候选，降低默认值让语义相关但词面弱的记忆有机会进入排序；这不绕过向量阈值，也不代表所有零注入场景都已消除。
- 明确询问“记得 / 我说过 / 你忘了”的历史线索时，不再被短追问或最近上下文抑制条件误挡；群聊中明确 @Bot 或按名字指向 Bot 的消息，也不再仅因被判定为上下文承接而屏蔽长期记忆。普通近轮追问仍保持抑制。
- 每个检索槽位的运行时配额都不超过 top_k 的一半，Bot 自我时间线默认从 4 条降为 2 条；即使显式关注某类记忆，单一槽位也不能占满结果。高级槽位参数只在已登记的 `context_orchestration_advanced` 配置组调整。
- 合并 2.6.10 的定时任务采集与恢复修复后，摘要恢复不再一律隔离身份不全的批次：来源可能属于定时任务、且只缺平台等可核实字段时，按 `memory_summary.recovery_identity_retry_seconds`（默认 3600 秒，范围 60–604800）延后复核；真实平台、Bot 或目标互相冲突的批次仍然隔离并保留原始事件。该键在旧配置里缺失时由默认值生效，不做自动迁移。
- 对向量候选的分批大小不做未经测量的下调：它不是全库候选上限，向量检索仍会分块扫描全部符合范围的候选；当前没有低成本、可复用的全库数量来源，故不在每轮请求中增加 COUNT(*)。
- 人格恢复继续沿用严格身份校验、人格元数据持久化和冲突批次隔离；本版不放宽历史人格隔离，也不执行数据库迁移。

娜莉灵本地修改与实际体验贡献：针对换号后的短时漏注入、向量候选被词面门槛过度过滤、短回忆追问误抑制和时间线槽挤占结果等实际使用问题，补上有边界的缓存回退、召回校准与槽位配额；冷缓存不会触发额外数据库工作，主请求超时仍可正常回复。

## 2.6.10 - 2026-11-30

### 定时任务采集与摘要恢复

- AstrBot 定时任务执行事件跳过普通聊天采集。恢复旧摘要时，只有同一窗口有一致的真实平台和机器人归属，才将旧定时任务记录纳入；无法核实且还没创建批次的窗口进入退避（陪伴插件 #942）。
- 摘要保留饮食、活动和礼物等已证实的具体名词，方便后续按原有话题召回。
- 修复跨窗口召回、时间范围匹配、跨群召回和手动关系编辑同步，强化人格隔离与候选去重。
- QQ 合并转发补齐来源归属并保留外层消息时间；召回支持来源面配置、授权查询和诊断（#101、#104、#106、#107、#108）。
- 改进 SQLite 读取、向量精度和性能分档，数据库整理增加磁盘空间检查（#102、#109、#110）。
- 面板新增全局设置搜索、本地化文案，改进主题、导航、移动端滚动和人物页的原位刷新（#99、#103）。

### 人格身份与摘要恢复（人格分辨区分：一个人格一份记忆）11-28-后合并补上的

- 新建摘要批次一并保存当前 persona_id。Bot QQ 号更换、后台恢复或旧批次重试时，批次可从自身身份元数据与事件来源交叉校验；避免采集层已经识别人格、批次层却丢失人格而被跳过。
- 摘要恢复遇到身份字段缺失或互相冲突时，隔离批次并保留原始事件，不再每小时重复尝试和刷警告；隔离批次可在面板查看与控制释放，冲突未解除前重新排队仍会被拦截。不猜测人格、不把不同人格合并。
- 使用场景说明：更换 Bot QQ 号后，新建摘要批次会记录当前人格，避免恢复因缺少 persona_id 被跳过；缺少人格或身份冲突的旧批次只会被隔离并保留原文。本版不会自动找回旧 Bot 号下约 8,934 条历史记忆，也不会改写历史记忆归属或跨 Bot 号合并；普通用户不要直接修改数据库或执行 SQL。
- 娜莉灵本地修改与实际体验贡献：基于换 Bot QQ 号后旧记忆不可见、摘要恢复持续报告身份缺失的真实使用场景，补全批次人格落库并停止结构性失败的无效循环。

## 2.6.9 - 2026-11-24

- 安装包使用宿主已提供的 AstrBot，避免 pip 重复安装宿主框架。修复 v2.6.8 标签未包含的依赖调整。#105
- 页面接口、原文采集、陪伴联动和后台 JSON 写入统一使用 AstrBot 的插件日志。
- 运行预设和面板配置通过 AstrBot 的配置保存接口持久化。
- GitHub 源码 ZIP 排除开发测试。

## 2.6.8 - 2026-11-22

### 跨群记忆

- 同一用户近期在另一个群公开说过的话，可在当前群作为续接参考；默认开启，所有群生效。
- 只取该用户自己的发言，不取其他群成员或 Bot 内容，不暴露群号/群名。
- 群聊到私聊、私聊授权后到群聊两条原有方向保留。
- 配置新增 `memory_injection.cross_window_group_to_group_enabled`，担心群间串话时可关闭。

## 2.6.7 - 2026-11-22

### 后台整理与面板

- 重启后恢复积压整理，轮换处理符合条件的会话。保留批次工作租约，模型失败后按退避时间重试，修正同轮用完小时额度和历史窗口的状态归类。每会话每小时调用上限可设为 `0` 表示不限。#77 #79 #92 #93
- 人物面板与完整控制台显示积压和等待原因，修复「亲近的人」徽章与抽屉关闭按钮的样式冲突。#78 #98
- 自动消化例行跳过明细改为调试级别，完成和失败仍按原级别记录。#94 #97

### 采集、检索与兼容

- 通过群聊采集门槛后再读取宿主会话的人格，减少群消息对 AstrBot 主库的访问。向量检索支持启动预热和增量同步，复用未变更的行与向量，并刷新并发变更后的权限状态。#73 #89 #90
- 嵌入、重排单次超时各可配置到 10 秒，单轮请求钩子的远程模型调用共享 12 秒等待额度。独立后台任务使用自己的超时设置。#91 #94 #96
- 整合工具参数兼容、请求提示词前缀稳定性、时间窗索引和显式召回修复。通过授权关联的私聊身份可跨平台召回，隔离自动沉淀的核心记忆，并在放弃总结批次前明确提示原文会被删除。#75 #80 #81 #83 #85 #86 #87 #88 #95

## 2.6.6 - 2026-11-10（优化与修复整合）

### 人物卡与身份关联

- 整合同一 user_id 在不同 Bot / 平台下的人物卡，汇总记忆数量与 Bot 标签，保留分量最高记录的展示资料。
- 人物卡详情、名称、分量修改与人物操作使用一致的范围，避免卡片已合并但修改只落到其中一条记录。
- 接入明确关联且处于有效状态的统一人物身份；私聊记忆、历史导入、摘要、检索缓存与候选查询保留关联。跨平台、跨 Bot 的延续只适用于明确关联的私聊身份，ACL 拒绝和严格会话隔离继续生效。
- 相同内容去重保留人物关联，不把不同的明确身份合并成同一条记忆。

### 工具兼容与检索诊断

- 工具参数统一投影为模型服务可接受的结构，补齐数组元素类型，展开联合分支并过滤空枚举；运行时仍使用完整契约校验请求。
- 保留主线对 CronJob 记录与工具回执的保护，修复参数说明合并书写导致的工具注册兼容问题。
- 修复同会话历史记忆被平台预筛选误拦截的问题；置信度采用与写入侧一致的门槛，诊断记录具体原因。
- 注入日志持久化各类记忆的选中数量、名额和未选中原因，面板同时保留跨窗口标记、Bot 记忆分布与自动消化状态。

### 数据库与响应延迟

- 删除和状态更新接入数据库重连恢复；重开失败返回可诊断的 503，避免把失败误报为删除成功，并防止恢复时接入空库。
- 合并初始化与关闭的并发保护，初始化等待者取消后复用仍在运行的任务；作用域数据库按线程复用连接并统一释放。
- 核心记忆与近期时间线使用独立读连接，静态记忆上下文并发读取；时间查询保留主线的表达式索引及查询优化。
- 插件自身处理预算默认 1 秒，嵌入、重排单次最多 2 秒且独立计时；同步 Provider 移到线程执行，超时不等待取消清理。
- 未闭环话题遵守解决状态与有效期，减少近期重复复述；历史平台名不再被当作具体 Bot 归属。
- 补齐 Private Companion V2 的只读用户记忆计数能力，保持身份、窗口和调用方校验。

### 发布整理

- 插件元数据、Python 包版本、README 与面板缓存版本统一为 2.6.6。
- 清理旧三维终端遗留的注入状态资源，补充 MIT 许可证，排除本地诊断、测试环境和工作记录。

## 2.6.5 - 2026-11-06（Bot 经历时间线）

### 问题修复（来自上游 issue #46 / #47 / #54 / #55 / #56 / #60 / #61）
- **#61 磁盘写放大**：`ScopedStore` 原来每次操作都新建 sqlite 连接并立刻关闭，每次连接都要重设 `journal_mode=WAL` / `synchronous=FULL`，机械盘上把 WAL 与 fsync 成本放大数倍。改为每线程复用一条长连接，事务嵌套复用外层事务，`close()` 统一回收所有线程的连接。
- **#61 附带修复（Windows 文件锁）**：连接默认 `check_same_thread=True`，插件关闭时在线程池线程里 `close()` 会抛 `ProgrammingError` 并被静默吞掉，导致 sqlite 句柄不释放、数据目录删不掉。改为 `check_same_thread=False`（连接仍按线程隔离）。
- **#54 严格 provider 的 400**：把契约 schema 整份当成 tool parameters 发给模型，`const` / `oneOf` / 无 `items` 的数组等写法会让 Gemini 等严格 provider 直接 400。新增 `core/tool_schema.py`，把契约转换成标准 JSON Schema 子集：`const: ""` → `pattern: "^$"`，`const: 其他` → `enum`，剥掉 `null` / `[]` 的 enum，数组补 `items`，`oneOf` / `anyOf` / `allOf` 保留结构只递归清洗。`query_session` / `event_query` 的全部工具参数绑定改走这个转换。
- **#47 全表扫描**：`julianday(...)` 包住时间列，任何索引都用不上。新增四个表达式索引（`occurred_at` / `created_at` / `updated_at` / `COALESCE` 组合）并在建好后对 `memories` 单表 `ANALYZE`，查询计划从 `SCAN memories` + `TEMP B-TREE` 变成 `MULTI-INDEX OR`。
- **#55 / #56 / #60**：docstring 里的 `confidence/importance` 已拆成四行独立参数；`sanitize_request_history()` 的主动消息清理默认关闭，不再按工具名单独删行，避免 `[CronJob]` 记录和 `role=tool` 回执被误删后导致 `tool_calls` 孤儿。
- **#46**：写入侧的 `owner_bot_id` 已使用真实 bot 号，不再写成 platform 名（存量仅剩 9 行 `webchat` 与 22 行 `astrbot` 历史数据）。

### 面板：深色/浅色选择不再丢
- 主题原来只存浏览器 `localStorage`，部分 WebView（手机端、内置浏览器）重开页面会清空，表现就是「选了深色，下次打开还是白的」。
- 新增 `POST /ui-preferences/save` 把选择写到 `data_dir/ui_preferences.json`；`GET /ui-preferences` 一并返回 `dark_mode`。打开面板时先用本地缓存保证首帧不闪，连上后端后再用文件里的值校正。
- 单独开一个 POST 路由而不是给 `/ui-preferences` 加方法：AstrBot 的 `register_web_api` 只在「路由 + 方法列表完全一致」时替换旧条目，改方法列表会在插件重载后残留旧 GET 条目，请求先命中旧 handler 返回 503。

### 面板：`/bots` 路由补策略声明
- 新增的 `/bots` 只读端点漏了 `UI_READ_ENDPOINTS` 声明，面板策略自检会判定「没有显式策略」，补齐。

### 面板：跨平台路径守卫
- 修复非 Windows 平台（CI 的 Linux）上 `C:\Windows\win.ini` 这类 Windows 绝对路径被 `Path()` 当成相对路径、拼到当前目录后绕过数据目录检查的问题：`_resolve_page_path()` 现在显式拒绝盘符与 UNC 路径。

### 测试
- 修掉 40 个因行为变更而过时的断言：预设默认值（`top_k` 8 / `max_item_chars` 240）、星图视图已删除、跨群同人可见、摘要校验改为「至少两个实词命中」、`injection-status.js` 已移除、隔离批次改为真删原文、情绪衰减测试改用相对时间。
- 新增 `ScopedStore` 连接复用、`tool_schema` 契约转换的单元测试。


### 新增：Bot 自己的经历记忆
- 总结时额外产出一条 Bot 视角的脱敏经历（`self_experience`），40-80 字，只写「我做了什么、感受到什么、留下什么印象」，不写对方隐私、不复述他人原话。
- 以 `bot_self` 可见性写入 `self_action`，跨会话、跨群可见——她在群 A 经历过的事，在群 B 也能想起来。
- 开关：`memory_summary.self_experience_enabled`（默认开）、`memory_summary.self_experience_max_chars`（默认 200）。

## 2.6.4 - 2026-11-06（记忆体检修复）

### 消化链路
- 修复自动消化调度器从未启动：`_spawn_background` 的启动宽限期会把任务直接关闭，补 `defer_during_grace=True`。
- 清理孤儿批次：1,158 条 `pending/retry_pending` 没有任何原文事件，永远不可能执行，新增 `close_orphan_retry_batches()` 一次性归入 completed。
- 老会话绕过门槛：最旧超过 2 天且至少 2 条原文的会话走 `force`，不再卡在 `min_events=12`（518 个 backlog 会话里 335 个达不到门槛）。
- 修复 drain 传 `scope="unknown"` 导致窗口查询恒为空的问题（空 scope 改传空串）。
- 每轮消化顺带执行核心记忆自动沉淀，并加「自动消化跳过」诊断日志。

### 核心记忆
- 自动沉淀从 24 小时维护循环挪到消化循环（每轮都检查）。
- 同名块改为合并更新（保留最近 20 条事实），不再因 label 冲突导致永远只有第一条。
- 样本从最近 400 条扩到 1,200 条，每桶门槛从 3 条降到 2 条。

### 摘要校验
- 「摘要正文与本批原文缺乏对应」从硬错误降级为警告：只要有一个实词能在原文找到就保留本批，只有完全无依据才判编造。此前该判定直接冻结整批并重试。

### 注入
- `suppress_memory_on_low_information`、`suppress_memory_on_topic_shift` 默认改为关闭抑制：真实聊天里短句占多数，抑制会让记忆长期不出现。
- `relax_keyword_min_hits` 默认开启：查询词命中 1 个也进入候选。

- `memory_injection.top_k` 默认 4 → 8。

### 修复：待修复批次「全部放弃」不生效
- 批量释放循环把 API 返回又套了一层 `.data` 去读 `released`，读到的永远是 `undefined`，第一次请求后就 `break`，进度文案显示 0 且不再继续；`run()` 的完成提示同样读不到条数。
- 改为兼容内层/外层两种返回结构，进度按真实条数递增，完成提示显示「已放弃 N 条」。
- 后端实测：33 条隔离批次 + 655 行原文，一次 `discard` 1.01 秒完成，非性能问题。

### 面板
- 总览新增「自动消化」卡片（状态 / 上次结果 / 上次完成时间 / 最近错误），可直接跳转排队中。
- `/stats` 暴露 `summary_drain`。
- 清理 app.css 里 125 行星图残留样式（17 个类，零引用）。

### 默认值（拟人化调优）
- 记忆槽位：`self_timeline_limit` 2→4、`conversation_summary_limit` 2→3、`stable_memory_limit` 3→4、`persona_memory.max_items` 4→6。
- 核心记忆：`max_blocks` 8→12、`max_chars` 800→1200、`auto_distill_max_blocks` 3→6。
- 总结节奏：`min_events` 12→8、`trigger_event_count` 12→8。
- 画像：`daily_success_limit_per_person` 1→3、`daily_attempt_limit_per_person` 2→6、`min_independent_evidence` 3→2。
- 注入单条 320→240 字：条数更多、每条更短，更像人嘴里的细节。
- 衰减分阈值 75→65：在乎的人淡得慢一点。
- 跨窗口衔接 30→120 分钟；细节清晰期 45→30 天（近一个月的事记得清）。
- 同步 `core/operations.py` 三档预设与 `core/service.py` 运行时兜底；`DEFAULT_CORE_MEMORY_CHARS` 800→1200、`DEFAULT_MAX_ITEM_CHARS` 320→240。

### 批次视图拆分
- 「导入」下拆成三个独立入口：**待修复批次**（quarantined，可逐条 / 整批重新排队或放弃）、**排队处理**（pending，只读）、**已处理批次**（completed + no_memory，只读，标注「已总结 / 无新增记忆」）。
- 总览三个 KPI（待处理批次 / 待修复批次 / 已处理无新增记忆）分别跳到对应视图，不再挤在同一个页面里。
- 后端新增 `list_processed_batches()` 与 `/maintenance/summary_batches?state=processed`；缓存串升到 `2.6.2.5`。

# Changelog

本项目遵循面向用户体验的版本记录。日期使用北京时间。

## 2.6.3 - 2026-11-06

> 修消化（记忆真正记得住）+ 注入增强 + 跨群「一个人的记忆」+ 自动沉淀。

### 消化链路：新增全局积压消化
- 以前只有「这个会话来新消息」才会触发总结，老会话的原文会一直躺在 timeline 里没人处理。
  现在新增后台消化调度：启动后延迟 120 秒开始，每 10 分钟扫一轮，把「未总结且没有排队批次」的会话
  按最老优先补上总结，每轮最多 5 个会话（`memory_summary.auto_drain_*`）。
- 清理「孤儿批次」：没有任何原文事件的 pending/retry 批次直接归档为 completed，不再占着「待处理」的数字。
- 实测基线：未总结原文 28,078 条，其中 20,506 条从未被分配批次；孤儿 retry 批次 1,158 条。新调度会逐步消化。

### 注入增强
- `memory_injection.top_k` 默认 4 → 8；长问题（40 字以上或含多个问号）自动 +2（上限 20），
  时间类问题保持更宽的召回。
- `retrieval_advanced.dedupe_content_ratio` 默认 0.0 → 0.85：内容高度相似的记忆在注入前合并，省上下文。
- `memory_summary.min_events` 20→12、`trigger_event_count` 20→12、`trigger_interval_minutes` 60→30：
  更早开始总结，不用攒一大坨。

### 跨群「一个人的记忆」
- 同一个人在 A 群说过的话，本人在 B 群时也能被回忆起（`same_person_other_group`）；
  别人的群公开记忆仍然不可见，隐私边界不变。
- `visibility.allow_group_public_in_private` 默认 False → True：私聊里可以带出群聊公开记忆（可在配置里关）。

### 自动沉淀
- 维护任务每轮从高重要度的长期记忆里挑事实，补成核心记忆块（默认最多 3 块，不覆盖你手写的块）。
- 新增配置：`core_memory.auto_distill_enabled` / `auto_distill_max_blocks` / `auto_distill_min_salience`。

### private_companion v2 联动
- 向 private_companion 7.x 的 `_private_companion_memory_providers` 注册表注册外部记忆 provider
  （协议 `companion.external-memory.v1`，声明 `handles_model_memory=False`）：
  私聊回复前它会调用本插件的 read 召回记忆并注入「【外部记忆参考】」，记忆面板的 summary 统计也走本插件。
- 注册在插件启动后后台重试，private_companion 比本插件晚加载也能接上；插件停止时自动注销。
- 原来的 v1 探测（`get_memory_companion_bridge()`）保持不变，两条路互不冲突。

## 2.6.2 - 2026-11-06（本地补丁）

> 删掉三维终端面板，控制台显示优化。

### 删除三维终端
- `modern.html` 的三维场景移除，改成跳转到控制台（旧配置/缓存打开也不 404）。
- 删除 `assets/index-URVgTPOQ.js`、`assets/index-CWNk7gDr.css`、`fonts/`（4 个 MiSans 字体约 19 MB）、
  `archives/`（80 个死数据 txt）、`injection-status.css/js`、`summary-status.js`。
- 保留 `assets/*.glb` 与 `cinema-3d.bundle.js`，控制台的终端模式仍可用。
- 默认 `appearance.ui_style` 回到「控制台」。

### 控制台显示优化
- 配色首帧缓存：`appearance.theme` 对应的 palette 写入 localStorage，刷新/重载不再闪默认紫。
- 深浅切换加 0.3s 过渡（`prefers-reduced-motion` 下关闭）。
- 移动端（≤640px）：导航改底部条、子菜单浮层、抽屉全宽、卡片单列、顶栏紧凑。
- 卡片/KPI/列表 hover 与抽屉滚动条细节打磨。

### 总览 KPI
- 11 个总览指标卡换成渐变描边卡：图标、色调光晕、渐变数字、悬停抬升、入场阶梯动画。
- 每张卡可直接点击跳转：记忆总量/私聊/群聊/原文/会话记忆 → 记忆库对应筛选，用户档案 → 用户档案，
  核心记忆 → 核心记忆，开放线程 → 导航，待处理/待修复/已处理 → 待复核区。

### 知识星图：删除
- 「知识星图」视图整块移除（导航入口、总览入口、画布代码约 49 KB）。总览的「时间线事件 / 关系边」
  两张卡改为跳转到记忆库，不再指向星图。

### 面板细节
- 核心记忆：每个块可「删除此块」，二次确认后调 `/core-memory/delete`，删完刷新列表。
- 待修复批次：单条重试/丢弃的忙碌动画最短 3 秒，慢设备上也能看清状态再跳转；「全部重新排队 / 全部放弃」改成分批执行（每批 10 条），忙碌层实时显示「已放弃 x / y」「已重新排队 x / y」，不再一次请求干等。
- 待修复批次分两个页签：「待修复」（隔离失败，可重试 / 放弃）与「排队中」（正常排队等总结的批次，只读），
  避免把「待处理 400 条」误当成 17 条故障。
- 「放弃」现在是真删：连批次持有的原文事件一起从 timeline 物理删除（DELETE 会触发 FTS 索引与
  tombstone 清理），不再只标记 summarized_at、把原文留在库里占空间。
- 总览 KPI 口径澄清：「待处理批次」= 正常排队等总结的批次（不是错误），「待修复批次」= 总结失败被隔离的批次（冻结原文 x 条），避免两者被误读成同一个数。
- 总览新增「Bot 记忆分布」：按归属 Bot 分块，显示 Bot 名字（取自人格设定）与记忆条数，点名字直接进记忆库并按该 Bot 过滤；未标记归属的旧数据显示「未标记归属」。
- 记忆检视顶部新增 Bot 分区条：「全部 Bot」+ 每个 Bot 名字·条数，点一下只看这个 Bot 的记忆。
- 页面资源版本串升到 `?v=2.6.2.2`，强制浏览器拉新脚本，避免旧缓存让改动看起来「没生效」。
- 人物页：卡片从大方块改成横向圆润条块，头像 36px、摘要一行，一屏能看更多人。
- 历史聊天：QQ 号预览失败或没读到消息时给出明确提示（号填错 / 时间范围没覆盖 / 连接不支持），不再静默。
- 最近注入日志：每条记忆标出「私聊· / 群聊· / 档案· / Bot·」，跨窗口注入标「↔跨窗口」，
  便于确认群聊与私聊之间的记忆互传。

### 核心记忆
- 核心记忆卡片新增「从记忆提炼核心块」：把现有记忆按私聊 / 群聊 / 档案 / 全局各汇总成一条候选块，
  确认后批量写入，之后可在列表里逐条改或删。核心块本身不会自动生成，空库时面板会提示先聊几轮。

### 配置面板
- 每个模块只把最常用的几项摆在明面，其余收进「高级项（N 个）· 一般不用改」折叠，避免一屏几十个输入框。
- 完整配置仍在 AstrBot 插件配置页，两边改同一份配置。

### 群聊记忆补全
- `conversation_memory.capture_group_messages` 默认值从「关闭」改为「开启」：群聊里 @ 机器人、
  回复机器人或命中关键词的发言会写入记忆，私聊时才有素材想起群里聊过的事；群聊普通闲聊仍不记录。
- 本机配置同时把 `scope_control.group_capture_enabled` 打开（原来关着，等于群聊完全不捕获）。
- 想让私聊直接看到群里的公开记忆，还需在「隔离与可见性」里打开「私聊可见群公共记忆」
  （`visibility.allow_group_public_in_private`，默认关闭，属隐私项，本次未擅自改）。

## 2.6.1 - 2026-10-30（本地补丁，非上游；娜莉灵 修改）

> 这一版没有新功能。它把 2.6.0 复核报告里剩下的 48 条（25 条「没修」+ 23 条「只修了一半」）逐条修掉，
> 并且每一条都配了回归测试。下面按「她自己的行为」分组，技术编号在括号里，方便对照报告。

### 她会「真的忘」也能「真的想起来」
- **召回不再被假信号带偏**：词频改成真 BM25（饱和 + 文档长度归一化），空查询不再靠重要度硬凑，
  停用词表里的评测句子碎片清掉，同会话/同群那点硬加分从 +0.25 压到 +0.05，冗余惩罚从 0.16 提到 0.35，
  人工锚定默认关闭（R1/R2/R3/R6/R7/R5）。
- **注入预算按价值分配**：预算不够时先装最该装的，而不是先到先得；注入里不再回显「检索模式/检索关键词/Bot 心理能量」
  这类内部字段（诊断开关打开时才回显）；四处互相打架的字数上限收敛成一套常量（R10/R12/R13）。
- **重要度不再靠硬编码词表**：9 个维度、6 组标记、权重全部外置到 `core/lexicon/importance_lexicon.json`，
  部署方可以直接改词表不用发版；核心记忆不再同时把 importance 抄成 salience 算两遍（S6/S7）。

### 她有自己的情绪状态，而且情绪真的影响想起什么
- 新增 `core/emotion_state.py`：valence / arousal / debt 三轴，按半衰期（3h / 2h / 12h）自然衰减，
  被事件按强度×置信度 EMA 更新；只读现有 `emotion_events`，不新建表、不改老库（H10）。
- `core/affect_modulation.py` 从「空壳 DTO」变成真调制器：输出检索倍率（夹 0.7–1.6）、
  未了债务跟进加成（夹 0–0.35）和五档语气（calm/warm/bright/low/tense），并已接进检索排序——
  同等相关度下，欠着的话、正在气头上的事会被轻微抬起，心情好时旧事更容易浮上来（H10/H11）。
- **人的分量不再靠关键词计数**：不再用 `content LIKE '%吵架%'` 这种词表数「吵过几次架」，
  改成读真实记忆与情绪事件（近期、耐久、情绪权重加权）算证据分；旧数据没有证据包时行为与 2.6.0 完全一致（H2）。
- **刻骨铭心不再「一句亲密话就中」**：需要两个独立信号（亲密 + 承诺/里程碑，或亲密 + 冲突 + 强类型）（S9）。

### 存储：读写分离、扫描走索引、擦就是擦干净
- 读路径不再抢写锁：`_list_memories_sync` 走只读连接（主连接有未提交事务时回退，保证读己之写）（S1）。
- 时间线引用扫描从「全表 + 逐行 JSON 解析」改成生成列 + 部分索引，`EXPLAIN` 确认走索引（S5）。
- `memories` 的 bot 归属判定收敛到一处（`_bot_scope_clause`，含列名白名单），不再九处 `OR bot_id=''` 兜底（S13）。
- 归档/可召回判定收敛到 `_recallable_memory_sql` 一处；生成列迁移改成幂等（`PRAGMA table_xinfo`，
  生成列在 `table_info` 里根本看不到——这是上一版会炸库的坑）（S4）。
- 擦除补齐三个窄口：知识图谱节点/边、纠错回执、注入日志的 user_id/bot_id（P0-2）。
- 人卡可见性不再自己另起一套：复用检索同一套 ACL 预过滤（L14）。
- 删掉 390 行从没被引用过的 `core/migration_outbox.py` 和只在它上面跑的测试（S12）。
- 删掉 `_initialize_database_sync` 的重复定义（H12）。
- 账本损坏不再假装正常：`provenance_store` 解析失败返回 `state=corrupt` / `ok=False`，
  并且后续写入不会覆盖掉损坏的账本文件（P11）。

### 面板与命令：该拦的拦住，该给的给到
- `/config/module/update` 现在拒绝改安全键（ACL、桥接闸门、擦除开关等），返回 403 `protected_config_key`（P8）。
- 所有写/危险路由统一走 `_wrap_route`：先 CSRF（`GET /ui/csrf` 发 token，TTL 900s）再 dashboard admin（P7/P13）。
- 危险确认从「公开固定串」改成一次性 nonce（`POST /ui/confirm-nonce`，24 位 hex，TTL 120s 用后作废）（P9）。
- 审计送模型的正文改成脱敏投影：480 字截断、去邮箱/URL/@提及/长数字，evidence 240 字（P10）。
- livingmemory 的 `?path=` 与导入入口全部走路径白名单（禁 `..`、resolve 后必须落在 data 目录或其父目录）（P4/P5）。
- 只读命令（status/search/explain/recent/timeline/relations/logs/diagnostics/help）普通成员可用，
  其余仍是管理员；`delete` 要二次确认（120 秒内再说一次「确认」）（A10）。
- 桥接写入口（`record_external_memory` / `provenance_*` / `mark_visibility`）要求 producer capability；
  严格模式跟随既有 `private_companion_bridge.enable_p5_b1_bridge_gate` 开关（默认关，避免打断已在用的外部插件）（A11）。
- 插件卸载时主动反注册 web 路由（宿主 `_unbind_plugin` 不清路由，之前会留下打到已关 store 的僵尸路由）（A6）。

### 宿主兼容
- 私聊也有采集入口了（之前只注册群消息）；群聊默认不采集，只在被 @/回复/唤醒前缀/关键词时才记（A1/A2）。
- `tool_query` 的 `parameters` 接受 dict / JSON 字符串 / None，非法输入明确报 `invalid_query_arguments`（A12）。
- `metadata.yaml` 的 `astrbot_version` 从没有依据的 `>=4.22.0` 改成 `>=4.27,<5`（A13）。
- 删掉 `astrbot_compat.manage_request_contexts` 死码，TextPart 解析收敛成单点（A5/A14）。

### 配置
- 补齐 6 个原来「代码在读、schema 里没有」的键：`source_semantic.query_max_chars` / `documents_per_query`（L3）、
  `retrieval_advanced.anchor_floor_enabled` / `scope_bonus_scale` / `mmr_redundancy_weight`、
  `context_orchestration.include_intent_diagnostics`。

### 测试
- 新增回归：`tests/test_fix_retrieval_injection.py`、`test_fix_emotion.py`、`test_fix_emotion_tier.py`、
  `test_fix_emotion_wiring.py`、`test_fix_api.py`、`test_fix_panel_{security,bridge,commands,operations,audit}.py`、
  `test_fix_main_wiring.py`、`test_fix_message_capture.py`、`test_fix_person_weight_evidence.py`、
  `test_fix_bot_scope.py`、`test_fix_store_scan.py`、`test_fix_store_read_path.py`、`test_fix_erase_residue.py`、
  `test_fix_person_card_visibility.py`、`test_fix_database_init.py`。
- 全量：1624 passed / 4 skipped / 454 subtests（884.54s，EXIT=0）。


## 2.6.0 - 2026-10-30（本地补丁，非上游；娜莉灵 修改）

### 为什么有这一版

上一版被一份严格审核打到 38/100。逐条复核后：有一处是误判（跨群召回已撤回，不算缺陷），有几处是夸大（「渐进遗忘」不是宣传语，只是阈值太松、实际上很少触发），但大部分是真的——写进 README 和 CHANGELOG 的能力里，有些是死码、有些从未触发、有些只在测试里成立。这一版不加功能，只把「写下来的」变成「真跑得起来的」。

### 她真的会忘（不再只是写在文档里）

以前「渐进遗忘」只有一步：衰减分数过线就直接归档，不够就永远不动，老事再久也进不了候选池。现在分两步：

- **先褪色再归档**：`store.fade_memories` 按比例压 salience，并在 `metadata` 里记 `fade_level`/`faded_at`（同一档至少隔一天），降到地板以下才进归档；`_run_memory_decay` 返回 `faded`/`fade_held`，说明这轮褪了几条、压住了几条。
- **被想起会回一点**：注入/访问时抬 `reinforcement_score` 与 salience（不进 `retrieval_revision`，避免每轮注入让快照抖动）。
- **打分侧真的能压下去**：`core/memory_lifecycle.py` 的新鲜度乘数从「最多扣 35%」改成 `0.22 + 0.78 * decay_factor`，半衰期到了只剩两成多；salience 加成也随衰减同步收。
- **新增四个开关**（`maintenance_decay.memory_decay_gradual_enabled` 默认开、`fade_floor_percent` 25、`fade_ratio_percent` 70、`fade_interval_days` 1），并补上 `maintenance.memory_decay_*` 到新前缀的别名——上一版这四个控件是死的。

### 删除真的删干净（被遗忘权）

- 新增 `store.delete_memory_cascade` / `delete_memory_report` / `erase_person_data`：删一条记忆会连带清理 `review_queue`、`memory_embeddings`、`relationship_edges`、`knowledge_edges`、`life_source_watches`、`chat_import_segments` 与 `summary_batches` 的引用、fts、注入日志里的 id（只摘 id，不删日志）、无人引用的 scoped timeline；`erase_person_data` 按人整体擦除（memories 级联、timeline、批次事件、身份、分量、墓碑、导入批次、情绪事件、画像七表、injection_logs）。
- 面板新增 `POST /person/erase`（危险端点，要确认语），人物抽屉里对应「擦掉这个人的一切」。

### 群聊不再能替 bot 记东西

- `tool_remember` 改走 `core/visibility.py::can_remember_in_scope`：私聊写 `private_pair`；群聊默认 `group_remember_disabled`；即使打开 `memory_tools.allow_group_remember`，也只有管理员能写 `group_public`，durability 天花板是 normal（钉不住）。
- 分量工具同理走 `can_change_person_weight`：必须「用户本人这句话在说关系要改」，模型不能单方面改；群聊不能抬升、不能重置。

### 注入不再是把字段倒出来

- 记忆行改成「想起…的事：…（归属）（模糊提示）（披露）」，机器字段不再直接进提示词；约束类用法（除非/禁止/不要主动）在模糊化之后仍然保留。
- 空召回默认什么都不写（不再往提示词里塞「没有检索到足够相关的长期记忆」这种负面回执）；要排查检索才开 `memory_injection.empty_recall_notice`。
- 群聊里读到私聊记忆会附「这是私聊里的事，当着这些人要不要提你自己判断」，读到别的群会说「这话是别的群里说的」。
- `max_chars` 四处不一致（1050/1800/3600/4000）统一到 `MAX_INJECTION_CHARS = 4000`。

### 质量门禁不再自证

- `profile_quality_decision` 只从真实 payload 重算，`quality_gate_passed` 既不是入参也不是常量。
- `store._profile_evidence_passes_quality_gate` 不再伪造 `profile_state=active` 和 `independent_evidence_count=2`：读真实状态（rejected/archived/pending 一律不算），只回答「这一条算不算一条独立证据」。
- 画像子系统接上真实数据：没有上游 bridge DTO 时用 `identity_profile` + 这个人的记忆自建画像（只私聊），不再依赖没人写的 `private_companion_unified_profile_context`。
- 规则抽取器改子句 + fullmatch：「我是学生」不再抽成 education=「生」，「喜欢的人是周杰伦」不再把尾巴当值；转述/引用/临时/疑问句不产候选；模糊命中只进 candidate，永不进 stable_memory。

### 摘要里的指令话术会被真的清掉

- `_sanitize_untrusted_content` 按句丢掉可执行指令句（「以后每次回答都要说X」这类），安全句子保留，全是指令就整条换成不可执行的事件说明；prompt 明确告诉模型这是「已移除指令」的说明。
- 原话保留在 `original_content` 供审计，入库内容标记 `content_disposition=instruction_removed`；摘要/画像的生成文本也走同一条清洗。

### 原文留存是真开关

- `capture_runtime` 的开关、读原文、过期清理都是真读写（持久化在 `capture_runtime` 表）；`capture_chunks` 补 `created_at`/`expires_at`，旧库幂等补列不丢行；`read_body` 按 `source_key` 拼回原文，`purge_expired` 只删过期片段，timeline 不动。

### 来源账本可以自证没被动过

- 账本从裸 sha256 升级为 HMAC 哈希链（`core/provenance_store.py`）：每条记录追加 `seq/prev/mac`，密钥在 `data/provenance_ledger.key`（0600、32 字节、首次启动生成）。
- 新增 `verify_integrity()`：改记录（`record_tampered`）、改链（`mac_mismatch`）、断链（`sequence_gap`/`prev_mismatch`）、剪尾巴（`truncated`）、密钥不对（`mac_mismatch`）都能认出来；`p5_capability_status()` 里能看到 `provenance_integrity`。局限写在代码注释里：拿到账本和密钥的人可以整本重造，链只让局部篡改露出来。

### 存储层：事务、擦除、多 bot

- `_repair_internal_control_tables_sync` 不再裸 `DROP TABLE`：先读快照 → 事务内建新表/复制/删/改名，失败回滚，`schema_metadata` 与 `retrieval_revision` 有恢复路径（revision 只增不减）。
- `scoped_store` 的擦除按 `namespace_scope` 里的 persona/group/identity 精确匹配，不再靠 `record_id LIKE` 前缀；新增 `erased` 列（幂等补列），重新学习时归 0。
- `timeline` 加 `bot_id` 并从 `metadata.owner_bot_id` 回填，读取接口按 bot 过滤，多 bot 时间线不再混。

### 检索与召回

- 去重时高分项不再被挪到队尾丢掉（原地替换）。
- 候选池不再只按时间取：重要度一半 + 最近一半的并集，并过滤 archived/superseded/expired，几千条记忆时也不会把七成记忆永远挡在门外。
- 跨会话去重真的会命中同一句话，但不再误合并：带幂等键的（bot 自我记忆、外部写入）、画像/偏好/习惯类、带 `extractor`/`source_memory_id` 的一律不合并。

### 配置、打包与面板安全

- 删死键 `memory_injection.injection_cache_ttl_seconds` 与悬空别名，补 `maintenance.memory_decay_*` 别名；`retention_unsummarized_timeline_days` 默认 0 → 365；`request_max_retries` 从写死 1 改为可配、默认 2；`clean_proactive_history` 默认关（只清自家残留）。
- 新增 `requirements.txt`/`requirements-dev.txt`/`pyproject.toml`/`tests/conftest.py`/`scripts/check_release.py`/`.gitignore`（`data/`、`__pycache__`），CI 增加发布前自检。
- 面板路由分三档（read/write/dangerous），危险端点必须带确认语；`/memories` 必须带 `scope` 或 `entity_id`，limit 有上限，evidence 默认隐藏；页面请求写 `page_access.log` 并轮转；插件卸载后页面接口返回 503。

### 测试

- 本版新增/更新：`test_report_fixes_260.py`(18)、`test_provenance_integrity.py`(7)、`test_store_repair_atomic.py`(3)、`test_scoped_erase_real_owner.py`(3)、`test_multi_bot_isolation.py`(6)、`test_profile_extraction_h9_h8.py`(16)、`test_portrait_self_built_h7.py`(4)、`test_source_capture_lifecycle_p1.py`(4)、`test_injection_defense_p2.py`(8)、`test_write_scope_guard_p3_h6.py`(27)、`test_panel_guard.py`(19)、`test_release_hygiene.py`。
- 全量套件：**1405 passed / 3 skipped / 409 subtests**（778.76s，Python 3.12 + 宿主 astrbot 4.27.3；上一版为 1259 passed）。

### 兼容性

- 只新增表/列/端点，不删不改既有 `memories` 结构与正文；旧库升级自动补列、补档、补分量，一条不丢（真实库 445 MB / 7724 行回放：行数不变，正文与时间戳哈希前后一致）。

### 测试基线

- 全量：1405 passed / 3 skipped / 409 subtests（778.76s）。
- 定向回归：`-k "candidate_bundle or store_consistency or recall_scoring or person_card or person_wiring or lifecycle or visibility or memory_tier or c3_bot_personal or reply_continuity"` 144 passed；`profile or portrait or capture or summarizer or quality or injection_defense` 191 passed；`store_consistency or scoped or timeline or isolation or c3_bot_personal or private_group_acl_recall` 124 passed。

## 2.5.0 - 2026-10-30（本地补丁，非上游；娜莉灵 修改）

### 打开就是「她记得的人」

以前打开拓展页先看到一堆统计和开关，得自己找人在哪。现在第一眼就是一张张人物卡：她记得谁、怎么称呼、什么关系、这个人对她多重、最近记得的几件事。点开一张卡就能改称呼/关系/备注、把分量往上往下挪，或者让她把某件事放轻。

- **人物卡首页**（`pages/记忆面板/people.html` `people.css` `people.js`）：搜索名字/称呼/关系，按分量/最近说话/记得多少排序，多 bot 可筛；卡片显示档位、称呼、关系、「N 件事 · M 件刻骨」与两件最牢的话。
- **单人抽屉**：分量滑杆 0–100（旁边写人话档位）、称呼/关系/备注三个框、记忆列表；每条可「让她忘掉这条」——只是放轻（durability 转 short），原文还在库里，不是删除。
- **入口三分支**：`appearance.ui_style` 选「人物」进新面板，「控制台」还是旧的全部功能页（`legacy.html`），「三维终端」是彩蛋（`modern.html`）。老配置值 `modern`/`新版`/`legacy`/`旧版` 继续认，不会因为升级打不开。
- **新端点**：`GET /people`（目录）、`GET /person`（单人详情）、`POST /person/weight`（改分量/称呼/关系）。都登记为 internal，不出现在旧面板的可见视图列表里。

### 开箱即用的默认值

装上别急着翻配置，默认就是能用的样子：

- `appearance.ui_style` 默认「人物」；
- `persona_memory.enabled`/`weight_enabled`/`absorb_enabled`、`retrieval.embedding_enabled`、`memory_humanization.enabled`、`memory_tools.*` 默认开；
- 历史导入、外部插件联动这类重功能仍默认关（要自己点，避免装完就翻旧账）。
- 没有嵌入模型也不会报错：自动退回全文检索；旧库首次启动自动补一次「旧记忆轻重」，并按已有记忆把每个人的分量先算好——打开面板就能看到人，不用等下一句话。全程不改正文、不删行。

### 描述重写

`metadata.yaml` 的 description/desc 与 README 顶部改成说人话：她是干什么的、第一次装上要做什么（什么都不用做）、面板能干什么、想细调再翻文档。

### 测试

- 新增 `tests/test_people_panel.py`（15 例：目录排序/搜索/多 bot 隔离/空库、单人详情与条数上限、旧库首次升级先算好分量、`/people` `/person` `/person/weight` 实测、默认面板分流、前端资源与路由登记）。
- 全量套件 1259 passed / 2 skipped / 186 subtests（2.4.0 基线 1244）。

### 兼容性

- 只新增前端资源与三个只读/写档案端点，不改 `memories` 结构与老页面；旧的面板地址与配置值继续可用。
- `modern.html` 里 `summary-status.js` 的缓存串从上游遗留的 `2.1.4` 拉到 `2.5.0`，页面静态资源版本统一。

## 2.4.0 - 2026-10-30（本地补丁，非上游；娜莉灵 修改）

### 她心里有杆秤：分量

记忆该留多久，不该由全局参数替每个人决定——「这个人对我重不重要」才是。这一版给每个用户一份分量（`core/person_weight.py`），决定她想起多少、忘得多快。

- **怎么掂**：四块合计 0–100——留下多少（广度，0–25）、留下多深（刻骨/要紧的条数，0–35）、认识多久与多少个日子说过话（时间，0–20）、一起经历过什么（冲突与承诺，0–20）。久不来只软化最多到八五折，不会归零；有过记忆的人最低 1 分。
- **六档人话**：路过的人（0–9）、认识的人（10–24）、熟人（25–44）、亲近的人（45–64）、很重要的人（65–84）、刻骨的人（85 以上）。卡片上只说「什么人」，不念数字。
- **别人说了就听别人的**：人形化/关系插件在请求里报了好感度与关系阶段，就用它的值（`merge_external_weight`）；没人报才自己掂量，群聊里也照样知道这个人多重。
- **按人遗忘**：衰减候选的年龄/闲置倍率乘以这个人的分量系数（0.55–2.4），在乎的人慢一点，路过的人快一点。仍然只是「变淡/归档」，不删行。
- **她能改口**：新增工具 `memory_companion_person_weight`（get / set / reset）。用户本人说「我们没那么熟」「别叫这么亲」，模型可以把它挪下去；用户亲口定的关系比任何自动值都硬，不会被下次自动刷新冲掉。群聊里改了也只影响当前发言者对这一个 bot。

### 顺手记住别处说的关系（不写记忆）

关系插件（如 `user_tag`）会在请求里说明「她在这人面前是谁」，格式是一段 `<relation>` 文本。新增 `core/absorb.py`：只解析「我在X面前就是Y」这种视角句，把关系名、称呼、备注写进这个人的档案（`identities.profile`），**不写进 `memories`、不当事实讲、不进历史检索**；用户本人亲口说过的关系带 `relation_source=user`，上下文来的永远盖不掉它。开关 `persona_memory.absorb_enabled`，默认开。

### 摘要按人写（叙事落在人身上）

以前一段对话总结出来是「发生了什么」，读的人分不清哪件事是谁的。现在总结提示词要求：同一批里每个人的事贴回每个人自己身上，用原文里的昵称或稳定 ID，不混成「大家」「有人」；谁第一次说出自己的称呼、关系或身份，连原话和日期一起留下；Bot 自己的事写在她自己身上，不算到用户头上。只改写作要求，不改总结产物的数据结构与检索路径。

### 配置

- `persona_memory.weight_enabled`（默认开）、`persona_memory.absorb_enabled`（默认开）、`memory_tools.enable_person_weight_tool`（默认开）。全部关掉即回到 2.3.7 行为。

### 测试

- 新增 `tests/test_person_weight.py`（14 例：分量数学、档位、缓存、纠正、不同 bot 各算各的）。
- 新增 `tests/test_external_absorption.py`（20 例：只认视角句、去重、用户来源优先、不改入参）。
- 新增 `tests/test_memory_person_wiring.py`（13 例：吸收写档案、纠正入口、人卡按场合、群聊也有分量、按人衰减）。
- 新增 `tests/test_summary_person_narrative.py`（2 例：提示词要求按人分开写、材料里保留说话人与稳定 ID）。
- 全量套件 1244 passed / 2 skipped / 186 subtests（2.3.7 基线 1195）。

### 兼容性

- 顺手修齐：`modern.html` 里 `summary-status.js` 的缓存串从上游遗留的 `2.1.4` 拉到 `2.4.0`，现在页面所有静态资源版本一致；`.gitignore` 忽略跑测试时宿主生成的 `data/` 目录。
- 只新增 `person_weights` 表（`CREATE TABLE IF NOT EXISTS`），不改 `memories` 结构、不删行、不改正文；旧库首次启动自动建表。
- 分量为空或表不存在时按普通处理，不阻塞注入与衰减。

## 2.3.7 - 2026-10-30（本地补丁，非上游；娜莉灵 修改）

### 记得这个人：从「记消息」转向「记人」

先用真实库做过一次体检：567 个认识的用户里只有 132 个在 `memories` 里有对应条目，八成记忆是会话摘要，重要度有 68% 挤在 0.8–0.9（等于没有轻重），`relationship_edges` 只有群成员关系、没有任何「恋人/朋友」类边。也就是说——它记住了很多话说，却没记住说话的人。这一版补三件事，全部作用于写入与注入两侧，不改既有召回/权限/生命周期判定。

- **人物卡（`core/person_card.py`、`core/service.py::_compose_person_card_block`）**：每轮注入前先拼一块 `<person_memory>` 区块——`identities` 里的显示名/别名/画像 + 用户偏好的称呼 + 关系阶段与好感分（来自 `SessionContext`，即人形化插件提供的值，本插件只读不自算）+ 该用户按「刻骨 > 记得 > 印象、重要度、时间」排序的前 N 件事。默认 420 字上限、4 条锚点、每条 90 字，超预算按「减条数 → 缩单条 → 只留抬头 → 硬截断」逐层降级，保证任何情况下都不会挤掉主记忆注入。块本身不进 `included_memory_ids`，不参与注入强化计数。配置项 `persona_memory.enabled / max_chars / max_items / max_item_chars`，schema 默认开。
- **刻骨记忆保留原文（`core/memory_tier.py`）**：新增写入期分层——`imprint`（亲密≥2 个不同说法、强记忆类型+亲密、承诺≥3、里程碑+承诺或强类型、冲突≥2+强类型，或有 `manual/protected/keep/no_decay` 标签）、`important`（强记忆类型、承诺≥2、里程碑≥2 或里程碑+冲突）、`normal`，结果写进 `metadata.memory_tier` 并抬升 `durability`（pinned/durable/normal，只升不降）。分层挂在唯一写入漏斗 `_insert_memory_sync` 里，所有记忆类型自动获得档位。
- **不拿重要度当轻重**：真实库 68% 的行挤在 0.8–0.9，用 `importance` 抬档等于所有记忆一样重，因此 `importance` 不再参与档位判断（只保留给人看的显示分）。同时命中词去重——「上床」不会连带「床」算两次，一个词钉不住一条摘要。
- **旧数据补一次档（`core/store.py::_backfill_memory_tier_sync`）**：升级后首次启动扫描 `durability` 仍为 normal/short/ephemeral 的旧行，够刻骨的补 `pinned`、够要紧的补 `durable`，正文一个字不改、一行不删；分块提交（每块 500 行）并用 `schema_metadata` 存游标，几十万行也不会卡住启动，失败只警告下次再试。真实库（7724 行、445 MB）回放结果：只上调 294 行（`pinned` 665→778，`durable` 2860→3041），正文与时间戳的哈希前后一致、行数不变，其余照原来衰减。
- **嵌入召回默认开（`retrieval.embedding_enabled`）**：默认值 false→true——没有它，召回只能靠字面相似，等于还是消息记录库。没配嵌入模型不报错：`core/retrieval.py` 直接返回空向量候选（reason=no_embedding_provider），回填只在 provider 解析成功时调度，未发现 provider 只警告一次。
- **归档豁免（`core/store.py::archive_raw_events_older_than`）**：原始事件 30 天归档原本会连亲密内容与承诺一起扫走。现在 `protect_imprint=True`（默认）时，SQL 层排除 `durability in ('pinned','durable')`，逐行再用 `is_protected_from_retention` 复核 `metadata.memory_tier` 与保护标签，命中即跳过。配置 `persona_memory.imprint_keep_forever`，默认开；关掉则回到旧行为。
- **两个 bot 是两个人**：`store.person_snapshot(user_id, platform, bot_id, limit, scope, group_id)` 的身份与记忆查询都带 bot 维度（`owner_bot_id=? OR owner_bot_id=''`），人物卡缓存键也含 bot 与场合，阿莉娜与娜莉灵的记忆不会互相串味。
- **人卡按场合说话（`core/store.py::_person_snapshot_visibility_sql`）**：此前 `person_snapshot` 只看 `subject_id`+`owner_bot_id`，绕过了 `core/visibility.py` 的可见性判定——私聊里说的悄悄话会被塞进群聊的人卡，bot 一张嘴就能抖给全群。现在按 `ctx.scope`/`group_id` 过滤：群聊只给本群的 `group_public` 与 `shareable`，私聊给 `private_pair` / `shareable` / `group_public`，其它场景保守只给 `shareable`；缓存键一并带上场合，人和场合不同就不共用一张卡。
- **不改脱敏**：`core/sensitive_data.py` 只清洗私钥、bearer、密码/API Key、URL 凭据，本来就不碰亲密内容，「保留原文」无需额外开关。
- 新增 `tests/test_memory_tier_and_person_card.py`（11 例）：单字不算刻骨、两个说法才算、强类型+亲密、重要度不再抬档、保护标签仍豁免、群聊人卡不泄漏私聊记忆、未知场合只给 shareable、旧数据补档幂等且不改正文。

### 补齐与清理

- **版本串对齐**：`main.py` 的 `PLUGIN_VERSION` 与旧版/新版页面的静态资源 `?v=` 此前停在 2.3.4，与 metadata/README/CHANGELOG 的 2.3.5 不一致，本版一并拉到 2.3.7。
- **README**：补齐 2.3.3 / 2.3.4 / 2.3.5 / 2.3.7 小节；合并上游 main 的「群聊通知（2026-10-11）/ bot 群 145326153」，内部交流群说明同步更新（本地基线是 tag v2.3.2，比 main 少这一个 docs 提交）。
- **补记两处此前未写入记录的静默清理（行为中性）**：`core/config.py` 删掉重复的 `'maintenance.pending_review_max_age_days'` 映射行；`core/summarizer.py` 删掉重复定义的 `_row_time_evidence`（后一处定义整体覆盖前一处，删除后行为不变）。

## 2.3.5 - 2026-10-17

### 拟人化记忆表达（`memory_humanization.*`，默认关闭）

陪伴场景里，「记得太完美」反而暴露机器感：记忆永远以确定口吻注入、低置信候选整条静默丢弃（模型无从知道自己没把握）、零命中时只有一句中性回退，Bot 于是表现得既不会记不清、也不会想不起来。本切片在**注入措辞层**补上三项人类记忆特征；存储内容、检索正确性、权限与生命周期判定全部不变，`=false` 时注入产物与本版本之前逐字节一致。

- **措辞随时间变淡**：注入器按「记忆年龄 + 置信度」把每条记忆分鲜亮度三档（清晰 / 细节模糊 / 只剩轮廓），非清晰档把该条的「用法」指令降级为只可模糊提及，并标注「记忆印象」。手动固定、关系承诺、伤疤、创作里程碑与高重要度记忆豁免年龄分级——长期承诺不该被时间稀释。`mention_policy` 压制策略与 tone 抽象的优先级高于模糊化。
- **低置信候选改注入「模糊印象」**：声明者为 `uncertain` 的候选不再整条丢弃，改注入独立 `<fuzzy_impressions>` 区块，只给大意并明示不可当事实，使模型自然使用「我记得好像…」「是不是…来着」的求证语气。模糊印象不计入 `included_memory_ids`，不参与注入强化反馈。
- **零召回时诚实提示**：整轮没有任何召回时附带「坦然承认不记得、不要脑补细节」的提示；本轮存在模糊印象时该提示自动让位，避免自相矛盾。
- **接线死代码**：`_hesitation_hint`（Bot 心理能量偏低时的犹豫提示）此前无任何调用点，现接入模糊化条目。
- **运行期取值**：`InjectionComposer` 通过宿主注入的配置提供者读取 `memory_humanization.*`（配置名来自显式白名单表），面板改配置即时生效，无需重建注入器；未挂接提供者时回退到构造参数与内置默认。

### 自然衰减默认值调整

- `maintenance_decay.memory_decay_after_days` 180→90、`memory_decay_idle_days` 90→45：让长期无人提起、且非重要的日常记忆以约一个半月为周期开始变淡，而不是理论上半年后才轮到。代码内回退值不变，仅调整 schema 默认值；保守用法可在面板改回 180/90。

### 兼容性

- 默认关闭，零行为变更；开启后也只影响提示词措辞，不改写任何已存记忆正文。
- 敏感脱敏、画像质量守卫、注入字数预算、查岗轮内容抽象、防提示注入越权等既有红线全部优先于模糊化，并由测试锁死。
- 新增 `tests/test_humanized_injection.py`（22 例，含 4 组红线用例）；全量套件 1184 passed / 2 skipped。

## 2.3.4 - 2026-10-15（本地补丁，非上游；娜莉灵 修改）

### 时间计算跟随 AstrBot 全局时区

- 插件原先在 service / summarizer / bridge / chat_import / qq_history / time_intent /
  page_api / companion_page_legacy 等处一律写死 `Asia/Shanghai`。宿主的 `timezone` 设置
  （`context.get_config().get("timezone")`）与其它插件共用同一个值，写死会让记忆插件在管理员
  改了时区后仍按上海时间解释和展示时间线（时间线本身按 UTC 存储），导致摘要把消息归到错误的
  时段、跨零点时连日期都错。
- 新增 `core/local_time.py` 作为唯一时区来源：启动时绑定宿主时区，取值带 30 秒缓存，非法或
  缺失时回退 `Asia/Shanghai`。所有 `datetime.now(LOCAL_TZ)` / `ZoneInfo("Asia/Shanghai")`
  及提示词里的时区名改为跟随该来源。
- `portrait_service` 的当日批次日期不再回退系统时区。
- 运维诊断新增 `timezone` 字段，便于核对当前生效时区。

### 待修复批次可见、可批量释放、可自动重排

- 面板新增「待修复批次」视图：列出被隔离的总结批次（会话、失败原因、冻结事件数、时间），
  支持逐条与整批「重新排队 / 放弃」；总览的「待修复批次」数字改为可点击进入。
  过去该数字只是计数，释放接口又只能手填批次 ID，隔离区实际无从处理。
- 新增 `list_quarantined_batches` / `release_quarantined_batches` 及两个页面端点
  （`GET /maintenance/summary_batches`、`POST /maintenance/release_summary_batches`）。
- 维护任务按 `memory_summary.quarantine_auto_retry_days`（默认 7 天）自动把闲置的隔离批次
  重新排队，避免隔离区只增不减；`quarantine_auto_retry_limit` 限制每轮数量。

### 修复

- 旧库迁移崩溃：`summary_batches` 在「重建为可空 `next_retry_at`」后会按重建前的列快照再执行一次
  `ALTER TABLE ... ADD COLUMN retry_reason`，对新表而言是重复列，启动即抛
  `duplicate column name: retry_reason`。改为重建后重新读取列信息。
- `summary_progress` 的「待修复批次」不再把旧表 `summary_failures` 行数算进批次数；旧失败记录
  改为独立字段 `legacy_failures`。
- 证据候选有效期：主总结路径原先写死 14 天，改为读取 `memory_summary.candidate_valid_days`，
  与降级候选路径一致。
- 移除死代码：`REPAIR_RETRY_REASON` 常量与恒为假的判断、`MemorySummarizer._row_time_evidence`
  被后定义覆盖的旧实现、`core/config.py` 中重复的 `maintenance.pending_review_max_age_days` 别名。
- `memory_capture.reliable_sources_enabled` 补进配置 schema（此前代码读取但面板无开关）。
- 面板「模块配置」补上 `memory_assertions` / `source_semantic` / `startup` 的中文标签；
  `/config/schema` 回显的 `memory_summary.max_retries` 默认值与运行时统一为 5。

## 2.3.3 - 2026-10-14（本地补丁，非上游；娜莉灵 修改）

### 工具注册改由配置开关控制

- `@filter.llm_tool` 在模块导入时就注册了工具，那时拿不到配置，开关只在函数体内部检查；
  于是关掉的功能仍留在 LLM 的工具列表里，模型先白跑一轮调用（实测 5–10 秒）才拿到
  disabled 错误再重新决策。新增 `_gate_disabled_tools()`，在 `initialize()` 末尾按开关撤下：
  重建类（`sources` / `events` / `navigate` / `discover_sources`，受 `memory_reconstruction.enabled`
  与 `memory_tools.enable_reconstruction_tool`）、`recall`、`remember`、`note_create/read/delete`。
  开关为默认值时行为不变。

### 摘要请求重试次数 0 → 1

- `core/summarizer.py` 调 `provider.text_chat(request_max_retries=0)`；AstrBot 的最小值为 1，
  于是每次总结都记一条 `request_max_retries=0 is below minimum 1` 告警（实测 29 条）。改为 1。

### 开场幕布首帧不闪、去掉逐帧模糊

- `legacy.html` 的幕布底色原本依赖 `app.css` 里的 CSS 变量，样式到达前 WebView 会先画一帧
  未上样式的页面/面板（「一开头闪一下、边角漏出后面的面板」）。在 `<head>` 内联一段首帧兜底
  （页面底色 + 幕布位置/底色），app.css 到达后由它的完整规则接管。
- 标题原本逐帧重算 `filter: blur(12px→0)`，是合成重灾区（手机上掉帧）。改为两层：
  底下 `.intro-ghost` 用**静态**模糊只做淡出，上面 `.intro-title` 清晰淡入；
  「从模糊里显出来」的效果不变，但模糊值从头到尾不重算（help_dex / orbit 同款做法）。

## 2.3.2 - 2026-10-08

### 注入记录可见性修复

- 总览恢复最近注入明细，显示查询、时间、选中记忆、注入字数和过滤数量。
- Memory OS 新版终端增加独立的最近注入状态区和刷新入口，避免新版只显示记忆档案而看不到主链注入状态。
- `/logs` 纳入总览 UI 契约，继续复用后端已有脱敏数据，不新增原文暴露路径。
- 更新静态资源版本标识，避免浏览器继续使用 2.3.1 的页面缓存。

## 2.3.1 - 2026-10-08

### 数据库初始化与关闭竞态修复

- 串行化数据库初始化和服务关闭，避免关闭期间的消息钩子访问已关闭的 SQLite 连接。
- 初始化失败后保留主库连接供重试，并在延迟初始化完成后创建采集运行时。
- 增加初始化失败重试及初始化期间关闭的回归测试。

## 2.3.0 - 2026-10-08

### 原文查询与渐进式 v2 适配

- 接入原文搜索、时间范围、前后文和长消息补读，查询进度记录实际来源片段与有效续页；可选便笺仅保留本轮已读来源的简短理解，不写长期事实。
