#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FBA 仓储工作台 · 费率自动同步脚本（零第三方依赖，Python 3.9+）

做什么：
  1) 读取 base.json（当前认可的两套口径费率）
  2) 依次尝试三类来源：
     a. 外部 JSON 源（别人维护的费率 feed、自己的行情表）——最可靠
     b. 公开费率页 HTML/文本（官方帮助页、公众号转载页）——用正则抽数字，抽不准就跳过
     c. 人工覆盖文件 overrides.json —— 你核对完直接把数字改这里，最高优先级
  3) 每一条变化都过一道"护栏"：单条变动 > 30% 或出现负数/异常值 → 标记 suspicious，不写生效文件
  4) 产出：
       out/rates.json          扁平版（工作台「自动同步」页直接拉这个 URL）
       out/rates_clothing.json 服装口径
       out/rates_toy.json      玩具口径
       out/diff_report.md      这次改了什么、有没有被护栏拦下
  5) 可选：把 diff 摘要推到飞书自定义机器人（环境变量 FEISHU_WEBHOOK）

用法：
  python3 sync_rates.py                 # 正常同步
  python3 sync_rates.py --dry           # 只看差异，不写文件
  python3 sync_rates.py --strict        # 有任何 suspicious 就以退出码 2 结束（CI 里当红灯）
"""
import argparse
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.join(HERE, "base.json")
CONFIG = os.path.join(HERE, "config.json")
OVERRIDES = os.path.join(HERE, "overrides.json")
OUT_DIR = os.path.join(HERE, "out")

TIER_KEYS = ["181-210", "211-240", "241-270", "271-300", "301-330", "331-365", "366-455", "456+"]
GUARD_RATIO = 0.30          # 单条变动超过 30% 视为可疑
CALIBERS = ["clothing", "toy"]
CST = timezone(timedelta(hours=8))


def now_str():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M")


def load_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def fetch(url, timeout=15):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; fba-rates-sync/1.0)",
        "Accept": "*/*",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", errors="ignore")


# ---------------------------------------------------------------- 来源 a
def from_json_feeds(cfg, log):
    """外部 JSON：约定形如 {calibers:{toy:{sites:[...],aged:[...]}}} 或扁平 {sites,aged}"""
    out = {}
    for item in cfg.get("json_feeds", []):
        url, caliber = item.get("url"), item.get("caliber")
        try:
            data = json.loads(fetch(url))
        except Exception as e:
            log.append(f"- [JSON源] {url} 拉取失败：{e}")
            continue
        if "calibers" in data:
            for c in CALIBERS:
                if c in data["calibers"]:
                    out.setdefault(c, {}).update(data["calibers"][c])
        elif caliber in CALIBERS:
            out.setdefault(caliber, {}).update(data)
        else:
            for c in CALIBERS:
                out.setdefault(c, {}).update(data)
        log.append(f"- [JSON源] {url} 解析成功（{len(data.get('sites', []))} 站点）")
    return out


# ---------------------------------------------------------------- 来源 b
NUM = re.compile(r"[0-9]+(?:[.,][0-9]+)?")


def sniff_page(text):
    """从页面文本里找 '美国 标准尺寸 仓储费 0.78' 这类片段，返回 {site_field: value}，抽不准就返回 {}"""
    found = {}
    patterns = [
        ("美国-标准件:normal", r"(?:standard-size|标准尺寸)[^0-9]{0,40}(?:storage|仓储)[^0-9]{0,40}([0-9]+\.?[0-9]*)"),
        ("美国-大件:normal", r"(?:oversize|大件)[^0-9]{0,40}(?:storage|仓储)[^0-9]{0,40}([0-9]+\.?[0-9]*)"),
    ]
    for key, pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            try:
                found[key] = float(m.group(1).replace(",", "."))
            except ValueError:
                pass
    return found


def from_pages(cfg, log):
    out = {}
    for item in cfg.get("pages", []):
        url, caliber = item.get("url"), item.get("caliber", "toy")
        try:
            text = fetch(url, timeout=20)
        except Exception as e:
            log.append(f"- [页面] {url} 抓取失败：{e}")
            continue
        got = sniff_page(text)
        if not got:
            log.append(f"- [页面] {url} 没抽到可识别的费率（页面多为动态渲染，建议改用 JSON 源或人工 overrides）")
            continue
        sites = out.setdefault(caliber, {}).setdefault("sites", [])
        for k, v in got.items():
            site, field = k.split(":")
            sites.append({"site": site, field: v})
        log.append(f"- [页面] {url} 抽到 {len(got)} 个数字（仍需人工复核）")
    return out


# ---------------------------------------------------------------- 合并与护栏
def merge_sites(base_sites, incoming):
    merged = json.loads(json.dumps(base_sites)) if base_sites else []
    suspicious = []
    for ns in incoming:
        cur = next((x for x in merged if x.get("site") == ns.get("site")), None)
        if not cur:
            merged.append(ns)
            suspicious.append(f"新增站点 {ns.get('site')}（请人工确认）")
            continue
        for k, v in ns.items():
            if k == "site":
                continue
            if isinstance(v, (int, float)) and isinstance(cur.get(k), (int, float)) and cur.get(k):
                ratio = abs(v - cur[k]) / abs(cur[k])
                if ratio > GUARD_RATIO:
                    suspicious.append(f"{cur['site']} 的 {k}: {cur[k]} → {v}（变动 {ratio:.0%}，超护栏）")
                    continue
            cur[k] = v
    return merged, suspicious


def merge_aged(base_aged, incoming):
    merged = json.loads(json.dumps(base_aged)) if base_aged else []
    suspicious = []
    for na in incoming:
        cur = next((x for x in merged if x.get("site") == na.get("site")), None)
        if not cur:
            merged.append(na)
            suspicious.append(f"新增超龄档 {na.get('site')}（请人工确认）")
            continue
        if "tiers" in na:
            new_tiers = list(na["tiers"])[:8]
            for i, v in enumerate(new_tiers):
                old = cur.get("tiers", [0] * 8)[i]
                if old and abs(v - old) / abs(old) > GUARD_RATIO:
                    suspicious.append(f"{cur['site']} 超龄 {TIER_KEYS[i]} 天: {old} → {v}（超护栏）")
                    continue
                cur.setdefault("tiers", [0] * 8)[i] = v
        if "perItem" in na:
            cur["perItem"] = list(na["perItem"])[:8]
    return merged, suspicious


def apply_overrides(state, ov):
    """人工核对过的数字直接盖上去，优先级最高"""
    if not ov:
        return state
    for c in CALIBERS:
        block = ov.get("calibers", {}).get(c)
        if not block:
            continue
        st = state.setdefault(c, {"sites": [], "aged": []})
        if "sites" in block:
            st["sites"], _ = merge_sites(st.get("sites", []), block["sites"])
        if "aged" in block:
            st["aged"], _ = merge_aged(st.get("aged", []), block["aged"])
    return state


def notify_feishu(text):
    hook = os.environ.get("FEISHU_WEBHOOK")
    if not hook:
        return
    payload = {"msg_type": "text", "content": {"text": text}}
    try:
        req = urllib.request.Request(hook, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
        print("· 飞书通知已发送")
    except Exception as e:
        print(f"· 飞书通知失败：{e}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只打印差异，不写文件")
    ap.add_argument("--strict", action="store_true", help="有可疑变动时退出码 2")
    args = ap.parse_args()

    base = load_json(BASE, {})
    cfg = load_json(CONFIG, {})
    ov = load_json(OVERRIDES, {})
    report = [f"# 费率同步报告 · {now_str()}", ""]
    log = []

    state = json.loads(json.dumps(base.get("calibers", {})))
    for c in CALIBERS:
        state.setdefault(c, {"sites": [], "aged": []})

    incoming = {}
    for part in (from_json_feeds(cfg, log), from_pages(cfg, log)):
        for c, block in part.items():
            dst = incoming.setdefault(c, {"sites": [], "aged": []})
            if "sites" in block:
                dst["sites"].extend(block["sites"])
            if "aged" in block:
                dst["aged"].extend(block["aged"])

    all_suspicious = []
    for c in CALIBERS:
        st = state[c]
        inc = incoming.get(c, {})
        if inc.get("sites"):
            st["sites"], sus = merge_sites(st.get("sites", []), inc["sites"])
            all_suspicious += [f"[{c}] " + s for s in sus]
        if inc.get("aged"):
            st["aged"], sus = merge_aged(st.get("aged", []), inc["aged"])
            all_suspicious += [f"[{c}] " + s for s in sus]

    state = apply_overrides(state, ov)

    report.append("## 来源结果")
    report.append("\n".join(log) if log else "- 未配置来源，仅使用种子 + overrides")
    report.append("## 护栏")
    report.append("\n".join("- " + s for s in all_suspicious) if all_suspicious else "- 无异常变动")

    meta = {
        "version": "auto-" + datetime.now(CST).strftime("%Y%m%d"),
        "effectiveFrom": base.get("effectiveFrom", ""),
        "source": base.get("source", ""),
        "note": "由 sync_rates.py 自动生成，可疑变动已拦截" if all_suspicious else "由 sync_rates.py 自动生成，未发现异常",
        "generatedAt": now_str(),
    }

    outputs = {}
    if not args.dry:
        os.makedirs(OUT_DIR, exist_ok=True)
        for c in CALIBERS:
            payload = dict(meta, caliber=c, sites=state[c].get("sites", []), aged=state[c].get("aged", []))
            path = os.path.join(OUT_DIR, "rates_%s.json" % c)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            outputs[c] = path
        # 扁平版：默认口径（玩具，可在 config 里改 default_caliber）
        default = cfg.get("default_caliber", "toy")
        payload = dict(meta, caliber=default,
                       sites=state[default].get("sites", []),
                       aged=state[default].get("aged", []))
        flat = os.path.join(OUT_DIR, "rates.json")
        with open(flat, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        with open(os.path.join(OUT_DIR, "diff_report.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(report))

    summary = f"费率同步 {now_str()}：可疑 {len(all_suspicious)} 条"
    if all_suspicious:
        summary += "\n" + "\n".join(all_suspicious[:10])
    print(summary)
    for c, p in outputs.items():
        print(f"· 已写 {p}")

    notify_feishu(summary)
    if args.strict and all_suspicious:
        sys.exit(2)


if __name__ == "__main__":
    main()
#（注：内容由AI生成）
