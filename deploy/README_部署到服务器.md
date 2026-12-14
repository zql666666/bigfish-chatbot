# 大肥鱼 部署到 Windows 服务器（RDP）

> 适用场景：把本地 `E:\大肥鱼` 搬到一台 Windows Server（2012R2/2016/2019/2022），
> 让机器人 24 小时运行，QQ 网关（NapCat）和机器人在同一台机器上。

---

## 一、你需要知道的 3 件事

1. **登录方式 = 远程桌面（RDP）**，不是 SSH。
   - RDP 地址：`111.170.14.40:15036`（云厂商 NAT 映射），用户 `administrator`
   - 密码：**不写进文档/git**，找你自己的云主机凭据记录
   - 云厂商 Web 控制台在另一个端口（15650），控制台密码与系统密码是两套
2. **项目 2.7GB，绝大部分是 `napcat/`（Windows 版 QQ 网关）**，机器人代码本身只有约 30MB。
   整目录原样复制最稳，端口/配置和你本地保持一致。
3. **唯一需要你本人动手的是扫 QQ 登录二维码**（NapCat 那步），脚本替不了你。

---

## 二、步骤

### 1. 进入服务器
- 打开云控制台（`111.170.14.40:15036`），用 RDP 远程桌面连进去
  （用户 `administrator`，密码见你自己的凭据记录；端口 15036）。
- RDP 连接时**勾选"本地资源 → 磁盘映射"**，这样服务器上能看到你本机 `E:` 盘，
  直接把 `E:\大肥鱼` 拖到服务器的 `C:\bigfish` 即可（约 2.7GB，一次性拷贝）。

### 2. 跑一键部署脚本
在服务器上**以管理员身份**打开 PowerShell，执行：

```powershell
cd C:\bigfish\deploy
Set-ExecutionPolicy Bypass -Scope Process
.\deploy_server.ps1 -Server
```

脚本会自动完成：
- 安装 Python 3.11（若未装）+ 建虚拟环境 `venv`
- `pip install -r requirements.txt`
- 下载 nssm，把机器人注册成 Windows 服务 `bigfish`（崩溃自启 + 开机自启）
- 把 NapCat 也注册成 Windows 服务 `bigfish-napcat`（看门狗：掉线自动拉起、二维码过期刷新、开机自启）
- 启动这两个服务

### 3. 扫码登录 QQ（仅需首次，且必须你本人操作）
- 在服务器上打开 `C:\bigfish\napcat\扫码登录.png`，**用手机 QQ 扫这个二维码**登录你的机器人账号。
- 若图片没出现，进 RDP 桌面双击 `C:\bigfish\napcat\扫码助手.bat` 也会弹出二维码。
- 登录成功后，NapCat 会记住登录态，**之后服务器重启会继承登录、无需再扫**。机器人自动连接 `ws://127.0.0.1:3001` 开始 24h 工作。

### 4. 验证
```powershell
# 看机器人日志
type C:\bigfish\logs\bigfish.out.log

# 服务状态
nssm status bigfish
```

---

## 三、日常运维

| 操作 | 命令 |
|------|------|
| 停止机器人 | `nssm stop bigfish` |
| 启动机器人 | `nssm start bigfish` |
| 重启机器人 | `nssm restart bigfish` |
| 停止 NapCat 网关 | `nssm stop bigfish-napcat` |
| 启动 NapCat 网关 | `nssm start bigfish-napcat` |
| 重启 NapCat 网关 | `nssm restart bigfish-napcat` |
| 卸载服务 | `nssm remove bigfish confirm` / `nssm remove bigfish-napcat confirm` |
| 看机器人日志 | `type C:\bigfish\logs\bigfish.out.log` |
| 看网关日志 | `type C:\bigfish\logs\napcat.out.log` |

> **关于 24 小时运行**：机器人（`bigfish`）和 QQ 网关守护（`bigfish-napcat`）现在都是
> Windows 服务，且设了「开机自启 + 崩溃自启」。只要云电脑不关机，两者都会一直运行，
> 跟 RDP 是否连接、你是否注销桌面**都没有关系**。若云电脑被重启，两个服务会自动起来，
> NapCat 会沿用上次扫码的登录态自动重连（无需重新扫码，除非登录态过期）。

---

## 四、模型

`config.yaml` 里 `models.active: gemma-4` 指向外网 `https://models.hunnu.edu.cn/v1`，
服务器需能访问外网。若想换本地模型，在服务器装 Ollama 并改 `config.yaml` 的
`api_base: http://localhost:11434/v1` 即可（本项目自带 Ollama 配置示例）。

---

## 五、只传机器人代码、不传 2.7GB NapCat？（可选）

如果你嫌 2.7GB 拷贝慢，也可以只把除 `napcat/` 外的文件传到服务器，
然后在服务器上单独装 NapCat（官方 OneKey / 安装包），并确保其 OneBot
WebSocket 监听 `127.0.0.1:3001`。`deploy_server.ps1` 在未找到
`napcat\启动NapCat.bat` 时会提示你手动启动 NapCat。
