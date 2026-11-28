// Bridges ClawBot/iLink messages to the Python bot over HTTP and relays replies back.

import fs from "node:fs";
import path from "node:path";
import {
  BASE_URL,
  State,
  extractText,
  fetchImage,
  getUpdates,
  imageItems,
  loadState,
  saveState,
  sendFile,
  sendImage,
  sendText,
  sendTyping,
  uploadImage,
  voiceSeconds,
} from "./client.mjs";
import { spawn } from "node:child_process";
import { isAuthError, rescueLogin, notifyDesktop } from "./rescue.mjs";

// 整份配置读一次，给救援流程用（邮件 SMTP 设置在那里）。
const APP_CFG = (() => {
  try {
    return JSON.parse(
      fs.readFileSync(path.join(process.cwd(), "..", "..", "config.json"), "utf-8"),
    );
  } catch {
    return {};
  }
})();

const DIR = process.cwd();
const stateArg = process.argv.find((a) => a.startsWith("--state="));
const STATE_NAME = stateArg ? stateArg.slice("--state=".length) : process.env.ILINK_STATE || "state.json";
const STATE_FILE = path.join(DIR, STATE_NAME);
const HISTORY_FILE = path.join(DIR, STATE_NAME.replace(/\.json$/, "") + ".history.jsonl");
const BOT_URL = process.env.BOT_URL || "http://127.0.0.1:9101/message";
const BOT_NAMES = process.env.BOT_NAMES || "http://127.0.0.1:9101/names";
const BOT_TOKEN = process.env.BOT_HTTP_TOKEN || "";
const MAX_HISTORY = 60;

let state = loadState(STATE_FILE);
  let sendFails = 0;
  let rescuing = false;
  let lastRescueEnd = 0;
  // context_token 过期只提醒一次，别每轮都弹窗
  let contextExpiredNotified = false;
if (!state.token) {
  console.error("还没有登录。先运行：node login.mjs");
  process.exit(1);
}

let baseUrl = state.baseUrl || BASE_URL;
let buf = state.syncBuf || "";
const selfId = state.accountId || "";
const names = new Map();

function loadHistory() {
  try {
    return fs
      .readFileSync(HISTORY_FILE, "utf-8")
      .split("\n")
      .filter(Boolean)
      .slice(-MAX_HISTORY)
      .map((l) => JSON.parse(l));
  } catch {
    return [];
  }
}

const history = loadHistory();

function remember(entry) {
  history.push(entry);
  if (history.length > MAX_HISTORY) history.shift();
  fs.writeFileSync(HISTORY_FILE, history.map((h) => JSON.stringify(h)).join("\n") + "\n", "utf-8");
}

function learnName(userId, text) {
  const patterns = [/我叫\s*([^\s，,。！!？?]{1,12})/, /我是\s*([^\s，,。！!？?]{1,12})/];
  for (const p of patterns) {
    const m = text.match(p);
    if (m) {
      names.set(userId, m[1]);
      return m[1];
    }
  }
  return names.get(userId) || "";
}

// 从机器人服务拿到已配置的称呼（各账号对应的名字）
async function loadKnownNames() {
  try {
    const resp = await fetch(BOT_NAMES, { signal: AbortSignal.timeout(8000) });
    if (!resp.ok) return;
    const data = await resp.json();
    for (const [id, name] of Object.entries(data.names || {})) {
      if (id && name) names.set(id, name);
    }
    console.log(`已知联系人：${[...names.entries()].map(([, n]) => n).join("、")}`);
  } catch {
    // 拿不到就用默认称呼，不影响聊天
  }
}

async function askBot(envelope, signal) {
  const headers = { "Content-Type": "application/json" };
  if (BOT_TOKEN) headers["X-Bot-Token"] = BOT_TOKEN;
  const resp = await fetch(BOT_URL, {
    method: "POST",
    headers,
    body: JSON.stringify(envelope),
    signal,
    // 服务端也要能感知客户端断开
    keepalive: false,
  });
  if (!resp.ok) throw new Error(`bot HTTP ${resp.status}`);
  const data = await resp.json();
  return { reply: data.reply || "", image: data.image || null };
}

// 每个联系人的待处理消息：连发的几条合并成一次回答
const pending = new Map(); // user -> { msgs, images, timer, contextToken, name }
// 每个联系人最近一次的 context_token：主动消息没有新消息可依附，得复用上一次的。
//
// 必须落盘：这个 token 只在「收到对方消息」时才会刷新，
// 而服务重启后内存全清空 —— 之后所有主动消息都会 ret=-2 prepare failed，
// 一直失败到对方下次说话为止。实测这样积压过上万次失败。
// 存在 state.json 里（那里本来就存 token/syncBuf），重启后直接读回。
const lastContextToken = new Map(Object.entries(state.contextTokens || {}));

function saveContextTokens() {
  state = { ...state, contextTokens: Object.fromEntries(lastContextToken) };
  saveState(STATE_FILE, state);
}
// 每个会话当前正在进行的请求：新消息来了就打断它，带上新内容重新问
const inflight = new Map(); // user -> AbortController
const lastAsked = new Map(); // user -> 已经问过模型的文本，用于判断是否需要重来

// 收到第一条后等这么久；期间又来新消息就重置计时。
// 主人常常一句想法分两三条打完，窗口太短会被拆成两次请求，
// 第二句就丢了上下文（"帮我做作业" / "然后告诉我文件在哪" 各答各的）。
const MERGE_WAIT_MS = (() => {
  if (process.env.MERGE_WAIT_MS) return Number(process.env.MERGE_WAIT_MS);
  try {
    const cfg = JSON.parse(fs.readFileSync(path.join(DIR, "..", "..", "config.json"), "utf-8"));
    const v = cfg?.bot?.merge_wait_ms;
    if (Number.isFinite(Number(v)) && Number(v) > 0) return Number(v);
  } catch { /* 读不到就用默认 */ }
  return 4000;
})();

// 正在处理中的请求上下文：打断后重新提问时，要把之前的内容带回来。
// 否则主人分两口气说完（"帮我做作业" + "然后告诉我文件在哪"），
// 第二句单独去问模型，就只剩"告诉我文件在哪"，上下文全丢了。
const askingText = new Map(); // user -> 本轮已经问过的完整内容

function queueMessage(from, msg, text, name, images = [], voice = null) {
  // 先看有没有正在进行的请求——要在 push 之前判断，
  // 这样能清楚区分"上一轮问过的"和"这次新补的"。
  const ctrl = inflight.get(from);
  const before = ctrl ? (askingText.get(from) || "") : "";

  const entry = pending.get(from) || { msgs: [], images: [], voices: [], timer: null, contextToken: "", name };
  if (text) {
    // 上一轮的问话已经进了模型，但 pending 里可能还剩着；
    // 和它重复的就不再塞，免得同一条问两遍。
    const dup = before && before.split("\n").includes(text);
    if (!dup) entry.msgs.push(text);
    else if (!entry.msgs.length) entry.msgs.push(text);
  }
  if (images.length) entry.images.push(...images);
  if (voice !== null && voice !== undefined) entry.voices.push(voice);
  entry.contextToken = msg.context_token || entry.contextToken;
  if (msg.context_token) {
    const changed = lastContextToken.get(from) !== msg.context_token;
    lastContextToken.set(from, msg.context_token);
    // 只在真的变了才写盘：每条消息都写会把 state.json 刷爆
    if (changed) {
      try {
        saveContextTokens();
      } catch (err) {
        console.error("保存 context_token 失败：", String(err));
      }
    }
  }
  entry.name = name;
  if (entry.timer) clearTimeout(entry.timer);
  entry.timer = setTimeout(() => flushPending(from), MERGE_WAIT_MS);
  pending.set(from, entry);

  // 模型正在思考时又发了新消息 → 打断，让它把新内容一起考虑
  if (ctrl) {
    const asked = lastAsked.get(from) || "";
    let now = entry.msgs.join("\n");
    if (now && now !== asked) {
      // 上一轮已经发出去的内容要带回来，第二句才有上下文
      if (before && !now.startsWith(before)) {
        entry.msgs.unshift(before);
        now = entry.msgs.join("\n");
      }
      console.log(`[打断] ${from.slice(0, 12)} 补充了新内容，重新提问`);
      ctrl.abort();
    }
  }
}

async function flushPending(from) {
  const entry = pending.get(from);
  if (!entry) return;
  pending.delete(from);
  if (!entry.msgs.length && !entry.images.length) return;
  if (entry.timer) {
    clearTimeout(entry.timer);
    entry.timer = null;
  }

  const ctrl = new AbortController();
  inflight.set(from, ctrl);
  const ask = entry.msgs.join("\n");
  lastAsked.set(from, ask);
  askingText.set(from, ask);

  try {
    await doReply(from, entry, ctrl.signal);
  } catch (err) {
    if (err?.name === "AbortError") {
      // 被新消息打断，不当作错误。askingText 留着，下一轮会带上。
    } else {
      console.error("回复失败：", String(err));
    }
  } finally {
    if (inflight.get(from) === ctrl) {
      inflight.delete(from);
      askingText.delete(from);
    }
  }
}

async function doReply(from, entry, signal) {
  // 图片要留痕：不然下一句"然后呢"的时候，模型不知道刚才发过图
  const nImg = entry.images.length;
  const imgNote = nImg ? `[发了${nImg}张图片]` : "";
  const text = entry.msgs.join("\n") || imgNote || "[发了图片]";
  const name = entry.name;
  const token = entry.contextToken;

  const envelope = {
    session_key: `ilink:${from}`,
    chat_name: name,
    is_group: false,
    sender_id: from,
    sender_name: name,
    text,
    mentioned: false,
    images: entry.images,
    voices: entry.voices || [],
    recent: history.filter((h) => h.user === from).slice(-6),
  };

  let result;
  try {
    result = await askBot(envelope, signal);
  } catch (err) {
    if (err?.name === "AbortError") throw err;  // 让外层识别为"被打断"
    console.error("调用机器人失败：", String(err));
    return;
  }
  const answer = result.reply;
  if (!answer) return;

  // 拿到回复但已被新消息打断：这条作废，不发了
  if (signal?.aborted) throw new DOMException("aborted", "AbortError");

  remember({ user: from, role: "user", text, ts: Date.now() });
  try {
    await sendBubbles(from, answer, token, answer);
    if (result.image && result.image.b64) {
      try {
        await sendImageItem(from, result.image);
        console.log(`[图片] -> ${from.slice(0, 12)}: ${result.image.name}`);
      } catch (err) {
        console.error("表情包发送失败：", String(err));
      }
    }
    remember({ user: from, role: "assistant", text: answer, ts: Date.now() });
    console.log(
      `[${new Date().toLocaleTimeString()}] ${name}: ${text.slice(0, 30).replace(/\n/g, " / ")} -> ${answer.slice(0, 40)}`,
    );
  } catch (err) {
    console.error("回复发送失败：", String(err));
  }
}

/** 按每秒 4 字估算下一段的打字时间（第一段不等待）。 */
function typingDelayMs(text) {
  const chars = String(text).length;
  // 每秒 4 字 → 每字 250ms；略加抖动，别太机械
  const perChar = 250 * (0.85 + Math.random() * 0.3);
  return Math.min(12000, Math.max(300, chars * perChar));
}

async function sendBubbles(to, text, contextToken) {
  const parts = String(text)
    .split("\n")
    .map((s) => s.trim())
    .filter(Boolean);

  for (let i = 0; i < parts.length; i += 1) {
    if (i > 0) {
      // 后一段要等"打出来"的时间，先显示正在输入
      await sendTyping(state.token, to, contextToken, baseUrl);
      await new Promise((r) => setTimeout(r, typingDelayMs(parts[i])));
    } else {
      await sendTyping(state.token, to, contextToken, baseUrl);
    }
    await sendText(state.token, to, parts[i], contextToken, baseUrl);
  }
}

/** 上传并发一张真实图片。 */
async function sendImageItem(to, item) {
  const tmpDir = path.join(DIR, "tmp");
  fs.mkdirSync(tmpDir, { recursive: true });
  const filePath = path.join(tmpDir, item.name || `img-${Date.now()}.png`);
  fs.writeFileSync(filePath, Buffer.from(item.b64, "base64"));
  try {
    if (item.caption) {
      await sendBubbles(to, item.caption, item.contextToken || "");
    }
    const uploaded = await uploadImage(state.token, to, filePath, baseUrl);
    await sendImage(state.token, to, uploaded, "", item.contextToken || "", baseUrl);
  } finally {
    try {
      fs.unlinkSync(filePath);
    } catch {
      // 临时文件清理失败不影响主流程
    }
  }
}

// ---------- 后端发起的主动消息 ----------

const BOT_OUTBOX = process.env.BOT_OUTBOX || "http://127.0.0.1:9101/outbox";
const SEEN_OUTBOX = path.join(DIR, `${STATE_NAME.replace(/\.json$/, "")}.outbox.json`);

function loadSeen() {
  try {
    return new Set(JSON.parse(fs.readFileSync(SEEN_OUTBOX, "utf-8")).seen || []);
  } catch {
    return new Set();
  }
}

function saveSeen(seen) {
  fs.writeFileSync(SEEN_OUTBOX, JSON.stringify({ seen: [...seen].slice(-500) }), "utf-8");
}

async function pollOutbox() {
  const seen = loadSeen();
  while (!stopping) {
    await new Promise((r) => setTimeout(r, 15000));
    if (stopping) return;
    let items = [];
    try {
      // 一次拉大一点：积压时最老的排在文件前面，
      // 固定只取 40 条会让它们永远轮不到（token 过期期间积压是常态）。
      const resp = await fetch(BOT_OUTBOX + "?limit=200", {
        signal: AbortSignal.timeout(10000),
      });
      if (resp.ok) items = (await resp.json()).items || [];
    } catch {
      continue;
    }
    const done = [];   // 这一轮确实处理掉（发成功/放弃）的 id，用来回执
    for (const item of items) {
      // 救援进行中**不要整轮跳过**。踩过的坑：救援一旦启动就守 6 小时，
      // 期间 rescuing 一直是 true，用 break 会让所有主动消息全哑掉——
      // 可 token 往往还是好的（失效的只是 context_token），
      // 结果「文件建好了却怎么都发不出去」。
      // 正确做法是照常逐条发，失败自然会累加 sendFails；
      // 成功就把 sendFails 清零，让救援自己收敛。
      if (item.account !== selfId || !item.id || seen.has(item.id)) continue;
      // 别的账号的消息不归这个通道管，但也别让它一直占着队列
      if (item.account !== selfId) {
        done.push(item.id);
        continue;
      }
      if (!item.to) continue;
      // 超过 2 小时的主动消息直接放弃：token 早就凉了，再试也没用，
      // 只会把队列堵死，让新消息也发不出去。
      const born = Date.parse(String(item.created || "").replace(" ", "T"));
      if (born && Date.now() - born > 2 * 3600 * 1000) {
        seen.add(item.id);
        saveSeen(seen);
        done.push(item.id);
        console.error(`过期放弃（>2h）：${item.text?.slice(0, 30) || item.id}`);
        continue;
      }
      // 主动消息没有新消息可依附，用这个联系人上一次的 context_token
      const ctxToken = item.contextToken || lastContextToken.get(item.to) || "";
      let ok = false;
      try {
        if (item.kind === "image" && item.b64) {
          await sendImageItem(item.to, { ...item, contextToken: ctxToken });
          console.log(`[主动图片] -> ${item.to.slice(0, 12)}: ${item.name || ""}`);
        } else if (item.kind === "file" && item.path) {
          const r = await sendFile(state.token, item.to, item.path, null, ctxToken, baseUrl);
          console.log(`[主动文件] -> ${item.to.slice(0, 12)}: ${r.fileName} (${r.size} 字节)`);
        } else if (item.text) {
          await sendBubbles(item.to, item.text, ctxToken);
          console.log(`[主动] -> ${item.to.slice(0, 12)}: ${item.text.slice(0, 40)}`);
        }
        ok = true;
      } catch (err) {
        const msg = String(err);
        console.error("主动消息发送失败：", msg);
        // ret=-2 / prepare failed 说明 context_token 过期了。
        // 这种不是"发过就算了"，要留着等下个 token 再试，否则消息直接消失。
        if (/ret=-2|prepare failed|context/i.test(msg)) {
          sendFails += 1;
          console.error(`  → token 过期，保留待重试（连续 ${sendFails} 次）`);

          // **连续失败 3 次就当成凭据真的失效，触发救援。**
          //
          // 之前的 bug：这里只 continue，从来不救援——因为
          // isAuthError() 判断的是 getUpdates 的响应，而实测
          // "能收不能发"这种单向失效时 getUpdates 照样 200，
          // 救援永远不触发，用户也永远收不到二维码邮件。
          //
          // 另一个坑（用户被连着发 25 封邮件的直接原因）：
          // rescueLogin 守满 6 小时没等到扫码会返回 false，这里把
          // rescuing 放回 false，下一轮立刻又满足 >=3 再起一次救援，
          // 于是无限重来。加个冷却期，一次救援没成至少隔半小时再试。
          const cooled = Date.now() - (lastRescueEnd || 0) > 30 * 60 * 1000;
          if (sendFails >= 3 && !rescuing && cooled) {
            // **发不出去 ≠ 登录失效。** 这是两码事，必须分开判。
            //
            // sendmessage 的 ret=-2 / "prepare failed" 绝大多数时候
            // 是 context_token 过期——微信要求机器人主动发消息必须
            // 依附用户最近一次会话，用户几小时没说话，这个票据就废了。
            // 此时**登录凭据本身是好的**，getupdates 照样 200。
            //
            // 之前不区分，一失败就去生成二维码，结果用户被连发 116 次
            // 二维码、25 封邮件，而扫多少次码都没用——要的是他先说句话。
            // 所以这里先探一次 getupdates：凭据真失效才救助。
            rescuing = true;
            (async () => {
              let tokenDead = false;
              try {
                const probe = await getUpdates(state.token, buf, baseUrl);
                tokenDead = isAuthError(probe);
              } catch {
                tokenDead = false;
              }

              if (!tokenDead) {
                console.error(
                  "发不出去是因为 context_token 过期（用户久未发言），"
                  + "登录凭据本身有效 —— 不发二维码，等用户说句话即可。"
                );
                if (!contextExpiredNotified) {
                  contextExpiredNotified = true;
                  try {
                    notifyDesktop(
                      "机器人待命中",
                      "微信推送凭据过期：你在微信里随便说句话就能恢复。",
                      "",
                    );
                  } catch { /* 通知失败不影响主流程 */ }
                }
                rescuing = false;
                lastRescueEnd = Date.now();
                return;
              }

              console.error("连续 3 次发不出去，且 getupdates 确认凭据失效，启动自动救援…");
              try {
                const fixed = await rescueLogin(APP_CFG, STATE_FILE, console.error);
                if (fixed) {
                  state = loadState(STATE_FILE);
                  buf = state.syncBuf || "";
                  baseUrl = state.baseUrl || BASE_URL;
                  sendFails = 0;
                  console.log("凭据已刷新，恢复收发。");
                }
              } catch (err) {
                console.error("救援异常：", String(err).slice(0, 200));
              } finally {
                rescuing = false;
                lastRescueEnd = Date.now();
              }
            })();
          }
          continue;   // 不加进 seen，下轮再试
        }
      }
      if (ok) {
        sendFails = 0;   // 能发出去就说明凭据是好的，计数得归零
        seen.add(item.id);
        saveSeen(seen);
        done.push(item.id);
      }
    }

    // 回执：告诉服务端这些已经处理完，从队列里删掉。
    // 不回执的话队列只增不减，涨到上限会把还没发的挤出去。
    if (done.length) {
      try {
        await fetch(BOT_OUTBOX + "/ack", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ids: done }),
          signal: AbortSignal.timeout(8000),
        });
      } catch {
        /* 回执失败不影响主流程，下一轮队列里还有它们（seen 已挡住重发） */
      }
    }
  }
}

let stopping = false;
process.on("SIGINT", () => {
  stopping = true;
});
process.on("SIGTERM", () => {
  stopping = true;
});

async function loop() {
  console.log("已连接 ClawBot，开始收消息。");
  await loadKnownNames();
  pollOutbox().catch((err) => console.error("主动消息轮询退出：", String(err)));
  while (!stopping) {
    const resp = await getUpdates(state.token, buf, baseUrl);

    // 凭据失效：微信通道已经哑了，连"提醒你重新登录"都发不出去。
    // 所以必须走另一条路——自动生成新码，邮件 + 桌面弹窗送到你手上。
    if (isAuthError(resp)) {
      if (!rescuing) {
        rescuing = true;
        console.error("登录已失效（session timeout）。启动自动救援…");
        // **不能在这里 await**：rescueLogin 会守着二维码轮询最长 6 小时。
        // await 等于把收消息的主循环一起冻住；而"能收不能发"这种单向
        // 失效下 getUpdates 本来是好的，一 await 连收也没了。
        // 改成后台跑，主循环继续轮询，凭据一恢复就能接着收。
        (async () => {
          try {
            const ok = await rescueLogin(APP_CFG, STATE_FILE, console.error);
            if (ok) {
              state = loadState(STATE_FILE);
              buf = state.syncBuf || "";
              baseUrl = state.baseUrl || BASE_URL;
              sendFails = 0;
              console.log("凭据已刷新，恢复收发。");
            } else {
              console.error("长时间未扫码，稍后重新开始救援…");
            }
          } catch (err) {
            console.error("救援流程异常：", String(err).slice(0, 200));
          } finally {
            rescuing = false;
          }
        })();
      }
      await new Promise((r) => setTimeout(r, 5000));
      continue;
    }

    if (resp._error) {
      console.error("拉取消息出错（稍后重试）：", resp._error);
      await new Promise((r) => setTimeout(r, 3000));
      continue;
    }
    if (resp.get_updates_buf) {
      buf = resp.get_updates_buf;
      state = { ...state, syncBuf: buf };
      saveState(STATE_FILE, state);
    }
    for (const msg of resp.msgs ?? []) {
      handle(msg).catch((err) => console.error("处理消息失败：", String(err)));
    }
  }
}

function handle(msg) {
  if (msg.message_type === State.BOT) return Promise.resolve();
  const from = msg.from_user_id || "";
  if (!from || from === selfId) return Promise.resolve();

  const text = extractText(msg).trim();
  const imgs = imageItems(msg);
  const voice = voiceSeconds(msg); // null = 不是语音，数字 = 语音时长
  if (!text && !imgs.length) return Promise.resolve();

  const name = learnName(from, text) || names.get(from) || "微信朋友";

  const work = async () => {
    const encoded = [];
    for (const item of imgs) {
      try {
        const buf = await fetchImage(item);
        if (buf && buf.length) encoded.push(buf.toString("base64"));
      } catch (err) {
        console.error("图片下载失败：", String(err));
      }
    }
    queueMessage(from, msg, text, name, encoded, voice);
  };
  return work();
}

loop().catch((err) => {
  console.error("通道异常退出：", err);
  process.exit(1);
});
