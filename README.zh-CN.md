# carryover

把 Claude 工作区搬到新账号或新电脑：Claude Code 会话、Cowork 任务、Projects、定时任务和记忆。只读源数据，不拷任何凭证。

[English](https://github.com/lizhuojunx86/carryover/blob/main/README.md)

## 为什么做这个

2026 年 10 月我停用了一个 Claude 账号，在同一台 Mac 上换新账号接着干。我在应用里没找到 Cowork 本地 Projects、项目记忆、定时任务的导出功能，只能去翻磁盘上的文件，一项一项重建。翻完才知道三件事：

1. 项目指令、每个项目的记忆、62 份定时任务提示词都在本地文件里，应用界面里找不到入口。
2. 新建的定时任务读不到旧提示词，因为 Cowork 把 `~/Documents/Claude` 当成自己的目录，会话进不去。
3. 迁移做到一半，Claude Code 启动了一次，顺手删掉了我 13 份会话记录。它默认删除 30 天前的本地记录（`cleanupPeriodDays`），我从没改过这个设置。

carryover 就是那天写的脚本整理出来的版本。

## 怎么用

需要 Python 3.9 以上，只用标准库。

```
pipx install carryover
# 或者装 main 分支上还没发布的版本
pipx install git+https://github.com/lizhuojunx86/carryover

carryover scan                        # 盘点和预警，不写任何文件
carryover export ~/carryover-archive  # 生成归档
carryover disk                        # Cowork 虚拟机会话盘满没满（见下文）
```

不安装也能跑：`PYTHONPATH=src python3 -m carryover scan`。

归档目录从 `INDEX.md` 看起：

- `claude-code/`：按项目文件夹整理的精简会话记录（只留你的提问和 Claude 的回答）、项目记忆、全局 CLAUDE.md 和个人技能
- `cowork/<账号>-<组织>/`：全部任务的精简记录和产出文件；每个 Project 一份 `RESTORE.md`（名称、文件夹、指令、记忆、第一条任务的提示词）；`scheduled-tasks/TASKS.md` 列出每个定时任务的计划、文件夹、最近运行和全部提示词
- `manifest.json`：写了哪些文件、来源在哪，跳过了哪些文件、为什么跳过

## Cowork 磁盘满了

Cowork 在一台小 Linux 虚拟机里跑任务，虚拟机的 `/sessions` 盘是一个 10 GB 的镜像文件，每个任务都在上面留一个文件夹，没人清。我的 Mac 上攒了 960 个，`df` 显示 9.8 GB 用掉 9.3 GB、剩 0，应用一直提醒 Cowork 文件夹满了。真满了以后，任务会报 `ENOSPC`（No space left on device）。任务记录和产出文件不在这块盘上，在 Mac 这边的 `local-agent-mode-sessions` 里。
完整经过写在 [dev.to](https://dev.to/lizhuojunx86/claude-coworks-vm-disk-filled-up-with-960-old-task-folders-i-moved-it-aside-instead-of-wiping-it-3a9p)（英文）。

```
carryover disk                                   # 看满了没有，不写任何文件
carryover disk rotate --dry-run                  # 先看 rotate 会做什么
carryover disk rotate --quit-claude --relaunch   # 在「终端」里跑：退出 Claude，挪走镜像，再打开
carryover disk launchd > ~/Library/LaunchAgents/io.github.carryover.cowork-disk-rotate.plist
```

`rotate` 把镜像挪到 `~/Backups/claude-cowork-sessiondata/<时间>/`，旁边放一份怎么挪回去的说明，Claude 下次启动 Cowork 时自己建一块新盘。它不删任何东西：超过 `--keep`（默认 3 份）的旧备份只列出来，你确认不要了再自己删。虚拟机还开着镜像、备份目录在 Claude 应用目录里或在另一块盘上（那就变成拷 10 GB）、它自己就跑在 Claude 里面（退出 Claude 会把它也停掉），这几种情况一律拒绝。

LaunchAgent 每晚 01:37、02:13、02:49 各看一次，只在 01:30–03:15 之间动手，而且要满足：离上次轮换满 30 天或镜像满了 95%，最近 20 分钟没有 Cowork 会话在写盘。

先手工做过一遍，记两条：

- macOS 26 以后这个镜像是 ASIF 稀疏文件（开头是 `shdw`），不是裸的 ext4 镜像。GitHub issue 里流传的 `truncate -s 30G` 对它没用，虚拟机看到的容量写在文件头里。carryover 就是读这个文件头来算占用的。
- 在 Claude 里面的 shell 跑 `pgrep Claude` 什么也找不到：macOS 的 `pgrep` 默认跳过自己的祖先进程，要加 `-a`。从 Cowork 任务里判断「Claude 开着没有」的脚本都会踩这个坑。

Windows 上 `carryover disk` 能找到 `sessiondata.vhdx`，但看不出满没满；`rotate` 要你先自己退出 Claude。这条路径没测过。

在新账号里重建一个 Project，照 `RESTORE.md` 粘贴四次：名称、文件夹、指令，再把第一条任务的提示词发给 Claude，让它读旧记忆、对照文件夹现状核一遍，只把仍然成立的写进新记忆。

## 安全

- 只读：`carryover disk rotate` 是唯一的例外，它只挪一个文件（虚拟机会话盘），别的不碰。源文件只以读方式打开；输出目录不能在任何源目录里面；输出目录非空时拒绝写入（除非加 `--force`）。
- 会话元数据里还有系统提示词、连接器配置（含服务器 URL）、授权状态。carryover 只读其中 12 个指定字段，其余一概不碰。
- 像凭证的文件一律不拷：`.env*`、`*.pem`、`*.key`、`id_rsa`、`credentials.json`、Cookie 库等；`~/.claude.json` 从不打开；`~/.claude/settings.json` 只读 `cleanupPeriodDays` 和顶层键名，不拷贝。
- carryover 自己写出的文本（会话记录、记忆、指令、提示词）会遮盖常见密钥格式：Anthropic、OpenAI、GitHub、AWS、Slack、Google、Stripe 的 key，JWT，私钥块，Bearer token，`password=` 这类赋值。遮盖只是兜底，分享前自己再看一遍。
- 产出文件原样拷贝，不做遮盖。

## 搬不走的

登录状态和连接器授权、插件，以及只在云端的东西：claude.ai 的 Project 文档、聊天记录、云端定时任务和它们的运行日志。这些要趁旧账号还能登录时用官方数据导出。

## 状态

v0.2.0。在 macOS（Python 3.9、3.13）和 Linux 上测过；`disk rotate` 在一台 Mac（macOS 27，Claude 桌面版 19.x）上实际跑过，Windows 路径写了但没测。Cowork 的目录结构是截至 2026 年 10 月桌面版的实际情况，不是公开格式，以后可能变。

与 Anthropic 无关。MIT 许可。
