
import ast, json, re, sys
names = set(json.load(open(sys.argv[1]))); lim = float(sys.argv[2])
def num(n):
    if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)): return float(n.value)
    if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub): return -num(n.operand)
    if isinstance(n, ast.BinOp):
        a, b = num(n.left), num(n.right)
        return {ast.Add: a+b, ast.Sub: a-b, ast.Mult: a*b, ast.Div: a/b if b else 0}[type(n.op)]
    raise ValueError
res = {}
for f in sys.argv[3:]:
    tag = f.rsplit("vals-",1)[1][:-6]
    for line in open(f):
        i, ln, orig, expl = json.loads(line); base = re.sub(r"\[.*$", "", i, flags=re.S)
        if base not in names or "<" not in expl: continue
        try:
            c = ast.parse(expl, mode="eval").body
            if not isinstance(c, ast.Compare) or len(c.ops) != 1: continue
            a, b = num(c.left), num(c.comparators[0])
        except Exception: continue
        if a <= 0: continue
        k = (base.replace("tests/",""), ln, orig[:80]); d = res.setdefault(k, {})
        if tag not in d or b/a < d[tag][0]: d[tag] = (b/a, a, b)
for k, d in res.items():
    m = min(d.values()); print("VAL", json.dumps([f"{k[0]}:{k[1]}", round(m[0], 2), float(f"{m[1]:.4g}"), float(f"{m[2]:.4g}"), k[2]]))
