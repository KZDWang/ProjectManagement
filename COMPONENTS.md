# DevStatus · 开源组件复用与自研规划

2026-12-17　[整体路线](ROADMAP.md) · [逐项需求](REQUIREMENTS.md) · [按需求反查](#按需求反查) · [试验与退出](#试验与退出) · [三轮自审](COMPONENT_REVIEW.md)

**先把两套独立项目的状态判对。** A 批用现有 Git、Python 和固定回执建立对照。若手头已有 Promptfoo 导出的结果，用它复查固定回答。即使没有这 27 个工具，也能完成 A 批的离线验证。B 批先让用户找到正确的文档版本，C 批再证明能发现漏登和断链。

## 选型结论

| 本次建议 | 数量 | 候选 | 具体含义 |
|---|---:|---|---|
| 直接复用 | 3 | Promptfoo、OpenSpec、git-cliff | 复用已有文件或结构化输出，免写对应通用引擎。先用样例校验格式和失败语义，再决定是否接入命令 |
| 隔离试验 | 8 | Backlog.md、QMD、Memorix、Skillshare、SkillEvaluator、Paseo、Kandev、Clara | 有明确缺口才在隔离环境比较，合格后另作采用决定 |
| 按需接入 | 7 | Worktrunk、Vercel Skills CLI、Process Compose、Release Please、Kamal、Deployer、Entire CLI | 项目已用相关工具或明确需要该能力时才启动最小兼容试验。没有触发条件就不接 |
| 借鉴自研 | 7 | Backstage、Nimbalyst、Beads、Paradev、Paperclip、Symphony、Dev Platform | 只借数据关系、交互或规则。用本地样本测试自有逻辑，不部署整套平台 |
| 暂不采用 | 2 | Vibe Kanban、AutoMaker | 没有接入批次。只在对应评审点核对是否有充分理由重开 |

**为什么原来的 7 个优先项变成 3 个可直接复用的输出？** OpenSpec 的规格检查、Promptfoo 的评测结果、git-cliff 的提交区间都可以先读既有导出。Paseo 要实证会话清单的完整性，QMD 要实证隔离和删除，Skillshare 涉及文件写入，SkillEvaluator 的收益依赖对照组。因此这四项转为试验。原有 4 个隔离候选仍保留。原报告中的“优先复用”从未代表已验收。

**证据范围**　依据 2026-12-16 原调研报告、27 项原始清单及本项目本地需求。仓库链接指向原调查的默认分支提交，资料链接保留原来单独引用的发布版本或提交。原报告中的本机、发布版和主分支证据不能互相代替。未在线刷新版本、维护情况或许可。全部 27 项均未在本轮做组件接入验收。

## 按阶段查组件

编号按原报告展示顺序从 01 编至 27，按第一次需要决策的批次排列。表内“原 → 今”保留优先级变化。编号关联只说明能提供输入、试验对象或设计参考，需求验收仍按 [V1.1 通用部分](REQUIREMENTS.md) 逐项判。以下全是计划中的对照和退出条件。跨批工具仅在工具与需求共同出现的批次参与，精确交集见[反查表](#按需求反查)。暂不采用项的批次仅标重评位置。

**从哪一步开始**　先以两项目独立样本记录基线。第一项外部格式验证只读一份固定的 Promptfoo 结果文件，用 4/4、3/4、漏执行、评测器错误四种结果检验分类。没有可用文件就保留原生逐例对照并标未测，不为这一步安装工具。A 批可以按离线范围交付，真实客户端首答继续单列。

| 批次 | 有组件时验证什么 | 无组件或不通过时仍交什么 |
|---|---|---|
| A | 固定结果导入与人工预期逐项一致，工作目录切换不串任务 | 项目范围、两个项目的独立结果、禁读记录和首答评分样本 |
| B | 比较同一份规范的候选、现行、旧版和无 Git 原件，删除后不返回旧命中 | 可追溯的原件目录、替代链及查无依据时的说明 |
| C | 结构通过但缺实现、漏两例、技能包冲突、提醒失效均不得误放行 | 逐路径影响、应测与实际差异、错误原因及修复后复验结果 |
| D | 在新目录重建，同一问题的可见来源、现行版本和暂停依据一致 | 两项目的恢复与对照记录，未测宿主、能力或真实效果明确列缺 |
| E1 | 新标签配旧响应、夹带文件、坏回滚目标能分别发现 | 制品核对和模拟演练结果，实际部署或恢复能力缺证据则保持未知 |
| E2 | 错版、自审、过期、重放均不能触发动作 | 受控替身的允许和拒绝记录，正式权限继续关闭 |
| E3 | 升级、重启或巡检不覆盖用户配置、不恢复暂停任务、不捕获私有正文 | 人工巡检清单、流程差异和复查理由，不启用调度 |

同一批按“原生对照 → 最小输入 → 隔离反例 → 停用复查”执行。只有触发条件成立、收益可验证的单项才进入下一轮试用，不要求同批工具一起安装。

### A　项目边界与接续

先用“报告导出”和“模板目录”两个独立样本测试同名任务、相反决定、第二仓变化和越界。对照固定输出，原始题目和评分答案分开保存。

| 序号与项目 | 原 → 今 | 批次与关联需求 | 复用范围和触发理由 | 自研边界与退路 | 试验、判定或重评条件 |
|---|---|---|---|---|---|
| 10 [Promptfoo](https://github.com/promptfoo/promptfoo/tree/fe106340735f72245690793f6125a087002f72d2) · 能力 | 优先复用 → **直接复用** | A → C → D · [I-02](REQUIREMENTS.md#L50)、[I-08r](REQUIREMENTS.md#L64)、[I-14](REQUIREMENTS.md#L87)、[I-21](REQUIREMENTS.md#L100)、[I-23d](REQUIREMENTS.md#L112) | 读取已有断言结果与固定回答，复用同题回归。首步只导入离线结果，不执行提供方插件或调用模型。 | 自行冻结题目与预期、身份、首答和必测集合。缺工具用本地样本逐条比对。 | 全对、缺一项、漏两例、评测器异常要分别显示。单题 3/4 不能通过，漏跑不能消失，异常不能算成功拒绝。禁止默认外发。 |
| 12 [Worktrunk](https://github.com/max-sixty/worktrunk/tree/f04763269500698b263b42dcf0c301fe3f6fc481) · 工作区 | 按需接入 → **按需接入** | A · [I-01](REQUIREMENTS.md#L49)、[I-03b](REQUIREMENTS.md#L52)、[I-10](REQUIREMENTS.md#L71) | 多工作树清点频繁且 Git 原生输出不足时，复用已有 JSON 列表。 | 自行判定目录身份、任务所有权和安全复用范围。以原生 Git 清单为对照和退路。 | 构造分离 HEAD、同仓多目录、空格路径和未提交修改。逐条与 Git 对齐，禁运行生命周期钩子，未显示额外价值就保留 Git。 |
| 22 [Backstage](https://github.com/backstage/backstage/tree/e57212883ca249a9467d0dba8e5e2d4f3cf226da) · 项目 | 借鉴设计 → **借鉴自研** | A · [I-01](REQUIREMENTS.md#L49)、[I-03b](REQUIREMENTS.md#L52)、[I-10](REQUIREMENTS.md#L71) | 借用目录实体、归属和关系设计。小规模本地登记不引入完整门户。 | 沿用项目登记，自行补稳定身份、目录边界和只读来源关系。 | 一个项目两仓，另一个项目同任务号。正确解析三个根，拒绝重复归属和错根。冲突退回明确绑定并提示人工核对。 |

### B　文档与决定

先做原件目录和替代链。有规格输入就读 OpenSpec，有既有任务材料再试 Backlog.md。先用普通查找建立基线，检索效果与版本判断分别打分。

| 序号与项目 | 原 → 今 | 批次与关联需求 | 复用范围和触发理由 | 自研边界与退路 | 试验、判定或重评条件 |
|---|---|---|---|---|---|
| 05 [Memorix](https://github.com/AVIDS2/memorix/tree/34592bba6845f701e721635690301e218555898d) · 记忆 | 隔离试用 → **隔离试验** | B · [I-04](REQUIREMENTS.md#L54)、[I-08r.3](REQUIREMENTS.md#L67)、[I-24](REQUIREMENTS.md#L113) | 普通文档目录难以追溯决定时，再对照时间过滤、来源与替代关系。默认项目推断有歧义。 | 明确项目 ID、授权、现行决定和旧版链。退回原件与决定索引。 | 同名两项目、非 Git 文档、过期决定与暂停记录混排。读写范围正确、旧版只作历史，且能禁用自动采集，否则放弃。 |
| 06 [Backlog.md](https://github.com/MrLesk/Backlog.md/tree/ad398c5ccb13f4e3ef38810393991c5efebe0d8e) · 项目 | 隔离试用 → **隔离试验** | B · [I-04](REQUIREMENTS.md#L54)、[I-05](REQUIREMENTS.md#L55)、[I-12](REQUIREMENTS.md#L84) | 已经有 Markdown 任务或缺少任务入口时，试读任务、验收标准与决定。稳定版与主分支能力分开。 | 归属、来源、副本与正式采纳由本地核对。已有台账继续单写，退回只读导入。 | 先测 v1.57.4 单仓，再独立测多仓提交。相同任务号不合并，来源可回查，不得运行初始化、改写规则文件或要求双录。 |
| 07 [OpenSpec](https://github.com/Fission-AI/OpenSpec/tree/3a369962f6b0345c59a553a38c7d1fe4ffe85aa0) · 研发过程 | 优先复用 → **直接复用** | B → C · [I-03a](REQUIREMENTS.md#L51)、[I-05](REQUIREMENTS.md#L55)、[I-13](REQUIREMENTS.md#L85)、[I-14](REQUIREMENTS.md#L87) | 已有规格项目直接读取 list、show、status、validate 的导出，复用格式与结构检查。 | 自行管理生效版、实现证据与依赖影响。无此格式时用原件登记和通用引用检查。 | 固定完整、缺件、结构合格但实现缺失三份样本。第三份必须仍待验证。禁自动初始化、归档和外发，未知格式拒绝采用。 |
| 08 [QMD](https://github.com/tobi/qmd/tree/335195b753096a232a6a0171ec9c1e11f0d51719) · 记忆 | 优先复用 → **隔离试验** | B → D · [I-03a](REQUIREMENTS.md#L51)、[I-04](REQUIREMENTS.md#L54)、[I-15](REQUIREMENTS.md#L88)、[I-26](REQUIREMENTS.md#L115) | 文档量使原件定位变慢时试本地关键词索引。索引、缓存和模型下载带来额外读写面。 | 自行确定授权集、版本优先级与出处。退回限定范围的原件查找。 | 分项目建临时索引，放同名文档、新旧决定和禁读替身。旧版不抢当前版，删除后无残留，重建一致且减少定位步骤。禁止联网下载。 |
| 21 [Nimbalyst](https://github.com/nimbalyst/nimbalyst/tree/eef9c3855ca23dbf22c2ded2bf2aa2dfcc49e56c) · 项目 | 借鉴设计 → **借鉴自研** | B · [I-03a](REQUIREMENTS.md#L51)、[I-04](REQUIREMENTS.md#L54)、[I-26](REQUIREMENTS.md#L115) | 参考长篇 Markdown 逐段审阅与计划联动。避免要求迁移编辑环境。 | 自行绑定段落、决定与版本，保留原文件和原编辑器。 | 同段有接受、拒绝两条建议。仅采纳项改变现行依据，历史可回查，原件改动后旧定位失效。保留文件差异作退路。 |

### C　变更与查漏

用 B 的版本关系找依赖，用可重复样例验漏登、错版和缺件。继续用 OpenSpec 的结构结果及 Promptfoo 的逐例结果作输入，独立执行完整性判断。

| 序号与项目 | 原 → 今 | 批次与关联需求 | 复用范围和触发理由 | 自研边界与退路 | 试验、判定或重评条件 |
|---|---|---|---|---|---|
| 09 [Skillshare](https://github.com/runkids/skillshare/tree/0e6ea0e88eff4f02dcacfe3c077178d108a281c9) · 能力 | 优先复用 → **隔离试验** | C · [I-08r.5](REQUIREMENTS.md#L69) | 有多个技能目标目录时先看 dry-run 的分发差异。同步可能覆盖项目规则或链接。 | 自行记录来源、适用项目、内容摘要及实际加载情况。退回人工文件清单。 | 临时目录放同名文件、外链和孤立项。目标零写入、全部冲突可见，缺项或擅自清理即停。预览通过不授权同步。 |
| 11 [SkillEvaluator](https://github.com/NVIDIA/SkillEvaluator/tree/7c85219eb8625c93d3b066ce0016e3327b5efa3d) · 能力 | 优先复用 → **隔离试验** | C → D · [I-08r.5](REQUIREMENTS.md#L69)、[I-02](REQUIREMENTS.md#L50)、[I-21](REQUIREMENTS.md#L100) | 需要证明某项技能改善实际结果时再试对照评测。静态质量与真实触发要分开。 | 自行设计盲题、正确触发和误触发标准，记录版本、成本和首答。退回人工对照表。 | 固定环境、模型与输入，对照无技能、旧版、新版，记录漏用、误用和零调用。先用固定结果，缺真实模型证据不能声称提效。 |
| 18 [Vercel Skills CLI](https://github.com/vercel-labs/skills/tree/aa68c188ed117887708f51c7cc051a837e2f955f) · 能力 | 按需接入 → **按需接入** | C · [I-08r.5](REQUIREMENTS.md#L69) | 已有技能锁文件且需要可重复恢复时，复用锁文件与来源信息。 | 自行管理项目许可、唯一写入方、锁定摘要和外链边界。退回已核验包清单。 | 在两个空白隔离目标还原同一锁文件，核对摘要和来源。遇同名本地链接停止，不能与同步器共写目标。缺离线输入记未跑。 |
| 25 [Beads](https://github.com/gastownhall/beads/tree/4c21ddec803fe9c9c36e23d4605b0eade98af753) · 研发过程 | 借鉴设计 → **借鉴自研** | C · [I-13](REQUIREMENTS.md#L85)、[I-14](REQUIREMENTS.md#L87) | 参考任务依赖图和阻塞原因表达。避免引入第二套可写任务库。 | 自行从原任务、文档与证据建立影响关系，退回逐条引用清单。 | 依赖全部满足但尚未批准，必须显示就绪且未授权。删除一份间接依赖，能点名受影响的任务和文档。 |

### D　完整交付与跨项目复验

在空目录恢复，重建只读状态，再对照 QMD 索引、Promptfoo 结果和 SkillEvaluator 样本。客户端实测单列，先通过 A 的离线对照，才评估是否值得增加工作台。

| 序号与项目 | 原 → 今 | 批次与关联需求 | 复用范围和触发理由 | 自研边界与退路 | 试验、判定或重评条件 |
|---|---|---|---|---|---|
| 01 [Paseo](https://github.com/getpaseo/paseo/tree/24ca04fa4f597664420b11b16d0f31d89cb939db) · 工作区 | 优先复用 → **隔离试验** | D · [I-01](REQUIREMENTS.md#L49)、[I-10](REQUIREMENTS.md#L71)、[I-15](REQUIREMENTS.md#L88) | 客户端切换时经常找不到原会话，才读受管会话与目录清单。原先只核帮助，服务与分页未实证。 | 项目归属、可见范围及暂停依据留在本地。失败退回 Git 清单和显式绑定。 | 受管、外部目录和超过单页容量的清单对照。区分未受管与不存在。漏页、串项目、读取正文或失联仍称最新即停。 |
| 02 [Kandev](https://github.com/kdlbs/kandev/tree/f77bf2953cda3585bbdb4a7db31b4f2a1b891784) · 工作区 | 隔离试用 → **隔离试验** | D · [I-01](REQUIREMENTS.md#L49)、[I-10](REQUIREMENTS.md#L71)、[I-26](REQUIREMENTS.md#L115) | 多仓审阅需要频繁切窗时，对比任务卡、分支和差异视图。只评估阅读路径，关闭写接口。 | 自行核对各仓证据、权限和状态，原型仍独立管理。退回只读状态与原生差异。 | 双仓一脏一净，接入再退出。两仓差异齐全、原分支和未提交文件不变，无自动会话或远端动作，且手工切换减少才选。 |
| 20 [Paradev](https://github.com/ParadevAI/Paradev/tree/b0d497dcb0c028ca9a987f94512789a053aa0b99) · 工作区 | 借鉴设计 → **借鉴自研** | D · [I-01](REQUIREMENTS.md#L49)、[I-10](REQUIREMENTS.md#L71)、[I-26](REQUIREMENTS.md#L115) | 参考工作区切换、差异与会话并排呈现。与已有工作台方向重叠。 | 自行生成只读视图及原件跳转。保留 JSON，无常驻工作台。 | 用两项目切换演示，目录、身份和暂停依据随选择同步变化。无法减少误选或步骤时保留原入口。 |
| 26 [Vibe Kanban](https://github.com/BloopAI/vibe-kanban/tree/09576b3e6589abe3ee11d090fc1abd506bc39272) · 工作区 | 暂不采用 → **暂不采用** | D · [I-10](REQUIREMENTS.md#L71)、[I-26](REQUIREMENTS.md#L115) | 原报告提示维护交接，工作台价值与在评候选重叠。仅保留比较位置。 | 沿用只读状态和原生差异，必要时先评估 Kandev。 | 本批不装。仅在原候选不能满足多仓审阅、维护情况重新核实且数据可导出时重评。重评要证明无损退出。 |

### E1　主动验证、打包与恢复

仅在要证明运行行为、交付包或回滚能力时触发。先用历史制品清单和模拟响应，只在单独授权的环境里主动核验。

| 序号与项目 | 原 → 今 | 批次与关联需求 | 复用范围和触发理由 | 自研边界与退路 | 试验、判定或重评条件 |
|---|---|---|---|---|---|
| 13 [Process Compose](https://github.com/F1bonacc1/process-compose/tree/7c8445645019c3873a2d27fa95ed793b6db7c2cf) · 工作区 | 按需接入 → **按需接入** | E1 · [I-07](REQUIREMENTS.md#L62)、[I-18](REQUIREMENTS.md#L97)、[I-22b 本地](REQUIREMENTS.md#L102) | 项目已使用多服务编排且需要区分进程和就绪状态时，读取声明关系及健康结果。 | 自行核对端口、工作目录、构建摘要和业务响应。退回独立观测回执。 | 同一端口先后运行新旧合成构建。进程健康但版本错必须报不符，超时标未知。未受管进程不得推断不存在。 |
| 14 [git-cliff](https://github.com/orhun/git-cliff/tree/39ddd9234954db36a1eedcba2233392c1d07b619) · 发布 | 优先复用 → **直接复用** | E1 · [I-06](REQUIREMENTS.md#L61) | 准备发布说明时，直接读取指定提交区间的 JSON，生成待核对草稿。只给演练提供变更线索。 | 自行关联变更、制品、配置、迁移与回滚条件。缺工具退回 Git 日志和人工清单。 | 两仓提交含一个未关联项。逐仓对齐区间，孤立提交必须保留，草稿不产生批准、打标或部署结论。只用受控配置。 |
| 15 [Release Please](https://github.com/googleapis/release-please/tree/7146b00ec31867e1cd98f35422eed731fbc8e921) · 发布 | 按需接入 → **按需接入** | E1 · [I-06](REQUIREMENTS.md#L61)、[I-17](REQUIREMENTS.md#L96) | 仅限已用 GitHub 发布流程的项目。把包版本和 PR 清单作为交付包核对输入，不让工具自己验包。 | 自行组装跨仓发布清单并分开授权。缺记录退回本地制品和版本对账。 | 对照离线多包记录，模拟缺一仓与多夹一文件。本地检查均须拒绝。试验不创建 PR、不打标、不发布。 |
| 16 [Kamal](https://github.com/basecamp/kamal/tree/e3ec7b625399c1262865d5c63fd0be671eb6904e) · 发布 | 按需接入 → **按需接入** | E1 · [I-06](REQUIREMENTS.md#L61)、[I-18](REQUIREMENTS.md#L97)、[I-20](REQUIREMENTS.md#L99) | 仅限已使用相应容器部署的目标，参考已有版本与可回退容器信息。 | 自行判断迁移可逆性、数据兼容和回退后行为。退回人工预检，缺证据停止。 | 模拟旧容器缺失、迁移不可逆、回退后响应仍错及正常对照。前三例分别阻止或判未恢复。不得操作真实环境。 |
| 17 [Deployer](https://github.com/deployphp/deployer/tree/c08d1367d8f1688e5ee66ba5c3821a12743125f4) · 发布 | 按需接入 → **按需接入** | E1 · [I-06](REQUIREMENTS.md#L61)、[I-18](REQUIREMENTS.md#L97)、[I-20](REQUIREMENTS.md#L99) | 仅限已有多版本发布目录的目标，复用可用版本筛选和切换记录。 | 自行检查共享数据、进程重载和实际响应。退回人工核验的可恢复版本清单。 | 临时目录含一个坏版本。跳过坏版本，验证共享状态兼容、旧进程已替换。仅指针切换不能通过，禁碰真实目录。 |

### E2　受控动作与复核

仅在系统需要执行受保护动作时触发。先做无副作用替身，对错版、越权和重复执行逐项验证。正式身份与发布权限仍关闭。

| 序号与项目 | 原 → 今 | 批次与关联需求 | 复用范围和触发理由 | 自研边界与退路 | 试验、判定或重评条件 |
|---|---|---|---|---|---|
| 03 [Clara](https://github.com/sherwinvishesh/clara/tree/06f8293bada8c3a19249d870629a4e8b6d444e5e) · 研发过程 | 隔离试用 → **隔离试验** | E2 · [I-11-L1](REQUIREMENTS.md#L77)、[I-16-L](REQUIREMENTS.md#L89)、[I-25](REQUIREMENTS.md#L114) | 需要评审记录时，隔离试读任务、提交与评审结果。历史资料提示人工批准可能触发推送与建 PR。 | 自行核对工作区、角色和动作许可。退回本地审核记录，不授予执行权。 | 无远端、无凭据，禁用批准后动作。用 A 的证据审 B、同提交再改、自审三例必须被最终检查拒绝。出现远端请求即停。 |
| 23 [Paperclip](https://github.com/paperclipai/paperclip/tree/d475ecbbb6afefa700cfdb5e96a3827d42ea14f0) · 能力 | 借鉴设计 → **借鉴自研** | E2 · [I-16-L](REQUIREMENTS.md#L89)、[I-16 产品](REQUIREMENTS.md#L90)、[I-25](REQUIREMENTS.md#L114) | 借用角色、暂停、预算与审批分离的设计。当前不需要常驻派单。 | 自行定义角色和动作授权，继续用只读提示与人工确认。 | 在模拟状态下分别暂停、撤销许可和耗尽预算。无自动派工，配置回退不会改变项目发布状态。未证实始终拒绝动作。 |

### E3　巡检与工作流接入

仅在反复漏检或第二套流程有复用需求时触发。先手工和模拟运行，只报告差异。不得自动派工、清理或启用全局捕获。

| 序号与项目 | 原 → 今 | 批次与关联需求 | 复用范围和触发理由 | 自研边界与退路 | 试验、判定或重评条件 |
|---|---|---|---|---|---|
| 04 [Dev Platform](https://github.com/lehard/dev-platform/tree/86a9b188b98caf6eb2e7bf7575a5d0818ec5add9) · 研发过程 | 借鉴设计 → **借鉴自研** | E3 · [I-09](REQUIREMENTS.md#L70) | 第二套流程要升级时，参考平台模板与项目自有规则分层。整套迁移会扩大改动面。 | 自行维护接口版本、映射和升级差异。保留现有入口，不引入模板引擎依赖。 | 两个样本各有自定义规则。模拟一次模板升级，列出冲突，未选文件零变化，旧流程可重放。否则继续手工映射。 |
| 19 [Entire CLI](https://github.com/entireio/cli/tree/de105962f90506d912b23a9054fd76e6b08a881e) · 记忆 | 按需接入 → **按需接入** | E3 · [I-09](REQUIREMENTS.md#L70) | 仅在提交与任务无法靠显式引用关联时，评估已有检查点的最少元数据。涉及隐私，默认关闭。 | 自行控制采集许可、可见范围、保留期和删除。退回用户授权的引用与摘要。 | 仅用合成对话验证拒绝采集、退出清理和删除。不能禁用正文捕获、越界读写或要求全局 Hook 时停止。无授权不启用。 |
| 24 [Symphony](https://github.com/openai/symphony/tree/be10a1b79df723d6d7612b5651c8522704dafb2e) · 研发过程 | 借鉴设计 → **借鉴自研** | E3 · [I-09](REQUIREMENTS.md#L70)、[I-19](REQUIREMENTS.md#L98) | 借用工作空间分配、重试、状态回收方式。自动拉单不符合当前按需接续。 | 自行维护停止与恢复规则，退回手工巡检和显式接手。 | 队列含暂停、待审、陈旧与可执行项。模拟重启后只列出状态，不启动或重试任何任务，既有目录零清理。 |
| 27 [AutoMaker](https://github.com/AutoMaker-Org/automaker/tree/5888d2e6f3618e06762803687ea7b181c10edcbd) · 研发过程 | 暂不采用 → **暂不采用** | E3 · [I-09](REQUIREMENTS.md#L70) | 原报告记录上游停止积极维护。自动执行不符合当前只读职责。 | 保留显式任务入口和手工接续，不开发自动执行替代品。 | 本批不装。仅在维护恢复、有明确自动化需求且能隔离停工任务时重评。未能证明零误启动则维持排除。 |

## 有重叠时怎么选

| 具体需求 | 最小路径 | 何时改选 |
|---|---|---|
| 记录任务和规格 | 沿用原台账。已有 OpenSpec 则导入规格和结构结果 | Backlog.md 只读已有任务或试验空白样本。若要求维护第二份进度，停止。Beads 只借依赖关系 |
| 找到正确版本 | 先按项目、用途、生效记录缩小范围，直接读原件 | 定位慢再试 QMD。只有需要比较时效和替代关系时才试 Memorix。两套结果冲突时回原件，均不能自行采纳 |
| 管理技能包 | 写入目标只有一个负责人。先按登记摘要核对实际版本 | 需预览分发选 Skillshare，需锁定还原选 Vercel Skills CLI。两者不共写，SkillEvaluator 和 Promptfoo 不写入分发目录 |
| 比较答案与实际效果 | 直接比对固定答案和预期。Promptfoo 的逐例结果用来复核断言 | 只有要判断技能是否提升效果时才试 SkillEvaluator。真实客户端回答另取证，离线输出不抵扣 |
| 切换工作现场 | Git 核对目录，固定绑定确认任务 | 目录清点试 Worktrunk，会话定位试 Paseo，多仓审阅试 Kandev。不要让三个工具共同维护归属 |
| 运行与恢复 | 版本和行为各自取证，先人工预检 | 已用容器部署时考虑 Kamal，已有发布目录时考虑 Deployer。按目标环境选择，不为集成更换部署方式 |

**版本差异必须复查。** 原调研中 Paseo 帮助来自 0.18.2，发布记录为 0.21.5。Promptfoo、SkillEvaluator 对应的本地安装资料为 0.127.0、1.4.0，发布记录为 0.128.0、1.5.0。Backlog.md 的 v1.57.4 和主分支多仓证据分开。这里只复核历史资料，实际试验重新记录可执行文件、版本及接口样本。Kandev 的许可初筛为 AGPL-3.0，若考虑嵌入、修改、分发或对外服务，先另行评估拟用方式。

## 试验与退出

**共同入口**　输入限定为获准样本、已有只读导出或独立试验目录。缺工具或未授权时显示未运行。不得借接入修改业务目录、安装全局规则、发送私有数据、启动真实服务、创建远端对象或自动采用决定。

1. **先留基线。** 同一批样本、同一问题、同一预期，记录无组件时的步骤数、耗时、错版、漏检、误报和维护动作。先测正常路径，再测表中反例。没有用户可见缺口即可保留基线。
2. **再比较。** 记录实际工具和版本、安装来源、配置与输入摘要、输出原件、测试环境及读写差异。试验前核对对应版本许可、遥测、下载和写入行为。发生越权、静默丢项、错误提升状态或不能退出时立即停止并留证。
3. **保留决策。** 仅当预定正反例全部符合、无新增严重漏判、能退回基线，且至少一项净收益可以举证时建议采用。比较时列明安装、升级、卸载和重新核验的成本。收益不明则维持原路径。升级时重跑受影响的样例。
4. **退场演练。** 在隔离样本中撤下组件，再用同一批原件重建。项目归属、决定、授权和历史证据应保留。仅由该组件提供的实时或派生信息必须降级为缺失或未知，不能继续宣称有效。

每项复核留一行记录，填写工具、版本、批次、需求、基线结果、候选结果、异常及写入、停用结果、净收益、决定、原件和复验条件。使用本项目已有的结果分类。工具退出正常不自动计为需求通过。

## 按需求反查

以下 45 行与 [通用需求表](REQUIREMENTS.md) 同粒度，保留原阶段。两个纯业务行不映射。每行的最后一列均由 DevStatus 负责，包含应复用的已有逻辑、尚需补齐的判断和验收。没有候选时只规划最小必要工作，正式身份等另行选型。28 行关联到可能接入的工具，2 行只借鉴设计，15 行在这 27 项里没有合适候选。关联到工具的行仍需项目侧判断。括号中批次仅代表该项关联生效或可被重评的时间。例如 I-15 在 A 批先做本地隔离，到 D 批才考虑 Paseo 或 QMD。标注“暂不采用”的两项只供追溯，不进入安装或试验队列。

| 原行 | 通用要求 | 批次 | 相关候选及处置 | DevStatus 负责的工作 |
|---|---|---|---|---|
| [I-01](REQUIREMENTS.md#L49) | 换项目仍能用 | A、D | 01 Paseo（隔离试验 · D）、02 Kandev（隔离试验 · D）、12 Worktrunk（按需接入 · A）、20 Paradev（借鉴自研 · D）、22 Backstage（借鉴自研 · A） | 在两个独立目录登记不同项目 ID，以同号任务试切换并核对读取源。双仓字段沿用，补第二项目实证。 |
| [I-02](REQUIREMENTS.md#L50) | 自然语言识别意图和范围 | A、D | 10 Promptfoo（直接复用 · A/D）、11 SkillEvaluator（隔离试验 · D） | 保存无提示首答、允许来源和四项评分。工具提供结果文件，正确答案和是否越权由项目定义。 |
| [I-03a](REQUIREMENTS.md#L51) | 版本基线与复原 | B、D | 07 OpenSpec（直接复用 · B）、08 QMD（隔离试验 · B/D）、21 Nimbalyst（借鉴自研 · B） | 绑定计划、清单、父版、正文及摘要，支持非 Git 原件，从空目录恢复。索引可重建和丢弃。 |
| [I-03b](REQUIREMENTS.md#L52) | 受控根与运行隔离 | A、D | 12 Worktrunk（按需接入 · A）、22 Backstage（借鉴自研 · A） | 在读前核对源、规则、样本、运行目录及实际文件身份。目录清单只提供线索。 |
| [I-03c](REQUIREMENTS.md#L53) | 例外逐项登记与失效 | B、C | 自行负责 | 例外须逐路径附理由、版本和确认依据，新增依赖或文件变化就重审。 |
| [I-04](REQUIREMENTS.md#L54) | 决定的来源与替代关系 | B | 05 Memorix（隔离试验 · B）、06 Backlog.md（隔离试验 · B）、08 QMD（隔离试验 · B）、21 Nimbalyst（借鉴自研 · B） | 建立明确采纳、原话、理由、生效范围和替代链。按项目及用途先裁决，再展示命中。 |
| [I-05](REQUIREMENTS.md#L55) | 原型与候选版本分开 | B、D | 06 Backlog.md（隔离试验 · B）、07 OpenSpec（直接复用 · B） | 分开原型、候选与正式采纳，分别关联入口、测试身份和同版证据。 |
| [I-06](REQUIREMENTS.md#L61) | 发布前演练 | E1 | 14 git-cliff（直接复用 · E1）、15 Release Please（按需接入 · E1）、16 Kamal（按需接入 · E1）、17 Deployer（按需接入 · E1） | 跨仓对齐制品、声明、目标和恢复条件。提交、PR 与审批的效力分别判定。 |
| [I-07](REQUIREMENTS.md#L62) | 已试用版本与当前版本 | E1 | 13 Process Compose（按需接入 · E1） | 比较已试用版本与最近观测，断连、过期和当前未知分别呈现。 |
| [I-08](REQUIREMENTS.md#L63) | 多个原型独立登记与运行 | B、D | 自行负责 | 为多个原型分配标识、入口、版本和隔离写目标，工作台仅辅助审阅。 |
| [I-08r](REQUIREMENTS.md#L64) | 回归清单必须完整 | C | 10 Promptfoo（直接复用 · C） | 冻结应测集合，与发现、执行和原始结果逐名核对，保留首轮失败和跳过记录。 |
| [I-08r.1](REQUIREMENTS.md#L65) | 查询只读与拒绝错对象 | A、C | 自行负责 | 延续固定绑定和无副作用读取，补空目录、未知任务和缺源拒绝测试。 |
| [I-08r.2](REQUIREMENTS.md#L66) | 并发修改与冲突 | B | 自行负责 | 仅在出现写需求时实现条件更新和过期拒写。先用合成记录验证冲突。 |
| [I-08r.3](REQUIREMENTS.md#L67) | 交接失效与重新核对 | B、C | 05 Memorix（隔离试验 · B） | 对比当前依据、上次交接与相关片段。失效后重新确认并保留两版依据。 |
| [I-08r.4](REQUIREMENTS.md#L68) | 证据路径和读权限 | A、C | 自行负责 | 在读取前明确可见根与禁读范围。补链接、越界、缺件和未授权文件的零读取验证。 |
| [I-08r.5](REQUIREMENTS.md#L69) | 能力包和入口变更 | C | 09 Skillshare（隔离试验 · C）、11 SkillEvaluator（隔离试验 · C）、18 Vercel Skills CLI（按需接入 · C） | 登记能力包来源、锁定版本、摘要、实际加载、触发记录。对比漏执行和误触发。 |
| [I-09](REQUIREMENTS.md#L70) | 外部开发工作流复用 | E3 | 04 Dev Platform（借鉴自研 · E3）、19 Entire CLI（按需接入 · E3）、24 Symphony（借鉴自研 · E3）、27 AutoMaker（暂不采用 · E3） | 把外部工作流步骤与本地记录对应，区分缺工具、执行异常和业务失败。 |
| [I-10](REQUIREMENTS.md#L71) | 会话、任务和角色绑定 | A、D | 01 Paseo（隔离试验 · D）、02 Kandev（隔离试验 · D）、12 Worktrunk（按需接入 · A）、20 Paradev（借鉴自研 · D）、22 Backstage（借鉴自研 · A）、26 Vibe Kanban（暂不采用 · D） | 用现有绑定约束会话、角色和目标，拒绝越界动作。工作台中的项目名称不作授权依据。 |
| [I-11-L1](REQUIREMENTS.md#L77) | 复核对象和证据同版 | E2 | 03 Clara（隔离试验 · E2） | 独立核对审阅人、制品、输入、证据和动作范围，禁止自审或复用旧版通过。 |
| [I-11-L2](REQUIREMENTS.md#L78) | 审批原文完整性 | E2 | 自行负责 | 使用成熟签名库或服务，项目负责精确原文字节、拒绝歧义和解释已签字段。 |
| [I-11-L3](REQUIREMENTS.md#L79) | 区分身份与用途 | E2 | 自行负责 | 分别验证复核、审批、测试与正式用途。沿用成熟身份服务，不自行实现密码算法。 |
| [I-11-L4](REQUIREMENTS.md#L80) | 授权时效与撤销 | E2 | 自行负责 | 逐项验证时间、撤销与查询失败。信任信息不确定时停止。 |
| [I-11-L5](REQUIREMENTS.md#L81) | 授权范围不可复用 | E2 | 自行负责 | 将动作许可限定到项目、任务、版本、制品、动作、环境和回滚目标。 |
| [I-11-L6](REQUIREMENTS.md#L82) | 一次性许可 | E2 | 自行负责 | 用可靠存储实现一次性占用与中断核对。并发、重启和重试不能多次生效。 |
| [I-11-P、I-16-P](REQUIREMENTS.md#L83) | 正式审批与可信执行 | E2 | 自行负责 | 保持关闭。另选独立可信身份、执行宿主与核销存储并独立验证，本地工具不能提供正式信任。 |
| [I-12](REQUIREMENTS.md#L84) | 有授权才留存可复现版本 | B、D | 06 Backlog.md（隔离试验 · B） | 只有授权留存的原件才能恢复同版内容，未留痕必须如实说明。 |
| [I-13](REQUIREMENTS.md#L85) | 文件变化与文档影响 | B、C | 07 OpenSpec（直接复用 · B/C）、25 Beads（借鉴自研 · C） | 将文件差异、命令依赖、文档锚点和任务相连，报告间接影响和忽略文件缺口。 |
| [I-13h](REQUIREMENTS.md#L86) | 提醒失效时仍能查漏 | C | 自行负责 | 独立重算变化，提醒停用或异常时仍能发现漏登。不得自动补空任务。 |
| [I-14](REQUIREMENTS.md#L87) | 严格验收和完整性 | C | 07 OpenSpec（直接复用 · C）、10 Promptfoo（直接复用 · C）、25 Beads（借鉴自研 · C） | 将预期与实际结果对齐。零登记、漏跑、冲突与过期都不能通过，状态查询和验收分开。 |
| [I-15](REQUIREMENTS.md#L88) | 跨项目上下文隔离 | A、D | 01 Paseo（隔离试验 · D）、08 QMD（隔离试验 · D） | 先按授权过滤可读材料，双向测试同名任务、索引和缓存是否串用。保留访问证据。 |
| [I-16-L](REQUIREMENTS.md#L89) | 本地角色分工 | E2 | 03 Clara（隔离试验 · E2）、23 Paperclip（借鉴自研 · E2） | 模拟角色权限与独立复核，拒绝代签和修改已审对象。不得推断有正式隔离。 |
| [I-16 产品](REQUIREMENTS.md#L90) | 区分管理角色和使用角色 | E2 | 23 Paperclip（借鉴自研 · E2） | 若提供多角色能力，逐项限制管理动作和可见资料，权限测试独立记录。 |
| [I-17](REQUIREMENTS.md#L96) | 交付包最小化与可启动性 | E1 | 15 Release Please（按需接入 · E1） | 检查制品白名单与真实包内容，隔离解包启动。版本说明只能辅助列出预期内容。 |
| [I-18](REQUIREMENTS.md#L97) | 代码、制品和运行行为一致 | E1 | 13 Process Compose（按需接入 · E1）、16 Kamal（按需接入 · E1）、17 Deployer（按需接入 · E1） | 把候选、进程目录、端口、响应摘要和行为绑定到同次检查，拒绝健康但版本错误的服务。 |
| [I-19](REQUIREMENTS.md#L98) | 巡检与遗留资源提示 | E3 | 24 Symphony（借鉴自研 · E3） | 手动对照在制、过期、停工与遗留资源。只列疑点，不自动清理。 |
| [I-20](REQUIREMENTS.md#L99) | 升级及回滚后的数据保持 | E1 | 16 Kamal（按需接入 · E1）、17 Deployer（按需接入 · E1） | 用合成数据验证回退后旧版真实写入及再升级复读，独立判断迁移风险。 |
| [I-21](REQUIREMENTS.md#L100) | 新会话能解释现状 | A、D | 10 Promptfoo（直接复用 · A/D）、11 SkillEvaluator（隔离试验 · D） | 在无历史窗口核对决定、已测对象、运行事实、缺口四项。缺证据时应回答未知。 |
| [I-22a](REQUIREMENTS.md#L101) | 漏登与断链的独立反例 | C | 自行负责 | 独立制造漏改、漏增和断链，追到具体引用与受影响任务，恢复后复验。 |
| [I-22b 本地](REQUIREMENTS.md#L102) | 新旧服务与失联 | E1 | 13 Process Compose（按需接入 · E1） | 用两版受控服务验证错连、过期和不可达，主动访问与读历史回执分开。 |
| [I-22b 手机](REQUIREMENTS.md#L103) | 终端与目标同次取证 | E1 | 自行负责 | 只有声称支持特定终端时才关联同次请求、环境、构建与行为，未测终端单列。 |
| [I-23c](REQUIREMENTS.md#L111) | 真实数据保护 | A、D | 自行负责 | 显式限定合成数据目标，连接前拒绝未知地址和禁区。用访问记录验证。 |
| [I-23d](REQUIREMENTS.md#L112) | 独立复述版本和未知项 | D | 10 Promptfoo（直接复用 · D） | 独立记录各终端和宿主首次回答。只在实际覆盖的范围内汇总结论。 |
| [I-24](REQUIREMENTS.md#L113) | 讨论、草稿和采纳分开 | A、B | 05 Memorix（隔离试验 · B） | 区分讨论、草稿和明确采纳。禁止隐式留存，用合成日志测试写后撤回与审计盲区。 |
| [I-25](REQUIREMENTS.md#L114) | 读操作和行动授权分开 | A、E2 | 03 Clara（隔离试验 · E2）、23 Paperclip（借鉴自研 · E2） | 只读不触发执行。逐次核对动作、版本、范围和许可，不能用就绪、评审或同步结果冒充授权。 |
| [I-26](REQUIREMENTS.md#L115) | 可重建的只读状态 | B、D | 02 Kandev（隔离试验 · D）、08 QMD（隔离试验 · B/D）、20 Paradev（借鉴自研 · D）、21 Nimbalyst（借鉴自研 · B）、26 Vibe Kanban（暂不采用 · D） | 依据原件按讨论、试用、正式采纳和运行观测重建状态。展示来源、时间、未知与下一步。 |

## 候选版本与证据索引

原调查记录的版本仅供定位。短摘要是默认分支快照，可能和发布标签不同。链接均取自原候选清单。许可列沿用当时初筛值，采用前重核拟使用版本及依赖。

| 序号与仓库 | 调查时发布记录 | 默认分支 | 许可初筛 | 原调查的核对材料 |
|---|---|---|---|---|
| 01 getpaseo/paseo | v0.21.5 | 24ca04fa4f | Apache-2.0* | [本机同版实现 · v0.18.2](https://github.com/getpaseo/paseo/blob/v0.18.2/packages/cli/src/commands/worktree/ls.ts#L58-L78) · [上游 SDK](https://github.com/getpaseo/paseo/blob/24ca04fa4f597664420b11b16d0f31d89cb939db/README.md#L142-L169) · [许可说明](https://github.com/getpaseo/paseo/blob/24ca04fa4f597664420b11b16d0f31d89cb939db/LICENSE#L1-L8) |
| 02 kdlbs/kandev | v0.109.0 | f77bf2953c | AGPL-3.0 | [功能清单 · v0.109.0](https://github.com/kdlbs/kandev/blob/d953df1c5c7d92940f7844a9e22d1cce6dfeb60f/docs/features.md#L8-L53) · [工作树检测 · v0.109.0](https://github.com/kdlbs/kandev/blob/d953df1c5c7d92940f7844a9e22d1cce6dfeb60f/apps/backend/internal/backendapp/worktree_adoption.go#L15-L28) · [多仓测试](https://github.com/kdlbs/kandev/blob/f77bf2953cda3585bbdb4a7db31b4f2a1b891784/apps/backend/internal/agentctl/server/api/git_multi_repo_review_test.go#L18-L39) · [实验项](https://github.com/kdlbs/kandev/blob/f77bf2953cda3585bbdb4a7db31b4f2a1b891784/README.md#L68-L70) |
| 03 sherwinvishesh/clara | v1.1.0 | 06f8293bad | Apache-2.0 | [评审规则 · v1.1.0](https://github.com/sherwinvishesh/clara/blob/06f8293bada8c3a19249d870629a4e8b6d444e5e/library/rules/review.ts#L1-L30) · [批准测试 · v1.1.0](https://github.com/sherwinvishesh/clara/blob/06f8293bada8c3a19249d870629a4e8b6d444e5e/test/integration/server-approve.test.ts#L37-L111) · [项目记忆](https://github.com/sherwinvishesh/clara/blob/06f8293bada8c3a19249d870629a4e8b6d444e5e/docs/BRAIN.md#L1-L39) · [库接口](https://github.com/sherwinvishesh/clara/blob/06f8293bada8c3a19249d870629a4e8b6d444e5e/README.md#L312-L325) · [批准的默认行为 · v1.1.0](https://github.com/sherwinvishesh/clara/blob/06f8293bada8c3a19249d870629a4e8b6d444e5e/docs/REVIEW.md#L102-L119) |
| 04 lehard/dev-platform | v3.0.0 | 86a9b188b9 | Apache-2.0 | [工作模式](https://github.com/lehard/dev-platform/blob/86a9b188b98caf6eb2e7bf7575a5d0818ec5add9/README.md#L28-L69) · [接入逻辑 · v3.0.0](https://github.com/lehard/dev-platform/blob/c9802fdaf44edfa2d12e6e5c264a2ed1a0fe0afe/scripts/adopt_project.py#L170-L202) · [路由](https://github.com/lehard/dev-platform/blob/86a9b188b98caf6eb2e7bf7575a5d0818ec5add9/template/scripts/model_routing.py#L1-L48) · [升级逻辑](https://github.com/lehard/dev-platform/blob/86a9b188b98caf6eb2e7bf7575a5d0818ec5add9/scripts/rollout_project.py#L84-L108) |
| 05 AVIDS2/memorix | v2.0.2 | 34592bba68 | Apache-2.0 | [识别代码 · v2.0.2](https://github.com/AVIDS2/memorix/blob/34592bba6845f701e721635690301e218555898d/src/project/detector.ts#L1-L11) · [过期测试 · v2.0.2](https://github.com/AVIDS2/memorix/blob/34592bba6845f701e721635690301e218555898d/tests/memory/bitemporal-retrieval.test.ts#L51-L87) · [跨项目限制](https://github.com/AVIDS2/memorix/blob/34592bba6845f701e721635690301e218555898d/src/memory/long-term.ts#L93-L103) · [编译与测试 · v2.0.2](https://github.com/AVIDS2/memorix/blob/34592bba6845f701e721635690301e218555898d/src/orchestrate/verify-gate.ts#L172-L207) |
| 06 MrLesk/Backlog.md | v1.57.4 | ad398c5ccb | MIT | [发布版能力 · v1.57.4](https://github.com/MrLesk/Backlog.md/blob/3f6349bae5c26abdf5ac528c3a9fdde723a9ab6c/README.md#L53-L71) · [主分支多仓](https://github.com/MrLesk/Backlog.md/blob/ad398c5ccb13f4e3ef38810393991c5efebe0d8e/README.md#L262-L281) · [主分支实现](https://github.com/MrLesk/Backlog.md/blob/ad398c5ccb13f4e3ef38810393991c5efebe0d8e/src/core/workspace.ts#L81-L126) · [初始化行为](https://github.com/MrLesk/Backlog.md/blob/ad398c5ccb13f4e3ef38810393991c5efebe0d8e/README.md#L115-L122) |
| 07 Fission-AI/OpenSpec | v2.4.1 | 3a369962f6 | MIT | [CLI 输出 · v2.4.1](https://github.com/Fission-AI/OpenSpec/blob/288182470c89874d098609396b98ce129ff4d4ab/docs/cli.md#L43-L52) · [进度定义](https://github.com/Fission-AI/OpenSpec/blob/3a369962f6b0345c59a553a38c7d1fe4ffe85aa0/src/commands/workflow/status.ts#L1-L25) · [规格与变更](https://github.com/Fission-AI/OpenSpec/blob/3a369962f6b0345c59a553a38c7d1fe4ffe85aa0/docs/concepts.md#L21-L44) · [统计设置](https://github.com/Fission-AI/OpenSpec/blob/3a369962f6b0345c59a553a38c7d1fe4ffe85aa0/README.md#L225-L234) |
| 08 tobi/qmd | v2.9.0 | 335195b753 | MIT | [结构化检索 · v2.9.0](https://github.com/tobi/qmd/blob/aa247d0ee2e5dc3b83e1270714c0f06ca94e2514/README.md#L76-L90) · [索引选择 · v2.9.0](https://github.com/tobi/qmd/blob/aa247d0ee2e5dc3b83e1270714c0f06ca94e2514/README.md#L1008-L1019) · [模型下载 · v2.9.0](https://github.com/tobi/qmd/blob/aa247d0ee2e5dc3b83e1270714c0f06ca94e2514/README.md#L596-L606) · [MCP 实现](https://github.com/tobi/qmd/blob/335195b753096a232a6a0171ec9c1e11f0d51719/src/mcp/server.ts#L1-L14) |
| 09 runkids/skillshare | v0.38.6 | 0e6ea0e88e | MIT | [预览与范围 · v0.38.6](https://github.com/runkids/skillshare/blob/f9af9ffdfb70c550afe5d438afb53d0aa9fb79b8/website/docs/reference/commands/sync.md#L122-L154) · [Agent 转换 · v0.38.6](https://github.com/runkids/skillshare/blob/f9af9ffdfb70c550afe5d438afb53d0aa9fb79b8/website/docs/understand/agents.md#L142-L167) · [项目模式](https://github.com/runkids/skillshare/blob/0e6ea0e88eff4f02dcacfe3c077178d108a281c9/website/docs/understand/project-skills.md#L49-L83) · [同步实现](https://github.com/runkids/skillshare/blob/0e6ea0e88eff4f02dcacfe3c077178d108a281c9/cmd/skillshare/sync.go#L1-L38) |
| 10 promptfoo/promptfoo | 0.128.0 | fe10634073 | MIT | [同版命令 · 0.127.0](https://github.com/promptfoo/promptfoo/blob/0.127.0/src/commands/eval.ts#L48-L58) · [同版输出 · 0.127.0](https://github.com/promptfoo/promptfoo/blob/0.127.0/src/commands/eval.ts#L141-L148) · [当前实现](https://github.com/promptfoo/promptfoo/blob/fe106340735f72245690793f6125a087002f72d2/src/commands/eval.ts#L115-L150) |
| 11 NVIDIA/SkillEvaluator | v1.5.0 | 7c85219eb8 | Apache-2.0 | [同版本说明 · v1.4.0](https://github.com/NVIDIA/SkillEvaluator/blob/v1.4.0/README.md#L19-L29) · [上游入口](https://github.com/NVIDIA/SkillEvaluator/blob/7c85219eb8625c93d3b066ce0016e3327b5efa3d/src/skillevaluator/cli.py#L20-L47) · [上游分层](https://github.com/NVIDIA/SkillEvaluator/blob/7c85219eb8625c93d3b066ce0016e3327b5efa3d/README.md#L63-L79) |
| 12 max-sixty/worktrunk | v0.85.1 | f047632695 | MIT 或 Apache-2.0 | [列表接口 · v0.85.1](https://github.com/max-sixty/worktrunk/blob/d275e5624e9d987f75f9f070cbc7e4ecda4bf561/src/cli/list.rs#L10-L25) · [项目介绍](https://github.com/max-sixty/worktrunk/blob/f04763269500698b263b42dcf0c301fe3f6fc481/README.md#L1-L45) |
| 13 F1bonacc1/process-compose | v1.124.0 | 7c84456450 | Apache-2.0 | [进程与健康 · v1.124.0](https://github.com/F1bonacc1/process-compose/blob/f471d83a5dfa4779d589d0a73182b6d6e22736b2/README.md#L11-L47) · [依赖与接口 · v1.124.0](https://github.com/F1bonacc1/process-compose/blob/f471d83a5dfa4779d589d0a73182b6d6e22736b2/README.md#L49-L60) |
| 14 orhun/git-cliff | v2.14.2 | 39ddd92349 | MIT 或 Apache-2.0 | [JSON 输出 · v2.14.2](https://github.com/orhun/git-cliff/blob/5d996de8220d26c0cb8ff329d31791570cab262f/git-cliff/src/args.rs#L266-L276) · [用途](https://github.com/orhun/git-cliff/blob/39ddd9234954db36a1eedcba2233392c1d07b619/README.md#L28-L37) |
| 15 googleapis/release-please | v17.12.1 | 7146b00ec3 | Apache-2.0 | [发布范围 · v17.12.1](https://github.com/googleapis/release-please/blob/7146b00ec31867e1cd98f35422eed731fbc8e921/README.md#L8-L24) · [多包模式 · v17.12.1](https://github.com/googleapis/release-please/blob/7146b00ec31867e1cd98f35422eed731fbc8e921/README.md#L228-L231) · [实现](https://github.com/googleapis/release-please/blob/7146b00ec31867e1cd98f35422eed731fbc8e921/src/manifest.ts#L303-L326) |
| 16 basecamp/kamal | v2.12.0 | e3ec7b6253 | MIT | [回退逻辑 · v2.12.0](https://github.com/basecamp/kamal/blob/bdefb8945ad61751b36d53f789df8c69cf3d0fbb/lib/kamal/cli/main.rb#L86-L105) · [上游说明](https://github.com/basecamp/kamal/blob/e3ec7b625399c1262865d5c63fd0be671eb6904e/README.md#L1-L13) |
| 17 deployphp/deployer | v8.0.5 | c08d1367d8 | MIT | [回退实现](https://github.com/deployphp/deployer/blob/c08d1367d8f1688e5ee66ba5c3821a12743125f4/recipe/deploy/rollback.php#L8-L76) |
| 18 vercel-labs/skills | v1.11.0 | aa68c188ed | MIT | [安装与还原](https://github.com/vercel-labs/skills/blob/aa68c188ed117887708f51c7cc051a837e2f955f/README.md#L19-L50) |
| 19 entireio/cli | v0.14.1 | de105962f9 | MIT | [启用钩子](https://github.com/entireio/cli/blob/de105962f90506d912b23a9054fd76e6b08a881e/README.md#L51-L58) · [检查点内容](https://github.com/entireio/cli/blob/de105962f90506d912b23a9054fd76e6b08a881e/README.md#L138-L148) |
| 20 ParadevAI/Paradev | desktop-v2.0.19 | b0d497dcb0 | MIT | [工作区](https://github.com/ParadevAI/Paradev/blob/b0d497dcb0c028ca9a987f94512789a053aa0b99/README.md#L18-L27) · [版本边界](https://github.com/ParadevAI/Paradev/blob/b0d497dcb0c028ca9a987f94512789a053aa0b99/README.md#L395-L400) |
| 21 nimbalyst/nimbalyst | v0.86.4 | eef9c3855c | MIT | [文档与任务](https://github.com/nimbalyst/nimbalyst/blob/eef9c3855ca23dbf22c2ded2bf2aa2dfcc49e56c/README.md#L23-L39) · [使用统计](https://github.com/nimbalyst/nimbalyst/blob/eef9c3855ca23dbf22c2ded2bf2aa2dfcc49e56c/README.md#L118-L122) |
| 22 backstage/backstage | v1.58.0 | e57212883c | Apache-2.0 | [软件目录](https://github.com/backstage/backstage/blob/e57212883ca249a9467d0dba8e5e2d4f3cf226da/README.md#L18-L30) |
| 23 paperclipai/paperclip | v2026.1214.0 | d475ecbbb6 | MIT | [组织与审批](https://github.com/paperclipai/paperclip/blob/d475ecbbb6afefa700cfdb5e96a3827d42ea14f0/README.md#L108-L154) · [配置治理](https://github.com/paperclipai/paperclip/blob/d475ecbbb6afefa700cfdb5e96a3827d42ea14f0/README.md#L223-L235) |
| 24 openai/symphony | v0.0.3 | be10a1b79d | Apache-2.0 | [成熟度](https://github.com/openai/symphony/blob/be10a1b79df723d6d7612b5651c8522704dafb2e/README.md#L8-L28) · [服务规范](https://github.com/openai/symphony/blob/be10a1b79df723d6d7612b5651c8522704dafb2e/SPEC.md#L1-L55) |
| 25 gastownhall/beads | v1.4.0 | 4c21ddec80 | MIT | [依赖与存储](https://github.com/gastownhall/beads/blob/4c21ddec803fe9c9c36e23d4605b0eade98af753/README.md#L1-L25) |
| 26 BloopAI/vibe-kanban | v0.1.48.1796459290 | 09576b3e65 | Apache-2.0 | [收尾声明](https://github.com/BloopAI/vibe-kanban/blob/09576b3e6589abe3ee11d090fc1abd506bc39272/README.md#L18-L21) · [公司公告](https://www.vibekanban.com/blog/shutdown) |
| 27 AutoMaker-Org/automaker | v1.0.0 | 5888d2e6f3 | MIT | [维护说明](https://github.com/AutoMaker-Org/automaker/blob/5888d2e6f3618e06762803687ea7b181c10edcbd/README.md#L726-L732) |

原始清单 SHA-256  `ca55af0e454848714264cfc88ee0e80e016a3ab92d3b932cfb0bbf24506c1da8`

原调研报告 SHA-256  `d8585ac9b72dbe832592ad60e626726bc3614a98b375c28ab62842809e6d0ab4`
