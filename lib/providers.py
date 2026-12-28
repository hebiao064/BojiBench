"""向各家模型发请求。每种接口只管两件事：怎么拼请求，怎么读回答。

所有模型收到的说明、状态和回答格式完全一样，都来自 App 自己的 CloudPrompt。
加一家新厂商：接口和下面某一种一样时，只在 models.json 里加几行；不一样时在 TYPES 里加一项。
"""
import http.client, json, os, socket, ssl, subprocess, tempfile, threading, time
from urllib.parse import urlsplit

MAX_TOKENS = 4000


class KeyMissing(Exception):
    pass


class Refused(Exception):
    """重试也没用的错误：key 不对、没余额、请求写错"""


def read_key(source):
    """依次找环境变量、钥匙串、.env。只放在内存里，不打印也不保存。"""
    value = os.environ.get(source["env"], "").strip()
    if not value and source.get("keychain"):
        p = subprocess.run(["security", "find-generic-password", "-s", source["keychain"], "-w"], capture_output=True, text=True)
        value = p.stdout.strip() if p.returncode == 0 else ""
    if not value and source.get("dotenv") and os.path.exists(os.path.expanduser(source["dotenv"])):
        for line in open(os.path.expanduser(source["dotenv"]), encoding="utf-8"):
            name, _, rest = line.strip().partition("=")
            if name.replace("export ", "").strip() == source["env"]:
                value = rest.strip().strip("'\"")
    if not value:
        raise KeyMissing("没找到 key：请设置环境变量 %s，或存进钥匙串（服务名 %s）" % (source["env"], source.get("keychain")))
    return value


class OpenAIResponses:
    @staticmethod
    def headers(key):
        return {"Authorization": "Bearer " + key}

    @staticmethod
    def body(model, effort, p, schema):
        return {"model": model, "store": False, "max_output_tokens": MAX_TOKENS, "reasoning": {"effort": effort},
                "input": [{"role": "developer", "content": [{"type": "input_text", "text": p["system"], "prompt_cache_breakpoint": {"mode": "explicit"}}]},
                          {"role": "user", "content": p["user"]}],
                "prompt_cache_options": {"mode": "explicit"},
                "text": {"format": {"type": "json_schema", "name": "actions", "strict": True, "schema": schema}}}

    @staticmethod
    def read(r):
        u = r.get("usage") or {}
        d = u.get("input_tokens_details") or {}
        cached, wrote = d.get("cached_tokens", 0), d.get("cache_write_tokens", 0)
        usage = {"input": u.get("input_tokens", 0) - cached - wrote, "cache_read": cached, "cache_write": wrote, "output": u.get("output_tokens", 0)}
        parts = [c for item in r.get("output", []) if item.get("type") == "message" for c in item.get("content", [])]
        refused = any(c.get("type") == "refusal" for c in parts)
        text = "".join(c.get("text", "") for c in parts if c.get("type") == "output_text")
        done = r.get("status") == "completed" and not refused
        return text, usage, "ok" if done else "refusal" if refused else str((r.get("incomplete_details") or {}).get("reason") or r.get("status"))


class AnthropicMessages:
    @staticmethod
    def headers(key):
        return {"x-api-key": key, "anthropic-version": "2026-10-21"}

    @staticmethod
    def body(model, effort, p, schema):
        out = {"model": model, "max_tokens": MAX_TOKENS,
               "system": [{"type": "text", "text": p["system"], "cache_control": {"type": "ephemeral"}}],
               "messages": [{"role": "user", "content": p["user"]}],
               "output_config": {"effort": "low" if effort == "off" else effort, "format": {"type": "json_schema", "schema": schema}}}
        if effort == "off":
            out["thinking"] = {"type": "disabled"}
        return out

    # 半价的批量接口：不急着要结果时用。测不了用时，回答和实时接口来自同一个模型。
    batch_path, batch_discount = "/v1/messages/batches", 0.5

    @staticmethod
    def read(r):
        u = r.get("usage") or {}
        usage = {"input": u.get("input_tokens", 0), "cache_read": u.get("cache_read_input_tokens") or 0, "cache_write": u.get("cache_creation_input_tokens") or 0, "output": u.get("output_tokens", 0)}
        text = "".join(c.get("text", "") for c in r.get("content", []) if c.get("type") == "text")
        return text, usage, "ok" if r.get("stop_reason") == "end_turn" else str(r.get("stop_reason"))


class OpenAIChat:
    """很多厂商都兼容的老接口"""
    headers = OpenAIResponses.headers

    @staticmethod
    def body(model, effort, p, schema):
        out = {"model": model, "max_completion_tokens": MAX_TOKENS,
               "messages": [{"role": "system", "content": p["system"]}, {"role": "user", "content": p["user"]}],
               "response_format": {"type": "json_schema", "json_schema": {"name": "actions", "strict": True, "schema": schema}}}
        if effort and effort != "default":
            out["reasoning_effort"] = effort
        return out

    @staticmethod
    def read(r):
        u = r.get("usage") or {}
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
        choice = (r.get("choices") or [{}])[0]
        usage = {"input": u.get("prompt_tokens", 0) - cached, "cache_read": cached, "cache_write": 0, "output": u.get("completion_tokens", 0)}
        return choice.get("message", {}).get("content") or "", usage, "ok" if choice.get("finish_reason") == "stop" else str(choice.get("finish_reason"))


class GrokCLI:
    """用会员登录的 grok 命令行，没有接口 key 时才用。和别家条件不同：
    不能强制格式，只能在提问里要求；前面还有命令行自带的说明，去不掉。"""
    ASK_JSON = "回答要求：只回一个 JSON 对象，符合下面的 JSON Schema。不要写别的字，不要用代码块。"
    # 不要工具、记忆、subagent、联网和计划，只跑一轮
    FLAGS = ["--output-format", "json", "--max-turns", "1", "--no-memory", "--no-plan", "--no-subagents", "--disable-web-search", "--verbatim", "--disallowed-tools",
             "run_terminal_cmd,read_file,grep,list_dir,search_replace,write,Delete,web_search,web_fetch,task,Agent,TodoWrite,Glob,Shell,Await,Execute,StrReplace,EditNotebook,ReadLints,SwitchMode,"
             "AskQuestion,CreatePlan,CallMcpTool,GetMcpTools,FetchMcpResource,ListMcpResources,GenerateImage,GenerateVideo,CreateGoal,UpdateGoal,XSearch,SendFeedback"]
    # 只对这次运行生效：不带上这台电脑里别的工具的规则、技能、hooks 和 MCP
    ENV = {**{"GROK_%s_%s_ENABLED" % (v, k): "false" for v in ("CLAUDE", "CURSOR") for k in ("AGENTS", "HOOKS", "MCPS", "RULES", "SKILLS")}, "GROK_DISABLE_AUTOUPDATER": "1", "GROK_MEMORY": "0"}

    @staticmethod
    def body(model, effort, p, schema):
        text = "%s\n\n%s\n%s\n\n%s" % (p["system"], GrokCLI.ASK_JSON, json.dumps(schema, ensure_ascii=False), p["user"])
        return {"model": model, "effort": effort, "prompt": text, "flags": GrokCLI.FLAGS}

    @staticmethod
    def read(r):
        u = r.get("usage") or {}
        usage = {"input": u.get("input_tokens", 0), "cache_read": u.get("cache_read_input_tokens") or 0, "cache_write": u.get("cache_creation_input_tokens") or 0, "output": u.get("output_tokens", 0)}
        return r.get("text") or "", usage, "ok" if r.get("stopReason") == "end_turn" else str(r.get("stopReason"))


TYPES = {"openai-responses": OpenAIResponses, "anthropic-messages": AnthropicMessages, "openai-chat": OpenAIChat, "grok-cli": GrokCLI}


def fits(value, schema):
    """回答合不合结构要求。官方接口强制了格式，本来就都合；命令行的不一定。"""
    kind = schema.get("type")
    if "enum" in schema and value not in schema["enum"]:
        return False
    if kind == "object":
        have, props = isinstance(value, dict), schema.get("properties", {})
        return have and set(schema.get("required", [])) <= set(value) and (schema.get("additionalProperties", True) or set(value) <= set(props)) and all(fits(v, props[k]) for k, v in value.items() if k in props)
    if kind == "array":
        return isinstance(value, list) and all(fits(v, schema.get("items", {})) for v in value)
    if kind in ("integer", "number"):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and (kind == "number" or value == int(value))
    return {"string": str, "boolean": bool}.get(kind, object) and isinstance(value, {"string": str, "boolean": bool}.get(kind, object))


def cost(usage, price):
    a, b, c, d = price
    return (usage["input"] * a + usage["cache_read"] * b + usage["cache_write"] * c + usage["output"] * d) / 1e6


class Client:
    """每个线程一条长连接，和手机上连着说几句话时一样"""

    def __init__(self, provider):
        self.kind = TYPES[provider["type"]]
        self.url = urlsplit(provider["url"])
        self._key = read_key(provider["key"])
        self.local = threading.local()

    def _connection(self, fresh=False):
        if fresh or not getattr(self.local, "c", None):
            make = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
            extra = {"context": ssl.create_default_context()} if self.url.scheme == "https" else {}
            self.local.c = make(self.url.netloc, timeout=90, **extra)
            self.local.c.connect()
        return self.local.c

    def _call(self, method, path, body=None):
        """批量接口用的普通请求"""
        for n in range(6):
            try:
                c = self._connection(fresh=True)
                c.request(method, path, json.dumps(body, ensure_ascii=False).encode() if body else None, {"Content-Type": "application/json", **self.kind.headers(self._key)})
                r = c.getresponse()
                data = r.read()
            except (OSError, http.client.HTTPException):
                time.sleep(2 ** n)
                continue
            if r.status == 200:
                return data.decode()
            if r.status != 429 and r.status < 500:
                raise Refused("HTTP %d" % r.status)
            time.sleep(2 ** (n + 1))
        raise Refused("批量接口一直没连上")

    def start_batch(self, model, effort, jobs, schema):
        """jobs: {编号: 题面}。返回批次号，可以隔一会儿再来取。"""
        rows = [{"custom_id": i, "params": self.kind.body(model, effort, p, schema)} for i, p in jobs.items()]
        return json.loads(self._call("POST", self.kind.batch_path, {"requests": rows}))["id"]

    def batch_results(self, batch):
        """做完了返回 {编号: 回答}，没做完返回 None"""
        path = self.kind.batch_path + "/" + batch
        if json.loads(self._call("GET", path))["processing_status"] != "ended":
            return None
        out = {}
        for line in self._call("GET", path + "/results").splitlines():
            r = json.loads(line)
            if r["result"]["type"] == "succeeded":  # 出错和过期的不收钱，下次再补
                text, usage, status = self.kind.read(r["result"]["message"])
                out[r["custom_id"]] = {"text": text, "usage": usage, "status": status}
        return out

    def ask(self, model, effort, prompt, schema, tries=5):
        """返回回答；一直没连上时 text 是 None。retries 里是中途失败的原因，不算答错。"""
        body, retries = json.dumps(self.kind.body(model, effort, prompt, schema), ensure_ascii=False).encode(), []
        for n in range(tries):
            try:
                c = self._connection(fresh=n > 0)
                start = time.monotonic()
                c.request("POST", self.url.path, body, {"Content-Type": "application/json", **self.kind.headers(self._key)})
                r = c.getresponse()
                data = r.read()
                seconds = time.monotonic() - start
            except (OSError, http.client.HTTPException) as e:
                self.local.c = None
                retries.append("timeout" if isinstance(e, socket.timeout) else "network")
                time.sleep(min(20, 2 ** n))
                continue
            if r.status == 200:
                text, usage, status = self.kind.read(json.loads(data))
                return {"text": text, "usage": usage, "status": status, "seconds": round(seconds, 3), "retries": retries}
            if r.status in (408, 409, 429) or r.status >= 500:
                if b"insufficient_quota" in data or b"credit balance" in data:
                    raise Refused("账号没有余额了")
                retries.append("HTTP %d" % r.status)
                time.sleep(min(30, float(r.getheader("retry-after") or 0) or 2 ** (n + 1)))
                continue
            try:
                e = json.loads(data).get("error", {})
                why = "%s %s" % (e.get("type") or e.get("code"), (e.get("message") or "")[:300])
            except ValueError:
                why = ""
            # 有的厂商会在报错里带上 key 的一部分
            raise Refused("HTTP %d %s" % (r.status, why if r.status not in (401, 403) else "key 不能用或没有权限"))
        return {"text": None, "retries": retries}


class CLIClient:
    """调用本机已经登录的命令行。只用会员包含的额度：到了上限，或者出现按量付费，就停。"""

    def __init__(self, provider):
        self.kind, self.limit, self.lock, self.count = TYPES[provider["type"]], provider["plan_percent_limit"], threading.Lock(), 0
        self.path = os.path.expanduser(provider["command"])
        if not os.path.exists(self.path):
            raise KeyMissing("没装 " + provider["command"])
        self.env = {"HOME": os.path.expanduser("~"), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8", "TERM": "dumb", **self.kind.ENV}
        self.cwd = os.path.join(tempfile.gettempdir(), "command-bench-empty")  # 空目录，不会带上项目里的东西
        os.makedirs(self.cwd, exist_ok=True)
        self.check()

    def _run(self, *args, text=None):
        return subprocess.run([self.path, *args], input=text, capture_output=True, text=True, env=self.env, cwd=self.cwd, timeout=240)

    def check(self):
        try:
            u = json.loads(self._run("usage", "--json").stdout)
            used, paid = u["usedPercent"], (u.get("payAsYouGo") or {}).get("usedCents", 0)
        except (ValueError, KeyError, subprocess.TimeoutExpired):
            raise Refused("查不到会员额度用了多少，先不跑")
        if paid:
            raise Refused("出现了按量付费，停下")
        if used >= self.limit:
            raise Refused("会员额度用到 %.1f%%，上限 %g%%，停下" % (used, self.limit))
        self.used = used
        return used

    def ask(self, model, effort, prompt, schema, tries=5):
        with self.lock:  # 每 10 句查一次额度
            self.count += 1
            if self.count % 10 == 0:
                self.check()
        body, retries = self.kind.body(model, effort, prompt, schema), []
        for n in range(tries):
            start = time.monotonic()
            with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8") as f:
                f.write(body["prompt"])
                f.flush()
                try:
                    out = self._run("--prompt-file", f.name, "-m", model, "--reasoning-effort", effort, *body["flags"])
                    r = json.loads(out.stdout)
                except subprocess.TimeoutExpired:
                    retries.append("timeout")
                    continue
                except ValueError:
                    r = {"is_error": True}
            if not r.get("is_error") and r.get("type") == "result":
                text, usage, status = self.kind.read(r)
                return {"text": text, "usage": usage, "status": status, "seconds": round(time.monotonic() - start, 3), "retries": retries, "served": sorted(r.get("modelUsage") or {})}
            retries.append("cli")  # 没连上、限流；和官方接口一样最多试 5 次，等得更久
            time.sleep(min(60, 5 * 2 ** n))
        return {"text": None, "retries": retries}


def client(provider):
    return (CLIClient if TYPES[provider["type"]] is GrokCLI else Client)(provider)
