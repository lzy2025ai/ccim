// 同一个浏览器里的标签页共用一条推送连接（#1123）：浏览器对同一地址最多同时 6 条，每页各占一条，开到第 6 个就什么都取不回来。
// 改了和页面之间的消息格式，文件名的编号加一，新旧页面各用各的。
const ports = new Set();
let es = null, open = false, fails = 0, timer = 0;
const say = m => { for (const p of ports) p.postMessage(m); };
function connect(){
  clearTimeout(timer);
  const me = es = new EventSource("/api/events");
  me.onopen = () => { open = true; fails = 0; say({open: true}); };
  me.onmessage = e => say({data: e.data});
  me.onerror = () => {                     // 一般会自己重连；重启、部署时收到错误响应就彻底关了，要自己再连（#249）
    open = false; say({lost: true});
    if (me === es && me.readyState === EventSource.CLOSED) timer = setTimeout(connect, Math.min(60000, 5000 * 2 ** fails++));
  };
}
onconnect = e => {
  const p = e.ports[0];
  ports.add(p);
  p.onmessage = m => {
    if (m.data !== "bye") return;
    ports.delete(p); p.close();
    if (!ports.size) { clearTimeout(timer); es.close(); es = null; open = false; fails = 0; }
  };
  p.postMessage({hi: true});
  if (!es) connect();
  else if (open) p.postMessage({open: true});
};
