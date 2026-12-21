# 豆包对话 → GitHub Pages 两个小工具

| 工具 | 作用 | 依赖 |
|---|---|---|
| `doubao2md.py` | 批量把 `www.doubao.com/thread/xxx` 分享链接抓成 Markdown（带 Jekyll front matter） | `requests`、`beautifulsoup4`、`markdownify`、`websocket-client` |
| `ghsync.py` | 把本地 md 目录增量同步进 GitHub 仓库的 `_posts`，只提交真正变化的文件 | 只需 `git` 命令行 |

装依赖：

```bash
pip install requests beautifulsoup4 markdownify websocket-client
```

---

## 一、doubao2md.py —— 链接批量转 Markdown

```bash
# links.txt 一行一个链接，可以带 # 注释
python3 doubao2md.py links.txt --out ./_posts
```

输出示例（`_posts/2026-12-21-物体中心指向球心可视化方法.md`）：

```markdown
---
layout: post
title: "物体中心指向球心可视化方法"
date: 2026-12-21
categories: [对话整理]
source: "https://www.doubao.com/thread/x5qxc0qGO8W4yoaK0"
---

> 来源：<https://www.doubao.com/thread/x5qxc0qGO8W4yoaK0>

## 问题
…
## 回答
…
```

### 三种后端

分享页是客户端渲染的 SPA，`curl` 只能拿到空壳，所以有三种进去的路子：

| 模式 | 怎么用 | 适用 |
|---|---|---|
| `cdp`（默认） | 连本机浏览器的调试端口，脚本自己导航、等渲染、抽 DOM | 批量，最省事 |
| `html` | 解析浏览器「另存为」保存下来的 HTML | 离线、网络受限 |
| `text` | 解析纯文本粘贴文件（`你：` / `豆包：` 分轮） | 兜底 |

```bash
python3 doubao2md.py --mode html 保存页1.html 保存页2.html --out ./_posts
python3 doubao2md.py --mode text 粘贴.txt --out ./_posts
```

### cdp 模式：调试端口怎么来

Chrome 136 之后默认 profile 禁止远程调试，必须用独立 profile：

```bash
# macOS
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --remote-debugging-port=9222 --user-data-dir="$HOME/.cache/doubao2md/profile"

# Windows (PowerShell)
& "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="$env:USERPROFILE\.cache\doubao2md\profile"

# Linux
chromium --remote-debugging-port=9222 --user-data-dir="$HOME/.cache/doubao2md/profile"
```

或者干脆让脚本自己起：

```bash
python3 doubao2md.py links.txt --launch --out ./_posts
```

> 公开分享页无需登录即可抓；只有「仅自己可见」或需要权限的链接才要在那个浏览器里登录一次。

### 常见参数

| 参数 | 说明 |
|---|---|
| `--out` | 输出目录，默认 `./_posts` |
| `--front-matter jekyll\|none` | 是否生成 Jekyll 头，默认生成 |
| `--date` | 强制日期，默认取页面上的日期，取不到用今天 |
| `--categories` / `--tags` | 分类与标签，如 `--tags 可视化 数学` |
| `--force` | 抓过的链接也重新抓（默认按 URL 去重跳过） |
| `--dry-run` | 只打印计划 |
| `--selector` | 豆包改版后消息节点选择器变了，用它覆盖，不用改代码 |
| `--port` / `--host` | 调试端口，默认 `127.0.0.1:9222` |

### 抓取时做的清洗

分享页里公式是 KaTeX 拼出来的字形，直接取文本会变成 `C=(cx,cy,cz)`。工具会读公式节点的 `copy-text` 属性把原始 TeX 还回 `\(\boldsymbol C=(c_x,c_y,c_z)\)`；同时会去掉「复制 / 和豆包继续聊 / AI 生成可能有误」这类界面文字，把代码块角标（python、js）转成围栏语言，把塞在 `<li>` 里的段落拆出来。

---

## 二、ghsync.py —— 本地 md 同步到 GitHub

```bash
export GITHUB_TOKEN=ghp_xxx          # 需要 repo 写权限的 PAT
python3 ghsync.py --repo 5jsjs/my-aipages --source ./_posts --dest _posts
```

做的事：

1. 缓存一个工作副本到 `~/.cache/ghsync/5jsjs-my-aipages`，首次 clone、之后 `fetch + pull --rebase`；
2. 逐字节比较，只写入真正变化的文件；
3. `git add -A && commit`，没变化就不提交；
4. `git push`，遇到 non-fast-forward 自动 rebase 再试，最多 3 次。

### 常用参数

| 参数 | 说明 |
|---|---|
| `--repo` | `owner/name`，配合 `GITHUB_TOKEN` 走 HTTPS |
| `--remote` | 完整 git 地址，SSH 也行：`git@github.com:owner/repo.git` |
| `--source` / `--dest` | 本地目录 / 仓库内目录 |
| `--branch` | 默认 `main` |
| `--prune` | 本地删掉的文件也从仓库删除（只删工具自己同步过的） |
| `--require-front-matter` | 没有 `---` 头的 md 不同步 |
| `--dry-run` | 只列新增/修改，不动仓库 |
| `--watch 60` | 常驻，文件变化后自动同步 |
| `--message` | 自定义提交信息 |

### 配置文件

`./.ghsync.toml` 或者 `~/.config/ghsync.toml`：

```toml
repo = "5jsjs/my-aipages"
branch = "main"
source = "./_posts"
dest = "_posts"
```

有了配置文件，命令可以短到：

```bash
python3 ghsync.py
```

### 定时同步

```bash
# 每小时同步一次
0 * * * * cd /path/to/tools && /usr/bin/python3 ghsync.py --repo 5jsjs/my-aipages >> /tmp/ghsync.log 2>&1
```

---

## 三、一条命令串起来

`daily.sh`（按需改路径和仓库）：

```bash
python3 doubao2md.py links.txt --out ./_posts || exit 1
python3 ghsync.py --repo 5jsjs/my-aipages --source ./_posts --dest _posts
```

---

## 安全与限制

- **token 不要写进脚本或提交进仓库**，用环境变量或 `gh auth login` 的凭据助手；日志里出现 `https://x-access-token:***@` 是工具做了打码。
- 抓取结果依赖豆包分享页的 DOM 结构；改版后如果正文为空，用 `--selector` 指定新的消息容器，或先用 `--mode html` 兜底。
- 工具只读公开分享页，不处理私密对话、不绕过登录、不模拟账号操作。
- 已实测：真实分享链接 → md（公式、代码块、列表、多轮问答均正确）；本地裸仓库 → 推送 / 增量 / 删除 / 远端领先 / watch 全部通过。
