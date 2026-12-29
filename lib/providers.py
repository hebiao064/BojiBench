"""向各家模型发请求。每种接口只管两件事：怎么拼请求，怎么读回答。

所有模型收到的说明、状态和回答格式完全一样，都来自 App 自己的 CloudPrompt。
加一家新厂商：接口和下面某一种一样时，只在 models.json 里加几行；不一样时在 TYPES 里加一项。
"""
import http.client, json, os, re, socket, ssl, subprocess, tempfile, threading, time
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


# ---- 2.0 用的会员通道：三家条件尽量一样 ----
# 同一条提问（GrokCLI.body 的拼法），自带说明都换成下面这一句，都不强制格式、不给工具、不联网、不带记忆和插件，都在空目录里只跑一轮。
PLAIN_SYSTEM = "按用户消息里的要求回答。"


class PlanCLI:
    """会员命令行的共同部分。子类只管：怎么拼命令、怎么读输出、怎么查用量。"""
    ENV = {}

    @classmethod
    def body(cls, model, effort, p, schema):
        return {"model": model, "effort": effort, "system": PLAIN_SYSTEM, "prompt": GrokCLI.body(model, effort, p, schema)["prompt"], "flags": cls.FLAGS}

    @staticmethod
    def env(effort):
        return {}

    @staticmethod
    def lines(out):
        rows = []
        for line in out.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
        return [r for r in rows if isinstance(r, dict)]


class CodexPlan(PlanCLI):
    """codex exec。去不掉的：约 2460 token 的工具定义，和 ~/.codex/AGENTS.md（登录信息在同一个目录，不能换目录）。"""
    OFF = ("shell_tool unified_exec unified_exec_tty apps plugins remote_plugin hooks browser_use browser_use_external in_app_browser computer_use image_generation multi_agent goals tool_suggest view_image "
           "sleep_tool skill_mcp_dependency_install model_catalog_in_context model_catalog_lookup workspace_dependencies mentions_v2").split()
    FLAGS = ["--json", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules", "-s", "read-only", "--web-search", "disabled", "--no-read-memories",
             *(x for k in ("project_doc_max_bytes=0", "include_permissions_instructions=false", "include_environment_context=false", "include_apps_instructions=false",
                           "include_collaboration_mode_instructions=false", "skills.include_instructions=false", "agents.enabled=false", 'forced_login_method="chatgpt"') for x in ("-c", k)),
             *(x for f in OFF for x in ("--disable", f))]

    @staticmethod
    def command(body, system_file):
        return ["exec", *body["flags"], "-m", body["model"], "-c", "model_reasoning_effort=" + json.dumps(body["effort"]), "-c", "model_instructions_file=" + json.dumps(system_file), "-"]

    @classmethod
    def read(cls, out):
        rows = cls.lines(out)
        items = [r["item"] for r in rows if r.get("type") == "item.completed"]
        done = next((r["usage"] for r in rows if r.get("type") == "turn.completed"), None)
        text = [i["text"] for i in items if i.get("type") == "agent_message"]
        if not done or not text:
            why = " ".join(json.dumps(r.get("error") or r.get("message") or "") for r in rows if r.get("type") in ("error", "turn.failed"))
            return {"error": why or "没有回答"}
        cached = done.get("cached_input_tokens", 0)
        usage = {"input": done["input_tokens"] - cached - done.get("cache_write_input_tokens", 0), "cache_read": cached, "cache_write": done.get("cache_write_input_tokens", 0), "output": done["output_tokens"], "thinking": done.get("reasoning_output_tokens", 0)}
        return {"text": text[-1], "usage": usage, "status": "ok", "extra_steps": sorted({i.get("type") for i in items} - {"agent_message", "reasoning"})}

    @staticmethod
    def plan(run, popen):
        """用 codex 自带的本机协议问登录方式和用量，不碰登录凭据"""
        p = popen("app-server", "--forced-login-method", "chatgpt")
        try:
            def call(i, method, params):
                p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
                p.stdin.flush()
                for line in p.stdout:
                    r = json.loads(line)
                    if r.get("id") == i:
                        return r["result"]
            call(1, "initialize", {"clientInfo": {"name": "command-bench", "version": "2"}})
            account, r = call(2, "account/read", {})["account"] or {}, call(3, "account/rateLimits/read", {})
        finally:
            p.kill()
            p.wait()
        now = r["rateLimits"]
        windows = {w["windowDurationMins"]: w for w in (now.get("primary"), now.get("secondary")) if w}
        week, short = windows.get(10080), next((w for m, w in windows.items() if m and m < 10080), None)
        blocked = r.get("ordinaryUsageAllowed") is False or now.get("rateLimitReachedType") or now.get("spendControlReached")
        return {"member": account.get("type") == "chatgpt", "week": week["usedPercent"], "week_id": str(week["resetsAt"] // 86400), "short": short and short["usedPercent"],
                "credits": float((now.get("credits") or {}).get("balance") or 0), "extra": "会员包含的额度不能用了" if blocked else None}


class ClaudePlan(PlanCLI):
    """claude -p。去不掉的：约 630 token。"""
    ENV = {"DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    FLAGS = ["-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence", "--max-turns", "1", "--safe-mode", "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands", "--no-chrome", "--tools", ""]

    @staticmethod
    def env(effort):
        return {"MAX_THINKING_TOKENS": "0"} if effort == "off" else {}

    @staticmethod
    def command(body, system_file):
        return [*body["flags"], "--model", body["model"], *([] if body["effort"] == "off" else ["--effort", body["effort"]]), "--system-prompt", body["system"]]

    @classmethod
    def read(cls, out):
        rows = cls.lines(out)
        start, end = next((r for r in rows if r.get("type") == "system" and r.get("subtype") == "init"), {}), next((r for r in rows if r.get("type") == "result"), {})
        limits = [r["rate_limit_info"] for r in rows if r.get("type") == "rate_limit_event"]
        if start.get("apiKeySource") not in (None, "none"):
            raise Refused("这次没走会员登录，停下")
        if any(i.get("isUsingOverage") for i in limits):
            raise Refused("开始用额外付费了，停下")
        if not end or end.get("is_error"):
            return {"error": str(end.get("result") or end.get("subtype") or "没有回答")}
        u = end["usage"]
        usage = {"input": u["input_tokens"], "cache_read": u.get("cache_read_input_tokens") or 0, "cache_write": u.get("cache_creation_input_tokens") or 0, "output": u["output_tokens"], "thinking": (u.get("output_tokens_details") or {}).get("thinking_tokens", 0)}
        return {"text": end.get("result") or "", "usage": usage, "status": "ok" if end.get("stop_reason") == "end_turn" else str(end.get("stop_reason")), "served": sorted(end.get("modelUsage") or {}), "extra_steps": start.get("tools") or []}

    @staticmethod
    def plan(run, popen):
        login = json.loads(run("auth", "status", "--json").stdout)
        text = json.loads(run("-p", "/usage", "--output-format", "json", "--safe-mode", "--no-session-persistence").stdout)["result"]
        week = re.search(r"Current week \(all models\): ([\d.]+)% used.*?resets (\w+ \d+)", text)
        short = re.search(r"Current session: ([\d.]+)% used", text)
        own = {name: float(used) for name, used in re.findall(r"Current week \(([^)]+)\): ([\d.]+)% used", text) if name != "all models"}  # 有的型号另有一条周额度，比如 Fable
        return {"member": login.get("authMethod") == "claude.ai" and bool(login.get("subscriptionType")) and "using your subscription" in text, "week": float(week.group(1)), "week_id": week.group(2),
                "short": float(short.group(1)) if short else None, "credits": None, "extra": None, "own": own}


class GrokPlan(PlanCLI):
    """grok。去不掉的：约 7000 token，自定义 agent 能去掉更多，但它的后台服务不支持。"""
    ENV, FLAGS = {**GrokCLI.ENV, "GROK_MANAGED_MCPS_ENABLED": "false"}, GrokCLI.FLAGS

    @staticmethod
    def command(body, system_file):
        return ["--prompt-file", "/dev/stdin", "-m", body["model"], "--reasoning-effort", body["effort"], "--system-prompt-file", system_file, *body["flags"]]

    @classmethod
    def read(cls, out):
        try:
            r = json.loads(out)
        except ValueError:
            return {"error": "没有回答"}
        if r.get("is_error") or r.get("type") != "result":
            return {"error": str(r.get("message") or r.get("result") or "没有回答")}
        text, usage, status = GrokCLI.read(r)
        return {"text": text, "usage": {**usage, "thinking": (r.get("usage") or {}).get("reasoning_tokens", 0)}, "status": status, "served": sorted(r.get("modelUsage") or {}), "extra_steps": []}

    @staticmethod
    def plan(run, popen):
        u = json.loads(run("usage", "--json").stdout)
        paid = (u.get("payAsYouGo") or {}).get("usedCents", 0)
        return {"member": "usedPercent" in u, "week": u["usedPercent"], "week_id": str(u.get("resetsAt") or u.get("periodEnd") or "")[:10], "short": None, "credits": None, "extra": "出现了按量付费" if paid else None}


TYPES = {"openai-responses": OpenAIResponses, "anthropic-messages": AnthropicMessages, "openai-chat": OpenAIChat, "grok-cli": GrokCLI, "codex-plan": CodexPlan, "claude-plan": ClaudePlan, "grok-plan": GrokPlan}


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


class PlanClient:
    """2.0 的会员通道。只用会员包含的额度：每 10 句查一次登录方式和用量，超过限额或出现额外付费就停。"""
    SAVED = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "build/plan-usage.json")
    busy = threading.Lock()

    def __init__(self, provider):
        self.kind, self.provider, self.limits = TYPES[provider["type"]], provider, provider["limits"]
        self.path, self.lock, self.count, self.over = os.path.expanduser(provider["command"]), threading.Lock(), 0, None
        self.turn, self.running = threading.Condition(), 0
        if not os.path.exists(self.path):
            raise KeyMissing("没装 " + provider["command"])
        # 环境变量只留这几个，OPENAI_API_KEY、ANTHROPIC_API_KEY、XAI_API_KEY 之类的都带不进去。USER 是 Claude 找登录信息要用的
        self.env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME") if k in os.environ}
        self.env.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", LANG="en_US.UTF-8", TERM="dumb", **self.kind.ENV)
        self.cwd = os.path.join(tempfile.gettempdir(), "command-bench-empty")
        os.makedirs(self.cwd, exist_ok=True)
        if os.listdir(self.cwd):
            raise Refused("用来跑的目录不是空的：" + self.cwd)
        self.system = os.path.join(tempfile.gettempdir(), "command-bench-system.txt")
        with open(self.system, "w", encoding="utf-8") as f:
            f.write(PLAIN_SYSTEM)
        self.check()

    def _run(self, *args, text="", env={}):
        return subprocess.run([self.path, *args], input=text, capture_output=True, text=True, env={**self.env, **env}, cwd=self.cwd, timeout=240)

    def _popen(self, *args):
        return subprocess.Popen([self.path, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=self.env, cwd=self.cwd)

    def _start(self, now):
        """这一周第一次用时的用量。别的 agent 用掉的也算在里面，所以只会早停，不会晚停"""
        with PlanClient.busy:
            saved = {}
            if os.path.exists(self.SAVED):
                with open(self.SAVED) as f:
                    saved = json.load(f)
            name = self.provider["type"]
            if saved.get(name, {}).get("week_id") != now["week_id"]:
                saved[name] = {"week_id": now["week_id"], "week": now["week"], "credits": now["credits"], "own": now.get("own", {})}
                os.makedirs(os.path.dirname(self.SAVED), exist_ok=True)
                with open(self.SAVED, "w") as f:
                    json.dump(saved, f)
            return saved[name]

    def check(self):
        while True:
            try:
                now = self.kind.plan(self._run, self._popen)
            except (ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
                raise Refused("查不到会员用量，先不跑")
            start = self._start(now)
            if not now["member"]:
                raise Refused("现在登录的不是会员，停下")
            if now["extra"]:
                raise Refused(now["extra"] + "，停下")
            if now["credits"] is not None and now["credits"] < start["credits"]:
                raise Refused("开始扣额外的点数了，停下")
            if now["week"] - start["week"] >= self.limits["week_points"]:
                raise Refused("本周额度从 %g%% 用到 %g%%，到了 %g 个百分点的上限，停下" % (start["week"], now["week"], self.limits["week_points"]))
            if now["week"] >= self.limits["week_stop"]:
                raise Refused("本周额度已经用了 %g%%，快到头了，停下" % now["week"])
            for name, used in now.get("own", {}).items():  # 单独的额度用完也会开始扣超额，一样管；没记过开始时的用量就从 0 算，只会早停
                if used - start.get("own", {}).get(name, 0) >= self.limits["week_points"] or used >= self.limits["week_stop"]:
                    raise Refused("%s 单独的本周额度用到 %g%%，停下" % (name, used))
            self.used = now
            with PlanClient.busy, open(self.SAVED.replace("usage", "now-" + self.provider["type"]), "w") as f:
                json.dump({**now, "start": start, "time": time.time()}, f)  # 看进度用
            if now["short"] is None or now["short"] < self.limits["short_percent"]:
                return now
            print("  5 小时额度用到 %g%%，等重置再继续" % now["short"], flush=True)
            time.sleep(300)

    def ask(self, *job):
        """电脑负载超过 100 时，同时最多 2 句，别的程序也要用电脑"""
        with self.turn:
            while self.running >= 2 and os.getloadavg()[0] > 100:
                self.turn.wait(10)
            self.running += 1
        try:
            return self._ask(*job)
        finally:
            with self.turn:
                self.running -= 1
                self.turn.notify_all()

    def _ask(self, model, effort, prompt, schema, tries=5):
        with self.lock:
            if self.over:
                raise self.over
            self.count += 1
            if self.count % 10 == 0:
                try:
                    self.check()
                except Refused as e:
                    self.over = e
                    raise
        body, retries = self.kind.body(model, effort, prompt, schema), []
        for n in range(tries):
            start = time.monotonic()
            try:
                r = self.kind.read(self._run(*self.kind.command(body, self.system), text=body["prompt"], env=self.kind.env(effort)).stdout)
            except subprocess.TimeoutExpired:
                r = {"error": "timeout"}
            if "error" not in r:
                return {**r, "seconds": round(time.monotonic() - start, 3), "retries": retries}
            if re.search(r"(?i)usage limit|hit your .*limit|out of .*(credits|usage)|not logged in|log ?in|unauthorized|not supported", r["error"]):
                raise Refused(re.sub(r"\S+@\S+", "<邮箱>", r["error"])[:200])  # 额度到头、没登录、型号不能用，重试也没用
            retries.append("timeout" if r["error"] == "timeout" else "cli")
            time.sleep(min(60, 5 * 2 ** n))
        return {"text": None, "retries": retries}


def client(provider):
    kind = TYPES[provider["type"]]
    return (PlanClient if issubclass(kind, PlanCLI) else CLIClient if kind is GrokCLI else Client)(provider)
