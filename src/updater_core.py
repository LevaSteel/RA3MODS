# -*- coding: utf-8 -*-
"""
启动器自更新核心（可整块合并进 ra3_launcher_v3.py）

只做四件事：查版本清单 → 下载到 .part → 校验大小和 sha256 → 落成 .new.exe，
再起一个「等文件不被占用后替换」的脚本。不依赖 PyQt，方便单独测试。

三个关键取舍（都是踩过坑改出来的）：
- 单文件 exe 没法自己覆盖自己：替换必须等主进程退出，交给后台 cmd 做；
- 替换脚本里不写中文：路径全部走环境变量。
  .bat 的编码跟着 cmd 当前代码页走（这台机是 65001，写 GBK 就变乱码，中文路径直接找不到）；
  环境变量是 Unicode 进 Unicode 出，不受代码页影响。
- 不靠 tasklist 判断进程死活，改成「反复尝试 move，锁着就等」：
  Windows 上文件被占用时 move 必失败，失败就说明还没退，简单且不挑系统语言。
"""
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

CHUNK = 64 * 1024
UA = "RA3ModLauncher-Updater/1.0"
class DownloadCancelled(Exception):
    """用户暂停/终止下载。.part 与断点记录由调用方决定是否保留。"""


MAX_MOVE_TRIES = 120          # 每次约 1.5 秒，够等主进程退出（约 3 分钟）
DL_THREADS = 48               # 默认并发连接数：GitHub 限的是单条连接（约 11KB/s），实测 8 条 56KB/s、
                              # 24 条 164KB/s、48 条 316KB/s；但 96 条会崩（22KB/s），别再往上加
DL_BLOCK = 1 * 1024 * 1024    # 分块粒度 1MB：断点续传的最小单位，块越小断点越细、请求越多


# ---------- 版本比较 ----------
def upd_ver_tuple(version):
    """把 "2.41" / "2.41.1" 拆成可比较的整数元组；非数字部分忽略。"""
    nums = re.findall(r"\d+", str(version))
    return tuple(int(n) for n in nums) if nums else (0,)


def upd_is_newer(remote, local):
    """远端是否比本地新。长度不齐时短的一方补 0，让 2.4 和 2.4.1 能分出高低。"""
    a, b = upd_ver_tuple(remote), upd_ver_tuple(local)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


# ---------- URL ----------
def upd_quote_url(url):
    """中文文件名/空格要转成 %XX 才能请求；已经转义过的不会再转一遍。"""
    parts = urlsplit(str(url))
    return urlunsplit((parts.scheme, parts.netloc,
                       quote(parts.path, safe="/%"), parts.query, parts.fragment))


# ---------- 清单 ----------
def upd_fetch_manifest(url, timeout=10):
    """
    取版本清单，返回 dict。至少要有 version 和 url；url 允许相对路径，按清单地址补全。
    可选字段：size（字节）、sha256（十六进制）、notes（更新说明）。
    """
    url = upd_quote_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("清单不是 JSON 对象")
    if not data.get("version") or not data.get("url"):
        raise ValueError("清单缺少 version 或 url")
    data["url"] = upd_quote_url(urljoin(url, str(data["url"])))
    return data


def upd_fetch_list(url, timeout=10):
    """
    取"列表"清单，给测试器显示多行用。
    兼容两种格式：versions.json 的 {"versions":[...]}，以及单条 version.json。
    返回条目数组，每条的 url 都已按清单地址补全并转义。
    """
    url = upd_quote_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8-sig"))
    if isinstance(data, dict) and isinstance(data.get("versions"), list):
        items = data["versions"]
    elif isinstance(data, dict) and data.get("version") and data.get("url"):
        items = [data]
    else:
        raise ValueError("清单格式不认识：既没有 versions 数组，也没有 version+url")
    out = []
    for e in items:
        if not isinstance(e, dict) or not e.get("url"):
            continue
        e = dict(e)
        e["url"] = upd_quote_url(urljoin(url, str(e["url"])))
        out.append(e)
    if not out:
        raise ValueError("清单里一条有效条目都没有")
    return out


# ---------- 下载 ----------
def upd_sha256_file(path):
    """分块算 sha256，别把 40MB 一次性读进内存。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _dl_open(url, start=None, end=None, timeout=15):
    """按 Range 打开下载流；start/end 都为 None 就是普通整文件请求。"""
    headers = {"User-Agent": UA}
    if start is not None:
        headers["Range"] = "bytes=%d-%s" % (start, "" if end is None else str(end))
    req = urllib.request.Request(upd_quote_url(url), headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def _dl_probe(url, timeout=15):
    """
    用 1 字节的 Range 请求探路，返回 (总大小, 是否支持分片, 跳转后的真实地址)。
    支持分片要同时满足：回 206、Content-Range 里能读到总长。
    GitHub 的 release 资源实测支持；不支持就退回单线程整包下载。
    第三个返回值很关键：GitHub 会 302 跳到 release-assets.githubusercontent.com，
    拿到最终地址后各线程直接连它，省掉每块一次的跳转。
    """
    try:
        with _dl_open(url, 0, 0, timeout) as r:
            cr = r.headers.get("Content-Range") or ""
            tail = cr.rsplit("/", 1)[-1] if "/" in cr else ""
            total = int(tail) if tail.isdigit() else None
            return total, bool(total) and r.getcode() == 206, r.geturl()
    except Exception:
        return None, False, url


def _dl_state_path(part):
    """断点记录就放在 .part 旁边：.part.json，里面记哪些块已经下完。"""
    return Path(str(part) + ".json")


def _dl_save_state(part, url, total, block, done, partial=None):
    """原子写断点记录：先写 .tmp 再 replace，避免掉电写坏。

    v2.39.5：除了「整块下完」的 done，还记 partial（每块已写了多少字节）。
    单条连接只有十几 KB/s，1MB 的块要一分多钟，只记整块等于暂停一次白下。
    """
    p = _dl_state_path(part)
    tmp = Path(str(p) + ".tmp")
    tmp.write_text(json.dumps({"url": url, "size": total, "block": block,
                               "done": sorted(done),
                               "partial": {str(k): int(v)
                                           for k, v in (partial or {}).items()}},
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _dl_load_state(part, url, total, block):
    """读断点记录；url/总长/块大小任意一项对不上就当作没有（换版本或换地址必须重下）。

    返回 (已完成块集合, 半块进度 {块号: 已写字节})。
    """
    try:
        st = json.loads(_dl_state_path(part).read_text(encoding="utf-8"))
        if st.get("url") == url and st.get("size") == total and st.get("block") == block:
            done = set(int(i) for i in st.get("done", []))
            partial = {int(k): int(v) for k, v in (st.get("partial") or {}).items()}
            return done, partial
    except Exception:
        pass
    return set(), {}


def _dl_single(url, dest, part, timeout, progress, expect_size, expect_sha256, cancel=None):
    """单线程整包下载：服务器不支持 Range 或文件太小时的退路。"""
    holder = {"resp": None}
    fin = threading.Event()

    def watch_cancel():
        """cancel 时关掉这条响应，卡在 read 的调用马上退出（不用等 64KB 读完）。"""
        while not fin.is_set():
            if cancel is not None and cancel.is_set():
                r = holder.get("resp")
                if r is not None:
                    try:
                        r.close()
                    except Exception:
                        pass
                return
            time.sleep(0.05)

    if cancel is not None:
        threading.Thread(target=watch_cancel, daemon=True).start()
    try:
        with _dl_open(url, timeout=timeout) as resp, open(part, "wb") as f:
            holder["resp"] = resp
            total = resp.headers.get("Content-Length")
            total = int(total) if total and total.isdigit() else None
            done = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled("已暂停")
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        size = part.stat().st_size
        if expect_size is not None and size != int(expect_size):
            raise ValueError("大小不对：清单 %d，实际 %d" % (int(expect_size), size))
        if expect_sha256:
            got = upd_sha256_file(part)
            if got.lower() != str(expect_sha256).lower():
                raise ValueError("sha256 不对：清单 %s…，实际 %s…" % (str(expect_sha256)[:12], got[:12]))
        os.replace(part, dest)
        return dest
    except DownloadCancelled:
        raise                       # 暂停：保留 .part 和已下字节，下次接着下
    except Exception:
        if cancel is not None and cancel.is_set():
            # 掐线导致的 OSError / 连接中断：这是用户按了暂停，不是坏包，.part 必须留着
            raise DownloadCancelled("已暂停")
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
        raise
    finally:
        fin.set()                   # 告诉看门线程收工


def _dl_sparse(f):
    """Windows 上把文件设成稀疏文件：先标稀疏再拉长，占盘只按真实写进去的字节算。
    不设的话 truncate 直接吃掉 911MB，下到一半取消就白占那么多盘。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        import msvcrt
        kernel32 = ctypes.windll.kernel32
        FSCTL_SET_SPARSE = 0x000900C4
        handle = msvcrt.get_osfhandle(f.fileno())
        buf = (ctypes.c_byte * 12)()        # FILE_SET_SPARSE_BUFFER，只要第 1 字节 = 1
        buf[0] = 1
        out = ctypes.c_ulong(0)
        kernel32.DeviceIoControl(ctypes.c_void_p(handle), FSCTL_SET_SPARSE,
                                 ctypes.byref(buf), 12, None, 0,
                                 ctypes.byref(out), None)
    except Exception:
        pass                                # 稀疏是优化项，失败也不影响下载


def _dl_prealloc(part, total):
    """生成一个长度正好等于总长的空壳文件，后面按偏移往里填。"""
    with open(part, "wb") as f:
        _dl_sparse(f)
        f.truncate(total)


def _dl_conn(final_url, timeout):
    """
    连到跳转后的真实地址，返回 (连接, 请求路径)。

    为什么不用 urllib：urllib 每次请求都新建连接，1MB 一块就意味着每块重做一次
    DNS + TLS 握手 + 302 跳转。慢网下握手本身就几秒，白白摊到每个块上。
    这里每条线程只连一次，所有块都复用这条连接（HTTP keep-alive）。
    """
    sp = urlsplit(final_url)
    host = sp.hostname or ""
    path = sp.path + ("?" + sp.query if sp.query else "")
    if sp.scheme == "https":
        return http.client.HTTPSConnection(host, sp.port or 443, timeout=timeout), path
    return http.client.HTTPConnection(host, sp.port or 80, timeout=timeout), path


def _dl_blocks(url, dest, part, total, block, threads, timeout, progress,
               resume, expect_size, expect_sha256, final_url=None, cancel=None):
    """
    分块并发下载（主体路径）。

    做法：先把 .part 文件按总长预占位，再用 N 条连接各拉一段，按偏移直接写进这个文件。
    断点续传靠 .part.json 里记的「已完成块号」：中断后重跑，已完成的块整块跳过，
    只补没下完的块，所以断一次不会白下。
    """
    nblocks = (total + block - 1) // block
    if resume:
        done, partial = _dl_load_state(part, url, total, block)
    else:
        done, partial = set(), {}

    # 分片文件的长度必须正好等于总长，否则说明是别的版本留下的，直接重建
    if not (part.exists() and part.stat().st_size == total):
        done, partial = set(), {}
        _dl_prealloc(part, total)
    elif not resume:
        done, partial = set(), {}

    # 记录得干净一点：已完成块不留在 partial 里，越界的丢掉
    done = set(i for i in done if 0 <= i < nblocks)
    partial = {i: min(int(v), min(block, total - i * block))
               for i, v in partial.items()
               if 0 <= i < nblocks and i not in done and int(v) > 0}

    lock = threading.Lock()
    stop = threading.Event()
    was_cancelled = {"hit": False}   # 用户主动暂停/终止时置位，和网络失败区分开
    live = []                        # 所有在途连接；cancel 时逐个 close，把 recv 掐醒
    errors = []
    # 已下字节数 = 整块 + 半块，续传时进度条直接从中间开始，不会跳回 0
    state = {"bytes": sum(min(block, total - i * block) for i in done)
             + sum(partial.values())}
    todo = [i for i in range(nblocks) if i not in done]
    if progress:
        progress(state["bytes"], total)

    def watch_cancel():
        """
        看门线程：cancel 一置位就把在途连接全关掉。
        光在块边界查 cancel 没用——一块 1MB、单条连接又慢，用户点暂停要等几十秒才停；
        关掉 socket 能让卡在 recv 的线程立刻抛异常退出，暂停基本是秒回。
        """
        while not stop.is_set():
            if cancel is not None and cancel.is_set():
                was_cancelled["hit"] = True
                stop.set()
                with lock:
                    conns = list(live)
                for c in conns:
                    try:
                        c.shutdown(socket.SHUT_RDWR)   # 先半关，recv/send 都立刻醒
                    except Exception:
                        pass
                    try:
                        c.close()
                    except Exception:
                        pass
                return
            time.sleep(0.05)

    def fetch(i, ch):
        """下第 i 块。ch 是本线程的常连接小盒子，块下坏了就地重连，从半块位置接着下。

        v2.39.5：每次请求都从 partial[i]（这块已写到的字节）开始，不在整块重来。
        单连接只有十几 KB/s，1MB 块一旦重头再来，前面白下的就全废。
        """
        base = i * block
        end = min(total, base + block) - 1
        for attempt in range(3):
            if stop.is_set():
                return
            if cancel is not None and cancel.is_set():
                was_cancelled["hit"] = True
                stop.set()
                return
            with lock:
                off = partial.get(i, 0)
            start = base + off
            if start > end:                 # 这块其实已经写满了
                with lock:
                    done.add(i)
                    partial.pop(i, None)
                return
            try:
                if ch["conn"] is None:
                    ch["conn"], ch["path"] = _dl_conn(final_url or url, timeout)
                    with lock:
                        live.append(ch["conn"])
                ch["conn"].request("GET", ch["path"], headers={
                    "Range": "bytes=%d-%d" % (start, end),
                    "User-Agent": UA})
                resp = ch["conn"].getresponse()
                if resp.status != 206:
                    raise ValueError("服务器无视 Range（回了 %s），不能分块" % resp.status)
                with open(part, "r+b") as f:
                    f.seek(start)
                    got = start
                    while got <= end:
                        # 每 64KB 查一次取消，块再大也能很快收手（socket 被关时这里直接抛错）
                        if stop.is_set():
                            return
                        data = resp.read(min(CHUNK, end + 1 - got))
                        if not data:
                            raise ValueError("连接提前中断")
                        f.write(data)
                        got += len(data)
                        with lock:
                            partial[i] = got - base      # 半块进度也记下来
                            state["bytes"] += len(data)
                            if progress:
                                progress(state["bytes"], total)
                with lock:
                    done.add(i)
                    partial.pop(i, None)
                    _dl_save_state(part, url, total, block, done, partial)
                return
            except Exception as e:
                # 这条连接可能卡在半截响应里了，扔掉重连，别拿它继续发请求
                try:
                    if ch["conn"] is not None:
                        ch["conn"].close()
                except Exception:
                    pass
                ch["conn"] = None
                if stop.is_set():
                    return
                if attempt == 2:
                    with lock:
                        errors.append("第 %d 块失败: %s" % (i, e))
                    stop.set()
                    return
                time.sleep(0.5 * (attempt + 1))     # 退避一下再试，下一轮从 partial 接着下

    def worker():
        ch = {"conn": None, "path": ""}
        while not stop.is_set():
            if cancel is not None and cancel.is_set():
                was_cancelled["hit"] = True
                stop.set()
                break
            with lock:
                if not todo:
                    break
                i = todo.pop(0)
            fetch(i, ch)
        try:
            if ch["conn"] is not None:
                ch["conn"].close()
        except Exception:
            pass

    if cancel is not None:
        threading.Thread(target=watch_cancel, daemon=True).start()

    fin = threading.Event()

    def save_loop():
        """每 2 秒把 done / partial 落一次盘。半块进度不能等整块下完才记，
        否则单连接十几 KB/s 时，暂停一次等于把进度全丢掉。"""
        while not fin.wait(2.0):
            with lock:
                try:
                    _dl_save_state(part, url, total, block, done, partial)
                except Exception:
                    pass

    threading.Thread(target=save_loop, daemon=True).start()

    ths = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, min(threads, nblocks)))]
    for t in ths:
        t.start()
    # 收尾等待：正常下完就老老实实等到所有线程结束；一旦用户暂停/终止，
    # 最多再给 0.3 秒就返回。个别线程会卡在 connect / TLS 握手里，Windows 上关
    # socket 不一定能立刻把它唤醒，等它等于让用户干等几十秒。这些线程是 daemon，
    # stop 已置位，醒来第一件事查 stop 就退出，不会继续往 .part 里写。
    end_cancel = {"t": None}
    while True:
        alive = [t for t in ths if t.is_alive()]
        if not alive:
            break
        if was_cancelled["hit"] or (cancel is not None and cancel.is_set()):
            if end_cancel["t"] is None:
                end_cancel["t"] = time.time() + 0.3
            if time.time() >= end_cancel["t"]:
                break
        time.sleep(0.02)

    fin.set()                         # 停掉定时存盘线程
    with lock:
        try:
            _dl_save_state(part, url, total, block, done, partial)   # 收尾再存一次，半块进度别丢
        except Exception:
            pass

    if was_cancelled["hit"]:
        # 暂停：保留 .part 和 .part.json，下次可续；终止由调用方自己删
        raise DownloadCancelled("已暂停")
    if errors:
        # 故意保留 .part 和 .part.json：下次重跑能接着下，不白费流量
        raise ValueError(errors[0])

    size = part.stat().st_size
    if expect_size is not None and size != int(expect_size):
        _dl_drop(part)
        raise ValueError("大小不对：清单 %d，实际 %d" % (int(expect_size), size))
    if expect_sha256:
        got = upd_sha256_file(part)
        if got.lower() != str(expect_sha256).lower():
            _dl_drop(part)
            raise ValueError("sha256 不对：清单 %s…，实际 %s…" % (str(expect_sha256)[:12], got[:12]))
    os.replace(part, dest)
    try:
        _dl_state_path(part).unlink()
    except OSError:
        pass
    return dest


def _dl_drop(part):
    """校验失败说明这些字节不可信，连断点记录一起清掉。"""
    for p in (Path(part), _dl_state_path(part)):
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def _dl_probe_cancellable(url, timeout, cancel):
    """
    探测（拿总大小 / 看支不支持 Range）放到后台线程跑。
    第一次连 GitHub 要 DNS + TCP + TLS 握手，慢的时候好几秒，而握手是阻塞的、
    关 socket 也掐不断；用户点暂停时不能陪它等，所以主流程只盯着 cancel。
    """
    box = {}

    def _run():
        try:
            box["ok"] = _dl_probe(url, timeout)
        except Exception as e:
            box["err"] = e

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    while th.is_alive():
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled("已暂停")
        time.sleep(0.02)
    if "err" in box:
        raise box["err"]
    return box["ok"]


def upd_download(url, dest, expect_size=None, expect_sha256=None, progress=None,
                 timeout=15, threads=DL_THREADS, block=DL_BLOCK, resume=True,
                 cancel=None):
    """
    下载到 dest，先写 dest.part，大小和 sha256 都对上才改名成正式文件。

    能分片就分块并发下载，并且支持断点续传（已完成块记在 .part.json 里）；
    服务器不支持 Range 时退回单线程。progress(已下载, 总字节) 给界面接进度条。
    网络类失败会保留 .part 等下次续传；校验不过则清空重下。
    """
    dest = Path(dest)
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)

    if cancel is not None and cancel.is_set():
        raise DownloadCancelled("已暂停")
    total, can_range, final_url = _dl_probe_cancellable(url, timeout, cancel)
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled("已暂停")
    if total and expect_size is not None and total != int(expect_size):
        raise ValueError("远端大小 %d 与清单 %d 不一致（传错包或资源名指错了版本）"
                         % (total, int(expect_size)))

    if can_range and total > block:            # 太小的文件分块没意义
        return _dl_blocks(url, dest, part, total, block, threads, timeout,
                          progress, resume, expect_size, expect_sha256, final_url, cancel)
    return _dl_single(url, dest, part, timeout, progress, expect_size, expect_sha256, cancel)


# ---------- 落盘 + 换壳 ----------
def upd_stage(target_exe, downloaded):
    """把下载的包挪到目标 exe 旁边，命名 "<名字>.new<后缀>"。目录不可写会抛 OSError。"""
    target_exe = Path(target_exe)
    new_exe = target_exe.with_name(target_exe.stem + ".new" + target_exe.suffix)
    if Path(downloaded).resolve() != new_exe.resolve():
        shutil.move(str(downloaded), str(new_exe))
    return new_exe


def upd_write_swap_bat(work_dir, restart=True):
    """
    生成替换脚本，内容全 ASCII（原因见文件头）：
      反复 move 新文件覆盖旧文件，成功就重新拉起；锁着就等 1.5 秒再试，最多 3 分钟。
    具体路径由 upd_launch_swap 通过环境变量带进去。
    """
    bat = Path(work_dir) / "_apply_update.bat"
    # 注意：这里一律用 f-string 拼 %RA3UPD_LOG%，别用 % 格式化——
    # 批处理里的 %date% / %time% 会被 Python 当成格式符，直接报错
    log = "%RA3UPD_LOG%"
    lines = [
        "@echo off",
        "setlocal enableextensions",
        'if not defined RA3UPD_LOG set "RA3UPD_LOG=%~dp0_update.log"',
        f'echo [%date% %time%] start >> "{log}"',
        'if not exist "%RA3UPD_NEW%" (',
        f'    echo [%date% %time%] new file missing >> "{log}"',
        "    goto fail",
        ")",
        "set /a tries=0",
        ":try_move",
        "set /a tries+=1",
        f'move /y "%RA3UPD_NEW%" "%RA3UPD_OLD%" >> "{log}" 2>&1',
        "if not errorlevel 1 goto ok",
        f"if %tries% geq {MAX_MOVE_TRIES} goto fail",
        "ping -n 2 127.0.0.1 >nul",
        "goto try_move",
        ":ok",
        f'echo [%date% %time%] move ok after %tries% tries >> "{log}"',
    ]
    if restart:
        lines.append('start "" "%RA3UPD_OLD%"')
    lines += [
        "goto done",
        ":fail",
        f'echo [%date% %time%] move failed after %tries% tries >> "{log}"',
        "exit /b 1",
        ":done",
        "exit /b 0",
    ]
    bat.write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
    return bat


def upd_launch_swap(bat, new_exe, target_exe, hidden=True):
    """后台起替换脚本：锁着就等，换好后重新拉起新版本。"""
    env = dict(os.environ)
    env["RA3UPD_NEW"] = str(new_exe)
    env["RA3UPD_OLD"] = str(target_exe)
    env["RA3UPD_LOG"] = str(Path(bat).with_name("_update.log"))
    flags = 0
    if hidden:
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
    return subprocess.Popen(["cmd", "/c", str(bat)], creationflags=flags, close_fds=True, env=env)


def upd_cleanup(work_dir):
    """收尾：删掉替换脚本本身（让 bat 自己删自己容易失败）。"""
    p = Path(work_dir) / "_apply_update.bat"
    if p.exists():
        try:
            p.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    print("2.41 > 2.40 ?", upd_is_newer("2.41", "2.40"))
    print("2.4.1 > 2.4 ?", upd_is_newer("2.4.1", "2.4"))
    print("2.40 > 2.41 ?", upd_is_newer("2.40", "2.41"))
