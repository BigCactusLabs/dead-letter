
import json, os
OUT = os.environ["ASSERT_OUT"]
def pytest_assertion_pass(item, lineno, orig, expl):
    if "<" in orig:
        with open(OUT, "a") as f: f.write(json.dumps([item.nodeid, lineno, orig, expl.split("\n")[0][:300]]) + "\n")
