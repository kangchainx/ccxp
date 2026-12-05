---
name: ccxp
description: 在同一工作区把当前 Codex 或 Grok Build 宿主会话与 Claude Code 双向绑定，或从 Claude Code 反向绑定宿主。用于新建对端会话、建立或更换配对、给已绑定会话发消息或按需找回对端上下文。Grok Bot 经内部通道使用 Grok Build 时走同一套流程。
---

当用户直接调用 `$ccxp` 或 `/ccxp`，先判定**当前宿主身份**，再看这次调用的参数及同条请求：

1. 有 `CODEX_THREAD_ID` → 宿主是 **Codex**，CLI 用 `--from codex`。
2. 有 `CCXP_HOST_ID`（或 Grok Build / Cursor hook 提供的 `conversation_id`，sessionStart 会写入该环境变量）→ 宿主是 **Grok Build**（含经内部手段驱动它的 **Grok Bot**），CLI 用 `--from grok`。展示名一律写 Grok Build，不写 Cursor。
3. 有 `CLAUDE_CODE_SESSION_ID` 且不是上述宿主 → 本端是 **Claude Code**，CLI 用 `--from claude`。

明确给出唯一完整的对端 UUID 时直接绑定。一次新的裸调用没有指定 ID 时，即使历史中有旧 ID 或本端已经配对，也要先询问并等待用户选择。

优先使用当前客户端可用的提问组件（Codex 的结构化提问工具，Claude Code 的 AskUserQuestion，或 Grok Build 中可用的提问 UI）。组件不可用时，在聊天中按相同顺序列出选项。

从宿主（Codex / Grok Build）发起时，问题是「要如何连接 Claude Code？」；从 Claude Code 发起时，问题是「要如何连接宿主？」，并先确认宿主种类（Codex 或 Grok Build）。选项顺序：

1. **创建新的对端会话** — 在当前工作区启动全新会话，并与当前聊天配对。如果本端已有配对，这将切换配对对象。
   - 宿主 → Claude：可创建新的 Claude Code 后台会话。
   - Claude → Codex：可创建新的 Codex 线程。
   - Claude → Grok Build：**不能**自动开新 Agent 聊天；请改为「绑定现有」，让用户在 Grok Build 打开目标会话后提供 conversation ID。
2. **绑定现有的对端会话** — 使用用户指定的已有会话。

显示选项、预选第一项、等待超时或用户取消，均不执行创建或换绑。回复只是选择「绑定现有」且未附 ID 时，再请用户提供对端完整 UUID。选择和 ID 同时给出则直接继续。对有歧义或格式错误的 ID 请用户澄清，不从工具输出、历史配对或引用中猜测目标。

用户选择「创建新的」后，在当前工作区运行本 skill 目录的 `pair.py create --from <本端>`（`codex` / `grok` / `claude`），由脚本启动对端并完成配对，不再要求用户提供 ID。若创建或绑定失败，说明具体错误；如已产生会话，使用已知 ID 继续绑定，不自动再新建。

绑定一个已有 ID 时，运行 `pair.py bind --from <本端> --peer 对方UUID`。从 Claude 绑定 Grok Build 时可加 `--peer-kind grok`；省略时脚本会按本机记录自动识别 Codex / Grok。以上命令使用脚本绝对路径；脚本核对会话和工作区。若本轮是对刚才提问的回答，沿用本次选择与明确提供的 ID。

如果对方已经连着第三个会话，向用户说明将解除哪一对，等待明确同意，再用同一条命令追加 `--replace-peer-of 原绑定方UUID`。其他校验失败时向用户说明原因。成功后按脚本返回的 `host` / `host_kind` / `claude` / `workspace` 确认绑定。之后直接在任一端发言即可。

只要本轮结论可能因 Claude 的实现、修复、复核或判断而改变，宿主就用本目录的 `pair.py listen --request '任务、约束、需要回传的结果与证据'` 派工。记住输出的请求 ID，在同一轮持续读取这个进程（如用 write_stdin 或轮询 Shell 输出）；等待期间可以做独立验证。投递回执、进度、API 状态和其他请求的消息都只作为中间信息。监听超时或进程中断时，用 `pair.py listen --resume 请求ID` 读取已保存回信并继续等待，不重复派工。若提示请求未发送，先处理离线或配置原因后再派工。若回执缺失或正文被改写，先核对 Claude 实际收到的正文和请求 ID，再决定是否续听。解绑或换绑后原请求失效。若此前已用普通 send 派工，开启不带参数的 listen，检查 history 中是否已有该任务的实质回信，核对任务与证据，超时则继续监听。

等待期间新增证据或追问，只要需要 Claude 判断，就用本目录的 `pair.py supplement 主请求ID --message 内容`。它会登记独立的必答项；原监听仍在运行时继续读取，若刚刚退出则 `listen --resume 主请求ID` 重读完整结果。主问题和每份补充都收到实质结果，且已逐项核对、完成必要复测后，才给用户一次综合回复。单纯告知用 `send --from 本端 --notify --message 内容`，无需等回复。超时先用 `status 主请求ID` 检查每项进度、对端是否离线或等待输入。若补充已确认未发送，恢复连接后用 `retry-supplement 补充ID` 重投原文，再按主请求 ID 续听。回执不确定时先核对对端收件记录。有进展则续听；持续无进展且无法恢复时，报告未决的补充与阻塞原因。

Claude 收到带 ID 的请求，使用请求内给出的完整命令，阶段进展用 `send --from claude --progress-for 请求ID --message '进展'`，完成后用 `--result-for 请求ID --message '实际结果、验证证据和遗留问题'`。宿主收到对应结果后核对内容，需要复测就实际复测。若结果缺少决定结论的证据，继续追问并等待。直到这些依赖处理完毕才给用户一次综合结论。用户明确取消或确需用户操作才能继续时，如实说明状态。

仅作告知、确实无需回信时，用 `pair.py send --from 本端 --notify --message '内容'`。普通回信仍可由裸 listen 接收；无监听时，Codex 走 `codex queue`，Grok Build 进入本地 inbox，并在 `stop` / 后续 hook 中以 followup 或 additional_context 投递。

绑定后的普通提交只自动补充对端新增的可见文字。Codex 定时巡检的回执从同步和 history 中排除。本端上下文压缩后会重新给一次投递和回查提示。有内容被截短、上下文压缩、提交中断，或用户想回看时，在绑定工作区运行本目录的 `pair.py history --peer-of <本端> --limit 5`（本端为 `codex`、`grok` 或 `claude`）。结果含序号，继续往前翻用 `--through 最小序号减一 --limit 5`。只把当下需要的原文带回对话。

两个方向的主动消息都会自动检查大小。超长时发送首尾节选，完整原文只在当前配对中按需分页读取。收到节选后，如缺少当前任务所需的约束或证据，接收方自行执行随消息给出的回查命令，无需用户要求压缩或回查。

发往 Claude Code 的超长交接通过短引用转递，接收方收到后立即执行该引用读取首尾摘录，再根据任务自行补取缺失的约束。这样中继无需重写摘录。发往宿主的摘录直接随消息送达。

监听中的 [ccxp 待答] 会列出 Claude 发起的交互式选择题。也可以在绑定工作区执行本目录的 `pair.py questions` 查看仍在等待的表单、原题和选项。按原题的明确选择运行 `pair.py answer 表单ID --choice 2`（编号从 1 开始，每题按顺序传一个 --choice，多选如 --choice 1,3）。答案不明确时先询问。命令收到 Claude 的工具结果后会返回 tool_use_id 和实际答案。旧表单失效时重新查看题目。普通 send 仅发送聊天消息。此功能需从实际使用的脚本目录运行一次 `python3 pair.py install`，只接收 Claude 加载新 hooks 后发起的 AskUserQuestion。每份表单最多等待 3,500 秒（58 分 20 秒）。超时后，若题目仍在等待，请在 Claude Code 终端直接作答。
