# 微信聊天整理与业务分析

在明确授权范围内，只读获取 Windows 微信 4 电脑端**已经存在**的指定聊天，校验后建立私密检索，再按使用者获准的 AI 处理方式，整理合作进展、待办、跨会话匹配候选与优先行动。

给 Agent 使用时，请直接打开并复制根目录的 **[AGENT_PROMPT.md](AGENT_PROMPT.md)**。完整操作步骤见 **[docs/SOP.md](docs/SOP.md)**。

## 它做什么，不做什么

能做：

- 用 `doctor` 检查本机环境（不读取聊天）
- 在授权范围内，从已登录的 Windows 微信 4 主进程只读导出指定会话
- 离线 `verify` 校验导出，`index` 建立单账号私密检索库
- 用 `contacts` / `search` / `context` / `status` 查找联系人、检索字面关键词、查看同快照上下文和覆盖范围
- 按 `references/` 中的分析 SOP 与提示词，把已授权资料交给使用者自己选择的 AI 做业务整理

不做：

- 不从手机获取聊天，也不恢复电脑里不存在的记录
- 不发送消息、不改备注、不点击微信、不写客户后台
- 不自动持续同步，不做向量语义搜索
- 没有内置模型或自动选模；是否把正文交给在线模型由使用者另行确认

## 运行条件

- Windows x64，Python 3.12+ 64 位
- 依赖见 `wechat-business-analysis/scripts/requirements.txt`：`cryptography`、`zstandard`、`psutil`、`Pillow`
- 实时导出时，电脑微信 4 必须已登录运行，并且目标聊天已经在电脑端
- 当前采集器版本 0.2.0；已知真实适配基础为微信 **4.1.13.65 单聊**。其他微信 4 版本、真实群聊、多账号需要单独验证
- 没有微信 3、macOS 或手机适配器

## 快速开始

```powershell
python -m venv "C:\PrivateTools\wechat-business-analysis-env"
& "C:\PrivateTools\wechat-business-analysis-env\Scripts\python.exe" -m pip install -r "wechat-business-analysis\scripts\requirements.txt"
& "C:\PrivateTools\wechat-business-analysis-env\Scripts\python.exe" -X utf8 -B "wechat-business-analysis\scripts\wechat_history.py" doctor
```

之后按 [docs/SOP.md](docs/SOP.md) 进行授权确认、`export` / `verify` / `index` / `search` / 分析。示例路径是占位符，不要原样执行。完整命令、产物和错误码见 `wechat-business-analysis/references/commands.md`。

导出和索引都是私密明文，必须放到本机新的私密目录，避开 Git、同步网盘、微信原目录和本仓库。

## 仓库结构

```
AGENT_PROMPT.md                     可直接粘贴给 Agent 的完整提示词
docs/
  SOP.md                            安装、授权、操作步骤、常见问题、限制
  交付与使用说明.md
  验证与限制.md
  examples/                         虚构输入与分析示例，不是真实聊天
wechat-business-analysis/           可安装的 skill
  SKILL.md
  references/                       命令、兼容性、检索、分析 SOP、商业边界
  scripts/wechat_history.py         CLI 入口
  tests/                            合成单元测试
```

采集器实现要点来自 `references/compatibility.md`：SQLCipher page4096/reserve80、AES-CBC、SHA512 页认证；消息文本含 zstd；支持 V2 图片缓存。格式校验失败或达到时间上限则停止，不修改或降级微信客户端。默认不把密钥或完整解密数据库写入磁盘。

只读配置对象发现和数据库布局改编自 [wechatauto/db.py 的固定提交](https://github.com/fanyuantaier/wechatauto-replica/blob/c350cd66a1e23711e2089c03473aaaf8b42cff41/wechatauto/db.py)，图片缓存布局改编自同提交的 `media.py`。保留 `LICENSE.upstream.txt` 与 `THIRD_PARTY_NOTICES.md`。未使用上游 UI 自动化或密钥缓存。

## 许可与边界

请同时阅读上游 Apache-2.0 许可与第三方说明。本人授权不等于平台许可，不能声称获得腾讯官方授权。公司禁止使用的模型或禁止外传的资料不得使用；国家秘密不得进入本工具或普通 AI。详细边界见 `wechat-business-analysis/references/commercial-boundaries.md`。

本仓库不包含真实聊天、密钥、口令、卖方私有定价或营销主图。`docs/examples/` 中的人物、金额和会话均为虚构。

`build_technical_pack.py` 是当时打包技术 ZIP 的辅助脚本，不属于运行时命令。
