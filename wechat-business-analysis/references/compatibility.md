# 实现与兼容性

## 输入条件

Windows 微信4电脑端必须已有目标聊天记录，实时获取时微信须已登录运行。只在手机上的记录、没有同步到电脑的历史、电脑端缺失或被删除的数据暂不支持；本工具不读取手机备份或恢复缺失数据。

运行环境为 Windows x64、Python 3.12+ 64 位和 `scripts/requirements.txt` 中的依赖。真实适配基础为微信 4.1.13.65 单聊；其他微信4版本、真实群聊、多账号需单独验证。没有微信3、macOS 或手机适配器。`doctor` 不验证解密材料是否可用。

当前采集器 0.2.0：SQLCipher page4096/reserve80、AES-CBC、SHA512 页认证；消息文本含 zstd；支持 V2 图片缓存。格式校验失败或达到时间上限则停止，不修改或降级客户端。

## 模块职责与限制

- `backend.py`：显式 PID/exe 只读内存发现、页认证、DB/WAL 内存快照，不输出密钥。
- `records.py`：精确联系人匹配、分片身份、群成员显示名、时间筛选和卡片文本。
- `media.py`：所选会话本地附件定位、受限图片材料查找与格式验证；失败保留消息和缺失状态。
- `storage.py`：路径校验、Windows 新目录私密 ACL、原子写入和任务互斥。
- `bundle.py`：HTML/Markdown/JSON 展示和哈希校验。
- `cli.py`：参数、授权声明、阶段状态、恢复范围和离线命令。
- `contacts.py`：联系人包含或近似拼写匹配、排序分页，不自动选择。
- `library.py`：单账号私密 SQLite 索引、已验证来源导入、字面搜索与同快照上下文。

索引是额外私密明文副本；新快照导入不是自动增量采集。配置契约仍为 v0.1，检索升级不改变旧检查点签名。默认不保存完整解密数据库或密钥，但不承诺清零系统分页或崩溃转储。

DB/WAL 连续两次相同读取是有界稳定检查，不提供跨库事务一致性；使用各库指纹与快照时间描述覆盖。不得把一个库的 rowid 套到另一个库的身份表。异常输出不得带聊天正文或密钥。

## 来源

只读配置对象发现及数据库布局改编自 [wechatauto/db.py 固定提交](https://github.com/fanyuantaier/wechatauto-replica/blob/c350cd66a1e23711e2089c03473aaaf8b42cff41/wechatauto/db.py)，图片缓存布局改编自 [同提交 media.py](https://github.com/fanyuantaier/wechatauto-replica/blob/c350cd66a1e23711e2089c03473aaaf8b42cff41/wechatauto/media.py)。保留 `../LICENSE.upstream.txt` 与原代码通知，未使用上游 UI 自动化或密钥缓存。WAL 布局依据 [SQLite WAL File Format](https://www.sqlite.org/fileformat2.html#wal_file_format)。

设计变更与验收边界见 [design.md](design.md)。当前版本实际验收、已修复问题与未验证范围见 [validation.md](validation.md)。测试命令见 commands.md；人工 fixtures 不包含任何真实微信 ID、聊天正文或密钥。
