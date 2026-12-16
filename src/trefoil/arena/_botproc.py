"""The process one submitted bot runs in. Standalone on purpose: it imports nothing from
Trefoil, is started with ``python -I -S`` and talks JSON lines on its standard streams.

    argv: BOT_FILE MEMORY_MB ALLOWED_MODULES(comma separated)
    in :  {"hello": seed}      -> out: {"ready": true} | {"error": text} | {"unlimited": why}
    in :  {"view": {...}}      -> out: {"action": value} | {"error": text}
    either answer may be {"over_memory": true}: the bot's code went over its memory limit

MEMORY_MB is the limit this process sets on itself (RLIMIT_AS) before the bot's code runs. If
it cannot, it answers the hello with "unlimited" and never runs that code. 0 means the parent
has set the limit already: on Windows this process runs in a job object (winjob.py).

The bot's code sees a short list of builtins and may import only the allowed modules. That,
the memory limit and the parent's clock keep an honest bot inside the rules; they are a guard
rail, not a security boundary (docs/ARENA.md)."""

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
    """Limit this process's address space. Returns "" when the limit is set, else why not."""
    try:
        import resource
    except ImportError:
        return "this Python has no resource module"
    try:
        limit = megabytes * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (ValueError, OSError) as exc:
        return "setrlimit(RLIMIT_AS) failed: " + str(exc)
    return ""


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
    unlimited = _limit_memory(megabytes) if megabytes else ""
    over_memory = json.dumps({"over_memory": True}) + "\n"  # made now: it must not need memory later
    not_json = json.dumps({"error": "the answer is not JSON"}) + "\n"
    choose = None
    for line in sys.stdin:
        try:
            message = json.loads(line)
            if "hello" in message and unlimited:
                reply = {"unlimited": unlimited}  # no limit, so the bot's code is not run at all
            elif "hello" in message:
                random.seed(message["hello"])
                exec(compile(source, "bot.py", "exec"), scope)
                choose = scope.get("choose")
                reply = {"ready": True} if callable(choose) else {"error": "no choose(view)"}
            else:
                reply = {"action": choose(message["view"])}
        except MemoryError:  # over the limit: the parent stops the bot
            reply = None
        except BaseException as exc:  # the bot's failure is an answer, never this process's end
            reply = {"error": (type(exc).__name__ + ": " + str(exc))[:200]}
        try:
            text = over_memory if reply is None else json.dumps(reply) + "\n"
        except MemoryError:
            text = over_memory
        except (TypeError, ValueError):
            text = not_json
        out.write(text)
        out.flush()


if __name__ == "__main__":
    main()
