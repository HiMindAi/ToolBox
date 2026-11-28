"""Offline regression test for the string-vs-sequence footgun fixed in web_box.py:
a bare string is itself a Sequence[str], so passing exts="json" (instead of ["json"]) used to be
silently iterated character by character (list("json") == ['j','s','o','n']) and matched nothing.
Covers the shared _as_list() helper and its use at the top of grab/get_app/get_program/get_hf."""
import inspect
import web_box as w

# --- the helper itself ---
assert w._as_list(None) is None
assert w._as_list("x") == ["x"]
assert w._as_list("config.json") == ["config.json"], "a bare string must become a single-item list, not be iterated"
assert w._as_list(["a", "b"]) == ["a", "b"]
assert w._as_list(("a", "b")) == ["a", "b"]
assert w._as_list([]) == []
print("_as_list: ALL ASSERTIONS PASSED")

# --- every call site actually guards its string-or-sequence parameter before using it ---
for owner, name, param in [
    (w.FileGrabber, "grab", "kinds"),
    (w.FileGrabber, "grab", "exts"),
    (w.FileGrabber, "get_app", "sources"),
    (w.FileGrabber, "get_program", "exts"),
]:
    src = inspect.getsource(getattr(owner, name))
    assert "_as_list(" in src, f"{owner.__name__}.{name} does not appear to guard its {param!r} param with _as_list()"

hf_src = inspect.getsource(w._grabber_get_hf)
assert "_as_list(files)" in hf_src, "get_hf does not appear to guard its 'files' param with _as_list()"
print("call-site guards: ALL ASSERTIONS PASSED")

print("ALL AS_LIST TESTS PASSED")
