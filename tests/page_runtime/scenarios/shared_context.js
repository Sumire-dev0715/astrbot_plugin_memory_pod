/* 管理概览里的共享私聊开关，走真实后端检查确认、取消和保存。 */
"use strict";
const { boot, assert, until, sleep, summary } = require("../harness.js");

(async () => {
  await (await boot()).reset();
  const p = await boot();
  await until(() => p.$(".nav-item"), "导航出现");
  p.click(p.find(".nav-item", "管理"));
  await until(() => p.find(".row-section", "概览"), "管理分区");
  p.click(p.find(".row-section", "概览"));
  const button = (label) => p.find(".pane-detail button", label);
  await until(() => button("开启共享"), "共享开关");
  assert(!button("新建共享对话"), "关闭时没有重开按钮");
  p.click(button("开启共享"));
  await until(() => p.find(".overlay button", "取消"), "风险确认");
  assert(/转述/.test(p.text(p.$(".overlay"))), "提醒好友间可能转述");
  p.click(p.find(".overlay button", "取消"));
  await until(() => !p.$(".overlay"), "取消开启");
  await sleep(0); // 等确认框的 Promise 完成，下一次点击属于新的事件循环。
  assert(!p.lastCall("shared/context"), "取消没有提交");
  p.click(button("开启共享"));
  await until(() => p.find(".overlay button", "开启共享"), "确认开启");
  p.click(p.find(".overlay button", "开启共享"));
  await until(() => button("关闭共享"), "共享已开启");
  assert(p.lastCall("shared/context").body.platform === "Bot-A", "只改选中的平台");
  assert(button("新建共享对话"), "可以重开");
  p.click(button("接入群聊"));
  await until(() => p.$(".overlay input"), "填写群号");
  p.input(p.$(".overlay input"), "777，888 777");
  p.click(p.find(".overlay button", "保存群号"));
  await until(() => p.find(".pane-detail .item-meta", "777, 888"), "显示所选群聊");
  assert((await p.getJson("/overview")).data.sharedContexts[0].groups.join(",") === "777,888", "群号保存并去重");
  p.click(button("关闭共享"));
  await until(() => button("开启共享"), "共享已关闭");
  assert(!(await p.getJson("/overview")).data.sharedContexts[0].enabled, "状态已保存");
  assert(!p.uncaught().length, "没有未捕获错误");
  process.exit(summary() ? 0 : 1);
})().catch((err) => {
  console.error("FATAL", err);
  process.exit(2);
});
