"""调用 build/engine：App 自己的代码出题面、执行回答。相同的执行只做一次。"""
import json, os, subprocess, threading
from concurrent.futures import ThreadPoolExecutor
from .questions import ROOT, fingerprint, read, sha

# 场景里的时间都是北京时间
ENV = dict(os.environ, TZ="Asia/Shanghai")
PATH = os.path.join(ROOT, "build/engine")
CACHE = os.path.join(ROOT, "build/cache")
# 编译和执行都占 CPU，别把电脑占满
WORKERS = 5


def built():
    if not os.path.exists(PATH):
        raise SystemExit("还没编译，先运行：./engine/build.sh")
    s = os.stat(PATH)
    return "%d-%d" % (s.st_size, int(s.st_mtime))


def app_version():
    """跑的是哪一份 App 代码：提交号加上还没合并的文件"""
    config = json.loads(read("config.json"))["app"]
    files = sorted(os.path.relpath(os.path.join(d, f), ROOT) for d, _, fs in os.walk(os.path.join(ROOT, config["overlay"] or "-")) for f in fs if f.endswith(".swift"))
    return config["commit"][:7] + ("+" + sha(*files) if files else "")


def call(args, jobs, workers=WORKERS):
    """把任务分成几份同时执行，按 id 返回"""
    if not jobs:
        return {}
    built()
    size = max(1, -(-len(jobs) // workers))
    parts = [jobs[i:i + size] for i in range(0, len(jobs), size)]

    def one(part):
        text = "".join(json.dumps(j, ensure_ascii=False) + "\n" for j in part)
        p = subprocess.run([PATH, *args, "-appLanguage", "zh"], input=text, capture_output=True, text=True, env=ENV)
        rows = [json.loads(l) for l in p.stdout.splitlines() if l.startswith("{")]
        if p.returncode or len(rows) != len(part):
            raise RuntimeError("执行器出错（%d/%d）：%s" % (len(rows), len(part), p.stderr[-800:]))
        return rows
    with ThreadPoolExecutor(len(parts)) as pool:
        return {r["id"]: r for rows in pool.map(one, parts) for r in rows}


class Memo:
    """一个 jsonl 文件做的缓存，键里带上执行器的版本"""
    lock = threading.Lock()

    def __init__(self, name):
        os.makedirs(CACHE, exist_ok=True)
        self.path = os.path.join(CACHE, "%s-%s.jsonl" % (name, built()))
        self.data = {}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                        self.data[row["key"]] = row["value"]
                    except ValueError:
                        pass  # 上次写到一半被打断

    def save(self, rows):
        with self.lock, open(self.path, "a", encoding="utf-8") as f:
            for key, value in rows:
                self.data[key] = value
                f.write(json.dumps({"key": key, "value": value}, ensure_ascii=False) + "\n")


def prompts(questions, scenes):
    """每题发给云端模型的内容。plain 为真的题，App 用规则就办了，不联网。"""
    memo = Memo("prompt")
    keys = {q["id"]: fingerprint([scenes[q["scene"]], q["text"]]) for q in questions}
    todo = [q for q in questions if keys[q["id"]] not in memo.data]
    got = call(["prompt"], [{"id": q["id"], "scene": scenes[q["scene"]], "text": q["text"]} for q in todo])
    memo.save([(keys[i], {k: v for k, v in r.items() if k != "id"}) for i, r in got.items()])
    return {i: memo.data[k] for i, k in keys.items()}


def execute(jobs, scenes):
    """jobs: [(id, 场景名, 原话, 回答的 JSON 文字)]。回答只差空格的算同一个。"""
    memo, keys, todo = Memo("run"), {}, {}
    for i, scene, text, answer in jobs:
        try:
            same = json.loads(answer)
        except (TypeError, ValueError):
            same = answer
        keys[i] = fingerprint([scenes[scene], text, same])
        if keys[i] not in memo.data and keys[i] not in todo:
            todo[keys[i]] = {"id": keys[i], "scene": scenes[scene], "text": text, "answer": answer}
    got = call(["run"], list(todo.values()))
    memo.save([(k, {a: b for a, b in r.items() if a != "id"}) for k, r in got.items()])
    return {i: memo.data[k] for i, k in keys.items()}
