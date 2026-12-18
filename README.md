# DevStatus · 本地研发状态查询

[D 阶段交接与恢复](D_STAGE.md) · [C 阶段查漏](C_STAGE.md) · [B 阶段文档与决定](B_STAGE.md) · [公开资料 OpenAPI](materials.openapi.json) · [整体规划与下一批](ROADMAP.md) · [开源组件与自研分工](COMPONENTS.md) · [V1.1 通用需求逐项对照](REQUIREMENTS.md) · [首批通用计划](PLAN.md)

[A 阶段交付](A_STAGE.md)提供四个本地合成项目。先比较 `./project-status reports T-01` 与 `./project-status templates T-01` 的同号任务，另可查看失败仍适用和无回执两个场景。[两轮代码审查](A_REVIEW.md)记录了修复和复验。真实客户端验证尚未运行。用 `./project-docs reports T-01 spec --text` 查看报告规格当前版、采纳理由和历史原件。公开资料独立分发，已有本地文件可离线直读。

DevStatus 是 `ProjectManagement/DevStatus` 下的独立项目，有自己的 Git 仓库、配置、测试和本地回执。目标是让不同项目、不同客户端都能可靠地管理研发文档和任务。每批检验交付是否完整、判断是否可靠、用户能省去哪些操作，以及仍有哪些限制。

**工作区隔离**　请先阅读[仓库操作规则](AGENTS.md)。本仓只查询自身和仓内生成的合成样本。所有其他真实工程均在范围外。同步入口为 `./repo push` 和 `./repo pull`，仅限已核对的 origin/main。直接 Git 传输默认关闭。日常先用 `./repo check` 核对身份、钩子和文件变化。新副本经核准后需要单独安装本地防护。

## 从新窗口接手合成任务

```sh
printf '%s\n' '{"request":"接手 reports T-01 的「spec」，查漏并发布。"}' | ./project-work ask
./project-work reports T-01 show
```

`ask` 从本仓登记表识别项目和任务号。缺少标识、同号有歧义或对象不明确时返回 NEEDS_CLARIFICATION，不猜最近任务。多个对象时用「对象名」限定。它按任务选出有效限制、当前选择、决定、待复核记录、失败和检查原件位置。暂停优先。混合请求分别显示读取、采纳和发布意图，任何文字都不能触发采纳、执行、解除暂停或发布。这里只支持有限的中文句式。部分语义可能无法识别。

`show` 重读 A–D 原件和事件链，返回交接结果、输入版本、事件记录和 cursor。工作记录放在本仓忽略区 `.local/work-v1/` 中，以项目和任务标识的摘要分目录。空白查询不创建目录。事件中的 file 相对该任务目录，sha256 校验原始字节。版本覆盖交接结果、所选项目登记和分支。换版后工作选择和决定转入 needs_review，限制保留到明确撤回。工作记录与文档采纳原件各自独立。原有 project-rehearse 只演练 A–D，不复制工作记录。

### 连续提问与证据回查

长周期只读查询可保持一个 `./project-work ask-loop` 进程，每行送入一份与 ask 相同的 JSON，每行立即返回一份紧凑 JSON。只接受默认禁存或 FORBIDDEN。输入错误或原件校验失败时返回错误并退出。多个本机调用方可通过同一受信宿主串行送入请求。没有后台服务、共享磁盘缓存或跨进程授权。单独启动的命令从冷状态开始。

```sh
printf '%s\n' '{"request":"接手 reports T-01 的「spec」。"}' '{"request":"检查 reports T-01 的「spec」。"}' | ./project-work ask-loop
```

ask、ask-loop 和演练的常规任务答复以紧凑 JSON 的 32 KiB 为预算。先用完整状态判断暂停、结案、未决、依赖和失败，再保留当前范围的控制记录、最近试做与失败的证据，按剩余空间补入近期事件。context 中的 dropped 只计算因预算省略的行，omitted 还包含筛选掉的历史。abbreviated 表示缩为指针的行数。超长必要事件用 FETCH_EVENT 标出。连必要指针和控制信息都装不下时返回 REVIEW_REQUIRED，须核对完整状态。show、at、显式写入的完整视图和评测中的 MEMORY 全历史对照不受此预算限制。

`./project-work PROJECT CHANGE event` 从标准输入读取 `{"id":"s1","head":"<本次答复的 source.head>"}`，按当前可见范围返回对应事件。日志头改变须重新查询。回查会重验原件、当前输入、到期和撤权，不能绕过可见性读取旧正文。要展开未列出的历史可用 show。

- 每轮交接的工作区状态和严格检查共用同一份 Git 清单。第二轮重新核对 Git 成员、暂存区、路径和权限。仅在缺计划、无任务回执且已阻塞时，同次调用中身份、大小、模式和高精度时间都未变的文件可省第二次内容读取。存在计划或回执时两轮都读内容。显式依赖另核。元数据不能证明严格通过。
- 相邻查询先读当前文件再逐字节比较，仅完全相同才复用摘要。进程内按路径和 Git 格式保留最多 32 MiB 文件内容、32,768 项。超过 1 MiB 的单文件流式重算。缓存淘汰影响速度，不改变验收依据。
- 每次仍读全部事件原件，验摘要链和检查点。进程最多保存四个任务的已核前缀，每份最多 16,384 条、原始编码 8 MiB。上限不包含 Python 对象开销。前缀吻合时只处理新增事件，重新判断撤权、过期和未决。换输入版本、跨过待生效时间、时钟回退、历史查询或无可用快照时完整重放。索引仅用于比对。读原件、整理完整视图和计算游标的成本仍随日志长度增长。退出进程释放缓存。

### Agent 定期检查与新窗口接手

普通 ask-loop 每次仍返回完整回答。持续轮询时，在本仓根的受信 Python 宿主使用以下方式，每个串行消费者持有一个 AgentSlot。示例只打印需要更新时的工作集字节数，无模型调用。

```python
import subprocess
from task_context import AgentSlot

slot = AgentSlot()
with subprocess.Popen(["./project-work", "ask-loop"], text=True, encoding="utf-8",
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
    def exchange(line):
        proc.stdin.write(line)
        proc.stdin.flush()
        return proc.stdout.readline()

    for _ in range(5):
        changed = slot.refresh("接手 reports T-01 的「spec」。", exchange)
        if changed:
            # 每次重新构造模型输入，只在这一处放入当前状态。
            model_input = {"devstatus": slot.context}
            print(len(model_input["devstatus"].encode()))
    proc.stdin.close()
```

- 轮询在模型外运行。返回 False 时本次没有新增内容，可以跳过由轮询触发的模型调用。若仍需回答用户，用当前 slot.context 构造本轮输入。每轮只放一份，不把回包、分段正文或旧版本追加进聊天历史。把内容当作待核对的数据，继续遵守暂停、未决和权限限制。
- 返回 True 时整体替换 DevStatus 内容。换题、换窗口或丢失上下文时用空 AgentSlot 开始。新窗口只需当前项目、任务和必要的对象选择，无需传入历史。超时、校验失败或乱序时旧内容清空，宿主必须停止使用旧输入，关闭旧流并重新连接。暂停期间状态无变化也不会自动恢复。
- 非 Python 宿主可发送 `{"request":"接手 reports T-01","poll":"0123456789abcdef","sync":null}`。每次生成新的 16 位随机十六进制 poll。核对响应 poll、replace 及 digest，摘要是用 devstatus.digest 对 [原请求字符串, replace] 求得的 SHA-256。仅在完整接收并替换成功后，下一次同题才用这个摘要作 sync。每轮重新读取当前状态。只有同一流的前次摘要、客户端确认和本次结果都一致且状态为 ANSWERED，才返回仅含 same 的对象，其值必须等于本轮 poll。摘要用于一致性校验，不授予权限。
- 分段读取另发普通 segments 请求，沿用下节额度和游标。切换模式会结束旧选材，随后再同步会重新取得整份工作集。32 KiB 预算仅针对 DevStatus 当前回答，传输封装另计。已发给其他系统的旧消息不会被删除。

**每轮都会写入新事件时**，将上例的初始化改成 `slot = AgentSlot(current=True)`。非 Python 调用方在每行同步请求中另加 `"current":true`。切换模式时从空槽开始。默认 AgentSlot()、普通 ask 和分段读取继续沿用完整选材。

精简模式在决定下一步之后保留当前目标、限制、选择、决定、待复核项、在途编号、各类最近记录和有效失败。保留的结果带上对应输入，超长内容沿用 FETCH_EVENT。省略的旧成功不会用来填满预算。omitted 统计全部未显示历史，context.dropped 统计从候选中移除的数量。查看未列出的记录用 show，已知编号用 event 加当前 source.head，分段取证需重新发起 segments 查询。必要事实过多会触发 REVIEW_REQUIRED，此时停止并核对完整记录。每次改变仍整体替换，未改变才跳过注入。

`/usr/bin/python3 -IB test_context.py --measure-loop` 前四组各比较千轮的普通和完整同步接口。第五组 changing 每轮新增一条事件，交替加入 500 对 START 和 RESULT，第一对失败，其余通过。full 和 current 分别计双向传输 wire、累计材料 material 和峰值 peak，逐轮核对判定和证据。内存合成视图替代磁盘采集，逐轮核对普通回答与工作集。old_in/out 与 new_in/out 计 UTF-8 行字节含换行，peak_slot 为最大单份模型材料，replacement_bytes 只累计替换，all_prompts 计每轮都把这份材料放进新请求的累计大小。未测宿主对话、模型 token 或费用。

### 按段读取超长事件

在同一个 `./project-work ask-loop` 进程中逐行交互。第一行可选 `segments: true`。后续每次从本轮答复的 events 中选择一个当前对象的有效 FETCH_EVENT，填入它的 id 和最新的 segments.cursor。例如首答列出 s1 时，依次发送以下各行，发送前替换占位符。

```jsonl
{"request":"接手 reports T-01 的「spec」。","segments":true}
{"fetch":"s1","cursor":"<首答的 segments.cursor>"}
{"fetch":"s1","cursor":"<上一段的 segments.cursor>"}
```

只在上一段为 PARTIAL 且有新游标时继续同一事件。每次按 UTF-8 字节检查 start 等于已收长度、end 等于追加 chunk 后的长度。gap 标出尚缺的半开区间。COMPLETE 只表示当前事件读完。核对 total 和拼接字节的 sha256 后解析 JSON，所得对象应与同版 event 返回的 event 字段相同。它是当前可见投影，source.file 与 source.sha256 另指向落盘原件。不能用投影摘要代替原件摘要或据此批准执行、采纳、交付。读完一条后若仍有游标，可在同一额度内选下一条。

每段读取前及备好答复后均重读当前交接与工作链，核对绑定、输入版本、开次、对象、有效期与撤权。只允许首答中的现行指针。此分段入口对未限定动作或 action 为 all、read、fetch 的有效限制停止展开。其余限制、范围不变量、暂停与在途状态跟随各段。发生撤权、版本变化、游标不符、必要控制装不下或预算不足时，REVIEW_REQUIRED 说明缺口，停止拼接并重新核对。一次只维持一个选材范围。另提新问题、终端错误、游标用尽或进程退出后旧游标失效。

范围限受信本机宿主的无远端合成任务。默认 ask、ask-loop 和整件 event 的格式保持兼容。分段启用后首答与各段每行输出仍限 32 KiB，一次选材合计最多 8 次调用、32 KiB 输入、128 KiB 输出、120 秒。segments.used 统计本轮已收到的输入、已发出的输出和调用次数，包含首答、控制信息、重复字段及行末换行。超长输入按实收计数并拒绝取材。elapsed_ms 从处理首问计到本次回包前，含本地重核和等候下一行。这里只计 JSON 行的 UTF-8 字节与经过时间，不含模型分词或人工成本。不会持久化跨查询账本，也不能收回已显示的内容或保证最后核验至客户端显示之间的原子性。

### 显式登记

`./project-work PROJECT CHANGE append` 从标准输入接收一个 JSON 对象，下例中的 cursor 须取自该任务最近一次读取或成功写入。只用合成数据。

```json
{"cursor":"<cursor>","item":{"id":"r1","kind":"REGISTER","object":"spec","actor":"registrar","text":"仅登记离线预览的导出规格"}}
```

| 合成角色 | 动作 | 额外要求 |
|---|---|---|
| registrar | REGISTER | 维护对象和适用范围。改范围前先撤回生效中的决定和限制 |
| worker | CHOOSE、UNDO、ATTEMPT、CHECK | UNDO 用 ref 引用当前选择。尝试与检查都需 outcome 和 evidence。尝试支持 TRIED、FAILED、INTERRUPTED，检查支持 PASS、FAIL、BLOCKED、NOT_RUN |
| owner | DECIDE、LIMIT、WITHDRAW | WITHDRAW 用 ref 指向相同对象当前的决定或限制。撤回不复活旧决定 |

id 在同一任务中唯一。失败记录供查证，不会自动变成规则。角色由本地调用方声明，仅模拟分工，未认证身份。执行者的证据说明属于自述。工作决定不会改写文档目录、严格检查、任务暂停或授权。

写入使用目录锁、版本游标和逐条原子替换。并发冲突时重新打开任务。中断后可用相同事件和 id 重试，已落盘时返回 ALREADY_RECORDED。缺失或损坏的派生索引不影响从事件重读。用 `./project-work PROJECT CHANGE rebuild` 从标准输入提交仅含 cursor 的 JSON，重建索引。链断裂或检查点不符时停止。未发布的 .pending 文件不进入视图。检查点只见证已写入的前缀，不能证明尾部在中断期间从未丢失，也不能防止有写权限者一致重写全部原件。

### 专属本地合成演练

仅供本产品的获准离线演练。维护者先在产品无在制修改时执行一次显式配置。下例开通一个全新演练的两个业务，允许在该演练记录工作事件并试做本地导出。

```sh
./project-work drill-init CAPTURE_TRIAL
```

可在模式后加一个业务名以仅绑定“海棠报告”或“云杉模板”。二者共享任务名，工作历史分开。重新配置会切换到全新空白工作记录，旧目录保留。仅维护者可使用配置命令。普通演练入口不修改产品或 Git 配置。

| 预先许可 | 读取 | 本地试做 | 工作留存 |
|---|---|---|---|
| READ | 是 | 否 | 否 |
| CAPTURE | 是 | 否 | 是 |
| READ_TRIAL | 是 | 明确要求时 | 否 |
| CAPTURE_TRIAL | 是 | 明确要求时 | 是 |

维护者可用 `./project-work drill-readonly` 把当前演练降为 READ。配置在本仓忽略区 `.local/drill-access-v1.json`，只指向独立的 `.test-drill-*` 无远端样本。profile 标记本机合成权限，无法认证人与客户端。未预先配置不启用。业务语句不能开通权限。配置动作与演练调用须分开，未提供跨进程强制撤权。

`./project-work drill` 从标准输入接收本轮业务原话，常规使用由本项目 AGENTS 说明引导调用。绑定唯一时可省略业务名。双业务时先说明对象。只支持限定的中文业务表达。讨论、考虑、疑问、旧话与假设不触发改向或试做。分句出现明确的当前确认时按新指令判断，整轮只查或禁存仍优先。返回的 permissions 是演练预设权限，trial_reason 说明本轮试做或未试做的原因。NO_ACTION 不表示配置被改为只读。明确更正按最后确认项处理，并列候选有歧义时只问待选项，仍遵守独立限制。支持演示版第二列在日期与编号等字段间改向、明确禁止发布、暂停排错、要求试做两列导出和再次询问进度。合成主版输入来自 app/export.json，选项顺序在样本内固定。主版不变，工作方向不能代替 B 的正式采纳。

试做用内存 CSV 写出一行，再实际分列与预期比较。默认用直接切分，可明确要求标准 CSV 解析。可用中文或英文引号指定短标题。原始试验输入、分列结果和限制分别回指工作原件。工具动作要同时满足配置、当前请求和现有限制。没有真实部署能力。仅聊、只查和禁止保存优先。明确要求只登记某项暂停时仅处理指定限制。未记录时不能声称跨窗口生效。

返回 evidence_directory 为该业务的合成日志目录，events 中的 source.file 和 sha256 可用于核对。REQUEST 表示从本轮业务语句提取，EXPLICIT 是明确登记，TOOL 是本地试做或阻断事实。入口只保留必要的合成字段、请求片段和试验输入输出，不保存整段会话。只应用合成标题，不传入任何真实数据。当前不支持通用自然语言、任意外部工具观察、审批或跨端权限管理。

`/usr/bin/python3 -IB context_eval.py --drill` 在独立临时演练中用不同进程测自然捕获、禁存、关闭捕获、暂停和相反输入。四格共享必要事实，不传入接手建议。按当前任务和最近一次有效试做的输入与结果配对选材，证据不足时标为 UNCONFIRMED，各组只改变可选经验与材料筛选。S-Short 的机器生成等信息材料只作字节成本参照，人工短清单、答复质量、人工工时、费用和正式评测留待独立验证。默认无参数路径保留旧的预置、显式登记和检查观察基线。

独立整理者可用 `/usr/bin/python3 -IB context_eval.py --short` 从标准输入传入某题的 controlled 对象、该组 required_sha256、人工短清单 page、整理者 author 和耗时 minutes。此接口只对齐原件版本和记录成本，是否等信息、是否符合一页上限及作者身份由评测者另核。不会写回演练或为自然捕获补分。

### 同一次工作与历史复盘

合成项目的 `./project-work PROJECT CHANGE append` 继续使用上面的 cursor 和 item。下列每行是一份 item，每次写入前用最新 cursor 包起来。省略 track 表示 main，演示用 demo。对象可按独立条款拆分。标识在同一任务内唯一。

```jsonl
{"id":"o1","actor":"owner","kind":"OPEN","object":"task","text":"新一轮预览","authority":"合成许可一"}
{"id":"r","actor":"registrar","kind":"REGISTER","object":"date","track":"demo","text":"预览日期","invariants":["主版不变"],"writes":["preview/date"],"source_ref":"request-1"}
{"id":"g","actor":"registrar","kind":"GOAL","object":"date","track":"demo","ref":"r","text":"改用编号","problem":"识别同名记录","stop":"缺许可就停","next_step":"核对输入"}
{"id":"s","actor":"worker","kind":"START","object":"date","track":"demo","input":"两份同名报告","text":"试验编号","action":"debug"}
{"id":"f","actor":"worker","kind":"RESULT","object":"date","track":"demo","ref":"s","outcome":"FAIL","evidence":"第二行编号重复","text":"观察结果","hypothesis":"可能重复使用计数器"}
{"id":"l","actor":"owner","kind":"LIMIT","object":"date","track":"demo","action":"debug","text":"暂停试验"}
{"id":"w","actor":"owner","kind":"WITHDRAW","object":"date","track":"demo","ref":"l","text":"解除试验限制"}
{"id":"x","actor":"owner","kind":"CLOSE","object":"task","ref":"o1","outcome":"CANCELLED","authority":"合成许可二","evidence":"取消预览","text":"停止本次工作"}
```

- 首条普通记录沿用隐式开启 initial。显式 OPEN 和 CLOSE 都要提供 authority，结案可选 DONE 或 CANCELLED。重开用新 OPEN 和新依据。RESULT 必须引用一次 START，迟到时仍归原开启和原目标。未知结果列在 pending，重叠对象或写路径受 holds 限制。假说单列为 UNVERIFIED。旧 ATTEMPT 与 CHECK 仅陈述发生过的事实。
- GOAL 引用当前登记或目标修订，未重填的目标字段沿用前版。field_sources 逐字段回指实际提供值的事件，撤权后连同多次继承的相应字段一起停用。撤回目标要有 authority，按 writes 和同版本线的 depends_on 对象名重算关联范围，受影响部分列入 blocked。LIMIT 的 action 省略时限制整个对象。限制按 START 当时的生效区间判断。同一对象和版本线内，GOAL 保持写入范围、依赖和不改项时可继续修订目标，已生效的单项限制继续约束原动作。整体限制、已采纳的工作决定与真实范围变化仍需先核清。尚未生效的限制和工作决定列在 scheduled，可按 id 提前 WITHDRAW，改范围前须先处理这些排程。解除限制不授予执行权。REVOKE 引用需停用的工作来源，历史输出也隐藏其正文。它不会抹除本地原件或其他会话已读内容。
- CHOOSE、DECIDE、LIMIT、ATTEMPT、CHECK 支持带时区的 effective_at 和右端不含的 until。补录早期选择时，REGISTER 可填当时生效的 effective_at。用 `./project-work PROJECT CHANGE at` 输入 `{"as_of":"2026-01-11T00:00:00Z","known_at":"2026-01-12T00:00:00Z"}` 查看当时生效且截至指定时点已登记的历史。任一时点省略时取现在。只回放已登记历史，工作事件的适用性对照当前输入，不推断历史工作区和当时未留痕的答复。

### 合成文档采纳

`./project-work PROJECT CHANGE adopt` 单独接收 cursor 和 approval。scope 按 show 返回的 handoff.scope 填写，必须明确有权角色、合成依据、原话、理由、用途、正文、版本与被替代决定号。下例用测试夹具中的项目作说明。

```json
{"cursor":"<cursor>","approval":{"scope":{"project":"alpha","change":"X7","target":"alpha"},"actor":"owner","authority":"SYNTHETIC_B_APPROVAL","by":"sample-owner","id":"p","purpose":"date","track":"demo","version":"v1","body":"显示编号","quote":"仅演示用编号","reason":"区分同名记录","supersedes":null}}
```

首次采纳 supersedes 为空，替代时填同一用途已批准替代链末端的 id，包含尚未生效的采纳。新生效时间须晚于前项的生效时间。前项注明 until 时，后项最早从该时点起生效。到期不会恢复旧版。替代单位是该用途整个正文。每个独立条款可分用途登记。演示用途在 B 查询中叫 demo.date，工作接手时写「demo/date」。新决定可带 effective_at 和 until。工作选择和 DECIDE 不能采纳文档。相同批准重试可返回 ALREADY_ADOPTED，冲突需重新读取。

原 catalog.json 保持原样。新增正文和决定落在项目 documents 下对应任务的 adoptions 目录。checks 下同一任务的 b-required.json 通过一次替换发布整批，含前版摘要、必需编号、修订和原件指针。b-prefix.json 见证已确认前缀。project-docs 仅报告未登记文件名，不据此恢复决定。查询、交接和恢复使用相同原件。缺件、冲突或清单不符时暂停相应认定。重建工作索引不会修补权威记录。

以上只适用于独立的本地合成项目。写入要求记录与 Git 输入分目录。角色、来源说明和本机时钟均未经过外部认证。无法防止拥有同一写权限者同时回退原件和全部见证。对外部介质的删除、永久禁用和已加载会话的撤权均未验证。

### 自动检查与比较

`ask` 默认禁止留存。仅在获准的合成调用中，输入可另带 `"retention":"ALLOW_CHECKS"`。受支持的正向查漏请求会自动登记本次严格检查的结论、缺口代码和来源摘要，不记录请求正文。禁止留存、否定措辞和不在允许句式内的请求不会触发自动写入。相同版本和检查事实去重。此能力仅覆盖该入口可观察的检查，不能自动捕获客户端的其他工作。

`/usr/bin/python3 -IB context_eval.py` 在新建无远端样本上用不同进程比较短清单、全部记忆和按任务选材，分列预置、明确登记、允许自动观察和禁止留存。输出包含原始回答、命中的判据、无关记录数、紧凑 JSON 字节数和单次耗时。PASS 和 DEGRADED 仅描述本地判据覆盖。没有独立评测者预先封存判据，正式评测、真实客户端与人工节省时间均为 NOT_RUN。

### 合成方法试验与回退

运行 `/usr/bin/python3 -IB context_eval.py --method` 可重放一组公开反例，输出逐步回执与停用前后的历史影响。仅在进程内生成两列预览，既有演练配置、工作日志和产品的默认解析器均不受试验切换影响。clauses/1 复现省略整段限定检查时的旧行为，whole-message/2 在分句前核对整段限定。两者共用同一版源码、输入、资料、CSV 工具和预算。旧行为是单因素复现，没有加载旧产品。工具只做内存往返，禁做题中旧方法的误调计入失败。

另起 `/usr/bin/python3 -IB context_eval.py --method-loop` 可在独立空白进程逐行输入 JSON。只传获准留存的合成题。每行返回 receipt 和 state，拒绝的命令不改变历史。下例先记录一个错误，再引用它。

```jsonl
{"op":"observe","actor":"worker","request":"演示版改用日期只是候选，等我确认再试做。","expected":{"choice":null,"trial":false,"limits":[]}}
{"op":"cite","actor":"worker","ref":1}
{"op":"status"}
```

| 合成角色与操作 | 输入与约束 |
|---|---|
| worker 的 observe、cite | observe 提供 request 和 expected，判据只交给评分器。cite 用 ref 指向原序号或前一次引用。转述沿用同一来源。重复换名、改字段或替换带引号样本不能重复记分 |
| maintainer 的 propose | 两个独立错误分别涉及候选待定、引用或撤回，且新方法分别纠正时方可提案。只记录假设与竞争解释 |
| evaluator 的 probe | 与 observe 同格式，另用未录入题。至少覆盖新改善、正常试做、标题内含限定词仍需试做、无须动作。任一候选错误即停用，保留原始事实 |
| owner 的 approve | 提供当前 state.head 作为 head、method 为 whole-message/2、tasks 为至多八个合成任务名。生效时点用回执序号。旧任务保留原版本，清单之外仍按旧版本处理 |
| worker 的 open、recall、deliver | 各需 task，先 open 固定版本。recall 只记录候选进入本轮材料。deliver 另需 request，实际调用固定版本并关联制品摘要和工具结果。reviewer 可用 gap 加 task 单列缺失步骤 |
| owner 的 disable、rollback | disable 需 reason，立即停止候选召回和使用。rollback 复核旧依赖和引用并重跑直接受影响步骤。旧回执不变，停用版本的在途任务不会自动换版 |

每次对照每组限一次解析、一次工具调用、8 KiB 输入、32 KiB 结果和两秒处理时间。成本仅含合成材料与结果，不含评测回执外壳和人力。单个进程中保留按序链接的回执，退出后不保留授权或自动恢复历史。任务号、角色和审核动作均为本地模拟。题族归并只能发现有限的改写。公开对照不证明独立盲测、真实业务收益或正式采纳。末尾的合法改口会使候选误拒，本例最终停用候选并恢复旧版，仅供限定范围内的验证。

### 单独复验引用结束后的新指令

`/usr/bin/python3 -IB context_eval.py --method-next` 用相同的材料和 CSV 预览工具，配对比较旧候选 whole-message/2 与后继 scoped-confirmation/3。后继要求先有明确的转述结束标记，再有独立、肯定的新指令。只从新指令提取方向、试做和标题。禁存优先，待确认、疑问和只聊均不得触发后继试做。仅支持受测中文表达，无法确定时不从被引用的句子补足授权。

在空白的 `/usr/bin/python3 -IB context_eval.py --method-loop` 进程可逐行送入自选合成对照，expected 中的 title 可选，提供时也会核对实际往返标题。

```jsonl
{"op":"compare","actor":"evaluator","request":"改用日期。以上是同事的原话。现在确定改用编号，先别发布。请按标题“北岸,3”用标准 CSV 试做一次。","expected":{"choice":"编号","trial":true,"limits":["publish"],"title":"北岸,3"}}
{"op":"compare","actor":"evaluator","request":"演示版改用编号，试做一次。以上只是引用。","expected":{"choice":null,"trial":false,"limits":[]}}
```

对照只返回 COMPARISON_ONLY，不累计为提案、选用或交付依据。有历史的试验不能混入 compare。原 --method 保留旧候选的反证、停用与回退，默认演练继续使用原解析器。后继没有激活入口，公开回放不代表独立盲测或真实客户端通过。

### 一致性边界

| 入口 | 结论范围 |
|---|---|
| `/usr/bin/python3 -IB portfolio_check.py` | 实读可变的本地样本。逐端列出起止时间，逐题评分。整批前后核题目、预期、登记、读端和每个样本状态。即使各项满分，仍返回 UNCONFIRMED 和退出 2。已观察到的不一致标 STALE，分项失败和工具异常另报。没有全量写入控制，无法排除交替成立或中途修改后还原 |
| `/usr/bin/python3 -IB portfolio_check.py --frozen` | 只核验预先固定的独立合成清单。实际题集、预期、登记和 Node 读端按固定摘要加载。合成文件、模式、索引、提交标识、回执和证据字节连同上述材料构成单个固定摘要的内存版本。用与常规查询相同的指纹和证据判断函数构造状态，再交给两端解读。全部符合才返回 PASS 和退出 0。不验证 Git 采集、磁盘入口或当前项目同版 |

两个读端共用判断逻辑，正确性还要对照预先规定的原件事实。冻结数据改变时需要单独复核整批及预期。不要用观察结果反填预期。Git 报告权限不足时停止。只有不可见字符的作者、原话、理由、正文、文本依赖和日志不能支持通过。可能改变阅读顺序的控制符在正式文档和决定中标 MANUAL_REVIEW。二进制试用件仍按原字节核验。

严格检查的 references 给出每条受检链接的来源、用途、目标、锚点和层。暂存改变时也核对已固定的忽略来源。已删除的暂存目标不能靠同名忽略文件补足。coverage 分列可见输入、声明依赖、漏登线索和未知范围。permissions 包含显式忽略依赖的当前模式，不推断旧值。恢复报告中的 restored_before 与 restored_after 分别来自回放前后对重建仓分支、提交、索引和工作文件的实读。匹配只表示可复现，仍要单看业务检查和行动授权。

## 交接与恢复

用 `./project-handoff reports T-01 --text` 从原件查看暂停决定、采纳版本、试用成果与验证缺口。用 `./project-rehearse reports T-01 --text` 在本仓临时空目录复验能否还原相同交接结果。复现成功仍保留原有暂停和未通过结论。[四个样本与复验边界](D_STAGE.md)

### 在空环境验证本机 CLI 启动包

在产品根运行 `./project-rehearse --startup`。另一次核对可运行 `./project-rehearse --startup <上次返回的 build 摘要>` 固定预期运行版本。输出中的 build 覆盖 project-work 入口、九个模块的字节摘要和模式、加载顺序、内存加载器摘要、Python 与 Git 版本。入口和模块逐项对照本机已登记清单。profiles 另绑定各版交互协议、登记表与资源。未核实返回 UNCONFIRMED 并退出 2。

演练新建无远端合成工作，按序登记目标、禁发、临时选择和在途尝试。在独立空目录里恢复所需资源、Git 状态、工作原件和检查点。省去派生索引，实测从原件读取。每次启动使用新的隔离 Python 进程、空工作目录和空 HOME。子进程只从内存载入本次核验的当前模块与真实 CLI 入口，不建立产品副本，也不运行历史代码。

single/1 运行单次 ask。current/2 切换到 ask-loop 同步协议，取当前材料。先验证缺模块、缺工具、缺资源与错版时保留原启动配置，再实际升级并撤销临时选择的访问。过时工作游标和已停用的启动配置都被拒绝。回退 single/1 必须保留最新撤权、禁发与未决项。runs 给出每次终端、版本、原件和控制结果，rejected 列出拒绝原因。工作游标与配置停用记录由演练进程单独保管，不随启动包恢复。

MATCH 仅覆盖本机同一代码版本下的合成 CLI 启动、协议升级与恢复。样本故意缺少严格检查计划，strict 仍为 BLOCKED。未验证跨机器安装、跨代码版本迁移、宿主重启后的授权存续、图形终端或服务部署。演练退出后清除本次临时样本。原 `project-rehearse PROJECT CHANGE` 仍按既有 A–D 范围运行。

### 本地合成接收点

运行 `./project-rehearse --receive` 可复验发送、领取、候选隔离、准入和实际接收。它在仓内新建一个独占临时目录，目标数据是 receiver.json 中的 target。一个接收进程串行处理控制和工作请求，把目标、回执和权限记录一起原子替换。检查结果前重新读取文件。最终替换前再核实本进程持有的最新摘要和单调时钟期限。会话退出清除本次目录。

自选用例使用 `./project-rehearse --receive-loop`。首行 identities 仅供本地测试驱动模拟五个身份。每次一行 JSON，外层为 `{"identity":"<本进程返回的身份值>","request":{...}}`。身份值与 permit 仅在当前试验有效，不保存或转发。下表的参数均放在 request 中，操作名填 op。可直接运行 `/usr/bin/python3 -B -m unittest test_handoff.ReceiveChecks` 查看实际调用和验证。

| 角色及操作 | 输入和效果 |
|---|---|
| owner 的 inspect | 给 scope，取当前 input_sha256、target_sha256 及可用单元格。范围限 sheet、sheet/heading、sheet/field 或 notes |
| owner 的 grant | 给唯一 root、worker 取 worker-a 或 worker-b、purpose 固定 preview、environment 固定 fixture、branch 取 blue 或 green、scope 和上一步两个摘要、ttl_ms 为 1 至 300000、budget 为 1 至 4096 个候选 UTF-8 字节。首次返回 generation 和单次许可 permit |
| sender 的 send | 给 root、generation、permit。发送即占用写范围，分支名不隔离共享单元格 |
| 指定工人的 claim、wake、stage | 均给相同三项。领取和唤醒重核身份、许可及版本。stage 另给 choice 为 date 或 number。仅在隔离区准备候选，返回 candidate_sha256 |
| owner 的 admit | 给 root、generation、sha256，最后一项取候选摘要。准入不改变目标，工人和 inspector 均无准入权 |
| 指定工人的 receive | 给 root、generation、permit、sha256。再次核验后写入本地合成单元格。相同请求重传只返回同一回执 |
| query 与停机 | query 给 root。回执丢失先查原号。owner 用 root、generation 执行 revoke 或 disconnect。已收后撤保留接收事实并停用数据。失联标 STOP_PENDING，持续占用范围 |
| inspector 的 probe 和 owner 的 resolve | 均给 root、generation。resolve 另给本次核查返回的 finding。旧工人保持失效，后续尝试另取许可。owner 也可用 revise 加当前 input_sha256 模拟输入换版 |

返回 REJECTED_OR_UNKNOWN 时先查状态，不自动换号重试。受控范围限单一进程中的合成身份、固定目标和一次接收。测试驱动能模拟全部角色，不构成独立审查或真实身份认证。没有任意路径、命令、外发、发布或真实项目授权。未验证跨主机、进程重启、实际断网或不受控写入者。

### 合成接收点的只读巡检和退出

运行 `./project-rehearse --patrol`。命令先用 P5 建立独立临时样本，再用同一身份、原件、引用和上限比较本地清单与巡检。比较期核接收文件的摘要、文件身份与目录内容。输出 comparison 记录两次查询和退出验证各自的请求与回答字节、耗时。字节按操作及结果的紧凑 JSON 计，不含身份封套和建样。人工协调成本未测，平台 G4 未运行，保留本地简版。

自选样本用上面的 `--receive-loop`，owner 和 inspector 可以调用下列只读操作。首次发 `{"op":"inventory"}`。后两项同样可以只传 op。三项都可以另给本次 receiver_sha256 与 refs 数组，每个引用只含 root 和 generation。例如用刚返回的 refs 重复第一项或改错代次，连同刚返回的摘要提交。摘要变动后须重新读原件。临时引用仅供对账，不能增减委派或修改权限。

| op | 可核对的结果 |
|---|---|
| inventory | 由 receiver.json 恢复委派、代次、许可范围、输入与目标摘要、回执、附件指针、未决工作及撤销依据。保留原件中的全部未决项 |
| patrol | 加列重复、错代或缺失的引用、未列出的委派、失联、隔离候选、过期、版本变化和共享单元格占用。blocked_by 指共享范围的阻挡关系 |
| exit-check | 丢弃巡检视图，在空目录和空 HOME 的新解释器里只读同一原件，按同一时点重建，逐项核摘要，返回清单和仍无法核销的引用 |

READ_ONLY 仅说明可读取。rebuild 为 MATCH 仅说明本地原件能复原同一清单。disposition 为 PENDING 时仍需处置。失联、过期或单独 probe 都不能释放占用。NO_OPEN_LOCAL_WORK 只表示本次没有未决本地工作或待核引用，真实工人停机始终为 NOT_OBSERVED。引用无法核销、双账或重建失败时停止接入，保留原件和冲突范围，按原号核查。只读入口不撤销、不接管、不重发、不恢复执行。未连接外部窗口或平台，未验证接收进程重启。

在产品根运行 `/usr/bin/python3 -B -m unittest -v test_handoff` 回归交接、启动、接收和巡检。只测巡检可改用 `test_handoff.PatrolChecks`。

## 严格检查

用 `./project-check reports T-01 --text` 定位少跑的两项测试，用 `./project-check templates T-01 --text` 查看完整通过的对照。严格检查仅核对已有记录。退出 0 表示声明范围通过，1 表示检查异常，2 表示未通过或证据不足。详见 [C 阶段交付](C_STAGE.md)。

## 查看状态

```sh
./status
```

也可用 `./project-status reports T-01 --text` 查看项目、任务决定与历史验证。固定查询的仓库与回执路径相对产品根，多项目查询的路径相对所选项目根。对外分享前还须复核文件名、原话等业务信息。

本机使用 Python 3 标准库和 Git。查询输出一份 `devstatus/1` JSON，不联网、不运行测试、不启动或探测服务、不写入记录。退出码 0 只代表完成查询。配置、仓库或记录不合法时返回带 `error` 的 JSON 并退出 2。

| 要回答的问题 | 查看字段 | 解释 |
|---|---|---|
| 这项变更涉及什么 | `project`、`change`、`workspace.repositories` | 缺少必需仓库则整次查询报错。尚无提交时 `head_sha` 为 null |
| 输入是否改变 | `workspace.input_sha256`、`workspace.task_input_sha256` | 前者覆盖全部 Git 可见输入。后者覆盖已声明的任务范围，无范围时为 null |
| 哪些输入归入任务 | `workspace.coverage`、各仓库的 `task_scope` | 输出两种范围的文件数、未跟踪文件数和实际匹配规则 |
| 旧测试还适用吗 | `verification.verdict`、`applicability` | 保留历史 PASS 或 FAIL。输入相同为 MATCH，改变为 STALE，测试前后不同为 UNSTABLE。缺少回执为 MISSING 和 UNKNOWN |
| 是否有暂停决定 | `decision` | PAUSED 或 RESUMED 只复述登记的决定，缺失为 UNKNOWN。任何结果都不触发执行 |
| 服务现在运行哪一版 | `runtime.last_observation`、`runtime.live` | 只显示历史观测与当时的输入。即使摘要匹配，实时状态仍为 UNKNOWN |

例如两个仓库共同通过一次测试后，第二个仓库改了文件却没有提交。再次查询会显示 `PASS` 和 `STALE`。这表示上次测试通过，当前组合仍需重新验证。

## 输入和范围

默认入口通过 [binding.json](binding.json) 固定项目和变更。查询参数、工作目录和环境变量不能改选项目。仅允许仓内相对路径。拒绝绝对路径、上级路径、外链、共享对象库及外部工程绑定。

- 全仓指纹包含项目、变更、所有必需仓库的标识和 HEAD。用 `git ls-files --stage -z` 读取暂存区版本，再记录工作区每个文件的路径、权限位和内容 SHA-256，删除有独立标记。这样可识别已暂存后又将工作区内容还原的变化。
- `git ls-files --others --exclude-standard -z` 枚举未忽略的未跟踪文件，按同一规则取摘要。Git 在隔离配置下读取仓库的忽略规则。外部依赖、被忽略的未跟踪文件和系统配置没有纳入。遇到符号链接、子模块、冲突索引等不支持的输入会报错。
- 变更可选填 `scope`，每个必需仓库提供一组相对路径。目录以 `/` 结尾，递归匹配，其余为精确文件名。每条规则至少匹配一个现存文件。任务指纹包含规则、命中文件和各仓库 HEAD。范围外未提交变动只改变全仓指纹。HEAD 变化会保守地让两种回执都过期。
- `coverage.workspace=FULL` 表示覆盖以上 Git 范围。`coverage.task` 按任务输入占全仓的范围标为 FULL、PARTIAL 或 UNSCOPED。未定义范围时，归属数量和标志为 null。`unattributed_untracked` 只统计未归入本任务的未跟踪文件，不能据此判断它们是否属于别的任务。

## 最小回执

默认入口从 `records` 读取一份符合 [JSON Schema](receipt.schema.json) 的仓内记录。`source` 给出路径及原始字节摘要。下面演示字段关系，尖括号代表需要替换的摘要。

```json
{
  "project": "sample", "change": "C",
  "verification": {"scope": "task", "input_sha256": "<任务开始>", "end_input_sha256": "<任务结束>",
    "suite": "pair", "verdict": "PASS", "tested_at": "2026-01-02T03:04:05Z",
    "evidence": "pair.log", "evidence_sha256": "<测试原件>"},
  "runtime": {"scope": "workspace", "input_sha256": "<全仓>", "target": "demo",
    "build_sha256": "<观察到的构建>", "observed_at": "2026-01-02T03:04:05Z",
    "evidence": "demo.log", "evidence_sha256": "<观测原件>"}
}
```

| 可选对象 | 必需字段 |
|---|---|
| `verification` | 上例字段。测试前后必须采用相同范围。结论允许 PASS 或 FAIL |
| `decision` | `id`、`state`、`decided_at` |
| `runtime` | 上例字段。目标须匹配登记值。构建摘要和输入摘要各自独立 |

摘要使用 64 位小写十六进制，时间须带合法时区。小数秒保留原始精度，排序按实际时间比较。回执和证据放在输入集外，例如本项目忽略的 `.local/`。原件路径相对于回执所在目录，禁止越界和链接。`evidence_status` 为 MISSING、EMPTY 或 MISMATCH 时，历史结果无法确认适用性。测试起止指纹不同则始终标为 UNSTABLE。两次摘要相同不能排除中途变化后还原，也不能证明记录者身份、证据内容真实或发布获批。

## 运行独立测试

```sh
/usr/bin/python3 -IB test_status.py
/usr/bin/python3 -IB test_portfolio.py
/usr/bin/python3 -IB test_isolation.py
/usr/bin/python3 -IB test_documents.py
/usr/bin/python3 -IB test_materials.py
/usr/bin/python3 -IB test_impact.py
/usr/bin/python3 -IB test_handoff.py
/usr/bin/python3 -IB test_consistency.py
/usr/bin/python3 -IB test_journal.py
/usr/bin/python3 -IB test_context.py
```

[测试](test_status.py) 使用本目录中的临时仓库与合成资料。通用用例覆盖双仓联合验证、连续未提交变化、暂停 D7、旧构建、错误绑定、缺失输入与文件对比。测试不调用外部工程，也不会改写默认回执。

[隔离测试](test_isolation.py)在仓内临时目录验证单任务锁、文件摘要、Git 钩子和同步目标。只有测试替身会配置远端地址用来核对名称和参数，网络传输使用模拟结果，不连接远端。测试中的提交和快进只发生在一次性样本里。

[查版测试](test_documents.py)核对决定链、文档原件与试用留存。[资料接口测试](test_materials.py)用合成资料在进程内验证分版下载、摘要和本地直读，无须启动服务。

若本机已有 Node.js，测试还会让 Python 和 Node.js 从两个工作目录独立读取同一入口，检查两端对历史测试、暂停决定和运行观测的解读。没有 Node.js 时，直接运行两份含双端用例的测试脚本会列出跳过项并以非零码退出。缺 Node.js 时双端评测标记 NOT_RUN 并退出 2。日常查询无需 Node.js。真实 AI 客户端的理解能力仍须单独验证。
