// 约定测试用（tests/test_contract.py）：把嵌入页里和应用打交道的那段代码放进假的页面里跑。
// 参数：contract/embed.json 的内容（环境变量 EMBED）。输出 JSON：页面发给应用的每种消息 said，应用发来的每条消息里没被用到的字段 unread。
const E = JSON.parse(process.env.EMBED), said = [], unread = [], wait = (ms = 15) => new Promise(r => setTimeout(r, ms));
const parent = {postMessage: m => said.push(m)}, window = {parent}, handlers = {};
const EMBED_APP = true, S = {me: "mac", agents: [
  {id: "agent-1a2b", name: "写手", role: "写公众号文章。别的", avatar: "01-navigator", color: "qing"}, {id: "agent-3c4d", name: "助理", role: ""}]};
const location = {search: "", origin: "http://127.0.0.1:8977", ancestorOrigins: ["app://demo"], hash: "", pathname: "/", reload(){}};
const history = {replaceState(){}}, localStorage = {getItem: () => null, setItem(){}}, AVATARS = [["01-navigator"]], COLORS = {qing: "#1f6f6f"}, BASE = {claude: "Claude Code"}, BASE_DESC = {};
const LOGO_URL = {claude: "/icons/claude.svg"}, BASE_MONO = [], baseLogo = () => "<img>", seal = () => "<i>", esc = x => String(x), ICON = {}, toast = t => { throw new Error(t); };
const chip = {isConnected: true, hidden: false, value: "", style: {setProperty(){}, removeProperty(){}}, dataset: {}, classList: {add(){}, remove(){}, toggle(){}}, setAttribute(){}, querySelector: () => null,
  getBoundingClientRect: () => ({left: 12, top: 600, right: 92, bottom: 624, width: 80, height: 24})};
const $ = () => chip, document = {documentElement: chip, querySelector: () => null, body: chip};
const addEventListener = (t, f) => { (handlers[t] = handlers[t] || []).push(f); };
let booted = false, STALE = null, starting = false, quotes = [], pendingFiles = [], chatRefs = [], VOICE = {on: ""}, quietOpen, detail = null;
const OPEN_AGAIN = "", openFailed = t => t;
const quoteList = () => quotes, addQuote = t => quotes.push(t), pocketFill = t => { chip.value = t; }, drawKbRow = () => {}, loadState = async () => {}, act = f => f(), route = () => {};
const closePop = () => {}, closeDialog = () => {}, agentOf = id => S.agents.find(a => a.id === id), quickAgent = () => {}, dialog = () => {}, appBarDraw = () => {}, remoteHeader = () => ({}), basesOf = () => [];
let ctxMachine = null;
const ownerOf = () => null, machineOf = id => [{id: "mac"}, {id: "m-5e6f"}].find(m => m.id === id);
const sendChat = async () => { chip.value = ""; }, micFed = [], voiceFeed = (v, d) => micFed.push(d.length);
const INFO = {bound: "agent-1a2b", agents: [{id: "agent-1a2b", used_at: "2026-01-02 10:00:00"}], base_list: [{id: "claude", name: "Claude Code", desc: "Anthropic 的编程 Agent", ready: false, need: "login"}]};
let connected = false, pushed = 0;
const onEvent = () => pushed++, eventsBack = () => pushed++;
const api0 = async p => p.startsWith("/api/appagent?") ? structuredClone(INFO) : p.startsWith("/api/appconn/info") ? {connected, origin: "app://demo"} : {};
const api = async p => p === "/api/chat/new" ? {id: "w-0123456789"} : {kb_dirs: []};
/*PAGE*/
// 读到了哪些字段：每条样例包一层，用过的记下来
const watch = m => { const got = new Set(); return [new Proxy(m, {get: (t, k) => (got.add(k), t[k]), has: (t, k) => (got.add(k), k in t)}), got]; };
const post = m => handlers.message.forEach(f => f({source: parent, origin: "app://demo", data: m}));
const real = console.error;
console.error = () => {};
(async () => {
  const [init, seen] = watch(E.to_page.find(m => m.type === "init"));
  let hello = appHello();
  post(init); await hello;                         // 还没连接过：引导去连接
  APP.init.opens_links; appGoConnect();
  connected = true; await appHello();
  await appBoot(); booted = true; detail = {id: "w-0123456789", agent: "agent-1a2b", base: "claude", log: [
    {type: "user"}, {type: "answer", turn: "3f2a", changed: [{path: "/Users/me/notes/a.md", new: false}]}]};
  detail.title = "整理会议纪要"; appTitle();        // 顶栏由应用画的才发（#1100）
  appKeyHeader(); hostMicOf(); appPickAgent(); appTurnDone();
  await appWhoAsk(chip); appWhoShut();
  for (const id of ["c1", "c2"]) appCall({client: APP.client, call: id, tool: "current_note", args: {}});
  APP.init = {...E.to_page.find(m => m.type === "init"), features: ["relay_events", "standby"]};
  for (const m of E.to_page) {
    if (m.type === "init") continue;
    if (m.type === "opening") booted = false;       // 对话打开之前才显示（#1093）
    if (m.type.startsWith("mic_")) appMicStart(m.sid).catch(() => {});
    if (m.type === "who_state") APP.who = "asked";
    const [w, got] = watch(m);
    post(w); await wait(m.type === "insert" ? 130 : 15);
    detail.id = APP.chat; booted = true;
    const left = Object.keys(m).filter(k => !got.has(k));
    if (left.length) unread.push(`${m.type}：${left}`);
  }
  VOICE = {host: true, sid: "s1"};
  post({ccim: 1, type: "mic_data", sid: "s1", data: new Float32Array(4)});
  if (micFed[0] !== 4) unread.push("mic_data");
  if (pushed !== 2) unread.push("event、resync 没交给页面");
  if (ctxMachine !== "m-5e6f") unread.push("open 的 machine 没用上");
  const left = Object.keys(E.to_page.find(m => m.type === "init")).filter(k => !seen.has(k));
  if (left.length) unread.push(`init：${left}`);
  await wait(450);
  console.log(JSON.stringify({said, unread}));
  process.exit(0);
})().catch(e => { real(e); process.exit(1); });
