# 🐟 大肥鱼 (BigFatFish)

一个可接入 **QQ / 企业微信 / B站 / 抖音 / Telegram** 的多平台聊天机器人中枢。
支持运行时热切换模型、自主写代码工作流、会学习的长期记忆、联网搜索、看图与表情包、
Web 控制台，以及 24 小时无人值守待机。代码规模约 8500 行 Python + 单页前端。

## 架构总览

```
平台消息 → 事件总线 bus → 插件（chat / weather / active / requests / coder）
                ↓
        模型路由（运行时热切换，OpenAI 兼容协议）
                ↓ tool_calls 循环（最多 6 轮）
        工具系统 core/tools.py → 39 个 QQ 工具 / web / memory
                ↓
        记忆四层：短期 / 长期(带学习) / 会话摘要 / 语言习惯
                ↓
        人设 + 投递 → 平台适配器.send_message()（自动拆分多条）
```

**设计原则**：平台只收发，功能在插件里，人设 / 权限 / 记忆都是可插拔对象；
配置改完立即生效，模型选择与面板设置写入 SQLite 持久化，重启不丢。

## 技术难点与亮点

### 1. 多平台统一适配层
一套事件总线抽象不同平台的消息格式，新增平台只需实现适配器；
发送侧统一处理长消息拆分、表情包与图片。

### 2. 运行时模型热切换
模型清单走 OpenAI 兼容协议，切换结果写入 settings 表，重启自动恢复；
支持扫描本机 Ollama 自动并入，`!model` 指令模糊匹配切换。

### 3. 自主写代码工作流
模型通过 tool_calls 循环（最多 6 轮）调用文件读写、执行、测试工具，
在隔离工作空间内完成"需求 → 写码 → 跑测 → 交付"。

### 4. 会学习的长期记忆
四层记忆结构，长期记忆带学习机制，会话摘要自动压缩，语言习惯单独建模，
全部落 SQLite，可按用户 / 会话隔离。

### 5. 无人值守守护
`deploy/supervise.ps1` 守护进程，崩溃自动拉起；10 秒内连崩指数退避（1→2→4…封顶 5 分钟），
连续 50 次仍崩则放弃，避免崩溃风暴刷屏。

### 6. 控制台安全
Web 面板默认开启登录鉴权，首次启动生成随机密码（仅日志打印一次），
面板绑到 `0.0.0.0` 却未开鉴权时程序拒绝启动，防止带密钥接口裸奔公网。

## 快速开始

```bash
cp config.example.yaml config.yaml   # 填入你的模型 API Key
pip install -r requirements.txt
python main.py
```

QQ 网关需自行部署 OneBot v11 实现（NapCat / go-cqhttp / LLOneBot），
在 WebUI 中配置正向 WebSocket `:3001`。

> 完整功能文档见原仓库 README（本仓库 README 为精简开源版）。
> 真实密钥与运行时数据已从公开仓库中排除，仅保留 `config.example.yaml` 模板。

## 技术栈

Python 3.11 · SQLite · OpenAI 兼容协议 / Ollama · OneBot v11 (NapCat) · FastAPI 风格单页控制台 · PowerShell 守护
