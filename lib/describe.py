"""把执行前后的变化写成人能看懂的话。复查标准答案、报告里的错题都用它。"""

KIND = {"normal": "", "warmup": "热身", "failure": "力竭", "drop": "递减"}


def num(x):
    return ("%.1f" % x).rstrip("0").rstrip(".")


def one(s):
    if s["sec"]:
        t = "%d秒" % s["sec"] + ("/%s米" % num(s["m"]) if s["m"] else "") + ("负重%s" % num(s["kg"]) if s["kg"] else "")
    else:
        t = (num(s["kg"]) if s["kg"] else "自重") + "×%d" % s["reps"]
    return t + (" RPE%s" % num(s["rpe"]) if s.get("rpe") else "") + KIND.get(s.get("kind"), "")


def rows(sets):
    """相同的几组合在一起"""
    out = []
    for s in sets:
        t = one(s)
        if out and out[-1][0] == t:
            out[-1][1] += 1
        else:
            out.append([t, 1])
    return "、".join(t + ("（%d 组）" % n if n > 1 else "") for t, n in out) or "空"


def changes(before, after):
    """列出每一处变化"""
    out = []
    a, b = before["entries"], after["entries"]
    old, new = {e["name"]: e for e in a}, {e["name"]: e for e in b}
    gone, come = [n for n in old if n not in new], [n for n in new if n not in old]
    if len(gone) == 1 and len(come) == 1 and [e["name"] for e in a].index(gone[0]) == [e["name"] for e in b].index(come[0]) and len(a) == len(b):
        out.append("今天：%s 换成 %s（%s）" % (gone[0], come[0], rows(new[come[0]]["sets"])))
    else:
        out += ["今天：去掉 " + n for n in gone]
        out += ["今天：加上 %s（%s）" % (n, ("已做 " if any(s["done"] for s in new[n]["sets"]) else "") + rows(new[n]["sets"])) for n in come]
    for n in old:
        if n not in new or old[n] == new[n]:
            continue
        x, y = old[n], new[n]
        if x["rest"] != y["rest"]:
            out.append("今天：%s 每组休息 %d → %d 秒" % (n, x["rest"], y["rest"]))
        dx, dy = [s for s in x["sets"] if s["done"]], [s for s in y["sets"] if s["done"]]
        if dx != dy:
            if len(dy) > len(dx) and dy[:len(dx)] == dx:
                out.append("今天：%s 记下 %s" % (n, rows(dy[len(dx):])))
            elif len(dy) < len(dx):
                out.append("今天：%s 已做的 %d 组变成 %d 组" % (n, len(dx), len(dy)))
            else:
                out.append("今天：%s 已做的 %s → %s" % (n, rows(dx), rows(dy)))
        px, py = [s for s in x["sets"] if not s["done"]], [s for s in y["sets"] if not s["done"]]
        if px != py:
            used = max(0, len(dy) - len(dx))
            if px[used:] != py:
                out.append("今天：%s 还没做的 %s → %s" % (n, rows(px), rows(py)))
    if [n for n in old if n in new] != [e["name"] for e in b if e["name"] in old]:
        out.append("今天：动作顺序变了")
    ra, rb = before["rest"], after["rest"]
    if rb != ra:
        out.append("休息：" + ("还剩 %s 秒" % ra if ra is not None else "没在休息") + " → " + ("还剩 %s 秒" % rb if rb is not None else "不休息"))
    seen, pa, pb = set(), before["plan"], after["plan"]
    for x, y in zip(pa, pb):
        if x["date"] == y["date"] and x["items"] == y["items"] and x["title"] == y["title"]:
            continue
        lines = []
        if x["date"] != y["date"]:
            lines.append("挪到 " + y["date"].split()[0])
        ox, oy = {i["name"]: i for i in x["items"]}, {i["name"]: i for i in y["items"]}
        g, c = [n for n in ox if n not in oy], [n for n in oy if n not in ox]
        if len(g) == len(c):
            lines += ["%s 换成 %s（%s）" % (p, q, rows(oy[q]["sets"])) for p, q in zip(g, c)]
        else:
            lines += ["去掉 " + n for n in g] + ["加上 %s（%s）" % (n, rows(oy[n]["sets"])) for n in c]
        lines += ["%s %s → %s" % (n, rows(ox[n]["sets"]), rows(oy[n]["sets"])) for n in ox if n in oy and ox[n] != oy[n]]
        for l in lines:
            t = "计划：%s %s %s" % (x["date"].split()[0], x["title"], l)
            if t not in seen:
                seen.add(t)
                out.append(t)
    return out
