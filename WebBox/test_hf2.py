import tempfile, web_box as w
box = w.WebBox(); box.configure_storage(tempfile.mkdtemp(prefix="wb_"), quota_bytes=3_000_000_000)
kw = dict(files=["pytorch_model.bin"], shard_threshold=1_000_000, shard_bytes=3_000_000, tar=False)
r1 = box.get_hf("prajjwal1/bert-tiny", max_shards=2, **kw); print("call 1: files", len(r1["files"]), "incomplete", r1.get("incomplete"), "errors", r1["errors"])
r2 = box.get_hf("prajjwal1/bert-tiny", **kw); print("call 2: files", [(f["repo_path"], f["size"], f["verified"]) for f in r2["files"]], "incomplete", r2.get("incomplete"), "errors", r2["errors"])
r3 = box.get_hf("meta-llama/Llama-3.2-1B", files=["config.json"]); print("gated download:", r3["files"], r3["errors"])
r4 = box.get_hf("nobody-xyz/does-not-exist-123", list_only=True); print("missing:", r4["errors"])
