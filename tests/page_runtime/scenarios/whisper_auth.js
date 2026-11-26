/* 运行时场景：悄悄话按人授权（PLAN 3.13.3）。
 * 管理页列出所有私聊对象与状态，可以开、关；只读时「移动到悄悄话」前后端
 * 都不让选这段私聊；群聊目标不受影响；没有悄悄话的私聊显示为「无」。 */
"use strict";
const { boot, backend, assert, until, sleep, section, summary } = require("../harness.js");

function authRows(p) {
  return p.$$(".pane-detail .item");
}

async function openAuth(p) {
  p.click(p.find(".nav-item", "管理"));
  await until(() => p.find(".row-section", "悄悄话授权"), "管理分区");
  p.click(p.find(".row-section", "悄悄话授权"));
  await until(() => p.$(".pane-detail .item") || p.$(".pane-detail .state-empty"), "授权列表");
}

async function openMoveDialog(p) {
  p.click(p.find(".nav-item", "小本本"));
  await until(() => p.find(".row", "plans.md"), "小本本文件");
  p.click(p.find(".row", "plans.md"));
  await until(() => p.find(".detail-head button", "移动到悄悄话"), "文件详情");
  p.click(p.find(".detail-head button", "移动到悄悄话"));
  await until(() => p.$(".overlay .move-targets"), "移动弹窗");
}

function targetTexts(p) {
  return p.$$(".overlay .move-target").map((el) => p.text(el));
}

function stateTag(p) {
  return p.text(p.$(".pane-detail .item .tag"));
}

(async () => {
  await (await boot()).reset();
  const p = await boot();
  const { $, text, find, click } = p;
  await until(() => $(".nav-item"), "导航出现");
  const overview = (await p.getJson("/overview")).data;
  const privateKey = overview.whispers.find((item) => item.name === "小红").key;

  section("W1 管理页列出私聊对象与状态，可以关、开");
  await openAuth(p);
  let rows = authRows(p);
  assert(rows.length === 1, "只有一个私聊对象: " + rows.length);
  assert(/小红/.test(text(rows[0])), "显示昵称");
  assert(stateTag(p) === "开", "状态为开: " + stateTag(p));
  assert(find(".pane-detail .item button", "关闭"), "有『关闭』按钮");
  click(find(".pane-detail .item button", "关闭"));
  await until(() => p.lastCall("whisper/grant"), "关闭请求");
  assert(p.lastCall("whisper/grant").body.state === "off", "提交 off");
  assert(p.lastCall("whisper/grant").body.key === privateKey, "提交的是这段对话");
  await until(() => stateTag(p) === "只读", "状态变成只读");
  assert(find(".pane-detail .item button", "打开"), "变成『打开』按钮");

  section("W2 只读时后端也拒绝移入");
  const rejected = await backend("/migrate/file", {
    from: { scope: "notebook", key: "Bot-A" },
    to: { scope: "whisper", key: privateKey },
    file: "plans.md",
    conflict: "overwrite",
  });
  assert(rejected.status === "error", "后端拒绝: " + JSON.stringify(rejected).slice(0, 200));
  assert(/「开」/.test(rejected.message || ""), "说明要先打开: " + rejected.message);

  section("W3 前端不把只读私聊列为移动目标");
  await openMoveDialog(p);
  let targets = targetTexts(p);
  console.log("  目标（只读）:", targets);
  assert(!targets.some((t) => /小红/.test(t)), "只读的小红不在目标里");
  assert(targets.some((t) => /产品群/.test(t)), "群聊目标照旧");
  click(find(".overlay button", "取消"));
  await until(() => !$(".overlay"), "关闭移动弹窗");

  section("W4 打开后重新出现在移动目标里");
  await openAuth(p);
  click(find(".pane-detail .item button", "打开"));
  await until(() => p.lastCall("whisper/grant").body.state === "on", "打开请求");
  await until(() => stateTag(p) === "开", "状态变回开");
  await openMoveDialog(p);
  targets = targetTexts(p);
  console.log("  目标（开后）:", targets);
  assert(targets.some((t) => /小红/.test(t)), "打开后出现在目标里");
  click(find(".overlay button", "取消"));
  await until(() => !$(".overlay"), "关闭移动弹窗");

  section("W5 没有悄悄话的私聊显示为无");
  const copied = await backend("/migrate/scope", {
    from: { scope: "whisper", key: privateKey },
    to: { scope: "whisper", umo: "Bot-A:FriendMessage:10002" },
    files: ["health.md"],
    mode: "copy",
    dryRun: false,
  });
  assert(copied.status === "ok", "造第二段私聊: " + JSON.stringify(copied).slice(0, 160));
  click($(".topbar-actions button"));
  await sleep(300);
  await openAuth(p);
  await until(() => authRows(p).length === 2, "两个私聊对象");
  rows = authRows(p);
  const emptyRow = rows.find((el) => /10002/.test(text(el)));
  assert(emptyRow, "新的私聊对象出现在列表里");
  const emptyTag = p.text(emptyRow.querySelector(".tag"));
  assert(emptyTag === "无", "没有悄悄话显示为无: " + emptyTag);

  console.log("\nuncaught:", p.uncaught().map((e) => String((e && e.stack) || e).slice(0, 300)));
  assert(p.uncaught().length === 0, "没有未捕获错误");
  process.exit(summary() ? 0 : 1);
})().catch((err) => {
  console.error("FATAL", err);
  process.exit(2);
});
