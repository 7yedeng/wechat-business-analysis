---
id: build-wechat-business-analysis
type: build
title: "微信聊天整理与业务分析"
description: "在授权范围内，把 Windows 微信 4 电脑端已有的指定聊天导出、校验并建立私密检索，再按选定的 AI 处理方式整理合作进展、待办与优先行动。"
slug: wechat-business-analysis
status: published
publishedAt: 2026-12-01
updatedAt: 2026-12-01
tags:
  - windows
  - local-first
sources:
  - title: "微信聊天整理与业务分析 v0.2 技术包源码"
    url: "https://anagnoraxis.com/builds/wechat-business-analysis/"
    author: "Anagnoraxis"
    accessedAt: 2026-12-01
  - title: "wechatauto db.py 固定提交（只读布局参考）"
    url: "https://github.com/fanyuantaier/wechatauto-replica/blob/c350cd66a1e23711e2089c03473aaaf8b42cff41/wechatauto/db.py"
    author: "fanyuantaier"
    accessedAt: 2026-10-14
  - title: "SQLite WAL File Format"
    url: "https://www.sqlite.org/fileformat2.html#wal_file_format"
    accessedAt: 2026-10-14
evidenceLevel: primary
aiAssistance: substantial
reviewedByHuman: false
ownerPublication:
  by: owner
  at: 2026-12-01
  scope: publish-ai-reviewed
  note: "2026年12月1日按本机 v0.2 技术包源码与方法文档整理 Builds 文稿，并准备独立仓库发布；文稿由 AI 依据源码撰写，不等同于已在本机完整复跑全部导出与分析流程。"
featured: true
version: "0.2.0"
artifact:
  name: "微信聊天整理与业务分析"
  url: "https://anagnoraxis.com/builds/wechat-business-analysis/"
validationCommands:
  - "阅读 SKILL.md、references/commands.md 与 references/compatibility.md，核对命令与运行条件"
  - "对照 scripts/wechat_history/cli.py 的子命令：doctor、export、verify、render、contacts、index、search、context、status"
  - "技术包内测试文件位于 tests/，覆盖 backend、records、media、storage、cli、contacts、library 等模块"
validationResult: "已根据 v0.2 技术包源码、SKILL、命令说明、兼容性文档和随附测试文件整理公开说明。本次未在生产微信账号上重新执行完整 export；公开文稿只描述源码中实际存在的命令与限制。"
knownLimitations:
  - "电脑微信中必须已有目标聊天；只在手机上、尚未同步到电脑或已被删除的记录暂不支持。"
  - "当前采集器 0.2.0 的已知真实适配基础是微信 4.1.13.65 单聊；其他微信4版本、真实群聊和多账号需要单独验证。"
  - "没有微信3、macOS 或手机适配器；doctor 不验证解密材料是否可用。"
  - "检索是字面与有限近似拼写，不是向量语义搜索；不自动全量导出，也不持续同步。"
  - "工具不发送消息、不改备注、不写业务后台；分析结论仍需人工核验。"
  - "是否把聊天正文交给在线模型，取决于使用者获准的处理方式；默认按私密本机资料处理。"
updateHistory:
  - date: 2026-12-01
    note: "按 v0.2 技术包源码整理公开 Builds 说明，并从站点 Research 受保护入口中撤下该资料页；源码与方法另行整理，准备发布到 GitHub。"
  - date: 2026-10-14
    note: "完成本机聊天获取、校验、私密检索与分析 SOP 的 v0.2 技术包。"
---

这是一套本机优先的聊天整理工具：只处理 Windows 微信 4 电脑端已经存在、并且经过明确授权的指定会话。它先把聊天导出成可校验的私密快照，再建立可检索的本地索引，最后按你选择的分析方式整理合作进展、待办和优先行动。

它不是获取陌生人或手机独有聊天的服务，也不内置模型。分析步骤写在 skill 与 SOP 里，由你在获准的 AI 环境中完成。

源码与方法已按实际功能整理完毕，准备发布到 GitHub；在仓库公开前，完整文件与说明见整理包。

## 它实际包含什么

工具分成三层，都在同一套源码里：

**获取。** `doctor` 只检查依赖、目录和显式进程，不读取聊天。`export` 要求明确给出账号、已登录微信主进程的 PID、完整 exe、会话范围和私密输出目录，最多 50 个指定会话，没有全量导出开关。`verify` 离线核对导出结果；`render` 只从兼容的 `chat.json` 重新生成阅读版。

**检索。** `index` 把已经校验的会话目录导入单账号私密 SQLite 库。`contacts` 用于模糊查找联系人候选，不会自动读取候选聊天。`search` 做字面关键词检索，`context` 读取同一快照里的上下文，`status` 只报告覆盖范围，不返回正文。

**分析。** 源码不调用任何模型 API。`references/analysis-workflow.md` 给出从覆盖检查、证据抽取、事项归并、跨会话匹配到最多五件优先行动的 SOP；`references/analysis-prompt.md` 是对应提示词。分类和优先级按使用者自己的业务归纳。

实现细节与限制写在 `references/compatibility.md`。采集器 0.2.0 使用 SQLCipher 页认证和内存中的 DB/WAL 快照；消息文本可能经过 zstd；本地图片附件可按需校验。格式校验失败或到达时间上限会停止，并且不修改微信客户端。

## 使用前先确认这些条件

- 目标聊天必须已经出现在电脑微信里。只在手机上的记录，本工具既不会去取，也不能凭空恢复。
- 实时导出时需要 Windows x64、Python 3.12+ 64 位，以及已登录运行的微信 4。已知真实适配基础是微信 4.1.13.65 单聊。
- 导出和索引都是私密明文，要放到新的本机私密目录，避开 Git、同步网盘、微信原目录和 skill 目录。
- 只处理本人或合法授权的范围。新账号或明显扩大范围时需要重新确认。本人授权不等于平台许可。
- 公司禁止使用的模型、禁止外传的资料不要进入分析；国家秘密不得进入本工具或普通 AI。

安装与命令示例见仓库中的 `references/commands.md`。先运行 `doctor`，再在授权范围内导出、校验、建立索引。

## 和这次站点调整的关系

此前 Research 中有一个受密码保护的资料入口。按站长要求，该入口和下载页已从站点 Research 中移除。公开 Builds 只说明工具本身的功能、条件和限制；源码与方法单独整理，准备发到 GitHub。
