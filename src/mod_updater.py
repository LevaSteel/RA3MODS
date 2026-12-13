# -*- coding: utf-8 -*-
"""
模组更新核心（独立于启动器，方便先测后并）

跟"替换 exe"完全是两套事：
- 目标是 Mods 目录下的一个模组文件夹，不是单个文件，所以没有换壳脚本这套；
- 但模组目录名来自入口 skudef 的文件名，新版本 skudef 常带版本号，
  不给"目标目录"就会出现"多装一个"而不是"更新旧的"；
- 必须能回滚：解压到同盘临时目录 → 自检 add-big 引用 → 旧目录改名备份 →
  新目录就位 → 成功再删备份，中途失败退回旧目录。

对外函数：
  mod_fetch_manifest(url)                     取模组清单（列表）
  mod_state_read(mods_dir) / mod_state_get()  本地已装版本
  mod_game_running()                          游戏在不在跑
  mod_install(zip, mods_dir, entry, mode)     装/更新一个模组
mode:
  "replace" 覆盖安装（装成功才删旧目录）
  "keep"    保留旧版（新版本装到带版本号的目录，两个并存）
"""
import json
import os
import re
import shutil
import subprocess
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urljoin

from updater_core import upd_quote_url, upd_sha256_file

MOD_STATE_NAME = ".ra3mod_state.json"      # 放在 Mods 目录里，跟模组平级
MOD_TMP_PREFIX = ".ra3mod_tmp_"            # 临时目录前缀，失败可一眼看出来
MOD_BACKUP_TAG = ".old-"                   # 覆盖安装时的备份后缀


# ---------- skudef 小工具（和启动器里的解析保持同一套规则） ----------
def _skudef_lines(path):
    """skudef 是纯文本，先按 utf-8-sig 读，读不动退 GBK。"""
    data = path.read_bytes()
    for enc in ("utf-8-sig", "gbk"):
        try:
            return data.decode(enc).splitlines()
        except UnicodeDecodeError:
            continue
    return []


def _refs(lines, key):
    """抓 add-big / add-config 后面的第一个参数（路径），忽略其它开关。"""
    out = []
    for line in lines:
        s = line.strip()
        if s.lower().startswith(key.lower()):
            rest = s[len(key):].strip()
            if rest:
                out.append(rest.split()[0].strip('"'))
    return out


def _safe_folder(name):
    """目录名里不能有 \\ / : * ? " < > |，换掉；空的话给个兜底。"""
    name = re.sub(r'[\\/:*?"<>|]', "_", str(name)).strip().strip(".")
    return name or "未命名模组"


def _entry_skudef(folder):
    """入口 skudef：没被别的 skudef 用 add-config 引用的那个。"""
    skudefs = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".skudef"]
    if not skudefs:
        return None
    used = set()
    for sk in skudefs:
        for ref in _refs(_skudef_lines(sk), "add-config"):
            used.add(Path(ref.replace("\\", "/")).name.lower())
    cands = [p for p in skudefs if p.name.lower() not in used]
    if not cands:
        # 全被引用时退一步：别挑语言基础那种
        cands = [p for p in skudefs if not p.stem.lower().startswith("lang")] or skudefs
    return cands[0]


def _mod_roots(base):
    """模组根 = 同一层同时有 .skudef 和 .big/.lyi 的目录。"""
    roots = []
    for dirpath, _, filenames in os.walk(str(base)):
        folder = Path(dirpath)
        exts = {Path(f).suffix.lower() for f in filenames}
        if ".skudef" in exts and (".big" in exts or ".lyi" in exts):
            roots.append(folder)
    return roots


def _missing_refs(root):
    """自检：每个 skudef 里 add-big 指到的文件都得在，缺了别装，免得进游戏黑屏。"""
    missing = []
    for sk in root.rglob("*"):
        if not sk.is_file() or sk.suffix.lower() != ".skudef":
            continue
        for ref in _refs(_skudef_lines(sk), "add-big"):
            rel = ref.replace("\\", os.sep)
            if (sk.parent / rel).exists():
                continue
            base = Path(ref.replace("\\", "/")).name.lower()
            if not any(p.is_file() and p.name.lower() == base for p in root.rglob("*")):
                missing.append("%s → %s" % (sk.name, ref))
    return missing


# ---------- 本地状态（哪个模组装的是哪个版本） ----------
def mod_state_read(mods_dir):
    p = Path(mods_dir) / MOD_STATE_NAME
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"mods": {}}


def mod_state_get(mods_dir, mod_id):
    return mod_state_read(mods_dir).get("mods", {}).get(str(mod_id), {})


def mod_state_write(mods_dir, data):
    """先写 .tmp 再 os.replace，写一半断电不会把老记录毁了。"""
    p = Path(mods_dir) / MOD_STATE_NAME
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


# ---------- 游戏是否在跑 ----------
def mod_game_running(exe_name="RA3.exe"):
    """
    游戏开着时 .big 被独占读，覆盖写入会失败，所以更新前先问一句。
    tasklist 只按镜像名精确过滤，再判断输出里有没有这个进程名。
    """
    try:
        # 输出按系统 ANSI（中文 Windows 是 cp936）解，别用 UTF-8，否则 tasklist 的中文提示会炸
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq %s" % exe_name, "/NH"],
                             capture_output=True, timeout=10,
                             creationflags=0x08000000).stdout
        return exe_name.lower() in out.decode("mbcs", "ignore").lower()
    except Exception:
        return False       # 查不到就当没开，别把更新卡死


# ---------- 清单 ----------
def mod_fetch_manifest(url, timeout=10, nocache=True):
    """
    取模组清单，兼容两种写法：
      A 本项目格式：{"mods":[{id,name,version,folder,url,size,sha256,notes}]}
      B 仓库里现有的：{"mods":[{id,name,version,description,download_url}]}
    字段统一规整成 A 的形状；缺 size/sha256 时给 None（界面会提示"无法校验"）。
    """
    import urllib.request
    # 清单地址本身一般不带中文；这里先补时间戳破 raw 的 5 分钟缓存，再统一转义
    request_url = url + ("&" if "?" in url else "?") + "t=%d" % int(time.time()) if nocache else url
    request_url = upd_quote_url(request_url)
    req = urllib.request.Request(request_url,
                                 headers={"User-Agent": "RA3ModLauncher-Updater/1.0",
                                          "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8-sig"))
    items = data.get("mods") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("清单格式不认识：找不到 mods 数组")

    out = []
    for e in items:
        if not isinstance(e, dict):
            continue
        raw_url = e.get("url") or e.get("download_url")
        mod_id = e.get("id") or e.get("mod_id")
        if not raw_url or not mod_id:
            continue
        def _num(v):
            try:
                return int(v) if v not in (None, "") else None
            except (TypeError, ValueError):
                return None
        out.append({
            "id": str(mod_id),
            "name": e.get("name") or str(mod_id),
            "version": str(e.get("version") or ""),
            "folder": e.get("folder") or "",
            "url": upd_quote_url(urljoin(url, str(raw_url))),
            "size": _num(e.get("size")),
            "sha256": (e.get("sha256") or "").lower() or None,
            "notes": e.get("notes") or e.get("description") or "",
        })
    # 空清单是合法状态（刚建好还没发包），不报错，交给界面说"0 条"
    if items and not out:
        raise ValueError("清单里有条目但都不合法（id 和下载地址是必须的）")
    return out


# ---------- 解压 ----------
def _safe_extract(zip_path, dest):
    """自己解压：挡掉 .. 和绝对路径，防 zip 往外写文件。"""
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            name = info.filename.replace("\\", "/")
            parts = [p for p in name.split("/") if p not in ("", ".", "..")]
            if not parts:
                continue
            target = Path(dest).joinpath(*parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(target, "wb") as f:
                shutil.copyfileobj(src, f)
            # 时间戳照包里的，方便以后比对是谁更新的
            try:
                ts = time.mktime(info.date_time + (0, 0, -1))
                os.utime(target, (ts, ts))
            except Exception:
                pass


def _unique_path(base):
    """目标已存在就在后面加 -2、-3，不覆盖不重名的东西。"""
    if not base.exists():
        return base
    for i in range(2, 100):
        cand = base.with_name("%s-%d" % (base.name, i))
        if not cand.exists():
            return cand
    raise ValueError("同名目录太多了：%s" % base.name)


# ---------- 安装 / 更新 ----------
def mod_install(zip_path, mods_dir, entry, mode="replace", game_check=True):
    """
    把 zip 装成一个模组目录，返回结果字典。

    entry 至少要有 id；folder/version 有就用，没有就按包里的入口 skudef 推。
    mode="replace"：旧目录改名备份 → 新目录就位 → 成功删备份；
    mode="keep"   ：新版本装到带版本号的目录，旧的原地不动。
    """
    zip_path, mods_dir = Path(zip_path), Path(mods_dir)
    mod_id = str(entry.get("id") or "").strip()
    if not mod_id:
        raise ValueError("清单条目缺少 id")
    version = str(entry.get("version") or "")
    if game_check and mod_game_running():
        raise RuntimeError("游戏正在运行（RA3.exe），关掉游戏再更新模组")

    mods_dir.mkdir(parents=True, exist_ok=True)
    state = mod_state_read(mods_dir)
    old = state.get("mods", {}).get(mod_id, {})
    old_folder = old.get("folder") or ""

    stamp = time.strftime("%Y%m%d-%H%M%S")
    tmp = mods_dir / (MOD_TMP_PREFIX + stamp + "-" + uuid.uuid4().hex[:4])
    backup = None
    target = None
    try:
        # 1. 解压到 Mods 同盘的临时目录：一会儿 rename 才是原子的
        tmp.mkdir(parents=True)
        extract_dir = tmp / "x"
        _safe_extract(zip_path, extract_dir)

        # 2. 找模组根，优先清单指定目录 / 上次装过的目录
        roots = _mod_roots(extract_dir)
        if not roots:
            raise ValueError("包里找不到模组根（同一层要有 .skudef 和 .big/.lyi）")
        want = (entry.get("folder") or old_folder or "").strip()
        chosen = None
        if want:
            for r in roots:
                if r.name.lower() == _safe_folder(want).lower():
                    chosen = r
                    break
        if chosen is None:
            chosen = roots[0]

        # 3. 新内容装之前先自检，缺 big 就别动旧目录
        missing = _missing_refs(chosen)
        if missing:
            raise ValueError("包不完整，skudef 引用的文件缺失：%s" % "；".join(missing[:3]))

        entry_sk = _entry_skudef(chosen)
        detected = _safe_folder(entry_sk.stem) if entry_sk else _safe_folder(chosen.name)

        if mode == "keep":
            # 并存：新版本按包里的名字另起一个目录，重名就加序号，旧的一动不动
            target = _unique_path(mods_dir / detected)
        else:
            # 覆盖：优先认"上次装过的目录"，这样 0.3.7 → 0.3.8 是原地更新，
            # 而不是留下旧的又新开一个；没装过才用清单目录、再退包里名字。
            target = mods_dir / _safe_folder(old_folder or entry.get("folder") or detected)

        # 4. 落地：旧目录先改名（不是先删，失败了还能退回来）
        if target.exists():
            backup = target.with_name(target.name + MOD_BACKUP_TAG + stamp)
            target.rename(backup)
        shutil.move(str(chosen), str(target))

        # 5. 成功后删备份（覆盖模式）；并存模式正常不会产生备份
        if backup:
            shutil.rmtree(backup, ignore_errors=True)
            backup = None

        files = sum(1 for p in target.rglob("*") if p.is_file())
        state.setdefault("mods", {})[mod_id] = {
            "version": version,
            "folder": target.name,
            "sha256": upd_sha256_file(zip_path),
            "installed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "files": files,
            "mode": mode,
        }
        mod_state_write(mods_dir, state)
        return {"id": mod_id, "folder": target.name, "files": files,
                "version": version, "action": "keep" if mode == "keep" else "replace"}
    except Exception:
        # 回滚：新目录清掉，旧目录改回原名（target.name 才是原来的名字）
        if target is not None and target.exists():
            shutil.rmtree(target, ignore_errors=True)
        if backup is not None and backup.exists():
            try:
                backup.rename(mods_dir / target.name)
            except Exception:
                pass
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    # 冒烟：只打状态和找根的函数，真正安装走 modselftest.py
    print("state 读取:", mod_state_read("."))
    print("游戏在跑:", mod_game_running())
