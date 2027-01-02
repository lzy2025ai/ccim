# ccim

在飞书里和本机的 Claude Code 对话。用法见 README.md；这份文件写给改代码的人（和 Claude）。

## 结构

各模块的设计、取舍和踩过的坑在 `docs/模块/`，**改哪块代码之前先读对应的文档**；改了行为顺手更新它（只写「为什么」和坑，代码里一查就知道的不写）。

| 文档 | 管什么 |
|---|---|
| 会话.md | `session.py` 一个对话一个 Claude 会话（worker、中途补充、/stop、卡住提醒、后台任务那一轮）；`codex.py`；平台重启不打断 `keep.py` / `keeper.py`；ccim 工具经 `toolsock.py` / `mcpstdio.py` 给任意底座；审批、斜杠命令、模型列表、/usage；`translate.py` 中英翻译 |
| 渠道.md | `cli.py` 主循环；`bridge.py` 消息分流；`registry.py` 登记表和状态；`daemon.py` 后台和常驻；`channels/` 飞书、微信；`weixin_hub.py` 一个微信号管多个项目；ccim-setup skill |
| 转接与派任务.md | `handoff.py` / `hook.py` 终端和飞书之间转接、网页对话转到微信 / 飞书；`asks.py` 的 `ccim ask` |
| 平台.md | 智能体平台（`ccim web`）：`agents.py`、`platform.py`、`web.py`、`web.html`、`history.py`；对话列表、分叉、退回、章节、已完成（以前叫归档）、侧边对话、任务面板 `board.py`（给应用的任务索引 `taskindex.py`）、派任务 `jobs.py`、管理员权限 `admin.py`、应用 `apps.py`、语音输入 `voice.py` |
| 协作.md | 群聊 `groups.py`、@ 其他 Agent `mentions.py`（含 ask_agent）、搜对话 `search.py`、对话之间转交 send_to_chat；老的项目拿掉后留下什么 |
| 定时任务.md | `schedules.py` 和 `ccim schedule` |
| Skill.md | `skills.py`（平台 Skill、Agent 本地 Skill、Skill 助手、市场）；知识库拿掉后留下什么 |
| 文档与文件.md | `docs.py` 文档预览和公众号排版、`workspace.py` 工作区、`filesend.py`、`devices.py` 设备管理 |
| 多台电脑与账号.md | `peers.py` 多台电脑、`hubserver.py` 服务器总控、`share.py` 账号与共享 |
| 运行与升级.md | `runtime.py` 稳定版 / 开发版、`upgrade.py`、`onboard.py` + `join.sh` 新电脑接入 |
| 开发页与重启.md | `devpanel.py` 开发页（试用、上线）、重启前的等待和交接 `drain.py`、启动器 `launcher.py`、部署 |
| 安卓客户端.md | `android/` 原生安卓 App：登录、对话列表、对话页、通知、分享进来、按住说话 |

**改网页界面**（web.html、嵌入页，以及跟 ccim 同品牌的新界面）前先读 `docs/设计规范.md`，交付前跑它最后一节的截图自查清单。

## 设计取舍

- **权限用 auto 模式**。实测过：auto 模式下普通操作（包括 rm）直接放行，auto 判定要拦的直接拒绝，都不走 `can_use_tool`；
  只有少数必须由人拍板的操作才会弹审批卡片。
- **模型和思考深度默认不传**，交给 Claude Code 按项目、全局设置自己取，这样飞书和终端里打开同一个对话用的是同一套。
  思考深度不记在对话记录里，是每次启动会话时传的，写死默认值会让两边不一致。
  用户自己设了才传，优先级：聊天里 /model /effort（state 的 chats）> 项目 `ccim config`（登记表）> `ccim config --global`
  （~/.ccim/config.json，只管 Claude Code 项目，Codex 的模型名和档位不一样）> 不传。`Chat.default` / `Chat.follow`（/model 默认）

## 开发流程（和用户约好的，#19、#42）

用户会同时和好几个 Agent（Claude Code 会话、网页群聊里的 Agent）提需求，大家并行开发，所以：

- **仓库主目录（本机网页平台、ccim 测试机器人跑的就是它）永远停在 main，任何人都不在里面切分支、改代码。**
- 每个功能需求或 bug 走下面的流程；纯说明类的小改动（比如改 CLAUDE.md 里的一句话）直接在 main 上提交推送，不用提 issue。
- 每个需求：
  1. 提 issue（仓库 lzy2025ai/ccim）：做什么、第一版要有的（勾选清单）、先不做的。issue、PR、提交说明都是公开的，不写服务器地址、
     用户名、内部路径、客户和项目名，措辞面向外部读者。
     已关闭的需求没修好、漏了情况（同一件事的第二轮修改）：不新建，重开原来的 issue（`gh issue reopen`），在下面评论这次的问题和计划，
     分支、提交、PR 照样用原来的编号（分支名加 -2、-3 区分），PR 写 `Closes #原编号`，合并后它再次关闭。
     有几轮修改看 issue 的重开次数和关联的 PR 就知道。确实是另一件事的才新建，并在描述里写「和 #编号 有关」。
  2. 建自己的工作目录再开工：
     `git -C <主目录> fetch origin && git -C <主目录> worktree add ~/.ccim/worktrees/ccim-issue-<编号> -b issue-<编号>-<简称> origin/main`，
     之后所有读写、提交都在这个目录里。跑测试用主目录的 .venv：`PYTHONPATH=<工作目录> <主目录>/.venv/bin/python …`（不另装环境）。
  3. 提交说明带 `#编号`，推上去开 PR（描述写 `Closes #编号`），然后告诉用户可以验收，或者按下面「小需求直接上线」自己上线。
     PR 描述按下面四节写（#1073），网页对话里开 PR 后会照它出一张「上线确认卡片」，用户在手机上扫一眼就决定上线还是打回：
     ```
     ## 你要的
     - [x] issue 里第一版要有的，逐条勾上（没做的不勾，在下面说明）
     ## 我替你拍板的
     - 需求没说、你自己定的产品细节（没有写「无」）
     ## 超出需求的改动
     - 需求没要、顺手加的改动，一条一条照实写；没有写「无」
     ## 验证
     - 跑了哪些测试；改了界面的说截了哪些图（截图用 send_file 发进对话，卡片会带上）
     Closes #编号
     ```
     用户点「打回」后：去掉超出需求的部分，推上去，用 `gh pr edit` 更新描述，会重新出卡片。
- **小需求直接上线**（#862）：自己判断是小或中等需求、对质量有把握、加了测试的，不等验收，用 `ccim ship --auto <PR 编号>` 上线，
  并在对话里说一句「这个我直接上线了」。它会先检查：改动的代码不超过 300 行（测试、文档不算），不碰会话核心、重启升级、多台电脑、
  账号共享、权限、部署这些部分，不改界面，PR 里新加或改过的测试都通过；不满足就拦下，照旧等用户验收。
  改了界面的：自己在无界面浏览器里截图、深浅色都看过，把截图发给用户，用户回一句「上」再 `ccim ship`。
  上线进度推到网页顶部（准备上线、已上线），用户能从那里打开这个对话、一键撤回。
- **验收**：`ccim try <编号>` 把本机跑开发版的进程（网页平台、ccim 测试机器人）切到那个工作目录上（安全重启，起不来用稳定版顶上），
  `ccim try` 看正在试哪个，`ccim try main` 切回。同一时间只试一个；有对话在干活会等它们做完再切。
  用户在飞书里体验也一样：`ccim try <编号>` 之后回复用户（重启会断掉当前这一轮）。
- **用户说验收通过**：除了上面能直接上线的小需求，没验收的不上线。上线一律用 `ccim ship <PR 编号…>`（#230，和开发页的「上线」一样）：先检查能不能合，
  能合的按顺序 squash 合并、issue 自动关闭，最后自己更新开发机（删已合并的工作目录和分支；要重启的等所有会被打断的对话做完，停的时候才换代码）。
  **不用再 pull、不用删工作目录、不用提醒用户点「更新这台 Mac」**；也可以请用户自己在开发页点「上线」。对话里直接 `gh pr merge` ccim 的 PR 会被拦下。
  在对话里运行完 `ccim ship`，**这一轮马上收尾**：本机 ccim 等这一轮和别的对话都做完再重启（#672、#1170），重启好了会在这个对话里说各进程的版本（#282）。还有别的要做的，等重启后下一轮再做。
  它说有冲突的：在自己的工作目录里 `git fetch && git rebase origin/main`、解决冲突、强推，再 `ccim ship`。要几分钟，放后台跑或把超时设长。
  不要直接 `ccim restart` 别的项目到开发版。web.html 每次请求现读，刷新网页就是新的；后台没重启时，新网页配旧后台，新功能会悄悄失效
  （#61 合并后删终端对话就这样没生效），所以要靠上线时的更新把进程换上新代码。
- 开发页（网页「设置 → 开发」）、重启、部署的实现细节见 docs/模块/开发页与重启.md。
- 合并进 main 后 GitHub Actions（.github/workflows/deploy.yml）先用 Python 3.11 检查，再把服务器上的总控更新到这个版本。
  别的电脑在网页「设置 → 电脑」里点升级（#37）。
- 推送、拉取已在仓库配置里固定用 lzy2025ai，不用切账号。gh 命令一律带上令牌：`GH_TOKEN=$(gh auth token -u lzy2025ai) gh …`。
  不要用 `gh auth switch`，它改的是全机共用的选中账号，会影响别的会话和仓库。
- 提交时只 `git add` 自己改的文件，不要 `git add -A`。
- 重启前先等（#136、#1170）：重启交给独立进程，等到没有会被打断的对话才停；等不及用 `ccim restart --now`，不想重启了用 `--cancel`。

## 约定

- **安全问题的细节不进仓库**：代码注释、CLAUDE.md、提交说明、issue、PR 都是公开的，只写中性的改动说明（做了什么），
  不写「不改的话能怎样被利用」。细节和已知风险记在仓库外的本地记录里，产品化前逐条评估

- 要能在 Python 3.11 上跑（pyproject 写的 >=3.11，别的电脑可能就是 3.11）：f-string 的 {} 里不能有反斜杠、不能用和外层相同的引号。
  改完用 3.11 过一遍：`for f in ccim/*.py ccim/channels/*.py; do python3.11 -c "import ast;ast.parse(open('$f').read())"; done`

- **别弄坏接入的应用**（#541、#982）：
  - 应用在用的接口、推送、嵌入页消息只加不改，样例在 `contract/`，`tests/test_contract.py` 守着；不过时改代码，不改样例。
    加字段、加给应用用的接口，照 contract/README.md 最后一节做。
  - 给网页对话页加新入口、加会改变行为的功能，应用里默认不出现：页面上的在 web.html 的 `APP_FEATURES` 登记名字、用 `appHas("名字")` 判断；
    后台改对话行为的在 `appconn.FEATURES` 登记、用 `appconn.wants` 判断；名字写进 docs/应用接入.md「新功能默认关」。
    修复、新的消息和卡片样式不用。拿不准算不算「改变行为」的，按算。
- 卡片、回复、命令行输出里只写用户需要的信息，不写实现细节。
- 本地验证不需要飞书：写个假渠道（实现 send_text / send_card / update_card / delete_message / add_reaction / send_file / download），
  在临时目录建项目，把 `registry.HOME` 指到临时目录，直接调 `Bridge.on_message`，就能跑真实的 Claude 会话。
