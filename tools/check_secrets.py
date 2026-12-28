#!/usr/bin/env python3
"""推送前检查：要提交的文件和全部 git 历史里有没有密钥、个人信息、服务器地址。
  python3 tools/check_secrets.py
真实的 key 只在内存里拿来比对。只说在哪个文件找到了哪一类，不显示内容。"""
import getpass, json, os, re, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import providers

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
git = lambda *a: subprocess.run(["git", "-C", ROOT, *a], capture_output=True).stdout
exact = {}
for name, p in json.load(open(os.path.join(ROOT, "models.json")))["providers"].items():
    if "key" not in p:
        continue  # 走会员命令行的没有 key，也不去读它的登录凭据
    try:
        exact["%s 的 key" % name] = providers.read_key(p["key"]).encode()
    except providers.KeyMissing:
        print("本机没有 %s 的 key，没法拿原文比对" % name)
    # 同一个 .env 里别的值也拿来比对
    env = os.path.expanduser(p["key"].get("dotenv", ""))
    if env and os.path.exists(env):
        for line in open(env, encoding="utf-8"):
            k, _, v = line.strip().partition("=")
            v = v.strip().strip("'\"")
            if v and not k.startswith("#") and len(v) >= 8 and v not in ("production", "development"):
                exact[".env 里的 " + k.replace("export ", "").strip()] = v.encode()
RULES = {
    "像密钥的字符串": rb"sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{10,}|AKIA[0-9A-Z]{16}|xox[abpr]-[0-9A-Za-z]{8,}|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "邮箱": rb"[A-Za-z0-9._%+-]+@(?<!noreply@)(?!users\.noreply\.github\.com|anthropic\.com)[A-Za-z0-9-]+\.(?:com|net|org|cn|io|me|dev)\b",
    "IP 地址": rb"(?<![\d.])(?!127\.0\.0\.1|0\.0\.0\.0)(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])",
    "服务器地址": rb"[a-z0-9-]+\.(?:azurewebsites\.net|cloudapp\.azure\.com|azurecontainerapps\.io|azure\.com|database\.windows\.net)",
    "本机用户目录": b"/Users/" + re.escape(getpass.getuser().encode()),
}


def check(where, data):
    found = [name for name, v in exact.items() if v in data] + [name for name, r in RULES.items() if re.search(r, data)]
    for name in found:
        print("!! %s：%s" % (where, name))
    return len(found)


bad = files = 0
for f in git("ls-files", "-co", "--exclude-standard", "-z").decode().split("\0"):
    path = os.path.join(ROOT, f)
    if f and os.path.isfile(path):
        files += 1
        bad += check(f, open(path, "rb").read())
objects = [l.split(" ", 1) for l in git("rev-list", "--objects", "--all").decode().splitlines()]
for o in objects:
    kind = git("cat-file", "-t", o[0]).decode().strip()
    if kind in ("blob", "commit", "tag"):
        bad += check("历史 %s %s" % (o[0][:8], o[1] if len(o) > 1 else kind), git("cat-file", kind, o[0]))
names = [f for f in git("ls-files", "-co", "--exclude-standard").decode().split() if re.search(r"(^|/)\.env|\.(pem|key|p8|p12)$", f)]
bad += len(names)
for n in names:
    print("!! 不该提交的文件：" + n)
print("查了 %d 个文件、%d 个历史对象，拿 %d 个真实值比对过：%s" % (files, len(objects), len(exact), "没有发现" if not bad else "发现 %d 处" % bad))
sys.exit(bad > 0)
