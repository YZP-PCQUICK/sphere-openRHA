// Tencent iLink / ClawBot protocol client, following the official
// @tencent-weixin/openclaw-weixin plugin (2.4.10) wire format.

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

export const BASE_URL = "https://ilinkai.weixin.qq.com";
const APP_ID = "bot";
const APP_VERSION = ((2 & 0xff) << 16) | ((4 & 0xff) << 8) | (10 & 0xff);
const CHANNEL_VERSION = "2.4.10";

export const State = {
  NONE: 0,
  USER: 1,
  BOT: 2,
};
const ITEM_TEXT = 1;

function headers(token) {
  const h = {
    "Content-Type": "application/json",
    AuthorizationType: "ilink_bot_token",
    "X-WECHAT-UIN": Buffer.from(String(crypto.randomBytes(4).readUInt32BE(0)), "utf-8").toString("base64"),
    "iLink-App-Id": APP_ID,
    "iLink-App-ClientVersion": String(APP_VERSION),
  };
  if (token) h.Authorization = `Bearer ${token}`;
  return h;
}

function baseInfo() {
  return { channel_version: CHANNEL_VERSION, bot_agent: "openRHA/1.0" };
}

async function request(url, { method = "POST", body, token, timeoutMs = 15000 } = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const resp = await fetch(url, {
      method,
      headers: headers(token),
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: ctrl.signal,
    });
    const text = await resp.text();
    if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${text.slice(0, 300)}`);
    return text ? JSON.parse(text) : {};
  } finally {
    clearTimeout(timer);
  }
}

export async function fetchQrCode(localTokens = []) {
  return request(`${BASE_URL}/ilink/bot/get_bot_qrcode?bot_type=3`, {
    body: { local_token_list: localTokens },
  });
}

export async function pollQrStatus(qrcode, baseUrl = BASE_URL, timeoutMs = 40000) {
  try {
    return await request(
      `${baseUrl}/ilink/bot/get_qrcode_status?qrcode=${encodeURIComponent(qrcode)}`,
      { method: "GET", timeoutMs },
    );
  } catch (err) {
    return { status: "wait", _error: String(err) };
  }
}

export async function getUpdates(token, buf, baseUrl = BASE_URL, abortSignal) {
  try {
    return await request(`${baseUrl}/ilink/bot/getupdates`, {
      token,
      body: { get_updates_buf: buf ?? "", base_info: baseInfo() },
      timeoutMs: 40000,
      ...(abortSignal ? { abortSignal } : {}),
    });
  } catch (err) {
    return { ret: 0, msgs: [], get_updates_buf: buf, _error: String(err) };
  }
}

export async function sendText(token, toUserId, text, contextToken, baseUrl = BASE_URL) {
  const body = {
    msg: {
      from_user_id: "",
      to_user_id: toUserId,
      client_id: `wechat-deepseek-${crypto.randomUUID()}`,
      message_type: State.BOT,
      message_state: 2,
      item_list: [{ type: ITEM_TEXT, text_item: { text } }],
      context_token: contextToken || undefined,
    },
    base_info: baseInfo(),
  };
  const resp = await request(`${baseUrl}/ilink/bot/sendmessage`, { token, body });
  if (resp.ret && resp.ret !== 0) {
    throw new Error(`sendmessage ret=${resp.ret} errmsg=${resp.errmsg ?? ""}`);
  }
  return resp;
}

export async function sendTyping(token, toUserId, contextToken, baseUrl = BASE_URL) {
  try {
    await request(`${baseUrl}/ilink/bot/sendtyping`, {
      token,
      body: {
        ilink_user_id: toUserId,
        context_token: contextToken,
        status: 1,
        base_info: baseInfo(),
      },
      timeoutMs: 8000,
    });
  } catch {
    // typing indicator is cosmetic
  }
}

export const CDN_BASE = "https://novac2c.cdn.weixin.qq.com/c2c";

// ---------- 媒体：图片收发 ----------

function parseKey(b64) {
  const raw = Buffer.from(b64, "base64");
  if (raw.length === 16) return raw;
  if (raw.length === 32 && /^[0-9a-fA-F]{32}$/.test(raw.toString("ascii"))) {
    return Buffer.from(raw.toString("ascii"), "hex");
  }
  throw new Error(`aes_key 长度不对: ${raw.length}`);
}

export function decryptEcb(buf, key) {
  const d = crypto.createDecipheriv("aes-128-ecb", key, null);
  return Buffer.concat([d.update(buf), d.final()]);
}

export function encryptEcb(buf, key) {
  const c = crypto.createCipheriv("aes-128-ecb", key, null);
  return Buffer.concat([c.update(buf), c.final()]);
}

export function paddedSize(n) {
  return Math.ceil((n + 1) / 16) * 16;
}

function cdnDownloadUrl(param) {
  return `${CDN_BASE}/download?encrypted_query_param=${encodeURIComponent(param)}`;
}

/** 下载并解密收到的图片，返回明文 Buffer。 */
export async function fetchImage(item) {
  const img = item.image_item;
  const media = img?.media;
  if (!media) return null;
  const aesField = img.aeskey
    ? Buffer.from(img.aeskey, "hex").toString("base64")
    : media.aes_key;
  const url = media.full_url?.trim() || cdnDownloadUrl(media.encrypt_query_param ?? "");
  const resp = await fetch(url, { signal: AbortSignal.timeout(30000) });
  if (!resp.ok) throw new Error(`图片下载失败 HTTP ${resp.status}`);
  const buf = Buffer.from(await resp.arrayBuffer());
  if (!aesField) return buf;
  return decryptEcb(buf, parseKey(aesField));
}

/** 上传一张图片到微信 CDN，返回发送所需的信息。 */
export async function uploadImage(token, toUserId, filePath, baseUrl = BASE_URL) {
  const plain = fs.readFileSync(filePath);
  const rawsize = plain.length;
  const rawfilemd5 = crypto.createHash("md5").update(plain).digest("hex");
  const filekey = crypto.randomBytes(16).toString("hex");
  const aeskey = crypto.randomBytes(16);

  // 先用真实密文长度算 filesize，必须和实际上传的字节数一致
  const cipher = encryptEcb(plain, aeskey);
  const filesize = cipher.length;

  const up = await request(`${baseUrl}/ilink/bot/getuploadurl`, {
    token,
    body: {
      filekey,
      media_type: 1,
      to_user_id: toUserId,
      rawsize,
      rawfilemd5,
      filesize,
      no_need_thumb: true,
      aeskey: aeskey.toString("hex"),
      base_info: baseInfo(),
    },
  });

  const uploadUrl = up.upload_full_url?.trim() ||
    (up.upload_param
      ? `${CDN_BASE}/upload?encrypted_query_param=${encodeURIComponent(up.upload_param)}&filekey=${encodeURIComponent(filekey)}`
      : "");
  if (!uploadUrl) throw new Error(`没有拿到上传地址: ${JSON.stringify(up).slice(0, 200)}`);

  const put = await fetch(uploadUrl, {
    method: "POST",
    headers: { "Content-Type": "application/octet-stream" },
    body: new Uint8Array(cipher),
    signal: AbortSignal.timeout(40000),
  });
  if (!put.ok) throw new Error(`CDN 上传失败 HTTP ${put.status}`);
  const downloadParam = put.headers.get("x-encrypted-param");
  if (!downloadParam) throw new Error("CDN 上传响应缺少 x-encrypted-param");

  return {
    downloadEncryptedQueryParam: downloadParam,
    // 协议要 base64(十六进制字符串)，不是 base64(原始 16 字节)。
    // 用错格式客户端会拿错密钥解密，显示"已损坏"。
    aeskey: Buffer.from(aeskey.toString("hex"), "utf8").toString("base64"),
    fileSizeCiphertext: filesize,
  };
}

/** 发送一张图片（可带一句文字）。 */
export async function sendImage(token, toUserId, uploaded, text, contextToken, baseUrl = BASE_URL) {
  const item = {
    type: 2,
    image_item: {
      media: {
        encrypt_query_param: uploaded.downloadEncryptedQueryParam,
        aes_key: uploaded.aeskey,
        encrypt_type: 1,
      },
      mid_size: uploaded.fileSizeCiphertext,
    },
  };  const body = {
    msg: {
      from_user_id: "",
      to_user_id: toUserId,
      client_id: `wechat-deepseek-${crypto.randomUUID()}`,
      message_type: State.BOT,
      message_state: 2,
      item_list: [item],
      context_token: contextToken || undefined,
    },
    base_info: baseInfo(),
  };
  const resp = await request(`${baseUrl}/ilink/bot/sendmessage`, { token, body });
  if (resp.ret && resp.ret !== 0) {
    throw new Error(`sendmessage(image) ret=${resp.ret} errmsg=${resp.errmsg ?? ""}`);
  }
  return resp;
}

/**
 * 发任意文件（Word/PDF/压缩包等）。
 * 协议里文件类型是 item.type = 4，走和图片相同的 CDN 上传，
 * 只是 item 换成 file_item，文件名放 file_name。
 */
export async function sendFile(token, toUserId, filePath, fileKey, contextToken, baseUrl = BASE_URL) {
  const fs = await import("node:fs");
  const path = await import("node:path");
  const plaintext = fs.readFileSync(filePath);
  const fileName = path.basename(filePath);
  const filekey = crypto.randomBytes(16).toString("hex");
  const aeskey = crypto.randomBytes(16);

  // 和图片一样走加密上传：先算密文长度，再传密文
  const cipher = encryptEcb(plaintext, aeskey);
  const filesize = cipher.length;

  const up = await request(`${baseUrl}/ilink/bot/getuploadurl`, {
    token,
    body: {
      filekey,
      media_type: 3,            // 3 = 文件（图片是 1）
      to_user_id: toUserId,
      rawsize: plaintext.length,
      rawfilemd5: crypto.createHash("md5").update(plaintext).digest("hex"),
      filesize,
      no_need_thumb: true,
      aeskey: aeskey.toString("hex"),
      base_info: baseInfo(),
    },
  });
  if (up.ret && up.ret !== 0) {
    throw new Error(`getuploadurl(file) ret=${up.ret} errmsg=${up.errmsg ?? ""}`);
  }
  const uploadUrl = up.upload_full_url?.trim() ||
    (up.upload_param
      ? `${CDN_BASE}/upload?encrypted_query_param=${encodeURIComponent(up.upload_param)}&filekey=${encodeURIComponent(filekey)}`
      : "");
  if (!uploadUrl) throw new Error(`没有拿到上传地址: ${JSON.stringify(up).slice(0, 200)}`);

  const put = await fetch(uploadUrl, { method: "POST", body: cipher });
  if (!put.ok) throw new Error(`文件上传失败 HTTP ${put.status}`);
  const downloadParam = put.headers.get("x-encrypted-param");
  if (!downloadParam) throw new Error("上传成功但没拿到 download param");

  const item = {
    type: 4,
    file_item: {
      file_name: fileName,
      file_size: plaintext.length,
      media: {
        encrypt_query_param: downloadParam,
        aes_key: Buffer.from(aeskey.toString("hex"), "utf8").toString("base64"),
        encrypt_type: 1,
      },
    },
  };
  const body = {
    msg: {
      from_user_id: "",
      to_user_id: toUserId,
      client_id: `wechat-deepseek-${crypto.randomUUID()}`,
      message_type: State.BOT,
      message_state: 2,
      item_list: [item],
      context_token: contextToken || undefined,
    },
    base_info: baseInfo(),
  };
  const resp = await request(`${baseUrl}/ilink/bot/sendmessage`, { token, body });
  if (resp.ret && resp.ret !== 0) {
    throw new Error(`sendmessage(file) ret=${resp.ret} errmsg=${resp.errmsg ?? ""}`);
  }
  return { resp, fileName, size: plaintext.length };
}

export function extractText(msg) {
  for (const item of msg.item_list ?? []) {
    if (item.type === ITEM_TEXT && item.text_item?.text != null) {
      return String(item.text_item.text);
    }
    if (item.type === 3 && item.voice_item?.text) {
      return String(item.voice_item.text);
    }
  }
  return "";
}

/** 判断这条消息里有没有语音，返回语音时长（秒）或 null。 */
export function voiceSeconds(msg) {
  for (const item of msg.item_list ?? []) {
    if (item.type !== 3) continue;
    const v = item.voice_item || {};
    // 协议里可能是毫秒或秒，取合理范围
    const raw = Number(v.playtime || v.play_time || v.duration || v.time || 0);
    if (!raw) return 0;
    return raw > 1000 ? Math.round(raw / 1000) : Math.round(raw);
  }
  return null;
}

export function imageItems(msg) {
  return (msg.item_list ?? []).filter((i) => i.type === 2);
}

export function loadState(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf-8"));
  } catch {
    return {};
  }
}

export function saveState(file, data) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify(data, null, 2), "utf-8");
}
