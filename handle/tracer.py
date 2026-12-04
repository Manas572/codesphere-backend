import ast
import builtins
import collections
import dis
import io
import itertools
import json
import os
import signal
import sys
import types

try:
    import resource
except ImportError:  
    resource = None


USER_FILENAME = "<user_code>"

DEFAULT_LIMITS = {
    "max_steps": 1000,
    "max_depth": 200,            
    "max_stdout": 64 * 1024,    
    "max_items": 50,            
    "max_str": 200,            
    "max_heap_objects": 200,     
    "max_trace_cells": 300_000, 
    "soft_timeout": 3.0,         
    "memory_mb": 256,
    "cpu_seconds": 5,
}
ALLOWED_MODULES = {"math", "random", "collections", "heapq", "bisect", "itertools", "functools"}

BLOCKED_MEMBERS = {
    "functools": {"singledispatch", "singledispatchmethod",   
                  "update_wrapper", "wraps"},                 
}

SAFE_DUNDERS = {
    "__init__", "__new__", "__str__", "__repr__", "__len__", "__iter__", "__next__",
    "__contains__", "__getitem__", "__setitem__", "__delitem__", "__call__", "__bool__",
    "__eq__", "__ne__", "__lt__", "__le__", "__gt__", "__ge__", "__hash__",
    "__add__", "__sub__", "__mul__", "__truediv__", "__floordiv__", "__mod__", "__pow__",
    "__neg__", "__pos__", "__abs__", "__radd__", "__rsub__", "__rmul__",
    "__iadd__", "__isub__", "__imul__", "__enter__", "__exit__",
    "__name__", "__doc__", "__post_init__",
}

BLOCKED_ATTRS = {
    "f_back", "f_globals", "f_builtins", "f_locals", "f_code", "f_trace",
    "gi_frame", "gi_code", "gi_yieldfrom", "gi_suspended",
    "cr_frame", "cr_code", "cr_await", "cr_origin",
    "ag_frame", "ag_code", "ag_await",
    "tb_frame", "tb_next", "co_code", "co_consts",
}

BLOCKED_NAMES = {
    "__builtins__", "__import__", "__build_class__", "__loader__", "__spec__",
    "__file__", "__cached__", "__package__",
}

SAFE_BUILTIN_NAMES = [
    "abs", "all", "any", "bin", "bool", "bytearray", "bytes", "callable", "chr",
    "classmethod", "complex", "dict", "dir", "divmod", "enumerate", "filter", "float",
    "format", "frozenset", "hash", "hex", "id", "int", "isinstance", "issubclass", "iter",
    "len", "list", "map", "max", "min", "next", "object", "oct", "ord", "pow", "property",
    "range", "repr", "reversed", "round", "set", "slice", "sorted", "staticmethod", "str",
    "sum", "super", "tuple", "type", "zip", "Ellipsis", "NotImplemented",
    "ArithmeticError", "AssertionError", "AttributeError", "BaseException", "EOFError",
    "Exception", "IndexError", "KeyError", "LookupError", "MemoryError", "NameError",
    "NotImplementedError", "OverflowError", "RecursionError", "RuntimeError",
    "StopIteration", "TypeError", "UnboundLocalError", "ValueError", "ZeroDivisionError",
]


def attr_allowed(name):
    if name in BLOCKED_ATTRS:
        return False
    if name.startswith("__") and name.endswith("__"):
        return name in SAFE_DUNDERS
    return True


def check_ast(tree):
    """Return (message, line) for the first forbidden construct, or None."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and not attr_allowed(node.attr):
            return f"Access to attribute '{node.attr}' is not allowed in the visualizer.", node.lineno
        if isinstance(node, ast.Name) and node.id in BLOCKED_NAMES:
            return f"Use of '{node.id}' is not allowed in the visualizer.", node.lineno
        if isinstance(node, ast.MatchClass):       
            for name in node.kwd_attrs:
                if not attr_allowed(name):
                    return f"Access to attribute '{name}' is not allowed in the visualizer.", node.lineno
    return None


def build_safe_modules():
    safe = {}

    def make(name):
        if name in safe:
            return safe[name]
        real = __import__(name)
        mod = types.ModuleType(name)
        safe[name] = mod
        blocked = BLOCKED_MEMBERS.get(name, ())
        for key, val in vars(real).items():
            if key.startswith("_") or key in blocked:
                continue
            if isinstance(val, types.ModuleType):
                if val.__name__ not in ALLOWED_MODULES:
                    continue                   
                val = make(val.__name__)
            setattr(mod, key, val)
        return mod

    for name in ALLOWED_MODULES:
        make(name)
    return safe


class LineInput:
    def __init__(self, text, writer):
        self.lines = text.splitlines()
        self.pos = 0
        self.writer = writer

    def __call__(self, prompt=""):
        if prompt:
            self.writer.write(str(prompt))
        if self.pos >= len(self.lines):
            raise EOFError("EOF when reading a line")
        line = self.lines[self.pos]
        self.pos += 1
        return line


class CappedWriter:
    def __init__(self, tracer, limit):
        self.tracer = tracer
        self.limit = limit
        self.parts = []
        self.size = 0

    def write(self, s):
        room = self.limit - self.size
        if len(s) > room:
            self.parts.append(s[:room])
            self.size = self.limit
            self.tracer.stop("output_limit", f"Program printed more than {self.limit} characters.")
        self.parts.append(s)
        self.size += len(s)
        return len(s)

    def flush(self):
        pass

    def getvalue(self):
        return "".join(self.parts)


def build_builtins(writer, user_input, safe_modules):
    b = {name: getattr(builtins, name) for name in SAFE_BUILTIN_NAMES}
    b["__build_class__"] = builtins.__build_class__   
    b["True"], b["False"], b["None"] = True, False, None

    def safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level:
            raise ImportError("Relative imports are not supported in the visualizer.")
        if name not in safe_modules:
            allowed = ", ".join(sorted(ALLOWED_MODULES))
            raise ImportError(f"Module '{name}' is not available in the visualizer (allowed: {allowed}).")
        return safe_modules[name]

    def safe_print(*args, sep=" ", end="\n", file=None, flush=False):
        builtins.print(*args, sep=sep, end=end, file=writer)

    def safe_getattr(obj, name, *default):
        if isinstance(name, str) and not attr_allowed(name):
            raise AttributeError(f"Access to attribute '{name}' is not allowed in the visualizer.")
        return builtins.getattr(obj, name, *default)

    def safe_hasattr(obj, name):
        if isinstance(name, str) and not attr_allowed(name):
            return False
        return builtins.hasattr(obj, name)

    def safe_setattr(obj, name, value):
        if isinstance(name, str) and not attr_allowed(name):
            raise AttributeError(f"Setting attribute '{name}' is not allowed in the visualizer.")
        return builtins.setattr(obj, name, value)

    b.update(__import__=safe_import, print=safe_print, input=LineInput(user_input, writer),
             getattr=safe_getattr, hasattr=safe_hasattr, setattr=safe_setattr)
    return b


SEQUENCE_TYPES = (list, tuple, set, frozenset, collections.deque)
GEN_FLAGS = 0x20 | 0x80 | 0x200          
_RESUME = dis.opmap.get("RESUME")
_YIELD_VALUE = dis.opmap.get("YIELD_VALUE")


def _int_repr(v):
    try:
        return repr(v)
    except ValueError:                    
        return f"<int with ~{int(v.bit_length() * 0.30103) + 1} digits>"


def _safe_repr(v, limit):
    try:
        s = repr(v)
    except Exception as e:
        return f"<repr failed: {type(e).__name__}>"
    return s if len(s) <= limit else s[:limit] + "..."


def _is_user_type(tp):
    return getattr(tp, "__module__", None) == "__main__"


class Encoder:
    def __init__(self, tracer):
        self.t = tracer
        self.lim = tracer.limits
        self.heap = {}
        self.queue = collections.deque()
        self.queued = set()
        self.count = 0
        self.truncated = False

    def value(self, v):
        self.count += 1
        tp = type(v)
        if v is None or tp is bool:
            return {"type": tp.__name__, "repr": repr(v)}
        if tp is int:
            return {"type": "int", "repr": _int_repr(v)}
        if tp is float or tp is complex:
            return {"type": tp.__name__, "repr": repr(v)}
        if tp is str:
            out = {"type": "str", "repr": repr(v[: self.lim["max_str"]])}
            if len(v) > self.lim["max_str"]:
                out["truncated"] = True
                out["len"] = len(v)
            return out
        oid = self.t.object_id(v)
        if oid not in self.queued:
            if len(self.queued) >= self.lim["max_heap_objects"]:
                self.truncated = True
                return {"type": "omitted", "class": tp.__name__}
            self.queued.add(oid)
            self.queue.append((oid, v))
        return {"ref": oid}

    def drain(self):
        while self.queue:
            oid, v = self.queue.popleft()
            self.heap[str(oid)] = self.describe(v)

    def _items(self, iterator):
        return [self.value(x) for x in itertools.islice(iterator, self.lim["max_items"])]

    def describe(self, v):
        tp = type(v)
        user = _is_user_type(tp)
        cap = self.lim["max_items"]

        if isinstance(v, dict):
            n = dict.__len__(v)
            pairs = dict.items(v) if user else v.items()   
            entry = {"type": "dict", "len": n,
                     "items": [[self.value(k), self.value(x)] for k, x in itertools.islice(pairs, cap)]}
            if tp is not dict:
                entry["class"] = tp.__name__
            if n > cap:
                entry["truncated"] = True
            return entry

        if isinstance(v, SEQUENCE_TYPES):
            base = next(b for b in SEQUENCE_TYPES if isinstance(v, b))
            n = base.__len__(v)
            entry = {"type": base.__name__, "len": n,
                     "items": self._items(base.__iter__(v) if user else iter(v))}
            if tp is not base:
                entry["class"] = tp.__name__
                fields = getattr(tp, "_fields", None)    
                if isinstance(fields, tuple):
                    entry["fields"] = list(fields)
            if n > cap:
                entry["truncated"] = True
            return entry

        if isinstance(v, types.FunctionType):
            code = v.__code__
            nparams = code.co_argcount + code.co_kwonlyargcount
            nparams += bool(code.co_flags & 0x04) + bool(code.co_flags & 0x08)   
            return {"type": "function", "name": v.__qualname__,
                    "params": list(code.co_varnames[:nparams]),
                    "builtin": code.co_filename != USER_FILENAME}
        if isinstance(v, (types.BuiltinFunctionType, types.BuiltinMethodType)):
            return {"type": "function", "name": v.__name__, "builtin": True}
        if isinstance(v, types.MethodType):
            return {"type": "method", "name": v.__func__.__qualname__, "self": self.value(v.__self__)}
        if isinstance(v, types.ModuleType):
            return {"type": "module", "name": v.__name__}
        if isinstance(v, (types.GeneratorType, types.CoroutineType)):
            return {"type": "generator", "name": v.__qualname__}

        if isinstance(v, type):
            entry = {"type": "class", "name": v.__name__,
                     "bases": [b.__name__ for b in v.__bases__ if b is not object]}
            if user:
                entry["attrs"] = {k: self.value(a) for k, a in list(vars(v).items())[:cap]
                                  if not k.startswith("__")}
            else:
                entry["builtin"] = True
            return entry

        if isinstance(v, BaseException):
            try:
                msg = str(v)
            except Exception:
                msg = ""
            return {"type": "exception", "class": tp.__name__, "message": msg[: self.lim["max_str"]]}

        if user:
            attrs = {}
            try:
                d = object.__getattribute__(v, "__dict__")
            except AttributeError:
                d = {}
            for k, a in itertools.islice(dict.items(d), cap):
                attrs[str(k)] = self.value(a)
            for klass in tp.__mro__:                       # __slots__ classes
                for slot in klass.__dict__.get("__slots__", ()):
                    if isinstance(slot, str) and slot not in attrs and not slot.startswith("__"):
                        try:
                            attrs[slot] = self.value(object.__getattribute__(v, slot))
                        except AttributeError:
                            pass
            entry = {"type": "object", "class": tp.__name__, "attrs": attrs}
            for base in (int, float, str):                 # class MyInt(int)
                if isinstance(v, base):
                    entry["value"] = _safe_repr(base.__repr__(v), self.lim["max_str"])
            return entry

        return {"type": "other", "class": tp.__name__, "repr": _safe_repr(v, self.lim["max_str"])}


class Tracer:
    def __init__(self, limits, out_fd):
        self.limits = limits
        self.out_fd = out_fd
        self.steps = []
        self.stdout = CappedWriter(self, limits["max_stdout"])
        self.obj_ids = {}         
        self.keepalive = []       
        self.frame_ids = {}        
        self.next_frame = 1
        self.depth = 0
        self.cells = 0
        self.exc_first_step = {}   
        self.unwinding = set()     
        self.finished = False
        self.saved_as = None

    def object_id(self, v):
        key = id(v)
        n = self.obj_ids.get(key)
        if n is None:
            n = len(self.obj_ids) + 1
            self.obj_ids[key] = n
            self.keepalive.append(v)
        return n

    def frame_id(self, frame):
        entry = self.frame_ids.get(id(frame))
        if entry is None:
            entry = (self.next_frame, frame)
            self.next_frame += 1
            self.frame_ids[id(frame)] = entry
        return entry[0]

    def global_trace(self, frame, event, arg):
        if frame.f_code.co_filename != USER_FILENAME:
            return None                    
        self.depth += 1
        if self.depth > self.limits["max_depth"] + 1:
            self.stop("recursion_limit",
                      f"Call stack went deeper than {self.limits['max_depth']} frames "
                      f"(infinite recursion?).",
                      error={"type": "RecursionError", "message": "maximum recursion depth exceeded",
                             "line": frame.f_lineno, "step": len(self.steps) - 1})
        if frame.f_code.co_name != "<module>":
            self.record(frame, "call")
        return self.local_trace

    def local_trace(self, frame, event, arg):
        if event == "line":
            self.unwinding.discard(self.frame_id(frame))
            self.record(frame, "line")
        elif event == "return":
            self.depth -= 1
            self.on_return(frame, arg)
        elif event == "exception":
            exc = arg[1]
            if not isinstance(exc, (StopIteration, StopAsyncIteration, GeneratorExit)):
                self.unwinding.add(self.frame_id(frame))
                self.exc_first_step.setdefault(id(exc), len(self.steps))
                self.keepalive.append(exc)
                self.record(frame, "exception", exc)
        return self.local_trace

    def on_return(self, frame, value):
        fid = self.frame_id(frame)
        code = frame.f_code
        is_gen = bool(code.co_flags & GEN_FLAGS)
        if fid in self.unwinding:
            self.unwinding.discard(fid)
            self.record(frame, "return", unwinding=True)
        elif is_gen and self._suspended_at_yield(frame):
            self.record(frame, "yield", value)
        else:
            self.record(frame, "return", value)
        if not is_gen:                  
            self.frame_ids.pop(id(frame), None)

    @staticmethod
    def _suspended_at_yield(frame):
        try:
            co, i = frame.f_code.co_code, frame.f_lasti
            return co[i] == _YIELD_VALUE or (co[i] == _RESUME and i >= 2 and co[i - 2] == _YIELD_VALUE)
        except Exception:
            return False

    # -- snapshots -----------------------------------------------------------
    def record(self, frame, event, arg=None, unwinding=False):
        if len(self.steps) >= self.limits["max_steps"]:
            self.stop("step_limit",
                      f"Stopped after {self.limits['max_steps']} steps (infinite loop?).")

        chain = []
        f = frame
        while f is not None:
            if f.f_code.co_filename == USER_FILENAME:
                chain.append(f)
            f = f.f_back
        chain.reverse()

        enc = Encoder(self)
        stack = []
        for fr in chain:
            local_vars = {}
            for name, val in fr.f_locals.items():
                if not name.startswith("__"):
                    local_vars[name] = enc.value(val)
            stack.append({"id": self.frame_id(fr), "func": fr.f_code.co_qualname,
                          "line": fr.f_lineno or fr.f_code.co_firstlineno, "locals": local_vars})

        step = {"event": event,
                "line": frame.f_lineno or frame.f_code.co_firstlineno,
                "func": frame.f_code.co_qualname,
                "frame_id": self.frame_id(frame),
                "stack": stack,
                "stdout_len": self.stdout.size}
        if event in ("return", "yield") and frame.f_code.co_name != "<module>":
            if unwinding:
                step["unwinding"] = True
            else:
                step["return_value"] = enc.value(arg)
        elif event == "exception":
            step["exception"] = {"type": type(arg).__name__, "message": _exc_message(arg)}

        enc.drain()
        step["heap"] = enc.heap
        if enc.truncated:
            step["heap_truncated"] = True

        self.cells += enc.count
        if self.cells > self.limits["max_trace_cells"]:
            self.stop("trace_too_large",
                      "The program's data is too large to visualize step by step; "
                      "try smaller inputs.")
        self.steps.append(step)

    # -- finishing -------------------------------------------------------------
    def uncaught(self, exc):
        line, trace = None, []
        tb = exc.__traceback__
        while tb is not None:
            if tb.tb_frame.f_code.co_filename == USER_FILENAME:
                line = tb.tb_lineno
                trace.append({"func": tb.tb_frame.f_code.co_qualname, "line": tb.tb_lineno})
            tb = tb.tb_next
        error = {"type": type(exc).__name__, "message": _exc_message(exc),
                 "line": line, "traceback": trace,
                 "step": self.exc_first_step.get(id(exc))}
        self.stop("error", f"{error['type']}: {error['message']}", error=error)

    def stop(self, status, message=None, error=None):
        sys.settrace(None)
        if self.finished:
            os._exit(1)
        self.finished = True
        try:
            signal.setitimer(signal.ITIMER_REAL, 0)
        except Exception:
            pass
        if resource is not None and self.saved_as is not None:
            try:  # give serialization its headroom back
                resource.setrlimit(resource.RLIMIT_AS, self.saved_as)
            except Exception:
                pass
        result = {"status": status, "message": message, "error": error,
                  "stdout": self.stdout.getvalue(), "steps": self.steps}
        try:
            data = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except Exception as e:  # pragma: no cover - last resort
            data = json.dumps({"status": "internal_error",
                               "message": f"Could not serialize trace: {type(e).__name__}",
                               "error": None, "stdout": "", "steps": []}).encode("utf-8")
        view = memoryview(data)
        while view:
            n = os.write(self.out_fd, view)
            view = view[n:]
        os._exit(0)


def _exc_message(exc):
    try:
        return str(exc)[:500]
    except Exception:
        return ""


def apply_rlimits(tracer, limits):
    if resource is None:
        return
    mem = int(limits["memory_mb"]) * 1024 * 1024
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        tracer.saved_as = (soft, hard)
        if hard == resource.RLIM_INFINITY or mem < hard:
            resource.setrlimit(resource.RLIMIT_AS, (mem, hard))
    except (ValueError, OSError):
        pass
    cpu = int(limits["cpu_seconds"])
    for rlim, value in ((resource.RLIMIT_CPU, (cpu, cpu + 1)),
                        (resource.RLIMIT_FSIZE, (0, 0)),
                        (resource.RLIMIT_CORE, (0, 0))):
        try:
            resource.setrlimit(rlim, value)
        except (ValueError, OSError):
            pass


def main():
    # Keep the real stdout for the JSON result; anything else that writes to fd 1 goes nowhere.
    out_fd = os.dup(1)
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    sys.stdout = io.StringIO()

    request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    limits = dict(DEFAULT_LIMITS)
    limits.update({k: v for k, v in (request.get("limits") or {}).items() if k in DEFAULT_LIMITS})
    code = request.get("code") or ""
    user_input = request.get("input") or ""

    tracer = Tracer(limits, out_fd)

    try:
        tree = ast.parse(code, USER_FILENAME)
        problem = check_ast(tree)
        if problem:
            msg, line = problem
            tracer.stop("rejected", msg, error={"type": "SecurityError", "message": msg, "line": line})
        code_obj = compile(tree, USER_FILENAME, "exec")
    except SyntaxError as e:
        tracer.stop("syntax_error", f"{type(e).__name__}: {e.msg}",
                    error={"type": type(e).__name__, "message": e.msg, "line": e.lineno,
                           "col": e.offset, "text": (e.text or "").rstrip("\n")})

    safe_modules = build_safe_modules()
    sandbox = {"__name__": "__main__",
               "__builtins__": build_builtins(tracer.stdout, user_input, safe_modules)}

    sys.setrecursionlimit(max(sys.getrecursionlimit(), limits["max_depth"] + 500))
    apply_rlimits(tracer, limits)
    signal.signal(signal.SIGALRM, lambda *_: tracer.stop(
        "timeout", f"Program ran longer than {limits['soft_timeout']} seconds."))
    signal.setitimer(signal.ITIMER_REAL, float(limits["soft_timeout"]))

    sys.settrace(tracer.global_trace)
    try:
        exec(code_obj, sandbox)
    except BaseException as e:   # user code can't raise SystemExit/KeyboardInterrupt, but be safe
        sys.settrace(None)
        tracer.uncaught(e)
    sys.settrace(None)
    tracer.stop("ok")


if __name__ == "__main__":
    main()