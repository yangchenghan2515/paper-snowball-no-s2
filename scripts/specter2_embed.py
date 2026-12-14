# Copyright 2026 yangchenghan2515
# SPDX-License-Identifier: Apache-2.0
"""本地 SPECTER2（allenai/specter2_base + proximity adapter）：lx rank 用子进程调它，算向量和对锚点的相似度特征。
在独立 venv 里跑（setup_specter2.sh 建）。只有 sim_feats 和 selftest 不要 torch。

用法（解释器用 venv 的 python）：
  specter2_embed.py feats <in.jsonl> <out.json> [--cache <npz>]
      in.jsonl 每行 {"id", "text", "anchor": true/false}，text 已拼成「标题 [SEP] 摘要」。先做 adapter 检查，再算向量
      （--cache 给了就按文本的 sha1 读写缓存，每算完约 500 篇落一次盘，被杀后续跑不重算），最后写
      out.json = {"feats": [[maxsim, top3, top10, minrank], ...]}：非锚点行，按输入顺序。
  specter2_embed.py embed <in.jsonl> <out前缀>    只算向量（核对用）：写 <out前缀>.npy（单位向量）和 .ids.json
  specter2_embed.py check                         adapter 检查（setup 最后一步跑）
  specter2_embed.py selftest                      sim_feats 的手算小例子（只要 numpy）
  specter2_embed.py fetch <安装目录>              下载钉死版本的模型文件、核 sha256、检查并转存 adapter（setup 用，会联网）
环境变量：LX_SPECTER2_HOME（默认 ~/.cache/lit-expand/specter2），LX_SPECTER2_BASE、LX_SPECTER2_ADAPTER 分别覆盖
base 模型目录（默认 $HOME/base）和 adapter 目录（默认 $HOME/adapter）。

输入截到 320 token、取 [CLS]、归一化成单位向量；相似度在 float32 下算，名次用 numpy 默认的 argsort。
"""
import hashlib, json, os, sys, time
from pathlib import Path

HOME = Path(os.path.expanduser(os.environ.get("LX_SPECTER2_HOME") or "~/.cache/lit-expand/specter2"))
BASE = Path(os.path.expanduser(os.environ.get("LX_SPECTER2_BASE") or HOME / "base"))
ADAPTER = Path(os.path.expanduser(os.environ.get("LX_SPECTER2_ADAPTER") or HOME / "adapter"))
MAX_LEN, BATCH = 320, 16

# 钉死的版本（HF 上 LFS 文件的 blob 名就是 sha256）
BASE_REPO, BASE_REV = "allenai/specter2_base", "3447645e1def9117997203454fa4495937bfbd83"  # main：配置和分词器
BASE_FILES = ("config.json", "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json", "vocab.txt")
BASE_ST_REV = "0044d7162a08098bd26f70a976469ae30ae99256"  # refs/pr/10：HF 转好的 safetensors（main 只有 .bin）
BASE_ST_SHA256 = "2f0142a21a43abce6e3a01d975b77ae4d04ac0925b3304a0529741add24e52a7"
AD_REPO, AD_REV = "allenai/specter2", "2081559630a80fc5851d8f798a05ba81e9468089"
AD_BIN_SHA256 = "5b6105714f78b294daa7e2d181134df12f0acb7a4ec7c1e3c13e512c908db94a"
# adapter 的 .bin 是 pickle：真正的把关是上面的 sha256，转存前再做一道辅助的静态检查，只许引用这三个
AD_ALLOWED = {("torch._utils", "_rebuild_tensor_v2"), ("torch", "FloatStorage"), ("collections", "OrderedDict")}

# adapter 检查：固定文本激活 adapter 后的向量前 16 维，和不激活时的余弦
REF_TEXT = "Ranking papers by citation context [SEP] We study a method that reads the sentences around each " \
           "citation and ranks related papers without any manual labels."
REF_HEAD = (-0.006712, 0.011247, -0.021182, -0.006463, -0.032586, -0.013438, 0.048175, -0.014585,
            -0.026249, 0.021159, 0.053585, -0.013530, -0.021337, 0.007646, 0.003067, -0.010495)
REF_TOL, REF_MAX_COS_PLAIN = 2e-3, 0.99  # 实测关掉 adapter 后余弦 约 0.96


def log(**kw):
    print(json.dumps(kw, ensure_ascii=False), file=sys.stderr, flush=True)


def sim_feats(VU, VA):
    """U 的向量 VU（n×d）、锚点向量 VA（m×d），都是 float32 单位向量 → (n×3 的 [最大余弦, 前 3 均值, 前 10 均值], 长度 n 的最好名次)。
    名次：每个锚点下在 U 内按余弦从高到低排、从 0 起，取各锚点里最小的（并列时的先后由 numpy 默认 argsort 决定，所以行的顺序要和调用方一致）。锚点不到 3 / 10 个时按实有的取均值。"""
    import numpy as np
    S = VU @ VA.T
    rank = np.argsort(np.argsort(-S, axis=0), axis=0)
    srt = -np.sort(-S, axis=1)
    return np.column_stack([srt[:, 0], srt[:, :3].mean(1), srt[:, :10].mean(1)]), rank.min(1)


def load_model():
    """加载 base（safetensors）和 proximity adapter（本地转存的 safetensors），激活 adapter。缺文件时报清楚。"""
    for p in (BASE / "config.json", BASE / "model.safetensors", ADAPTER / "adapter.safetensors", ADAPTER / "adapter_config.json"):
        if not p.exists():
            sys.exit(f"SPECTER2 模型文件不在：{p}。先跑 setup_specter2.sh（会下载，要用户批准），或用 LX_SPECTER2_BASE / "
                     "LX_SPECTER2_ADAPTER 指向已有的目录")
    import torch
    from transformers import AutoTokenizer
    from adapters import AutoAdapterModel
    tok = AutoTokenizer.from_pretrained(str(BASE))
    model = AutoAdapterModel.from_pretrained(str(BASE), use_safetensors=True)
    model.load_adapter(str(ADAPTER), load_as="proximity", set_active=True, use_safetensors=True)
    model.set_active_adapters("proximity")
    assert "proximity" in str(model.active_adapters), model.active_adapters
    model.eval()
    torch.set_num_threads(min(8, os.cpu_count() or 1))
    return tok, model


def embed(tok, model, texts, done=None):
    """文本 → float32 单位向量（n×768），按长度排序后每批 BATCH 篇（少补齐），结果按输入顺序。done(新算完的序号, 向量) 每批回调一次。"""
    import numpy as np, torch
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    out = np.zeros((len(texts), 768), np.float32)
    t0 = time.time()
    with torch.no_grad():
        for lo in range(0, len(order), BATCH):
            idx = order[lo:lo + BATCH]
            enc = tok([texts[i] for i in idx], padding=True, truncation=True, max_length=MAX_LEN, return_tensors="pt",
                      return_token_type_ids=False)
            v = model(**enc).last_hidden_state[:, 0, :].numpy()
            out[idx] = v / np.linalg.norm(v, axis=1, keepdims=True)
            if done:
                done(idx, out[idx])
            if (lo // BATCH) % 25 == 0:
                log(embedded=lo + len(idx), of=len(texts), s=round(time.time() - t0, 1))
    return out


def check(tok, model):
    """adapter 生效检查：固定文本的向量要和参考向量前 16 维一致（换了模型文件或 adapter 没加载就对不上）；
    关掉 adapter 后的向量要明显不同（余弦 < REF_MAX_COS_PLAIN）。不过就退出：静默用错模型时排序照样出数，没人发现。"""
    import numpy as np
    v = embed(tok, model, [REF_TEXT])[0]
    model.set_active_adapters(None)
    try:
        plain = embed(tok, model, [REF_TEXT])[0]
    finally:
        model.set_active_adapters("proximity")
    cos = float(v @ plain)
    diff = float(np.abs(v[:16] - np.array(REF_HEAD, np.float32)).max())
    if diff > REF_TOL or cos >= REF_MAX_COS_PLAIN:
        sys.exit(f"SPECTER2 adapter 检查没过：参考向量前 16 维最大差 {diff:.4f}（要 ≤{REF_TOL}），"
                 f"关掉 adapter 后余弦 {cos:.4f}（要 <{REF_MAX_COS_PLAIN}）。模型或 adapter 文件不是 setup 钉的版本，或 adapter 没生效")
    return {"ref_max_diff": round(diff, 6), "cos_without_adapter": round(cos, 4)}


def read_jsonl(p):
    return [json.loads(l) for l in Path(p).read_text().split("\n") if l.strip()]


def cmd_feats(inp, outp, cache=None):
    import numpy as np
    rows = read_jsonl(inp)
    if not rows or not all(isinstance(r.get("text"), str) and isinstance(r.get("anchor"), bool) for r in rows):
        sys.exit("输入为空或格式不对：每行要有 text（字符串）和 anchor（true/false）")
    if not any(r["anchor"] for r in rows) or all(r["anchor"] for r in rows):
        sys.exit("输入里要同时有锚点行和候选行")
    tok, model = load_model()
    log(adapter_check=check(tok, model))
    h = [hashlib.sha1(r["text"].encode()).hexdigest() for r in rows]
    have = {}
    if cache and Path(cache).exists():
        z = np.load(cache)
        have = dict(zip(z["h"].tolist(), z["v"]))
    todo = sorted({x for x in h if x not in have})
    text_of = dict(zip(h, (r["text"] for r in rows)))
    log(rows=len(rows), cached=len(set(h)) - len(todo), to_embed=len(todo))

    def save():
        if cache:
            tmp = Path(str(cache) + ".tmp")
            with open(tmp, "wb") as f:  # 给文件对象：np.savez 不会在文件名后面再加 .npz
                np.savez(f, h=np.array(list(have)), v=np.stack(list(have.values())) if have else np.zeros((0, 768), np.float32))
            os.replace(tmp, cache)
    pending = [0]

    def done(idx, vecs):
        for i, v in zip(idx, vecs):
            have[todo[i]] = v.copy()
        pending[0] += len(idx)
        if pending[0] >= 500:
            save()
            pending[0] = 0
    if todo:
        embed(tok, model, [text_of[x] for x in todo], done)
        save()
    V = np.stack([have[x] for x in h]).astype(np.float32)
    isa = np.array([r["anchor"] for r in rows])
    f3, mr = sim_feats(V[~isa], V[isa])
    if not np.isfinite(f3).all():
        sys.exit("相似度里有 NaN 或无穷大（多半是空文本的向量），拒绝输出")
    Path(outp).write_text(json.dumps({"feats": [a + [int(b)] for a, b in zip(f3.tolist(), mr.tolist())],
                                      "anchors": int(isa.sum()), "rows": int((~isa).sum())}))


def cmd_embed(inp, outp):
    import numpy as np
    rows = read_jsonl(inp)
    tok, model = load_model()
    np.save(outp + ".npy", embed(tok, model, [r["text"] for r in rows]))
    Path(outp + ".ids.json").write_text(json.dumps([r["id"] for r in rows]))


def adapter_globals(binp):
    """torch 的 zip 存档里 data.pkl 引用的全部 (模块, 名字)，pickletools 静态读，不执行。不是 zip 存档就拒绝。"""
    import pickletools, zipfile
    if not zipfile.is_zipfile(binp):
        sys.exit(f"{binp} 不是 zip 格式的 torch 存档，拒绝转存")
    with zipfile.ZipFile(binp) as z:
        pk = [n for n in z.namelist() if n.endswith("/data.pkl") or n == "data.pkl"]
        if len(pk) != 1:
            sys.exit(f"{binp} 里 data.pkl 有 {len(pk)} 个，拒绝转存")
        data = z.read(pk[0])
    refs, strs = set(), []
    for op, arg, _ in pickletools.genops(data):
        if op.name in ("GLOBAL", "INST"):
            refs.add(tuple(arg.split(" ", 1)))
        elif op.name == "STACK_GLOBAL":
            refs.add((strs[-2], strs[-1]) if len(strs) >= 2 else ("?", "?"))
        elif op.name in ("SHORT_BINUNICODE", "BINUNICODE", "UNICODE", "BINUNICODE8", "SHORT_BINSTRING", "BINSTRING", "STRING"):
            strs.append(arg)
    return refs


def convert_adapter(binp, cfgp, outdir):
    """adapter 的 pytorch_adapter.bin → adapter.safetensors：先用 pickletools 检查只引用 AD_ALLOWED，再 weights_only 加载、
    转存，转存后逐个张量核对相等。torch<2.6 时 transformers 拒绝加载 .bin（CVE-2025-32434），所以要转。"""
    bad = adapter_globals(binp) - AD_ALLOWED
    if bad:
        sys.exit(f"{binp} 引用了不在白名单里的对象 {sorted(bad)}，拒绝加载")
    import shutil, torch
    from safetensors.torch import load_file, save_file
    sd = torch.load(binp, map_location="cpu", weights_only=True)
    sd = {k: v.contiguous() for k, v in sd.items()}
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    save_file(sd, str(out / "adapter.safetensors"))
    shutil.copyfile(cfgp, out / "adapter_config.json")
    back = load_file(str(out / "adapter.safetensors"))
    assert set(back) == set(sd) and all(torch.equal(back[k], sd[k]) for k in sd), "转存后张量对不上"
    log(adapter_tensors=len(sd), out=str(out))


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fetch(home):
    """下载钉死版本的文件（经 huggingface_hub 缓存），拼成 <home>/base（safetensors 版）和 <home>/adapter。会联网。"""
    import shutil
    from huggingface_hub import hf_hub_download
    base, ad = Path(home, "base"), Path(home, "adapter")
    base.mkdir(parents=True, exist_ok=True)
    for f in BASE_FILES:
        shutil.copyfile(hf_hub_download(BASE_REPO, f, revision=BASE_REV), base / f)
    st = hf_hub_download(BASE_REPO, "model.safetensors", revision=BASE_ST_REV)
    if sha256(st) != BASE_ST_SHA256:
        sys.exit(f"{st} 的 sha256 不是钉的版本，拒绝使用")
    shutil.copyfile(st, base / "model.safetensors")
    binp = hf_hub_download(AD_REPO, "pytorch_adapter.bin", revision=AD_REV)
    if sha256(binp) != AD_BIN_SHA256:
        sys.exit(f"{binp} 的 sha256 不是钉的版本，拒绝使用")
    convert_adapter(binp, hf_hub_download(AD_REPO, "adapter_config.json", revision=AD_REV), ad)


def selftest():
    """sim_feats 的手算例子：3 篇候选、2 个锚点（二维单位向量）。"""
    import numpy as np
    VU = np.array([[1, 0], [0.6, 0.8], [0, 1]], np.float32)
    VA = np.array([[1, 0], [0, 1]], np.float32)
    f3, mr = sim_feats(VU, VA)
    # 余弦矩阵 [[1, 0], [.6, .8], [0, 1]]；锚点 1 下名次 [0, 1, 2]，锚点 2 下 [2, 1, 0] → 最好名次 [0, 1, 0]
    assert mr.tolist() == [0, 1, 0], mr
    want = [[1, 0.5, 0.5], [0.8, 0.7, 0.7], [1, 0.5, 0.5]]  # 最大值；只有 2 个锚点，前 3、前 10 均值都是两者平均
    assert np.allclose(f3, want, atol=1e-6), f3
    VU5 = np.array([[1, 0]] * 5, np.float32)  # 完全相同的 5 行：名次 0–4 各占一个（不全是 0）
    assert sorted(sim_feats(VU5, VA)[1].tolist()) == [0, 1, 2, 3, 4]
    VA12 = np.tile(np.array([[1, 0]], np.float32), (12, 1))
    VA12[10:] = [0, 1]  # 12 个锚点：10 个余弦 1、2 个余弦 0 → 前 3 均值 1，前 10 均值 1
    f3, _ = sim_feats(np.array([[1, 0]], np.float32), VA12)
    assert np.allclose(f3, [[1, 1, 1]]), f3
    f3, _ = sim_feats(np.array([[0, 1]], np.float32), VA12)  # 最大 1；前 3 = (1+1+0)/3；前 10 = 2/10
    assert np.allclose(f3, [[1, 2 / 3, 0.2]]), f3
    # adapter 转存前的 pickle 检查：GLOBAL（协议 2）和 STACK_GLOBAL（协议 4）两种写法的引用都要认出来；不在白名单就拒绝，不加载
    import collections, pickle, tempfile, zipfile
    with tempfile.TemporaryDirectory() as d:
        def zp(name, obj, proto):
            p = Path(d, name)
            with zipfile.ZipFile(p, "w") as z:
                z.writestr("archive/data.pkl", pickle.dumps(obj, protocol=proto))
            return p
        for proto in (2, 4):
            assert adapter_globals(zp(f"ok{proto}", collections.OrderedDict(a=1), proto)) == {("collections", "OrderedDict")}
            evil = zp(f"evil{proto}", os.system, proto)
            assert (os.system.__module__, "system") in adapter_globals(evil), adapter_globals(evil)
            try:
                convert_adapter(evil, evil, Path(d, "out")); raise AssertionError("白名单外的引用应拒绝")
            except SystemExit as e:
                assert "拒绝加载" in str(e) and not Path(d, "out").exists(), e
        Path(d, "raw").write_bytes(pickle.dumps(collections.OrderedDict()))
        try:
            adapter_globals(Path(d, "raw")); raise AssertionError("不是 zip 存档应拒绝")
        except SystemExit:
            pass
    print("specter2_embed selftest ok")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "feats" and len(argv) in (4, 6) and (len(argv) == 4 or argv[4] == "--cache"):
        cmd_feats(argv[2], argv[3], argv[5] if len(argv) == 6 else None)
    elif cmd == "embed" and len(argv) == 4:
        cmd_embed(argv[2], argv[3])
    elif cmd == "check" and len(argv) == 2:
        print(json.dumps(check(*load_model())))
    elif cmd == "selftest":
        selftest()
    elif cmd == "fetch" and len(argv) == 3:
        fetch(argv[2])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
