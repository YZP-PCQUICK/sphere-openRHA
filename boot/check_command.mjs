// 桥接：把 cc-safety-net 的 checkCommand 暴露成命令行工具，
// 供 Python 侧的命令审核器调用。只做检查，绝不执行被检查的命令。

import { checkCommand } from "cc-safety-net/api";

const command = process.argv[2] || "";
const cwd = process.argv[3] || process.cwd();

if (!command.trim()) {
  console.log(JSON.stringify({ denied: true, reason: "命令为空" }));
  process.exit(0);
}

try {
  const result = checkCommand({ command, cwd });
  // 实际结构：{kind: "allow"|"deny", reason?: string, ruleId?: string}
  const denied = result?.kind === "deny";
  console.log(
    JSON.stringify({
      denied,
      reason: denied ? String(result?.reason ?? result?.ruleId ?? "命中规则") : "",
      ruleId: result?.ruleId ?? "",
    }),
  );
} catch (err) {
  // 检查器本身出错：按最保守处理（拒绝）
  console.log(JSON.stringify({ denied: true, reason: `检查器异常: ${String(err).slice(0, 120)}` }));
}
