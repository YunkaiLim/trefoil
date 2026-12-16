"""The process one submitted bot runs in. Standalone on purpose: it imports nothing from
Trefoil, is started with ``python -I -S`` and talks JSON lines on its standard streams.

    argv: BOT_FILE MEMORY_MB ALLOWED_MODULES(comma separated)
    in :  {"hello": seed}      -> out: {"ready": true} | {"error": text}
    in :  {"view": {...}}      -> out: {"action": value} | {"error": text}

The bot's code sees a short list of builtins and may import only the allowed modules. That,
the memory limit (where the platform has one) and the parent's clock keep an honest bot
inside the rules; they are a guard rail, not a security boundary (docs/ARENA.md)."""

import builtins
import json
import sys

SAFE_BUILTINS = (
    "abs", "all", "any", "bool", "callable", "chr", "classmethod", "dict", "divmod", "enumerate", "filter", "float",
    "frozenset", "hash", "int", "isinstance", "issubclass", "iter", "len", "list", "map", "max", "min", "next",
    "object", "ord", "pow", "print", "property", "range", "repr", "reversed", "round", "set", "slice", "sorted",
    "staticmethod", "str", "sum", "super", "tuple", "type", "zip",
    "ArithmeticError", "AssertionError", "AttributeError", "Exception", "IndexError", "KeyError", "LookupError",
    "NotImplementedError", "OverflowError", "RuntimeError", "StopIteration", "TypeError", "ValueError",
    "ZeroDivisionError", "__build_class__",
)
BLOCKED_MODULES = ("socket", "_socket", "ssl", "_ssl", "subprocess", "_posixsubprocess", "ctypes", "_ctypes", "asyncio")


def _limit_memory(megabytes):
    try:
        import resource
    except ImportError:  # Windows has no such limit; the parent says so in its records
        return False
    try:
        limit = megabytes * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (ValueError, OSError):
        return False
    return True


def main():
    path, megabytes, allowed = sys.argv[1], int(sys.argv[2]), frozenset(filter(None, sys.argv[3].split(",")))
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    out = sys.stdout
    sys.stdout = sys.stderr  # a bot's prints must not reach the protocol stream
    for name in allowed:
        __import__(name)
    import random

    for name in BLOCKED_MODULES:
        sys.modules[name] = None
    real_import = builtins.__import__

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level or name.split(".")[0] not in allowed:
            raise ImportError("a bot may not import " + name)
        return real_import(name, globals, locals, fromlist, level)

    safe = {name: getattr(builtins, name) for name in SAFE_BUILTINS}
    safe["__import__"] = guarded_import
    scope = {"__builtins__": safe, "__name__": "bot"}
    limited = _limit_memory(megabytes)
    choose = None
    for line in sys.stdin:
        try:
            message = json.loads(line)
            if "hello" in message:
                random.seed(message["hello"])
                exec(compile(source, "bot.py", "exec"), scope)
                choose = scope.get("choose")
                reply = {"ready": True, "memory_limited": limited} if callable(choose) else {"error": "no choose(view)"}
            else:
                reply = {"action": choose(message["view"])}
        except BaseException as exc:  # the bot's failure is an answer, never this process's end
            reply = {"error": (type(exc).__name__ + ": " + str(exc))[:200]}
        try:
            text = json.dumps(reply)
        except (TypeError, ValueError):
            text = json.dumps({"error": "the answer is not JSON"})
        out.write(text + "\n")
        out.flush()


if __name__ == "__main__":
    main()
