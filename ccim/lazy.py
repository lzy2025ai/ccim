"""算一次要几十毫秒、又很少变的东西（#805）：整体状态里的版本信息（要启动 git）、底座状态（读配置、探端口）。

它们原来各有 10 秒左右的缓存，过期就在请求里现算。整体状态请求变少以后，两次之间通常超过 10 秒，缓存几乎次次过期，
这两块占了整体状态计算的三分之二。Lazy：过了 ttl 先给上次的，稍后在后台重算，算出来和上次不一样才叫 changed()（通知网页重取）。
"""
import logging, threading, time

log = logging.getLogger("ccim.lazy")


class Lazy:
    DELAY = 0.3                               # 后台重算晚这么一点再开始：让开这一次请求剩下的计算

    def __init__(self, fn, ttl=10, changed=None):
        self.fn, self.ttl, self.changed = fn, ttl, changed
        self.lock = threading.Lock()
        self.at = None                        # 上次算好的时刻；None 是还没算过
        self.val = None
        self.busy = False                     # 后台正在重算
        self.expired = False                  # 做了可能改它的操作：下一次当场算

    def get(self, wait=True):
        """wait=False：过期了也先给上次的，后台去算。第一次、expire() 之后总是当场算。"""
        with self.lock:
            old = self.at is not None and time.monotonic() - self.at > self.ttl
            if self.at is None or self.expired or (old and wait):
                self.val, self.at, self.expired = self.fn(), time.monotonic(), False
            elif old and not self.busy:
                self.busy = True
                t = threading.Timer(self.DELAY, self._refresh)
                t.daemon = True
                t.start()
            return self.val

    def _refresh(self):
        try:
            val = self.fn()
        except Exception:
            log.warning("后台重算出错，先用上次的", exc_info=True)
            with self.lock:
                self.busy = False
            return
        with self.lock:
            moved = val != self.val
            if not self.expired:              # 期间有人做了会改它的操作：这份可能是操作前的，留给下一次当场算
                self.val, self.at = val, time.monotonic()
            self.busy = False
        if moved and self.changed:
            try:
                self.changed()
            except Exception:
                log.warning("通知变化出错", exc_info=True)

    def expire(self):
        with self.lock:
            self.expired = True
