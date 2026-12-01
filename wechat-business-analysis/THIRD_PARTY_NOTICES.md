# 来源与归属说明

本整合包包含本机聊天获取、私密索引与业务分析指引。获取和检索代码复制自 `wechat-local-history` 采集器 0.2.0；业务分析 SOP 与通用提示词复制并整合自 `chat-opportunity-analysis` v0.1。整合时保留真实兼容范围、授权边界、合成测试和来源说明；脚本逻辑未因打包改变。

其中只读配置对象发现与数据库布局改编自：

- `fanyuantaier/wechatauto-replica` 的 `wechatauto/db.py`，固定提交 `c350cd66a1e23711e2089c03473aaaf8b42cff41`。
- 图片缓存布局改编自同提交的 `wechatauto/media.py`。
- 上游地址：[GitHub 固定提交](https://github.com/fanyuantaier/wechatauto-replica/tree/c350cd66a1e23711e2089c03473aaaf8b42cff41)。

随包保留 Apache License 2.0 全文于 `LICENSE.upstream.txt`，及源文件中的版权、来源和修改说明。未导入上游完整包，未使用上游 UI 自动化或密钥缓存。SQLite WAL 布局依据 SQLite 官方格式说明；详见 `references/compatibility.md`。

本文件记录代码归属与打包事实，不表示取得腾讯官方授权，不保证平台条款允许本方法或商业销售，也不代替第三方依赖、商标、数据处理和销售条件的核查。分发时保留本归属说明、上游许可与现有源文件中的相关通知。商业自有部分的销售条件另定，不以整包销售条款收回或限制上游 Apache 2.0 代码已经授予接收方的权利。
