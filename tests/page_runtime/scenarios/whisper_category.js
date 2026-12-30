/* 每个机器人一个悄悄话分类，与原会话存档分开。 */
"use strict";
const { boot, assert, until, summary } = require("../harness.js");
(async () => {
  const p = await boot();
  await until(() => p.$(".nav-item"), "导航出现");
  p.click(p.find(".nav-item", "管理"));
  await until(() => p.find(".row-section", "概览"), "管理分区");
  assert(!p.find(".row-section", "悄悄话授权"), "不再显示授权入口");
  p.click(p.find(".nav-item", "悄悄话"));
  await until(() => p.find(".row", "Bot-A · 悄悄话"), "机器人分类");
  const rows = (await p.getJson("/overview")).data.whispers;
  assert(rows.some((row) => row.category && row.platform === "Bot-A"), "按机器人区分");
  assert(rows.every((row) => !row.whisperState), "没有按人权限状态");
  assert(!p.uncaught().length, "没有未捕获错误");
  process.exit(summary() ? 0 : 1);
})().catch((err) => { console.error(err); process.exit(2); });
