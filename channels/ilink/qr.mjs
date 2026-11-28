// Generate a QR code PNG for the ClawBot login link, then poll in the background.

import fs from "node:fs";
import path from "node:path";
import QRCode from "qrcode";
import { BASE_URL, fetchQrCode, pollQrStatus, loadState, saveState } from "./client.mjs";

const DIR = process.cwd();
const STATE_FILE = path.join(DIR, process.env.ILINK_STATE || "state.json");
const PNG_FILE = path.join(DIR, process.env.ILINK_QR || "qrcode.png");
const LOG_FILE = path.join(DIR, process.env.ILINK_LOG || "login.log");

const log = (msg) => {
  fs.appendFileSync(LOG_FILE, `[${new Date().toLocaleTimeString()}] ${msg}\n`);
};

async function main() {
  fs.writeFileSync(LOG_FILE, "");
  const state = loadState(STATE_FILE);
  let qr = await fetchQrCode(state.token ? [state.token] : []);

  const render = async () => {
    await QRCode.toFile(PNG_FILE, qr.qrcode_img_content, { width: 420, margin: 2 });
    log(`二维码已生成：${qr.qrcode_img_content}`);
  };
  await render();
  console.log(PNG_FILE);
  console.log(qr.qrcode_img_content);

  let baseUrl = BASE_URL;
  let lastStatus = "";
  const deadline = Date.now() + 20 * 60 * 1000;

  while (Date.now() < deadline) {
    const res = await pollQrStatus(qr.qrcode, baseUrl);
    const status = res.status || "wait";

    if (status !== lastStatus) {
      log(`状态：${status}`);
      if (status === "scaned") log("已扫描，等待手机确认");
      lastStatus = status;
    }

    if (status === "confirmed" && res.ilink_bot_id) {
      saveState(STATE_FILE, {
        ...state,
        token: res.bot_token,
        accountId: res.ilink_bot_id,
        userId: res.ilink_user_id,
        baseUrl: res.baseurl || baseUrl,
        savedAt: new Date().toISOString(),
      });
      log(`登录成功 accountId=${res.ilink_bot_id}`);
      console.log("LOGIN_OK");
      process.exit(0);
    }

    if (status === "expired") {
      qr = await fetchQrCode(state.token ? [state.token] : []);
      if (qr.qrcode) {
        await render();
        log("二维码已刷新，新文件已覆盖 qrcode.png");
      }
    }

    if (status === "scaned_but_redirect" && res.redirect_host) {
      baseUrl = `https://${res.redirect_host}`;
    }

    if (status === "verify_code_blocked") {
      log("验证码多次错误，需重新登录");
      process.exit(2);
    }

    await new Promise((r) => setTimeout(r, 1500));
  }

  log("超时退出");
  process.exit(1);
}

main().catch((err) => {
  log(`异常：${String(err)}`);
  process.exit(1);
});
