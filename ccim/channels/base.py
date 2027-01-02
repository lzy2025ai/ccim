"""IM 渠道的通用接口。飞书、微信各实现一个子类。

卡片用和渠道无关的写法描述，由各渠道自己渲染：
    {"title": "工作中 · 0:23", "color": "blue|green|orange|red|grey", "body": "markdown 正文",
     "buttons": [{"text": "允许", "style": "primary|danger|default", "value": {...}}], "note": "灰色小字"}
没有 title 时不要标题栏；只有 note 时就是一行小字。
"""
from dataclasses import dataclass, field

from .. import appcard


def address(chat_id, thread_id=None):
    """对话地址：普通聊天就是 chat_id；话题是「chat_id|thread_id」，往这个地址发的消息都进话题。"""
    return f"{chat_id}|{thread_id}" if thread_id else chat_id


def parse_address(addr):
    chat_id, _, thread_id = addr.partition("|")
    return chat_id, thread_id or None


@dataclass
class Incoming:
    chat_id: str
    chat_type: str                 # p2p 私聊 / group 群聊
    sender_id: str
    message_id: str
    text: str                      # 已去掉 @机器人 的占位符
    mentioned_bot: bool = False
    files: list = field(default_factory=list)   # [(类型 image/file, key, 文件名)]，由 download 下载
    kind: str = "text"                          # 原始消息类型
    thread_id: str = None                       # 在话题里发的消息才有
    root_id: str = None                         # 话题的第一条消息
    queue: bool = False                         # /queue：正在干活时排到后面，不补充进这一轮（#79）
    speaker: dict = None                        # 多人群聊（#419）：{"fence", "who"} 这一轮按谁的权限跑、谁说的，见 people.speaker
    vouched: bool = False                       # 网页：接口已经核对过这个人能在这里说话，不用再看是不是主人（#1186）
    reply_in_group: bool = False               # 网页同时 @ 主助手和成员，回答带回这条消息的编号
    came: float = None                          # 用户发出来的时刻（网页：请求到的时候），算等了多久用（#1164）
    raw: str = None                             # text 里用户自己说的那部分，中英翻译只译它（#966）；None = 整段都是，"" = 不译


@dataclass
class CardAction:
    chat_id: str
    message_id: str
    operator_id: str
    value: dict
    vouched: bool = False          # 网页：已经核对过这个人能批（#1186）


class Channel:
    name = ""
    label = ""                 # 给用户看的渠道名：飞书、微信
    cards = True               # 能发可以改的卡片；不能的（微信）干活时只显示「正在输入」，审批改成文字
    style = ""                 # 告诉 Claude 这个渠道里回答该怎么排版
    error = None               # 连不上的原因（比如登录失效），ccim list / show 里显示

    @staticmethod
    def pair(project_path):
        """交互式配对（扫码），返回要写进登记表的条目，其中 secret 字段由调用方存进钥匙串后删掉。"""
        raise NotImplementedError

    def __init__(self, project_path, entry, secret, handlers):
        """handlers: on_message(Incoming)、on_action(CardAction)、on_bot_added(chat_id)，都是协程函数。
        on_action 返回 (新卡片或 None, 提示文字或 None)，渠道用它在回调里直接更新卡片。"""
        self.project_path, self.entry, self.secret, self.handlers = project_path, entry, secret, handlers

    async def start(self):
        raise NotImplementedError

    async def stop(self):
        pass

    # 下面的 chat_id 都可以是 address() 生成的话题地址

    async def send_text(self, chat_id, markdown, reply_to=None, uid=None):
        """uid：同一条消息重发时传同一个，渠道据此去重。"""
        raise NotImplementedError

    async def send_card(self, chat_id, card, reply_to=None):
        """返回消息 id，之后可以 update_card。"""
        raise NotImplementedError

    async def update_card(self, message_id, card):
        raise NotImplementedError

    async def send_to_user(self, user_id, markdown):
        """主动私聊某人，返回和他的私聊 chat_id。"""
        raise NotImplementedError

    async def chat_name(self, chat_id):
        return ""

    async def get_text(self, message_id):
        """读一条消息的文字内容（用于告诉 Claude 话题是针对哪条消息开的）。"""
        return ""

    async def delete_message(self, message_id):
        raise NotImplementedError

    async def send_file(self, chat_id, path):
        raise NotImplementedError

    async def send_chatlog(self, chat_id, log):
        """一份聊天记录 {"title", "items": [{"sender", "time", "text", "image"}]}。不能显示成卡片的渠道发成文字时间线。"""
        await chatlog_as_text(self, chat_id, log)

    async def send_app_card(self, chat_id, card, sendable):
        """应用卡片（#943）。不能显示成卡片的渠道发成文字；返回没取到的图片。"""
        await self.send_text(chat_id, appcard.as_text(card))
        return []

    async def download(self, message_id, kind, key, name, folder):
        """把收到的图片、文件下载到 folder，返回本地路径。"""
        raise NotImplementedError

    async def add_reaction(self, message_id, emoji=None):
        """给用户的消息加个表情表示收到了，返回之后删除要用的参数；不支持的渠道返回 None。"""
        return None

    async def remove_reaction(self, message_id, reaction_id):
        pass

    async def typing(self, chat_id, on):
        """显示 / 取消「正在输入」，cards=False 的渠道用它代替工作中卡片。"""

    def connected(self):
        return True


def inbox_path(folder, name):
    """收到的文件存到收件箱的路径：「月日-时分秒-原名」，同一秒里同名的（比如一次粘贴好几张 image.png）加 -2、-3，不覆盖（#167）。"""
    import os, time
    stem, ext = os.path.splitext(os.path.join(folder, f"{time.strftime('%m%d-%H%M%S')}-{name}"))
    path, n = stem + ext, 2
    while os.path.exists(path):
        path, n = f"{stem}-{n}{ext}", n + 1
    return path


def split_text(s, limit):
    """按段落拆长消息，尽量不把代码块拆开。"""
    if len(s) <= limit:
        return [s]
    out, cur = [], ""
    for para in s.split("\n"):
        while len(para) > limit:
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[:limit])
            para = para[limit:]
        if len(cur) + len(para) + 1 > limit:
            out.append(cur)
            cur = para
        else:
            cur = f"{cur}\n{para}" if cur else para
    if cur:
        out.append(cur)
    # 被拆断的代码块：前一段补上结尾、后一段补上开头
    fixed, open_fence = [], False
    for part in out:
        if open_fence:
            part = "```\n" + part
        open_fence = part.count("```") % 2 == 1
        fixed.append(part + ("\n```" if open_fence else ""))
    return fixed



def chatlog_text(log):
    """聊天记录写成 Markdown：每条一个引用块，发言人和时间在上面一行；图片写成「[图片]」，另外发。"""
    out = [f"**{log.get('title') or '聊天记录'}**"]
    for it in log.get("items") or []:
        head = " ".join(x for x in (f"**{it.get('sender') or ''}**" if it.get("sender") else "", it.get("time") or "") if x)
        body = it.get("text") or ""
        if it.get("image"):
            body = (body + "\n" if body else "") + "[图片]"
        out.append((head + "\n" if head else "") + "\n".join("> " + x for x in body.split("\n")))
    return "\n\n".join(out)


async def chatlog_as_text(channel, chat_id, log):
    await channel.send_text(chat_id, chatlog_text(log))
    for it in log.get("items") or []:
        if it.get("image"):
            await channel.send_file(chat_id, it["image"])
