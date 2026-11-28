// 登录失效时的自动救援：生成新二维码，通过邮件 + 桌面通知送到主人手上。
//
// 为什么需要：
// iLink 的凭据会失效（实测约 3 天）。失效后微信通道彻底哑掉——
// 收不到消息，也发不出消息，包括"告诉你该重新登录了"这条消息本身。
// 之前就是这样静默失败了 3 天、积压上万条，主人毫不知情。
//
// 这个模块只做一件事：发现失效 → 把新二维码送到不依赖微信的地方。
// 扫码本身仍需要人（微信不允许无感续期），但从"发现"到"送到你眼前"
// 全自动化。

import fs from "node:fs";
import path from "node:path";
import { spawn } from "node:child_process";
import { fetchQrCode, pollQrStatus, saveState, BASE_URL } from "./client.mjs";

// 失效判定的返回码。实测过：
//   errcode -14 / "session timeout"  = 凭据过期
// 正常的 getUpdates 会返回 sync_buf，不会带 errcode。
const AUTH_ERROR_CODES = new Set([-14]);
const AUTH_ERROR_TEXT = /session\s*timeout|login\s*required|invalid\s*token|登录.*(失效|过期)/i;

export function isAuthError(resp) {
  if (!resp || typeof resp !== "object") return false;
  if (resp._error) return false; // 网络问题不算，别误报
  const code = resp.errcode ?? resp.ret_code ?? resp.code;
  if (typeof code === "number" && AUTH_ERROR_CODES.has(code)) return true;
  const msg = String(resp.errmsg ?? resp.msg ?? "");
  return AUTH_ERROR_TEXT.test(msg);
}

// 生成二维码 PNG。优先用仓库里已有的 qrcode 包；没有就退回纯文本链接。
async function renderQrPng(text, outPath) {
  try {
    const QRCode = (await import("qrcode")).default;
    await QRCode.toFile(outPath, text, { width: 480, margin: 2 });
    return outPath;
  } catch (err) {
    return "";
  }
}

// ---------- 桌面通知 ----------

// Windows 下用 PowerShell 弹一个置顶窗口 + 打开图片。
// 不依赖任何第三方库，也不装东西。
export function notifyDesktop(title, body, imagePath) {
  const safeTitle = String(title).replace(/'/g, "''");
  const safeBody = String(body).replace(/'/g, "''");
  const openImg = imagePath
    ? `Start-Process '${String(imagePath).replace(/'/g, "''")}';`
    : "";
  const script = `
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
${openImg}
$f = New-Object System.Windows.Forms.Form
$f.Text = '${safeTitle}'
$f.Width = 520; $f.Height = 260
$f.StartPosition = 'CenterScreen'
$f.TopMost = $true
$lb = New-Object System.Windows.Forms.Label
$lb.Text = '${safeBody}'
$lb.AutoSize = $false
$lb.Dock = 'Fill'
$lb.TextAlign = 'MiddleCenter'
$lb.Font = New-Object System.Drawing.Font('Microsoft YaHei', 12)
$f.Controls.Add($lb)
$f.ShowDialog() | Out-Null
`;
  try {
    spawn("powershell", ["-NoProfile", "-WindowStyle", "Hidden", "-Command", script], {
      detached: true,
      stdio: "ignore",
    }).unref();
    return true;
  } catch (err) {
    return false;
  }
}

// ---------- 邮件通知 ----------

// SMTP 凭据放在 data/smtp.json，不写进 config.json：
// config.json 会被机器人自己的代码读到、也可能被一起备份/分享，
// 授权码这种东西单独放一个文件更稳。
//
// 收件人按账号区分：每个人只该收到自己那个号的二维码。
//   { "host": ..., "user": ..., "password": ...,
//     "to": "默认收件人",
//     "accounts": { "state.json": "owner@example.com" } }
// 环境变量 MAIL_TO 优先级最高（临时换收件人用）。
function loadSmtp(account) {
  const candidates = [
    path.join(process.cwd(), "..", "..", "data", "smtp.json"),
    path.join(process.cwd(), "smtp.json"),
  ];
  for (const f of candidates) {
    try {
      const d = JSON.parse(fs.readFileSync(f, "utf-8"));
      if (!d || !d.host || !d.user) continue;

      // 先看这个账号有没有专属收件人
      const perAccount = d.accounts?.[account];
      if (perAccount) {
        d.to = perAccount;
      }
      if (process.env.MAIL_TO) d.to = process.env.MAIL_TO;

      // 把其它账号的收件人表摘掉，免得被当成字段传下去
      delete d.accounts;
      return d;
    } catch {
      /* 试试下一个 */
    }
  }
  return null;
}

function notifyEmail(cfg, subject, body, imagePath, link, account) {
  // 用户明确说过邮箱刷屏受不了（一晚上 25 封）。默认只走桌面弹窗 +
  // qrcode-<state>.png，需要邮件时用 MAIL_ENABLE=1 显式打开。
  if (process.env.MAIL_ENABLE !== "1") return "已关闭";
  const smtp = loadSmtp(account) || cfg?.smtp;
  if (!smtp || !smtp.host || !smtp.to || !smtp.user) return false;

  // 交给 Python 发：标准库 smtplib 处理 MIME / CID 内联比在 Node 里手拼稳，
  // 而且项目本来就是 Python 服务，不引入新依赖。
  const payload = JSON.stringify({
    host: smtp.host,
    port: Number(smtp.port || 465),
    ssl: smtp.ssl !== false,
    user: smtp.user,
    password: smtp.password || "",
    to: smtp.to,
    subject,
    body,
    link: link || "",
    image: imagePath || "",
  });

  const py = path.join(process.cwd(), "..", "..", ".venv", "Scripts", "python.exe");
  const script = path.join(process.cwd(), "send_mail.py");
  try {
    spawn(py, [script], {
      detached: true,
      stdio: ["pipe", "ignore", "ignore"],
      env: { ...process.env, MAIL_PAYLOAD: payload },
    }).unref();
    return true;
  } catch (err) {
    return false;
  }
}

// ---------- 主流程 ----------

/**
 * 凭据失效时的救援流程。
 *
 * 做的事：申请新码 → 存成 PNG → 邮件 + 桌面通知 → 后台轮询等你扫。
 * 你扫完并确认后，新凭据写回 state.json，返回 true（调用方重启通道）。
 *
 * account 是 state 文件名（state.json / state2.json），用来决定
 * 二维码发到哪个邮箱——每个号只该收到自己的码。
 */
export async function rescueLogin(cfg, stateFile, log = console.error) {
  const account = path.basename(stateFile);
  const stamp = new Date().toLocaleString();
  log(`[${stamp}] 凭据失效（${account}），开始自动生成新二维码…`);

  // 记下开始救援前后 state.json 的落盘时间。
  // 主循环（isAuthError）和主动消息轮询（pollOutbox）都可能各起一次
  // 救援，它们互不知情：一边扫码成功后写了凭据，另一边只认**自己
  // 手里那张码**的 confirmed 状态，会继续守着过期的码刷满 6 小时，
  // 期间每 10 分钟发一封邮件。实测被连发 25 封才被发现。
  // 所以每轮都看一眼 stateFile：凭据被别人更新过就收工。
  const startSavedAt = loadStateSafe(stateFile)?.savedAt || "";

  let qr;
  try {
    // 关键：**不**把旧 token 传进去。
    // 传了旧 token，服务端会回 binded_redirect（"这个微信已经绑定过"），
    // 不会给你新凭据——实测踩过这个坑。
    qr = await fetchQrCode([]);
  } catch (err) {
    log(`申请二维码失败：${String(err).slice(0, 150)}`);
    return false;
  }

  if (!qr?.qrcode || !qr?.qrcode_img_content) {
    log(`二维码返回异常：${JSON.stringify(qr).slice(0, 200)}`);
    return false;
  }

  // PNG 按账号分文件：两个号同时失效时，后写的会覆盖前一个，
  // 发出去的邮件附件就对不上了。
  const pngPath = path.join(
    process.cwd(),
    `qrcode-${account.replace(/[^\w.-]/g, "")}.png`,
  );
  const rendered = await renderQrPng(qr.qrcode_img_content, pngPath);

  const title = `机器人登录失效（${account}），需要重新扫码`;
  const body =
    `账号 ${account} 的登录凭据在 ${stamp} 过期，这个号暂时收发不了消息。\n` +
    `下面是新的二维码，用对应微信扫一下并点确认就行。`;
  const link = qr.qrcode_img_content || "";

  // 跨轮次节流：救援守满 6 小时会重新开始一轮，不能每轮都立刻发信。
  // 上一次发信在 30 分钟内就跳过邮件，只弹桌面。
  // 节流标记也按账号分开，否则一个号刚发过会压住另一个号。
  const lastMail = readStamp(account);
  // 跨轮次节流。原来是 30 分钟，太粗了：二维码只有约 2 分钟有效期，
  // 用户半小时后才去翻邮件，看到的码早就废了，还以为"根本没收到"。
  // 5 分钟一封，一天最多几百封也远比"收不到"好。
  const tooSoon = Date.now() - lastMail < 5 * 60 * 1000;
  const mailOk = tooSoon
    ? "节流跳过"
    : notifyEmail(cfg, title, body, rendered, link, account);
  if (mailOk === true) writeStamp(account);
  const deskBody = rendered
    ? "新的二维码已自动打开，请用微信扫码"
    : "二维码链接见邮件正文";
  const deskOk = notifyDesktop(title, deskBody, rendered);
  log(`已通知：邮件=${mailOk === true ? "成功" : mailOk} 桌面=${deskOk ? "成功" : "失败"}`);

  // 后台轮询：你什么时候扫都行，扫完自动写凭据。
  //
  // 关键约束（实测出来的）：**二维码只有约 2 分钟有效期**，不是文档里
  // 常说的 20 分钟。所以策略必须是「码一过期就立刻换新的」，
  // 而且这件事要一直做下去——否则你 10 分钟后才看到邮件，码早就废了。
  //
  // 邮件不能每换一张就发一封：2 分钟一张，一小时就是 30 封。
  // 改成按间隔降频：前 30 分钟每张都发（你在电脑前能马上扫），
  // 之后每 10 分钟发一封，再之后每 30 分钟一封，直到 6 小时。
  const HARD_DEADLINE = Date.now() + 6 * 3600 * 1000; // 最多守 6 小时
  let baseUrl = BASE_URL;
  let current = qr;
  let notifiedForQr = current.qrcode;
  let refreshCount = 0;
  let lastMailAt = Date.now();
  let mailCount = 0;

  // 多久发一封邮件（毫秒）。返回 0 表示这张不用发，只换码。
  function mailGap(elapsedMs) {
    if (elapsedMs < 30 * 60 * 1000) return 0; // 前 30 分钟：每张都发
    if (elapsedMs < 2 * 3600 * 1000) return 10 * 60 * 1000; // 2 小时内：10 分钟一封
    return 30 * 60 * 1000; // 之后：30 分钟一封
  }

  const t0 = Date.now();

  while (Date.now() < HARD_DEADLINE) {
    await new Promise((r) => setTimeout(r, 2000));

    // 另一个救援已经拿到了新凭据（它扫的可能是同一张码，
    // 也可能是它自己那张），这边就没必要再换码发信了。
    // 判据只看 savedAt 变没变，不看 token 内容——扫码换了哪个号
    // 都算成功，反正 state.json 已经能用了。
    const nowSavedAt = loadStateSafe(stateFile)?.savedAt || "";
    if (nowSavedAt && nowSavedAt !== startSavedAt) {
      log(`凭据已被另一处救援更新（${nowSavedAt}），本次救援结束`);
      return true;
    }

    let st;
    try {
      st = await pollQrStatus(current.qrcode, baseUrl);
    } catch (err) {
      continue;
    }
    const status = st?.status || "wait";

    if (status === "confirmed") {
      if (!st.ilink_bot_id) {
        log("登录确认但服务端未返回机器人 ID，稍后重试");
        continue;
      }
      const old = loadStateSafe(stateFile);
      saveState(stateFile, {
        ...old,
        token: st.bot_token,
        accountId: st.ilink_bot_id,
        userId: st.ilink_user_id,
        baseUrl: st.baseurl || baseUrl,
        savedAt: new Date().toISOString(),
      });
      log(`重新登录成功（第 ${refreshCount} 次刷新后），凭据已更新`);
      return true;
    }

    if (status === "expired" && notifiedForQr === current.qrcode) {
      // 只对「当前这张」处理一次；同一张码重复返回 expired 直接跳过。
      notifiedForQr = ""; // 先占位，避免重入
      refreshCount += 1;
      try {
        const fresh = await fetchQrCode([]);
        if (fresh?.qrcode && fresh?.qrcode_img_content) {
          current = fresh;
          notifiedForQr = current.qrcode;
          await renderQrPng(current.qrcode_img_content, pngPath);

          const elapsed = Date.now() - t0;
          const gap = mailGap(elapsed);
          const shouldMail = gap === 0 || Date.now() - lastMailAt >= gap;

          if (shouldMail) {
            lastMailAt = Date.now();
            mailCount += 1;
            const mins = Math.round(elapsed / 60000);
            notifyEmail(
              cfg,
              `二维码已刷新（已等待 ${mins} 分钟）`,
              "上一张二维码过期了（有效期约 2 分钟），这是新的一张。\n" +
                "只要还没扫，程序会一直换新的码发给你。",
              pngPath,
              current.qrcode_img_content,
              account,
            );
            log(`二维码刷新第 ${refreshCount} 次，已发第 ${mailCount} 封邮件`);
          } else {
            log(`二维码刷新第 ${refreshCount} 次（未到发信间隔，跳过邮件）`);
          }

          // 桌面那张图每次都更新：你在电脑前时直接看得到
          notifyDesktop(
            "新的登录二维码",
            "上一张已过期，这是最新的一张，请用微信扫码",
            pngPath,
          );
        } else {
          log("刷新二维码返回异常，保持当前码继续等");
          notifiedForQr = current.qrcode;
        }
      } catch (err) {
        log(`刷新二维码失败：${String(err).slice(0, 120)}`);
        notifiedForQr = current.qrcode; // 允许下次重试
      }
    }

    if (status === "scaned_but_redirect" && st.redirect_host) {
      baseUrl = `https://${st.redirect_host}`;
    }
  }

  log(
    `守了 6 小时仍无人扫码（共刷新 ${refreshCount} 次、发信 ${mailCount} 封）。` +
      "通道继续每隔 5 分钟重试一次。",
  );
  return false;
}

function loadStateSafe(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf-8"));
  } catch (err) {
    return {};
  }
}

// 上一封救援邮件的发送时间。存文件是因为救援流程会跨进程/跨轮次重启，
// 内存变量保不住——电脑重启后立刻又发一封就没意义了。
// 按账号分文件：一个号刚发过不该压住另一个号。
function stampPath(account) {
  const safe = String(account || "").replace(/[^\w.-]/g, "") || "default";
  return path.join(process.cwd(), `.last-rescue-mail-${safe}`);
}

function readStamp(account) {
  try {
    const v = Number(fs.readFileSync(stampPath(account), "utf-8").trim());
    return Number.isFinite(v) ? v : 0;
  } catch {
    return 0;
  }
}

function writeStamp(account) {
  try {
    fs.writeFileSync(stampPath(account), String(Date.now()), "utf-8");
  } catch {
    /* 写不了就算了，顶多下次多发一封 */
  }
}
