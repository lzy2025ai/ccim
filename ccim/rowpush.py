"""推送里带上变化的那条对话（#798）。

以前对话里每来一条记录，网页都在 0.4 秒后整份取一次整体状态，只为了更新列表里那一行和它的 Agent 忙不忙；
几个页面、几台电脑同时来取，互相等。现在后台在记录之后稍等片刻（同一条对话连着来的合成一次），在自己的线程里
只算这一行，作为一条 {"type": "row"} 推送发出去，网页就地改。

- row 是 None：这条对话每个人看到的不一样（共享电脑上访客的、拉了别人进来的群聊），不推内容，网页照旧自己取。
- gone：这条对话没了，或者是不该出现在列表里的子对话，网页有就拿掉。
- 分页计数、从首页退出去这类变化不推：网页隔一段时间仍整份取一次带上（兜底），顺便核对推过的行。
"""
import logging, threading, time

from . import board, registry, share

log = logging.getLogger("ccim.rowpush")

WAIT = 0.3                      # 第一条记录之后等这么久再算：一轮开始、结束时几条记录连着来，合成一次
# 这些推送不改列表里那一行，或者网页另有办法（各自刷新、就地改）；row 是本模块自己发的
SKIP = {"row", "bg", "ctx", "brief", "edit", "file", "app", "drop", "dev", "skills", "app_call", "pairing", "machines",
        "group", "schedule"}


class RowPush:
    def __init__(self, pf):
        self.pf = pf
        self.cv = threading.Condition()
        self.pending = {}                     # 对话 → 到什么时刻算
        self.working = {}                     # 对话 → 上一条进度里卡没卡住：干活中的进度每 0.3 秒一条，只在开始、卡住 / 不卡了时算
        self.thread = None

    def touch(self, ev):
        """每条推送都过一眼（Events.on_publish）：要更新哪条对话的行就记下。"""
        cid, kind = ev.get("chat"), ev.get("type")
        if not cid or not isinstance(cid, str) or kind in SKIP or ev.get("_m") or cid.startswith("x:"):
            return                            # 别的电脑转来的由那台自己推；终端、飞书、微信里的对话不在这里管
        if kind == "progress":
            if ev.get("state") == "working":
                stall = bool(ev.get("stall"))
                if self.working.get(cid) == stall:
                    return
                self.working[cid] = stall
            else:
                self.working.pop(cid, None)
        self.push(cid)

    def push(self, cid):
        """这条对话的行稍后重算、推一次。没有推送、只改了标记的也用它。"""
        with self.cv:
            if cid not in self.pending:
                self.pending[cid] = time.monotonic() + WAIT
                if self.thread is None:
                    self.thread = threading.Thread(target=self._loop, name="ccim-rows", daemon=True)
                    self.thread.start()
                self.cv.notify()

    def _loop(self):
        while True:
            with self.cv:
                while not self.pending:
                    self.cv.wait()
                cid, due = min(self.pending.items(), key=lambda x: x[1])
                left = due - time.monotonic()
                if left > 0:
                    self.cv.wait(left)
                    continue
                del self.pending[cid]
            try:
                ev = self.row(cid)
                of = (self.pf.chats_view().get(cid) or {}).get("side_of")
                if of:                        # 侧边对话自己不进列表，它的动静标在主对话那一行上（#1178）
                    self.push(of)
            except Exception:
                log.warning("算这一行出错，网页自己取", exc_info=True)
                ev = {"type": "row", "chat": cid, "row": None}
            try:
                self.pf.channel.events.publish(ev)
            except Exception:
                log.warning("推这一行出错", exc_info=True)

    def row(self, cid):
        """这条对话现在的行：和整体状态里的一样（chat_view），加上它的 Agent 现在的状态。"""
        from . import people
        from .platform import agent_view, Problem
        pf = self.pf
        with registry.snapshot():
            m = pf.chats().get(cid)
            if m is None:
                return {"type": "row", "chat": cid, "gone": True}
            pmap = people.visible_map(pf)
            if share.owner_map(pf).get(cid) is not None or cid in pmap or people.root(pf, cid) in pmap:
                return {"type": "row", "chat": cid, "row": None}
            summ = board.summary(pf.channel.logs, cid)
            if not board.top_level(m, cid):
                # 群成员的子对话：只有直接聊的那一轮（在干活、卡住、等你处理）整体状态才带（_direct_subs），别的不该在列表数据里
                direct = (m.get("mention_of") and not m.get("archived") and board.board_kind(pf.channel.logs, cid, m, summ) == "direct"
                          and (m.get("busy") or pf._stall(cid) or board.attention(m, summ)))
                if not direct:
                    return {"type": "row", "chat": cid, "gone": True}
            ev = {"type": "row", "chat": cid, "row": pf.chat_view(cid, m=m, summ=summ)}
            if m.get("agent"):
                try:
                    ev["agent"] = agent_view(pf, m["agent"])
                except Problem:
                    pass
            return ev
