// Scan-to-login: prints a QR code in the terminal and stores the bot token.

import fs from "node:fs";
import path from "node:path";
import qrcode from "qrcode-terminal";
import { BASE_URL, fetchQrCode, pollQrStatus, loadState, saveState } from "./client.mjs";

const STATE_FILE = path.join(process.cwd(), process.env.ILINK_STATE || "state.json");
const TIMEOUT_MS = 8 * 60 * 1000;

async function main() {
  const state = loadState(STATE_FILE);
  const qr = await fetchQrCode(state.token ? [state.token] : []);
  if (!qr.qrcode || !qr.qrcode_img_content) {
    console.error("获取二维码失败：", JSON.stringify(qr).slice(0, 300));
    process.exit(1);
  }

  console.log("\n用手机微信扫描下面的二维码，并在手机上确认登录：\n");
  qrcode.generate(qr.qrcode_img_content, { small: true });
  console.log("二维码过期会自动刷新。二维码链接：");
  console.log(qr.qrcode_img_content + "\n");

  let baseUrl = BASE_URL;
  const deadline = Date.now() + TIMEOUT_MS;
  let lastStatus = "";

  while (Date.now() < deadline) {
    const res = await pollQrStatus(qr.qrcode, baseUrl);
    const status = res.status || "wait";

    if (status !== lastStatus) {
      if (status === "scaned") console.log("已扫描，等待手机上确认…");
      if (status === "need_verifycode") console.log("微信要求输入手机上的数字验证码（见下方提示）。");
      if (status === "expired") {
        console.log("二维码已过期，正在刷新…");
        const fresh = await fetchQrCode(state.token ? [state.token] : []);
        if (fresh.qrcode) {
          qr.qrcode = fresh.qrcode;
          qr.qrcode_img_content = fresh.qrcode_img_content;
          qrcode.generate(qr.qrcode_img_content, { small: true });
          console.log("新二维码链接：\n" + qr.qrcode_img_content + "\n");
        }
      }
      lastStatus = status;
    }

    if (status === "confirmed") {
      if (!res.ilink_bot_id) {
        console.error("登录确认但服务器未返回机器人 ID。");
        process.exit(1);
      }
      const next = {
        token: res.bot_token,
        accountId: res.ilink_bot_id,
        userId: res.ilink_user_id,
        baseUrl: res.baseurl || baseUrl,
        savedAt: new Date().toISOString(),
      };
      saveState(STATE_FILE, { ...state, ...next });
      console.log("\n登录成功。机器人 ID：", next.accountId);
      console.log("凭据已保存到：", STATE_FILE);
      process.exit(0);
    }

    if (status === "binded_redirect") {
      console.log("这个微信已经连接过，无需重复登录。");
      process.exit(0);
    }

    if (status === "scaned_but_redirect" && res.redirect_host) {
      baseUrl = `https://${res.redirect_host}`;
    }

    await new Promise((r) => setTimeout(r, 1500));
  }

  console.error("登录超时，请重新运行。");
  process.exit(1);
}

main().catch((err) => {
  console.error("登录失败：", err);
  process.exit(1);
});
