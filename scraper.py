#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PTCG 日版图鉴 · 数据后端（定时抓取 -> 自有 JSON -> 网页拉自己的地址）

一条命令完成：
  抓远端卡表 -> 归一化成本图鉴 JSON -> 可选镜像卡图到自有存储 -> 输出增量报告

用法（详见 README.md）：
  python3 scraper.py sync                  # 增量同步全部弹（默认）
  python3 scraper.py sync --full           # 全量重建（含逐张卡详情）
  python3 scraper.py sync --sets M1L,M5 --full --images
  python3 scraper.py probe --code M6a      # 官网卡表页结构探测（校准官方源用）
  python3 scraper.py verify                # 校验产物 + 抽样测试卡图可访问
  python3 scraper.py selftest --fixtures ./fixtures   # 离线自测（无网络时验证归一化逻辑）

设计要点
  1) 双数据源，可插拔：
     - tcgdex（默认，开放 JSON 接口，含日文名/稀有度/HP/招式/卡图，官方卡表公开后数小时内入库）
     - official（宝可梦卡牌日文官网卡表页，零延迟官方级；SPA 站点，首次需 probe 校准选择器）
  2) 归一化后写入自己的 JSON（data/index.json + data/cards/{代号}.json），
     网页只认这一套 schema，换源不影响前端。
  3) 增量：用 data/state.json 记录每弹的卡数与最后同步时间，卡数没变就不重复抓逐张详情。
  4) 卡图镜像（--images）：把卡图下载到自己的 images/ 目录，彻底摆脱外链防盗链与失效风险。
"""

import argparse
import json
import os
import re
import shutil
import ssl
import sys
import time
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "config.yaml")


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def load_config(path):
    """读配置。优先 PyYAML；没装 yaml 时退化为内置默认值（config.yaml 仅作示例）。"""
    cfg = {}
    if os.path.exists(path):
        try:
            import yaml  # type: ignore
            with open(path, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
        except ImportError:
            sys.stderr.write("[warn] 未安装 PyYAML，使用内置默认配置（pip install -r requirements.txt 后生效）\n")
        except Exception as e:
            sys.stderr.write(f"[warn] 配置解析失败（{e}），使用内置默认配置\n")
    d = {
        "output_dir": os.path.join(HERE, "data"),
        "lang": "ja",
        "delay_ms": 350,
        "timeout": 25,
        "retries": 3,
        "ssl_verify": True,          # 公司/代理环境有 TLS 中间人时改 false
        "user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
        "sources": {"primary": "tcgdex", "fallback": "official"},
        "tcgdex": {
            "api": "https://api.tcgdex.net/v2",
            "images": "https://images.tcgdex.net/db",
            "sizes": ["small", "medium", "large"],
        },
        "official": {
            "enabled": False,
            "render": True,               # 官网是 SPA，需 Playwright 渲染
            "index_page": "https://portal.pokemon-card.com/cardlists/",
            "set_page": "https://portal.pokemon-card.com/cardlists/detail/{code}",
            "base_url": "https://portal.pokemon-card.com",
            "selectors": {
                "card_item": "",           # probe 后填，如 "li.cardList-item"
                "card_image": "",          # 如 ".cardList-item img"
                "card_name": "",
                "card_number": "",
                "card_rarity": "",
            },
        },
        "mirror_images": {"enabled": False, "size": "large", "dir": "images", "max_per_set": 0},
        # TCGdex serie -> 本图鉴世代分组
        "era_map": [
            ("MEGA", "Mega"), ("メガ", "Mega"), ("LEGEND", "LEGEND"), ("レジェンド", "LEGEND"),
            ("BW2", "BW强化"), ("BW", "BW"), ("BEST", "BW强化"), ("XY BREAK", "XY BREAK"),
            ("BREAK", "XY BREAK"), ("XY", "XY"), ("SUN&MOON", "SM"), ("SM", "SM"),
            ("ソードシールド", "剑盾"), ("SWSH", "剑盾"), ("SCARLETVIOLET", "SV"),
            ("SV", "SV"), ("EX", "ADV"), ("ADV", "ADV"), ("NEO", "neo"), ("レジェンドシリーズ", "LEGEND"),
        ],
        # 列表接口不返回 serie，用代号前缀兜底判定世代
        "era_prefix": [
            (r"^PMCG", "基础&扩张"), (r"^NEO", "neo"), (r"^E[0-9]", "EX"), (r"^ADV", "ADV"),
            (r"^PCG", "PCG"), (r"^L[0-9]", "LEGEND"), (r"^LL", "LEGEND"),
            (r"^BW", "BW"), (r"^SC$", "BW强化"), (r"^DS$", "BW强化"), (r"^EBB", "BW强化"),
            (r"^CS", "BW强化"), (r"^XY", "XY"), (r"^CP", "XY"),
            (r"^SM", "SM"), (r"^S[0-9]", "剑盾"), (r"^SV", "SV"), (r"^WCS", "SV"),
            (r"^M[0-9]", "Mega"), (r"^MF", "Mega"), (r"^MC", "Mega"), (r"^M-", "Mega"),
        ],
        # 远端代号 -> 本图鉴条目代号（便于与内置 96 条种子合并去重）
        "code_alias": {
            "SV11W": "SV11a / SV11b", "SV11B": "SV11a / SV11b",
            "M1L": "M1L / M1S", "M1S": "M1L / M1S",
            "BW1a": "BW1", "BW1b": "BW1",
            "XY1a": "XY1", "XY1b": "XY1",
            "L1a": "LB/LS/LD", "L1b": "LB/LS/LD", "L2": "LB/LS/LD", "L3": "LB/LS/LD",
            "SC": "BW-EX", "EBB": "BW-EX", "DS": "BW-SP",
            "S6a": "S6a", "SM12a": "SM7",
        },
    }
    return deep_merge(d, cfg)


def deep_merge(a, b):
    out = dict(a)
    for k, v in (b or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def log(msg):
    sys.stderr.write(msg.rstrip() + "\n")
    sys.stderr.flush()


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Http:
    def __init__(self, cfg):
        self.cfg = cfg
        self.ctx = None
        if not cfg.get("ssl_verify", True):
            self.ctx = ssl.create_default_context()
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE
        self.last = 0.0
        self.cache_hits = 0
        self.hits = 0

    def get(self, url, binary=False, quiet=False):
        wait = (self.cfg["delay_ms"] / 1000.0) - (time.time() - self.last)
        if wait > 0:
            time.sleep(wait)
        err = None
        for attempt in range(1, self.cfg["retries"] + 1):
            req = urllib.request.Request(url, headers={
                "User-Agent": self.cfg["user_agent"],
                "Accept-Language": "ja,en;q=0.8,zh;q=0.6",
                "Referer": "https://portal.pokemon-card.com/",
            })
            try:
                with urllib.request.urlopen(req, timeout=self.cfg["timeout"], context=self.ctx) as r:
                    data = r.read()
                    self.last = time.time()
                    self.hits += 1
                    if not quiet:
                        log(f"    GET {url}  ({len(data)} bytes)")
                    if binary:
                        return data
                    return data.decode("utf-8", "replace")
            except Exception as e:            # URLError / HTTPError / timeout
                err = e
                self.last = time.time()
                if attempt < self.cfg["retries"]:
                    time.sleep(min(2 ** attempt, 8))
        raise RuntimeError(f"请求失败 {url}: {err}")


# --------------------------------------------------------------------------- #
# 数据源：TCGdex
# --------------------------------------------------------------------------- #
class TcgdexSource:
    name = "tcgdex"
    supports_card_detail = True

    def __init__(self, cfg, http):
        self.cfg, self.http = cfg, http
        self.api = cfg["tcgdex"]["api"].rstrip("/")
        self.img = cfg["tcgdex"]["images"].rstrip("/")
        self.lang = cfg.get("lang", "ja")

    def list_sets(self):
        raw = json.loads(self.http.get(f"{self.api}/{self.lang}/sets"))
        out = []
        for s in raw:
            cc = s.get("cardCount") or {}
            out.append({
                "remote_id": s["id"],
                "name_ja": s.get("name") or "",
                "total": cc.get("total"),
                "official": cc.get("official"),
                "serie": serie_text(s.get("serie")),
                "logo": s.get("symbol") or "",
                "date": s.get("releaseDate") or "",
                "source": self.name,
            })
        return out

    def set_detail(self, sid):
        d = json.loads(self.http.get(f"{self.api}/{self.lang}/sets/{urllib.parse.quote(sid)}", quiet=True))
        cc = d.get("cardCount") or {}
        d["symbol"] = d.get("symbol") or ""
        return {
            "remote_id": d.get("id") or sid,
            "name_ja": d.get("name") or "",
            "total": cc.get("total"),
            "official": cc.get("official"),
            "serie": serie_text(d.get("serie")),
            "logo": d.get("symbol") or "",
            "date": d.get("releaseDate") or "",
            "cards": [{"id": c.get("id"), "localId": c.get("localId"), "name": c.get("name") or ""}
                      for c in d.get("cards", [])],
            "source": self.name,
        }

    def card_detail(self, sid, local_id):
        cid = f"{sid}-{str(local_id).zfill(3)}"
        try:
            d = json.loads(self.http.get(f"{self.api}/{self.lang}/cards/{urllib.parse.quote(cid)}", quiet=True))
        except Exception as e:
            log(f"    [warn] 单卡详情失败 {cid}: {e}")
            return None
        return normalize_tcgdex_card(d, sid, self.img, self.cfg)

    def image_urls(self, sid, local_id, variant_id=None):
        cid = f"{sid}-{str(local_id).zfill(3)}"
        stem = variant_id or self.cfg["mirror_images"].get("size", "large")
        return {
            "small": f"{self.img}/{self.lang}/{sid}/{cid}/small.png",
            "medium": f"{self.img}/{self.lang}/{sid}/{cid}/medium.png",
            "large": f"{self.img}/{self.lang}/{sid}/{cid}/large.png",
            "variant": (f"{self.img}/{self.lang}/{self.lang}/{sid}/{cid}/{variant_id}.webp" if variant_id else ""),
        }

    def download(self, url):
        return self.http.get(url, binary=True, quiet=True)


def normalize_tcgdex_card(d, sid, img_root, cfg):
    lang = cfg.get("lang", "ja")
    local = d.get("localId") or (d.get("id", "").split("-")[-1])
    cid = d.get("id") or f"{sid}-{str(local).zfill(3)}"
    def u(size):
        return f"{img_root}/{lang}/{sid}/{cid}/{size}.png"
    variants = []
    for v in d.get("variants_detailed", []) or []:
        vid = v.get("variantId")
        if vid:
            variants.append({"type": v.get("type"), "size": v.get("size"), "variant_id": vid,
                             "image": f"{img_root}/{lang}/{sid}/{cid}/{vid}.webp"})
    return {
        "id": cid, "localId": str(local), "name": d.get("name") or "",
        "category": d.get("category") or "", "rarity": d.get("rarity") or "",
        "hp": d.get("hp"), "types": d.get("types") or [], "stage": d.get("stage") or "",
        "evolve_from": d.get("evolveFrom") or "", "dex_id": d.get("dexId") or [],
        "illustrator": d.get("illustrator") or "", "regulation_mark": d.get("regulationMark") or "",
        "attacks": [{"name": a.get("name"), "cost": a.get("cost") or [],
                     "damage": a.get("damage"), "effect": a.get("effect") or ""}
                    for a in d.get("attacks", []) or []],
        "abilities": [{"name": ab.get("name"), "type": ab.get("type"), "effect": ab.get("effect") or ""}
                      for ab in d.get("abilities", []) or []],
        "weaknesses": [w.get("type") + (" " + str(w.get("value")) if w.get("value") else "")
                       for w in d.get("weaknesses", []) or []],
        "resistances": [w.get("type") for w in d.get("resistances", []) or []],
        "retreat": d.get("retreat"),
        "pricing": {k: (v or {}).get("avg") for k, v in (d.get("pricing") or {}).items() if isinstance(v, dict)},
        "updated": d.get("updated") or "",
        "image_small": u("small"), "image_medium": u("medium"), "image_large": u("large"),
        "image_main": u("large"), "variants": variants,
    }


# --------------------------------------------------------------------------- #
# 数据源：宝可梦卡牌日文官网（官方级零延迟；SPA 站点需一次性校准选择器）
# --------------------------------------------------------------------------- #
class OfficialSource:
    name = "official"
    supports_card_detail = False      # 卡表页一次给全，无逐张详情接口
    JSON_HINT = re.compile(r'(https?:)?//[^\s"\'<>)]+\.(?:json|js)(?:\?[^\s"\'<>)]*)?|/api/[^\s"\'<>)]+', re.I)
    IMG_HINT = re.compile(r'(https?:)?//[^\s"\'<>)]*(card|image|cdn)[^\s"\'<>)]*\.(?:png|webp|jpg)[^\s"\'<>)]*', re.I)

    def __init__(self, cfg, http):
        self.cfg, self.http = cfg, http
        self.o = cfg["official"]

    def _fetch(self, url):
        if self.o.get("render"):
            try:
                from playwright.sync_api import sync_playwright          # type: ignore
            except ImportError:
                raise RuntimeError("官网是 SPA，需要渲染：pip install playwright && playwright install chromium")
            with sync_playwright() as p:
                b = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                pg = b.new_page(user_agent=self.cfg["user_agent"], locale="ja-JP")
                pg.goto(url, wait_until="networkidle", timeout=60000)
                html = pg.content()
                b.close()
            return html
        return self.http.get(url)

    def probe(self, code=None):
        url = (self.o["set_page"].format(code=code) if code else self.o["index_page"])
        log(f"[probe] 抓取 {url}（render={bool(self.o.get('render'))}）")
        html = self._fetch(url)
        open(os.path.join(self.cfg["output_dir"], "probe_last.html"), "w", encoding="utf-8").write(html)
        log(f"[probe] 页面长度 {len(html)} 字符，已存 data/probe_last.html")
        marks = [k for k in ("__NUXT__", "__NEXT_DATA__", "window.__INITIAL_STATE__", "application/json",
                             "cardList", "card-list", "card_image", "cardImage") if k in html]
        log(f"[probe] 命中的结构标记: {marks or '（无，可能是纯 CSR）'}")
        apis = sorted(set(m.group(0) for m in self.JSON_HINT.finditer(html)))[:25]
        log("[probe] 页面内疑似数据接口/JSON（可直接填进 config.yaml 的 official.api）:")
        for a in apis:
            log("   - " + a)
        imgs = sorted(set(m.group(0) for m in self.IMG_HINT.finditer(html)))[:15]
        log("[probe] 疑似卡图 CDN 前缀:")
        for i in imgs:
            log("   - " + i)
        cls = re.findall(r'class="([^"]{3,60})"', html)
        cand = [c for c in cls if re.search(r'card|list|item|detail', c, re.I)]
        freq = {}
        for c in cand:
            freq[c] = freq.get(c, 0) + 1
        top = sorted(freq.items(), key=lambda x: -x[1])[:20]
        log("[probe] 高频候选选择器（class 出现次数，用于 official.selectors.card_item）:")
        for c, n in top:
            log(f"   - .{c.strip()}  ×{n}")
        if re.search(r'(アクセス|認証|deny|forbidden|robot)', html[:2000], re.I):
            log("[probe][warn] 疑似被 WAF/反爬拦截：请降低频率、换出口 IP，或改用 --render")
        log("[probe] 校准完成后：config.yaml 里 official.enabled: true，并填 selectors；再跑 sync --source official")

    def list_sets(self):
        html = self._fetch(self.o["index_page"])
        if self.o.get("api"):                                    # 探到真实 JSON 接口时优先用它
            data = json.loads(self.http.get(self.o["api"]))
            return [self._from_api(x) for x in data]
        items = re.findall(r'href="([^"]*(?:cardlists|set)[^"]*)"', html)
        out = []
        for h in dict.fromkeys(items):
            code = re.sub(r'[/\s]+$', '', h.rstrip('/')).split('/')[-1]
            if code and len(code) <= 24:
                out.append({"remote_id": code, "url": urllib.parse.urljoin(self.o["base_url"], h),
                            "name_ja": "", "total": None, "official": None,
                            "serie": "", "date": "", "source": self.name})
        return out

    def _from_api(self, x):
        return {"remote_id": str(x.get("codename") or x.get("id") or ""),
                "name_ja": x.get("name") or x.get("set_name") or "",
                "total": x.get("count") or x.get("total"), "official": x.get("official"),
                "serie": x.get("generation") or x.get("serie") or "",
                "date": x.get("release") or x.get("releaseDate") or "", "source": self.name}

    def set_detail(self, sid):
        url = self.o["set_page"].format(code=sid)
        html = self._fetch(url)
        sel = self.o.get("selectors") or {}
        if not sel.get("card_item"):
            raise RuntimeError("official.selectors.card_item 未配置：先跑 `python3 scraper.py probe --code <代号>` 校准")
        from bs4 import BeautifulSoup                              # type: ignore
        soup = BeautifulSoup(html, "html.parser")
        title = (soup.title.get_text(strip=True) if soup.title else "")
        cards, seen = [], set()
        for it in soup.select(sel["card_item"]):
            img = it.select_one(sel["card_image"]) if sel.get("card_image") else it.find("img")
            if not img:
                continue
            src = img.get("data-src") or img.get("src") or ""
            src = urllib.parse.urljoin(self.o["base_url"], src)
            num_el = it.select_one(sel["card_number"]) if sel.get("card_number") else None
            nm_el = it.select_one(sel["card_name"]) if sel.get("card_name") else None
            local = (num_el.get_text(strip=True) if num_el else "") or re.sub(r'\.(png|webp|jpg).*$', '', src.split("/")[-1])
            local = local.split("/")[-1]
            if local in seen:
                continue
            seen.add(local)
            cards.append({"id": f"{sid}-{local}", "localId": local,
                          "name": nm_el.get_text(strip=True) if nm_el else "",
                          "image_main": src, "image_large": src,
                          "image_medium": src, "image_small": src,
                          "rarity": (it.select_one(sel["card_rarity"]).get_text(strip=True)
                                     if sel.get("card_rarity") and it.select_one(sel["card_rarity"]) else ""),
                          "types": [], "attacks": [], "abilities": [], "variants": [], "category": ""})
        return {"remote_id": sid, "name_ja": title, "total": len(cards), "official": len(cards),
                "serie": "", "date": "", "cards": cards, "source": self.name}

    def card_detail(self, sid, local_id):
        return None      # 官网卡表页已含展示所需字段，无需二次请求


# --------------------------------------------------------------------------- #
# 同步
# --------------------------------------------------------------------------- #
def serie_text(x):
    """TCGdex 的 serie 在列表接口里为 None，在详情接口里是 {id,name} 对象。"""
    if isinstance(x, dict):
        return (x.get("name") or x.get("id") or "")
    return x or ""


def infer_era(serie, code, cfg):
    txt = serie_text(serie)
    up = txt.upper()
    for key, era in cfg["era_map"]:
        if key.upper() in up:
            return era
    cid = str(code or "").upper()
    for pat, era in cfg.get("era_prefix", []):
        if re.match(pat, cid):
            return era
    return "其他"


def pick_source(cfg, http, force=None):
    order = [force] if force else [cfg["sources"]["primary"], cfg["sources"].get("fallback")]
    objs = {"tcgdex": TcgdexSource, "official": OfficialSource}
    last_err = None
    for name in order:
        if not name:
            continue
        if name == "official" and not cfg["official"].get("enabled"):
            log(f"[skip] 官方源未启用（config.yaml: official.enabled）")
            continue
        src = objs[name](cfg, http)
        try:
            src.list_sets()
            log(f"[source] 使用数据源：{name}")
            return src
        except Exception as e:
            last_err = e
            log(f"[warn] 数据源 {name} 不可用：{e}")
    raise SystemExit(f"所有数据源都不可用：{last_err}")


def load_state(out):
    p = os.path.join(out, "state.json")
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            pass
    return {"sets": {}, "runs": []}


def save_state(out, st):
    json.dump(st, open(os.path.join(out, "state.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)


def mirror_card_images(cfg, src, sid, cards):
    m = cfg["mirror_images"]
    if not m.get("enabled"):
        return
    root = os.path.join(cfg["output_dir"], m.get("dir", "images"), sid)
    os.makedirs(root, exist_ok=True)
    limit = int(m.get("max_per_set") or 0)
    n = 0
    for c in cards:
        if limit and n >= limit:
            break
        size = m.get("size", "large")
        url = c.get(f"image_{size}") or c.get("image_large") or c.get("image_main")
        if not url:
            continue
        fn = os.path.join(root, f"{c['id']}.png")
        if os.path.exists(fn) and os.path.getsize(fn) > 1000:
            c["image_local"] = f"images/{sid}/{c['id']}.png"
            continue
        try:
            data = src.download(url) if hasattr(src, "download") else src.http.get(url, binary=True, quiet=True)
            open(fn, "wb").write(data)
            c["image_local"] = f"images/{sid}/{c['id']}.png"
            n += 1
        except Exception as e:
            log(f"    [warn] 卡图镜像失败 {url}: {e}")


def cmd_sync(args):
    cfg = load_config(args.config)
    if getattr(args, "insecure", False):
        cfg["ssl_verify"] = False
    out = os.path.abspath(args.out or cfg["output_dir"])
    os.makedirs(os.path.join(out, "cards"), exist_ok=True)
    http = Http(cfg)
    src = pick_source(cfg, http, args.source)
    state = load_state(out)

    sets = src.list_sets()
    if args.sets:
        want = {s.strip().upper() for s in args.sets.split(",") if s.strip()}
        sets = [s for s in sets if str(s["remote_id"]).upper() in want]
    if args.limit:
        sets = sets[: args.limit]
    log(f"[sync] 远端弹数 {len(sets)}（源 {src.name}），增量模式 {'关闭' if args.full else '开启'}")

    index, added, refreshed, skipped, failed = [], 0, 0, 0, 0
    for i, s in enumerate(sets, 1):
        sid = s["remote_id"]
        if not sid:
            continue
        detail = None
        try:
            detail = src.set_detail(sid)
        except Exception as e:
            log(f"  [{i}/{len(sets)}] {sid} set_detail 失败：{e}")
        detail = detail or {}
        if args.since:
            d0 = detail.get("date") or s.get("date") or ""
            if d0 and d0 < args.since:
                skipped += 1
                continue
        cards = detail.get("cards") or []
        total = detail.get("total") or s.get("total") or len(cards)
        prev = state["sets"].get(sid, {})
        cpath = os.path.join(out, "cards", f"{sid}.json")
        need_cards = args.full or args.detail or (not os.path.exists(cpath)) or (prev.get("total") != total)

        if need_cards and getattr(src, "supports_card_detail", True) and cards:
            full = []
            for c in cards:
                d = src.card_detail(sid, c.get("localId") or c["id"].split("-")[-1]) if (args.full or args.detail) else None
                full.append(d or {"id": c["id"], "localId": c.get("localId"), "name": c.get("name"),
                                  "image_large": src.image_urls(sid, c.get("localId"))["large"],
                                  "image_medium": src.image_urls(sid, c.get("localId"))["medium"],
                                  "image_small": src.image_urls(sid, c.get("localId"))["small"],
                                  "rarity": "", "attacks": [], "abilities": [], "variants": []})
            cards = full
            log(f"  [{i}/{len(sets)}] {sid} {detail.get('name_ja','')} -> 抓取 {len(cards)} 张卡")
            refreshed += 1
        elif os.path.exists(cpath) and not args.full and prev.get("total") == total:
            skipped += 1
        else:
            refreshed += 1

        if cards:
            if args.images:
                mirror_card_images(cfg, src, sid, cards)
            payload = {"set_id": sid, "name_ja": detail.get("name_ja") or s.get("name_ja") or "",
                       "name_cn": "", "date": detail.get("date") or s.get("date") or "",
                       "serie": serie_text(detail.get("serie") or s.get("serie")),
                       "total": total, "official_count": detail.get("official") or s.get("official"),
                       "source": (detail.get("source") or src.name), "fetched_at": now_iso(),
                       "cards": cards}
            json.dump(payload, open(cpath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

        entry = {
            "id": sid,
            "code": cfg["code_alias"].get(str(sid), str(sid)),
            "name_ja": detail.get("name_ja") or s.get("name_ja") or "",
            "date": detail.get("date") or s.get("date") or "",
            "serie": serie_text(detail.get("serie") or s.get("serie")),
            "era": infer_era(detail.get("serie") or s.get("serie"), sid, cfg),
            "logo": detail.get("logo") or s.get("logo") or "",
            "total": total, "official_count": detail.get("official") or s.get("official"),
            "card_file": f"cards/{sid}.json" if cards else "",
            "source": detail.get("source") or src.name,
            "synced_at": now_iso(),
        }
        index.append(entry)
        if not prev:
            added += 1
        state["sets"][sid] = {"total": total, "last_sync": now_iso(),
                              "first_seen": prev.get("first_seen") or now_iso(),
                              "remote_updated": max([c.get("updated") or "" for c in cards] or [""])}
        if not cards and not os.path.exists(cpath):
            failed += 1

    # 保留已有的旧条目（本次未抓到的弹不丢）
    old_p = os.path.join(out, "index.json")
    if os.path.exists(old_p) and not args.full:
        try:
            have = {e["id"] for e in index}
            for e in json.load(open(old_p, encoding="utf-8")).get("sets", []):
                if e.get("id") not in have:
                    index.append(e)
        except Exception:
            pass

    index.sort(key=lambda e: (e.get("date") or "9999", str(e["id"])))
    doc = {"meta": {"generated_at": now_iso(), "source": src.name, "lang": cfg.get("lang", "ja"),
                    "counts": {"sets": len(index), "cards": sum(int(e.get("total") or 0) for e in index)},
                    "schema": "ptcg-illustrated-index/v1"},
           "sets": index}
    json.dump(doc, open(old_p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    state["runs"].append({"at": now_iso(), "source": src.name, "sets": len(index),
                          "added": added, "refreshed": refreshed, "skipped": skipped, "failed": failed})
    state["runs"] = state["runs"][-50:]
    save_state(out, state)

    log("\n================ 同步完成 ================")
    log(f"  产物目录 : {out}")
    log(f"  index    : index.json（{len(index)} 弹 / {doc['meta']['counts']['cards']} 张卡）")
    log(f"  本次     : 新增 {added} · 刷新 {refreshed} · 跳过 {skipped} · 无卡表 {failed}")
    log(f"  网页配置 : DATA_BASE_URL = https://你的域名或仓库raw地址/data")
    log("==========================================")
    if added:
        new_ids = [e["id"] for e in index if state["sets"][e["id"]]["first_seen"] == state["sets"][e["id"]]["last_sync"]]
        log("  新发现的弹：" + ", ".join(new_ids[:20]) + (" …" if len(new_ids) > 20 else ""))


def cmd_verify(args):
    cfg = load_config(args.config)
    if getattr(args, "insecure", False):
        cfg["ssl_verify"] = False
    out = os.path.abspath(args.out or cfg["output_dir"])
    ip = os.path.join(out, "index.json")
    if not os.path.exists(ip):
        raise SystemExit(f"找不到 {ip}，先跑 sync")
    doc = json.load(open(ip, encoding="utf-8"))
    http = Http(cfg)
    ok = bad = 0
    log(f"[verify] index：{len(doc['sets'])} 弹，meta={doc['meta'].get('generated_at')}")
    missing = [e["id"] for e in doc["sets"] if e.get("card_file") and
               not os.path.exists(os.path.join(out, e["card_file"]))]
    log(f"[verify] 卡表文件缺失：{missing or '无'}")
    for e in doc["sets"][: args.sample]:
        if not e.get("card_file"):
            continue
        d = json.load(open(os.path.join(out, e["card_file"]), encoding="utf-8"))
        cs = d.get("cards") or []
        if not cs:
            log(f"  - {e['id']}: 卡表为空")
            bad += 1
            continue
        url = cs[0].get("image_local") or cs[0].get("image_large") or cs[0].get("image_main")
        if url and url.startswith("http"):
            try:
                http.get(url, binary=True, quiet=True)
                log(f"  - {e['id']}: {len(cs)} 张卡，卡图可访问 ✓")
                ok += 1
            except Exception as ex:
                log(f"  - {e['id']}: {len(cs)} 张卡，卡图访问失败 ✗（{ex}）→ 建议开 mirror_images.enabled 镜像到本地")
                bad += 1
        else:
            log(f"  - {e['id']}: {len(cs)} 张卡，卡图为本地路径 {url}")
            ok += 1
    log(f"[verify] 通过 {ok} · 异常 {bad}")


def cmd_probe(args):
    cfg = load_config(args.config)
    if getattr(args, "insecure", False):
        cfg["ssl_verify"] = False
    if args.render:
        cfg["official"]["render"] = True
    OfficialSource(cfg, Http(cfg)).probe(args.code)


def cmd_selftest(args):
    """离线自测：用已下载的接口样本验证归一化与产物写出（无网络也能跑）。"""
    cfg = load_config(args.config)
    fx = os.path.abspath(args.fixtures)
    out = os.path.abspath(args.out or os.path.join(HERE, "data_selftest"))
    os.makedirs(os.path.join(out, "cards"), exist_ok=True)

    class FakeSrc:
        name = "fixture(tcgdex)"
        supports_card_detail = True

        def list_sets(self):
            d = json.load(open(os.path.join(fx, "tcgdex_ja_sets.json"), encoding="utf-8"))
            return [{"remote_id": s["id"], "name_ja": s.get("name"), "total": (s.get("cardCount") or {}).get("total"),
                     "official": (s.get("cardCount") or {}).get("official"), "serie": serie_text(s.get("serie")),
                     "logo": s.get("symbol") or "",
                     "date": s.get("releaseDate") or "", "source": self.name} for s in d]

        def set_detail(self, sid):
            p = os.path.join(fx, "m1l.json")
            if sid.upper() == "M1L":
                d = json.load(open(p, encoding="utf-8"))
                cc = d.get("cardCount") or {}
                return {"remote_id": d["id"], "name_ja": d.get("name"), "total": cc.get("total"),
                        "official": cc.get("official"), "serie": serie_text(d.get("serie")),
                        "logo": d.get("symbol") or "", "date": d.get("releaseDate"),
                        "cards": [{"id": c["id"], "localId": c["localId"], "name": c["name"]} for c in d["cards"]],
                        "source": self.name}
            return {"remote_id": sid, "name_ja": "", "total": 0, "official": 0, "serie": "",
                    "logo": "", "date": "", "cards": [], "source": self.name}

        def card_detail(self, sid, local):
            p = os.path.join(fx, "card_a.json")
            if sid.upper() == "M1L" and str(local) == "003":
                return normalize_tcgdex_card(json.load(open(p, encoding="utf-8")), sid,
                                             "https://images.tcgdex.net/db", cfg)
            return None

        def image_urls(self, sid, local):
            cid = f"{sid}-{str(local).zfill(3)}"
            r = "https://images.tcgdex.net/db/ja/" + sid + "/" + cid
            return {"small": r + "/small.png", "medium": r + "/medium.png", "large": r + "/large.png"}

    global pick_source
    _real = pick_source
    pick_source = lambda cfg, http, force=None: FakeSrc()
    try:
        ns = argparse.Namespace(full=True, detail=True, images=False, source=None, sets=None,
                                since=None, limit=None, config=args.config, out=out)
        cmd_sync(ns)
    finally:
        pick_source = _real
    d = json.load(open(os.path.join(out, "index.json"), encoding="utf-8"))
    m = [e for e in d["sets"] if e["id"] == "M1L"][0]
    c = json.load(open(os.path.join(out, "cards", "M1L.json"), encoding="utf-8"))
    one = [x for x in c["cards"] if x["id"] == "M1L-003"][0]
    log("\n[selftest] 断言：")
    log(f"  弹数条目 = {len(d['sets'])}（远端样本 204）")
    log(f"  M1L: name_ja={m['name_ja']} date={m['date']} total={m['total']} era={m['era']}")
    log(f"  M1L 卡数 = {len(c['cards'])}；M1L-003 = {one['name']} / {one['rarity']} / HP{one['hp']} / 招式{len(one['attacks'])}")
    assert m["date"] == "2025-08-01" and len(c["cards"]) == 92
    assert one["image_large"].endswith("M1L/M1L-003/large.png") and one["variants"]
    log("[selftest] 全部断言通过 ✓")


def main():
    # 公共参数：子命令里用 SUPPRESS，避免子解析器把主解析器已解析的值覆盖成默认值
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS)
    common.add_argument("--out", default=argparse.SUPPRESS, help="产物目录，默认取 config.output_dir")
    common.add_argument("--insecure", action="store_true", help="跳过 TLS 校验（代理环境用）")

    ap = argparse.ArgumentParser(description="PTCG 日版图鉴数据后端")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--out", default=None, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("sync", help="抓取并写出 JSON", parents=[common])
    p.add_argument("--full", action="store_true", help="全量重建（含逐张卡详情）")
    p.add_argument("--detail", action="store_true", help="抓逐张卡详情（稀有度/HP/招式）")
    p.add_argument("--images", action="store_true", help="镜像卡图到自有存储")
    p.add_argument("--source", choices=["tcgdex", "official"], help="强制指定数据源")
    p.add_argument("--sets", help="只同步这些代号，逗号分隔，如 M1L,M5,M6a")
    p.add_argument("--since", help="只同步发售日 >= 该日期的弹，如 2025-01-01")
    p.add_argument("--limit", type=int, help="只处理前 N 个弹（调试用）")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("probe", help="官网卡表页结构探测（校准官方源）", parents=[common])
    p.add_argument("--code", help="某个弹的代号，如 M6a")
    p.add_argument("--render", action="store_true", help="用 Playwright 渲染后再探测")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("verify", help="校验产物与卡图可达性", parents=[common])
    p.add_argument("--sample", type=int, default=5, help="抽样检查的弹数")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("selftest", help="离线自测（用接口样本验证归一化逻辑）", parents=[common])
    p.add_argument("--fixtures", default=os.path.join(HERE, "fixtures"), help="样本目录")
    p.set_defaults(func=cmd_selftest)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
