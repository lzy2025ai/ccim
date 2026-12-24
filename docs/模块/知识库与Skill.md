# 知识库和平台 Skill

改 kb.py、skills.py 前先读。

- `ccim/kb.py`：知识库（#27）。~/.ccim/kb/<库>/_lib.json + 每条一个 .md（第一行注释是编号、标题、来源、修改时间，后面「# 标题」和正文，
  助手直接用 Grep / Read 查）。删除记在 _tombstones.json。每台电脑一份完整的：平台 `_kb_sync_loop` 每 30 秒（本机改了就 `kb_changed`
  叫别的电脑马上来）问在线的其他电脑要清单（/api/kb/manifest），比自己新的用 /api/kb/export 拉过来（`wanted` / `apply`），后改的算数；
  服务器只转发。网页读写本机这份（S.me）。挂到对话：对话 meta 的 kbs → WebChannel.kbs_of → `Chat._connect` 里 add_dirs + `kb_note`
  （只有 Claude Code）；改了挂哪些要 reconnect。条目的 source 记来源对话（machine、chat、at），网页按 at 找到那条消息定位（`doJump`）
  开关（#477）：设置 →「对话」里的「知识库」，默认关，存在全局设置 kb=on（`kb.enabled()`），和工作区一样每台电脑各存一份、网页一起改
  （`/api/kb_on`）；经总控、访客看到的 global 要带上这个键（peers.PAGE_GLOBAL、share 里访客的过滤），不然那边永远是关的。
  关着时只是不露、不给：数据照存照同步，对话 meta 的 kbs 不动，打开就恢复。网页藏侧栏 / 手机「更多」入口（nav 默认 hidden，
  拿到状态后 `drawKbNav` 再放出来，免得闪一下）、#/kb 路由跳回对话、回答下和选中文字浮条的「存到知识库」、输入框和右下角助理 + 里的
  知识库、新对话页的「挂知识库」；后端 `_connect` 不加 add_dirs、不拼 kb_note，访客沙箱也不放知识库目录。
  开关改了，挂着知识库、正开着的会话标 reconnect，下一条消息起按新开关来（不然要等进程重开才变）。
- `ccim/skills.py`：平台 Skill（#101）。~/.ccim/skills/lib/<名字>/ + meta/<名字>.json（来源 github / upload / local、停用、修改时间），
  删除记 _tombstones.json；同步复用知识库那套（`_kb_sync_loop` 里第二组，/api/skills/manifest、export，整个 Skill 打成 tar.gz）。
  挂载：`Chat._connect` 按 `b.entry["agent_id"]` 取 Agent，`plugin_for` 生成 views/<Agent>/ 本地插件（plugin.json 名字 platform，skills/ 下软链到 lib，
  只放没停用、Agent 的 skills_off 里没有的），SDK `plugins` 挂上，Claude 里是 platform:名字，不和本地 Skill 冲突；没变就不重建。
  其他底座（Codex、DSH、ACP 那几个，#955）没有这种参数，改成在消息里给清单（`skills.brief`：名字、说明、SKILL.md 位置，范围和挂插件的同一份 `mounted`）。
  只留一句「用 skill_list 去查」不够：它不知道有，就不会去查，会先翻项目文件。`CodexChat._opening` 拼：新会话跟着开场说明给；接着聊的，
  没给过或清单变了才补一次，记在对话的 skills_given（会话编号:清单摘要，分叉、换会话编号自然重给），答出来了才记。写文件位置不写工具名：Pi 用不了 ccim 的工具。
  说明以 `history.NOTE_DONE` 结尾，读 Codex 历史时靠它去掉说明，改开场说明时别丢了这一句。
  安装：GitHub（codeload 下 tar.gz，地址可以指到仓库里某个文件夹，找出所有带 SKILL.md 的文件夹）、上传（zip / .skill / tar.gz / SKILL.md）、
  从某台电脑的 ~/.claude/skills 导入（请求发到那台电脑，装进它的平台库再同步）。解压时拦掉往外写的路径和软链。网页 #/skills：装好后留在列表；详情左边文件树、右边看文件（Markdown 预览 / 源码，代码用 hlCode 简单高亮，图片直接显示），能改能存（/api/skills/file/save 带打开时的 mtime，改完算这个 Skill 更新、同步）。Agent 设置里勾挂哪些
  Agent 的本地 Skill（#115）：Agent 页「Skill」标签，`agent_skills` 按 `_groups` 分组（工作目录 .claude/skills、~/.claude/skills、开着的插件带的只读；
  Codex 是 ~/.codex/skills），接口 /api/agent/skill*（按 id 转到 Agent 所在的电脑）。查看编辑和平台 Skill 共用 SKV（src.kind platform / local），
  软链接过去的保存前提示改的是原件（原地写）。「提交成平台 Skill」= `agent_share` → `_put`（同名替换，source 记 agent）。
  Skill 助手（#116）：Skill 页右侧对话栏（`skContent` 把 #main 分成内容和 #sk-chat，收起状态存 localStorage，手机上是全屏层）。
  背后是每台电脑一个的网页对话，meta 里 helper=skills（`Platform.helper_chat`，/api/helper，不进对话列表、任务面板），
  `_bridge` 按 HELPERS 给它角色说明和 entry.helper，`session._skill_tools` 给它 skill_list / files / read / write / install / enable / delete；
  写文件走 `skills.write_any`（没有的新建），删除先弹审批卡片（approvals.ask）。改了平台 Skill 都调 `skills.changed()`：
  叫别的电脑同步、推送 type=skills 让网页刷新。发消息带 ctx（正看着哪个 Skill、哪个文件），拼在交给助手的话前面，不进记录。
  助手在哪台电脑上跑（`skcMid`）：localStorage 记的；没选过用总控那台，再不行用 S.me；标题下一行显示电脑 · 模型 · 思考深度，点开换（模型、思考深度走 /api/chat/set）；那台离线时提示并给「换到 xx」
  普通 Agent 对话（#276，不管哪个底座，Codex 经 toolsock 拿到同一份）：`_skill_tools(chat, full=False)` 只给 skill_list / skill_read（只读），
  再加 `share_skill_to_platform(path)`（`_can_sync`：访客、借给访客的、助手不给）把 Agent 自己的某个 Skill 共享到平台。
  参数是 Skill 文件夹的路径（绝对或相对项目目录），不限定目录：第一版写死 ~/.claude/skills 等于绑死 Claude Code，Codex、别的底座装的交不上来。
  平台 Skill 会装到所有电脑的所有 Agent 上，而用户常常只想装到某个项目，所以工具说明、系统提示（SKILL_SHARE，Claude Code 和 Codex 都拼上）
  不写任何底座的目录，只说「平常照你自己的方式和位置装，用户明确要共享到平台才用」；执行前弹确认卡片，写名字和来源路径。
  `import_path` 只拷普通文件（`_copy_plain`：软链的文件和文件夹都跳过，超过大小中途停），不用 copytree，免得顺着软链拷到外面。
  改写、停用、删除、从 GitHub 装照旧只给助手。
  从电脑导入的（source.type=local、没有 agent）记 machine、mid，Agent 共享的还记 path：Skill 页「更新」把 /api/skills/update 发到那台电脑
  （`updateSkill`，旧记录没 mid 按名字找），`skills.update` 有 path 按路径、没有按 ~/.claude/skills 里的原名重新导入。是拷贝，原件改了不会自己跟着变。
  网页上「从电脑导入」照旧只列 ~/.claude/skills
  市场：`market` 查 skills.sh / ClawHub / SkillsMP 的公开搜索接口，名字相同的算，同一个 GitHub 仓库的优先（same），结果缓存 6 小时；网页显示安装、下载、仓库星数，没收录的链到市场搜索
