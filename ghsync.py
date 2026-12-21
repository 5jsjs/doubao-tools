#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ghsync —— 把本地 Markdown 目录增量同步到 GitHub 仓库（默认推到 _posts）。

只依赖 git 命令行，不需要装 SDK。核心逻辑：
  本地 md 与缓存工作副本里的文件逐字节比较 → 只提交真正变化的文件 → 推送失败自动 rebase 重试。

用法
----
    # 首次：把 tools/ 下的 md 同步到 5jsjs/my-aipages 的 _posts
    export GITHUB_TOKEN=ghp_xxx          # 有 repo 写权限的 PAT
    python3 ghsync.py --repo 5jsjs/my-aipages --source ./_posts --dest _posts

    python3 ghsync.py --repo 5jsjs/my-aipages --source ./_posts --dry-run
    python3 ghsync.py --repo 5jsjs/my-aipages --source ./_posts --watch 60
    python3 ghsync.py --remote git@github.com:5jsjs/my-aipages.git --source ./_posts

配置也可以写进 .ghsync.toml（放在当前目录或 ~/.config/ghsync.toml）：

    repo = "5jsjs/my-aipages"
    branch = "main"
    source = "./_posts"
    dest = "_posts"
    workdir = "~/.cache/ghsync/my-aipages"

鉴权顺序：--token > 环境变量 GITHUB_TOKEN / GH_TOKEN > 已有 git 凭据（含 SSH）。
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

STATE_NAME = ".ghsync-state.json"
DEFAULT_GIT_NAME = "ghsync bot"
DEFAULT_GIT_EMAIL = "ghsync@users.noreply.github.com"


# ----------------------------------------------------------------------------
# 基础
# ----------------------------------------------------------------------------
def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def mask(text: str) -> str:
    """日志里别把 token 打出来。"""
    return re.sub(r"(https://)[^@/]+(:[^@/]*)?@", r"\1***@", text)


def run_git(args: list[str], cwd: Path | None = None, check: bool = True,
            capture: bool = True) -> subprocess.CompletedProcess:
    cmd = ["git"] + args
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")  # 不要卡在交互式密码输入
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=capture,
                          text=True, env=env)
    if check and proc.returncode != 0:
        raise RuntimeError("git %s 失败：%s" % (" ".join(args[:3]),
                                                mask((proc.stderr or proc.stdout).strip())))
    return proc


def load_config(path: Path | None) -> dict:
    candidates = [path] if path else [Path(".ghsync.toml"),
                                     Path.home() / ".config" / "ghsync.toml"]
    for c in candidates:
        if c and c.exists():
            try:
                import tomllib
                with c.open("rb") as f:
                    cfg = tomllib.load(f)
                log("读取配置：%s" % c)
                return cfg
            except Exception as e:  # noqa: BLE001
                log("配置解析失败（%s）：%s" % (c, e))
    return {}


def repo_url(repo: str, token: str | None) -> str:
    if repo.startswith(("http://", "https://", "git@", "ssh://", "file://", "/")):
        return repo
    if not re.fullmatch(r"[\w.\-]+/[\w.\-]+", repo):
        raise SystemExit("--repo 需要 owner/name 或完整地址，收到：%s" % repo)
    if token:
        return "https://x-access-token:%s@github.com/%s.git" % (token, repo)
    return "https://github.com/%s.git" % repo


def collect_sources(src: Path, patterns: list[str]) -> dict[str, Path]:
    """返回 {仓库内相对路径: 本地文件}。"""
    if not src.exists():
        raise SystemExit("源目录不存在：%s" % src)
    if src.is_file():
        return {src.name: src}
    out: dict[str, Path] = {}
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if any(fnmatch.fnmatch(p.name, pat) for pat in patterns):
            out[str(rel).replace(os.sep, "/")] = p
    return out


# ----------------------------------------------------------------------------
# 工作副本
# ----------------------------------------------------------------------------
def ensure_workcopy(url: str, branch: str, workdir: Path) -> Path:
    """准备一个可用的仓库工作副本。"""
    if (workdir / ".git").exists():
        run_git(["remote", "set-url", "origin", url], cwd=workdir, check=False)
        run_git(["fetch", "origin", "--prune"], cwd=workdir, check=False)
        has_branch = run_git(["rev-parse", "--verify", branch], cwd=workdir,
                             check=False).returncode == 0
        if has_branch:
            run_git(["checkout", branch], cwd=workdir, check=False)
            run_git(["pull", "--rebase", "--autostash", "origin", branch],
                    cwd=workdir, check=False)
        else:
            remote_has = run_git(["rev-parse", "--verify", "origin/%s" % branch],
                                 cwd=workdir, check=False).returncode == 0
            if remote_has:
                run_git(["checkout", "-B", branch, "origin/%s" % branch], cwd=workdir)
            else:
                run_git(["checkout", "-B", branch], cwd=workdir)
        return workdir

    workdir.parent.mkdir(parents=True, exist_ok=True)
    proc = run_git(["clone", "--no-single-branch", url, str(workdir)], check=False)
    if proc.returncode != 0:
        # 空仓库 clone 会返回 0 但提示 empty；真失败就手动 init
        err = mask((proc.stderr or "").strip())
        if "empty repository" not in err.lower():
            log("clone 失败，改为本地初始化：%s" % err)
        workdir.mkdir(parents=True, exist_ok=True)
        run_git(["init"], cwd=workdir)
        run_git(["remote", "add", "origin", url], cwd=workdir, check=False)
        run_git(["checkout", "-B", branch], cwd=workdir)
        return workdir

    run_git(["checkout", "-B", branch], cwd=workdir, check=False)
    return workdir


def ensure_identity(workdir: Path) -> None:
    if run_git(["config", "user.email"], cwd=workdir, check=False).stdout.strip():
        return
    run_git(["config", "user.name", DEFAULT_GIT_NAME], cwd=workdir, check=False)
    run_git(["config", "user.email", DEFAULT_GIT_EMAIL], cwd=workdir, check=False)


# ----------------------------------------------------------------------------
# 同步
# ----------------------------------------------------------------------------
def sync_once(args: argparse.Namespace, cfg: dict) -> int:
    src = Path(args.source).expanduser().resolve()
    dest = args.dest.strip("/")
    branch = args.branch
    token = args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    repo = args.repo or cfg.get("repo")
    if not repo and not args.remote:
        raise SystemExit("需要 --repo owner/name 或 --remote <git url>")
    url = args.remote or repo_url(repo, token)

    workdir = Path(args.workdir or cfg.get("workdir") or
                   (Path.home() / ".cache" / "ghsync" /
                    (repo or "repo").replace("/", "-"))).expanduser()

    files = collect_sources(src, args.include)
    if not files:
        log("源目录里没有匹配 %s 的文件，什么都没做。" % args.include)
        return 0
    if args.require_front_matter:
        bad = []
        for rel, p in files.items():
            head = p.read_text(encoding="utf-8", errors="ignore")[:400].lstrip()
            if not head.startswith("---"):
                bad.append(rel)
        if bad:
            log("这些文件缺少 Jekyll front matter，已跳过：%s" % ", ".join(bad))
            for b in bad:
                files.pop(b, None)
        if not files:
            return 0

    log("源：%s（%d 个文件）" % (src, len(files)))
    log("目标：%s @ %s → %s" % (mask(url), branch, dest or "/"))

    if args.dry_run:
        wd = workdir
        if not (wd / ".git").exists():
            log("注意：本地还没有工作副本缓存，下面的判断只反映本地差异，不代表远端状态。")
        for rel, p in files.items():
            target = wd / dest / rel
            state = "新增" if not target.exists() else (
                "修改" if target.read_bytes() != p.read_bytes() else "无变化")
            log("  [dry-run] %-4s %s" % (state, rel))
        return 0

    workdir = ensure_workcopy(url, branch, workdir)
    ensure_identity(workdir)

    # 状态文件放 .git 里，避免被 git add 带进仓库
    state_path = workdir / ".git" / STATE_NAME
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        state = {"files": [], "repo": repo, "branch": branch}

    dest_root = workdir / dest if dest else workdir
    dest_root.mkdir(parents=True, exist_ok=True)

    changed: list[str] = []
    for rel, p in files.items():
        target = dest_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        data = p.read_bytes()
        existed = target.exists()
        if existed and target.read_bytes() == data:
            continue
        target.write_bytes(data)
        changed.append(rel)
        log("  %s %s" % ("更新" if existed else "新增", rel))

    pruned: list[str] = []
    if args.prune:
        for rel in list(state.get("files", [])):
            if rel in files:
                continue
            target = dest_root / rel
            if target.exists():
                target.unlink()
                pruned.append(rel)
                log("  删除 %s（本地已没有）" % rel)

    if not changed and not pruned:
        log("没有变化，跳过提交。")
        state["files"] = sorted(files)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0

    run_git(["add", "-A"], cwd=workdir)
    msg = args.message or "sync posts: %s（%d 个文件）" % (
        dt.datetime.now().strftime("%Y-%m-%d %H:%M"), len(changed) + len(pruned))
    run_git(["-c", "user.name=%s" % (args.author or DEFAULT_GIT_NAME),
             "-c", "user.email=%s" % (args.email or DEFAULT_GIT_EMAIL),
             "commit", "-m", msg], cwd=workdir)

    pushed = False
    for attempt in range(1, 4):
        proc = run_git(["push", "origin", branch], cwd=workdir, check=False)
        if proc.returncode == 0:
            pushed = True
            break
        err = mask((proc.stderr or proc.stdout).strip())
        log("push 第 %d 次失败：%s" % (attempt, err.splitlines()[-1] if err else "未知错误"))
        if any(k in err for k in ("rejected", "non-fast-forward", "fetch first",
                                  "Updates were rejected")):
            run_git(["fetch", "origin", branch], cwd=workdir, check=False)
            run_git(["pull", "--rebase", "--autostash", "origin", branch],
                    cwd=workdir, check=False)
            continue
        break

    if not pushed:
        log("推送失败。改动已提交在本地工作副本 %s，修好网络或权限后重跑即可。" % workdir)
        return 1

    state["files"] = sorted(files)
    state["repo"] = repo
    state["branch"] = branch
    state["last_sync"] = dt.datetime.now().isoformat(timespec="seconds")
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    sha = run_git(["rev-parse", "--short", "HEAD"], cwd=workdir, check=False).stdout.strip()
    log("已推送 %d 个改动（%s）到 %s/%s" % (len(changed) + len(pruned), sha, repo or url, branch))
    if changed:
        for rel in changed:
            print("%s/%s/%s" % (repo or "", dest, rel))
    return 0


def fingerprint(src: Path, patterns: list[str]) -> str:
    h = hashlib.sha1()
    for rel, p in collect_sources(src, patterns).items():
        st = p.stat()
        h.update(("%s:%d:%d" % (rel, st.st_size, int(st.st_mtime))).encode())
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="把本地 Markdown 增量同步到 GitHub 仓库。")
    p.add_argument("--repo", help="owner/name，例如 5jsjs/my-aipages")
    p.add_argument("--remote", help="完整 git 地址（SSH/HTTPS/file:// 都行），优先于 --repo")
    p.add_argument("--source", default="./_posts", help="本地 md 目录，默认 ./_posts")
    p.add_argument("--dest", default="_posts", help="仓库内目标目录，默认 _posts")
    p.add_argument("--branch", default="main", help="分支，默认 main")
    p.add_argument("--include", nargs="*", default=["*.md", "*.markdown"],
                   help="包含的文件模式，默认 *.md *.markdown")
    p.add_argument("--workdir", help="工作副本缓存目录，默认 ~/.cache/ghsync/<repo>")
    p.add_argument("--token", help="GitHub PAT；也可用环境变量 GITHUB_TOKEN")
    p.add_argument("--message", "-m", help="提交信息，默认带时间戳")
    p.add_argument("--author", help="提交者名字")
    p.add_argument("--email", help="提交者邮箱")
    p.add_argument("--config", help="配置文件路径（默认 ./.ghsync.toml）")
    p.add_argument("--prune", action="store_true", help="本地删掉的文件也从仓库删掉")
    p.add_argument("--require-front-matter", action="store_true",
                   help="没有 Jekyll front matter 的 md 不同步")
    p.add_argument("--dry-run", action="store_true", help="只列差异，不写不推")
    p.add_argument("--watch", type=int, metavar="秒", help="常驻模式，文件变化后自动同步")
    args = p.parse_args(argv)

    cfg = load_config(Path(args.config) if args.config else None)
    for key in ("repo", "branch", "source", "dest", "workdir"):
        if cfg.get(key) and getattr(args, key, None) in (None, "", "./_posts", "_posts", "main"):
            if key in ("source", "dest", "branch") and getattr(args, key) not in (None, ""):
                continue
            setattr(args, key, cfg[key])

    if args.watch:
        src = Path(args.source).expanduser()
        last = fingerprint(src, args.include)
        log("watch 模式：每 %d 秒检查一次 %s（Ctrl-C 退出）" % (args.watch, src))
        try:
            sync_once(args, cfg)
            while True:
                time.sleep(max(5, args.watch))
                cur = fingerprint(src, args.include)
                if cur != last:
                    last = cur
                    log("检测到变化，开始同步")
                    sync_once(args, cfg)
        except KeyboardInterrupt:
            log("已退出 watch。")
            return 0
    return sync_once(args, cfg)


if __name__ == "__main__":
    sys.exit(main())
