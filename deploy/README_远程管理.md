# 远程管理：用 ngrok 把云服务器变成可 ssh/scp 访问

目标：在云服务器上跑一次初始化，之后从本机（WorkBuddy 环境）就能 `ssh`/`scp`
直接操作服务器上的 `大肥鱼`，改完代码一键推上去，不用再手动搬文件。

## 原理
云服务器默认只开了 RDP(3389) 和 Web 控制台(15036)，没开可被脚本化访问的 22。
用 **ngrok 内网穿透** 在服务器上把本机 SSH(22) 反穿透到公网：
服务器主动连 ngrok 中继（出方向，必放行）→ ngrok 给你一个公网 `tcp://地址:端口`
→ 你/WorkBuddy 从本机 `ssh 地址 -p 端口` 就等于直连服务器 22。

> ngrok 装在【云服务器】上，不是本机。本机的 ngrok.exe 只是样本，要拷过去。

## 一次性准备（在服务器上，只需做一次）

1. 你本机已有 ngrok（`C:\Users\24979\Desktop\ngrok-v3-stable-windows-amd64\...\`），
   把 **`ngrok.exe`** 和 **`ngrok.yml`**（含你的 authtoken）拷到服务器的 `大肥鱼\deploy\` 目录。
   - 也可以只拷 `ngrok.exe`，然后用本目录的 `ngrok_server.yml` 模板，
     把 authtoken 换成你 ngrok.yml 里的那个（第 7 行）。
2. 服务器上**以管理员**打开 PowerShell，进入 `deploy` 目录，运行：
   ```powershell
   Set-ExecutionPolicy Bypass -Scope Process
   .\setup_remote.ps1
   ```
   脚本会：确认/安装 OpenSSH → 开密码登录+放行端口 → 下载 nssm →
   把 ngrok 注册成开机自启服务 → 启动 sshd 和 ngrok。

3. 查看 ngrok 分配的公网地址（`tcp://地址:端口`）：
   - 登录 ngrok.com → Endpoints / Status 看 Forwarding 地址；
   - 或临时在服务器跑 `.\ngrok.exe start --all --config=.\ngrok_server.yml` 看屏幕输出。
4. **把 `tcp://地址:端口` 发给 WorkBuddy**，并确认 SSH 登录密码（即 administrator 的 Windows 密码）。

## 之后怎么用
- WorkBuddy 直接从本机 `scp` 把 `E:\大肥鱼` 的改动推到服务器，例如：
  ```bash
  scp -P <端口> -r E:/大肥鱼/big_fish administrator@<地址>:/path/大肥鱼/
  ```
- 服务器重启后 ngrok + sshd 自动拉起，通道一直在线。
- 想临时手动进服务器：`ssh administrator@<地址> -p <端口>`。

## 安全提醒
- 把 SSH 暴露到公网 = 全世界可撞密码，**务必用强密码**；条件允许改用密钥登录。
- ngrok 免费版 TCP 隧道每次重连会换 `地址:端口`（SSH 用变动地址略烦），
  可在 ngrok 后台买固定 TCP 地址；或仅用 ngrok 做初次打通，
  之后在云控制台(15036)直接放行入站 22，就可彻底不用 ngrok。
- authtoken 等同账号凭证，不要外泄；本文件仅存于你本地/服务器。
