#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置备份：手动 + 每日定时，单 JSON 快照，可列表 / 恢复 / 删除 / 按份数清理。

为什么用单个 JSON 而不是 tar/zip：
  · 只用标准库，不引入解包器；单文件恢复不涉及压缩包路径穿越这类问题。
  · 备份的是配置本身，直接就能看、能 diff —— 出问题不用先解压才知道里面是什么。
  · config + state 通常十几 KB，压缩收益为零。

为什么不备份日志：
  日志是排障用的过程文件，动辄几十 MB，恢复它没有意义（还会把当前日志糊掉）。
  要留证据去「查看日志」里复制，不要塞进备份。

为什么恢复时保留当前的 backup_* 设置：
  备份设置属于「管理面」—— 从旧快照恢复业务配置时，不应该顺手把备份开关、
  备份目录也退回旧值，否则会出现「恢复完配置，备份功能自己关了」的坑。
"""

import base64
import errno
import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import config as C
import s3 as S3

PREFIX = "erm-backup-"
SUFFIX = ".json"
# 只认自己写出来的文件名，防止 restore/delete 被 ../ 之类的话术带出备份目录
NAME_RE = re.compile(r"^erm-backup-\d{8}-\d{6}(?:-\d+)?\.json$")

MAX_EXTRA_BYTES = 2 * 1024 * 1024      # 单个额外文件上限 2 MB
MAX_IMPORT_BYTES = 8 * 1024 * 1024     # 手动导入的备份文件上限 8 MB（正常十几 KB）
PEEK_MAX_BYTES = 256 * 1024            # 列表页最多解析这么大的备份文件

# 恢复 config 时**不覆盖**的键（管理面，属于当前实例的部署选择）
PROTECTED_ON_RESTORE = (
    "backup_enabled", "backup_dir", "backup_time", "backup_weekdays", "backup_keep",
    "backup_include_config", "backup_include_state", "backup_extra_files",
    # v1.2.5：对象存储是这台机器的部署选择，恢复旧快照不该把连接参数、
    # 密钥、落点一并退回旧值 —— 否则会出现「恢复完配置，备份又只写本地了」
    "backup_target", "s3_endpoint", "s3_region", "s3_bucket", "s3_prefix",
    "s3_access_key", "s3_secret_key", "s3_path_style", "s3_verify_ssl", "s3_keep",
)


# ------------------------------------------------------------------ 时间

def _tz(cfg):
    name = str((cfg or {}).get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return None


def now_dt(cfg=None, ts=None):
    return datetime.fromtimestamp(ts if ts is not None else time.time(), _tz(cfg))


def today_str(cfg=None, now=None):
    return (now or now_dt(cfg)).strftime("%Y-%m-%d")


def _hm(cfg):
    raw = str((cfg or {}).get("backup_time") or "03:00").strip()
    try:
        hh, mm = raw.split(":")
        h, m = int(hh), int(mm)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except Exception:
        pass
    return 3, 0


# ------------------------------------------------------------------ 目录

def dir_of(cfg):
    """返回备份目录 Path；没配就返回 None（不猜默认位置，避免往用户盘上乱写）。"""
    raw = str((cfg or {}).get("backup_dir") or "").strip()
    if not raw:
        return None
    return Path(raw)


_IO_HINT = {
    errno.EIO: "输入/输出错误",
    errno.ENOTCONN: "设备未连接",
    errno.ESTALE: "句柄已失效",
    errno.ENODEV: "设备不存在",
    errno.EHOSTDOWN: "远端主机已停机",
    errno.EHOSTUNREACH: "远端主机不可达",
    errno.ENETUNREACH: "网络不可达",
    errno.ETIMEDOUT: "访问超时",
    errno.EPERM: "没有权限",
    errno.EACCES: "没有权限",
}


def _io_reason(exc):
    """把 OSError 翻成一句人话，给「目录不可访问」的提示用。"""
    txt = getattr(exc, "strerror", "") or str(exc)
    hint = _IO_HINT.get(getattr(exc, "errno", None))
    if not hint or hint in txt:
        return txt
    return "%s：%s" % (hint, txt)


# v1.2.6：远端挂载的 IO 探测加超时。
# 半死的 FUSE 挂载不只是「抛异常」——它还会挂。实测把一个备份目录指回断掉的
# WebDAV 挂载后，mkdir/stat 在内核里重试，调用线程被拖住；而备份线程持着
# 全局 LOCK，于是 /api 的所有请求一起挂起，页面白屏。异常能接，挂起接不住，
# 所以每次探测都丢进临时线程里，join 一个上限，超时就当「不可用」。
PROBE_TIMEOUT = 3.0        # 秒；NAS 内网正常远低于此
PROBE_FAIL_TTL = 60.0      # 探测超时/出错后记住多久，避免每轮轮询再挂 3 秒
_PROBE_FAIL = {}           # key -> (ts, reason)


def _probe(key, fn):
    """带超时与短期缓存的 IO 探测，返回值同 fn；超时抛 OSError(ETIMEDOUT)。"""
    now = time.time()
    cached = _PROBE_FAIL.get(key)
    if cached and now - cached[0] < PROBE_FAIL_TTL:
        raise OSError(errno.ETIMEDOUT, cached[1])
    box = {}

    def worker():
        try:
            box["v"] = fn()
        except BaseException as exc:           # noqa: BLE001 交给调用方处理
            box["e"] = exc

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(PROBE_TIMEOUT)
    if t.is_alive():
        # 线程还在内核里等，不能回收；记下原因，接下来一分钟不再发起探测。
        reason = "响应超时（远端挂载可能已断开）"
        _PROBE_FAIL[key] = (now, reason)
        raise OSError(errno.ETIMEDOUT, reason)
    _PROBE_FAIL.pop(key, None)
    if "e" in box:
        raise box["e"]
    return box.get("v")


def dir_usable(d):
    """d 是不是一个能列的目录 —— 对 OSError 免疫、且带超时的 is_dir()。

    远端挂载（WebDAV / NFS / SMB / 云盘 FUSE）掉线时，is_dir()/exists() 抛的是
    OSError(EIO) 而不是返回 False。逐个调用点去接太容易漏，统一走这里。
    """
    if d is None:
        return False
    try:
        return bool(_probe("isdir:%s" % d, d.is_dir))
    except OSError:
        return False


def dir_status(cfg, create=False):
    """检查备份目录能否用。返回 (ok, 说明)。

    **远端目录不能裸调 exists/is_dir**（v1.2.6）：备份目录常挂在 WebDAV / NFS /
    SMB 的 FUSE 挂载上，对端一断，stat 拿到的是 OSError(EIO)，不是「不存在」。
    Path.exists() 内部就是裸 os.stat，异常会一路穿透到 status 接口和备份线程——
    实测表现是页面每 15 秒刷一次完整 traceback、21 小时堆了 3248 条，而且
    「关掉备份开关」也止不住（开关只停定时任务，status 仍在检查目录）。
    目录不可用是可预期状态，在这里就地转成 (False, 原因)，不向上抛。
    """
    d = dir_of(cfg)
    if d is None:
        return False, "未设置备份目录"
    if not d.is_absolute():
        return False, "备份目录必须是绝对路径"
    try:
        exists = _probe("exists:%s" % d, d.exists)
    except OSError as e:
        return False, "目录不可访问：%s（%s）" % (d, _io_reason(e))
    if not exists:
        if not create:
            return False, "目录不存在：%s" % d
        try:
            _probe("mkdir:%s" % d,
                   lambda: d.mkdir(parents=True, exist_ok=True))
        except OSError as e:
            return False, "创建目录失败：%s（%s）" % (d, _io_reason(e))
        except Exception as e:
            return False, "创建目录失败：%s" % e
    try:
        is_dir = _probe("isdir:%s" % d, d.is_dir)
    except OSError as e:
        return False, "目录不可访问：%s（%s）" % (d, _io_reason(e))
    if not is_dir:
        return False, "不是目录：%s" % d
    try:
        writable = _probe("access:%s" % d, lambda: os.access(str(d), os.W_OK))
    except OSError:
        writable = False
    if not writable:
        return False, "目录不可写：%s" % d
    return True, str(d)


def _tighten(path):
    """尽力把备份文件收紧到 0600（里面是 webhook / 加签密钥 / SMTP 授权码）。

    **必须容错**：外接盘上的 exFAT / FAT32、部分 ntfs-3g 没有 POSIX 权限位，
    chmod 直接抛 EPERM（Operation not permitted）—— 这不是写入失败。
    历史上「立即备份」包了 try，「导入」漏了，表现就是备份好好的、导入必失败。
    """
    try:
        os.chmod(path, 0o600)
        return True
    except OSError:
        return False


# ------------------------------------------------------------------ 对象存储（S3，v1.2.5）

def target(cfg):
    t = str((cfg or {}).get("backup_target") or "local").strip().lower()
    return t if t in C.BACKUP_TARGETS else "local"


def want_local(cfg):
    return target(cfg) in ("local", "both")


def want_s3(cfg):
    return target(cfg) in ("s3", "both")


def s3_ready(cfg):
    """对象存储配置是否齐备。返回 (ok, 说明)。

    缺项一律当错误，不做「悄悄退回本地」——用户以为在往云端备份、
    其实文件一直只躺在同一块盘上，这种静默降级比直接报错危险得多。
    """
    if not want_s3(cfg):
        return False, "未启用对象存储"
    miss = []
    if not str(cfg.get("s3_endpoint") or "").strip():
        miss.append("服务地址")
    if not str(cfg.get("s3_bucket") or "").strip():
        miss.append("Bucket")
    if not str(cfg.get("s3_access_key") or "").strip():
        miss.append("Access Key")
    if not str(cfg.get("s3_secret_key") or "").strip():
        miss.append("Secret Key")
    if miss:
        return False, "缺少：" + "、".join(miss)
    ep = str(cfg.get("s3_endpoint") or "")
    if not (ep.startswith("http://") or ep.startswith("https://")):
        return False, "服务地址要以 http:// 或 https:// 开头"
    return True, "已配置"


def _client(cfg):
    return S3.S3Client(
        endpoint=str(cfg.get("s3_endpoint") or ""),
        access_key=str(cfg.get("s3_access_key") or ""),
        secret_key=str(cfg.get("s3_secret_key") or ""),
        region=str(cfg.get("s3_region") or "us-east-1"),
        path_style=bool(cfg.get("s3_path_style", True)),
        verify_ssl=bool(cfg.get("s3_verify_ssl", True)),
    )


def _key_of(cfg, name):
    return str(cfg.get("s3_prefix") or "") + str(name)


def _name_of(cfg, key):
    """从对象 key 还原备份文件名；不是本前缀下的就返回空串。"""
    pre = str(cfg.get("s3_prefix") or "")
    if pre and not str(key).startswith(pre):
        return ""
    return str(key)[len(pre):]


def s3_test(cfg):
    """连通性自检：head_bucket + 一次写入/读取/删除探针。

    为什么真写一次而不是只 head：head 通过但密钥只有读权限、或 bucket 策略
    禁止 PutObject 的情况真实存在，只测读会让人以为「配好了」，等到半夜定时
    备份才发现传不上去。
    """
    ok, msg = s3_ready(cfg)
    if not ok:
        return {"ok": False, "error": msg}
    bucket = str(cfg.get("s3_bucket"))
    try:
        cli = _client(cfg)
        cli.head_bucket(bucket)
    except Exception as e:
        return {"ok": False, "error": "连接失败：%s" % e}

    probe_key = _key_of(cfg, ".probe-%d.json" % int(time.time()))
    try:
        cli.put_object(bucket, probe_key, b'{"probe":true}', content_type="application/json")
        got = cli.get_object(bucket, probe_key)
        if got != b'{"probe":true}':
            return {"ok": False, "error": "写入后读回内容不一致"}
    except Exception as e:
        return {"ok": False, "error": "读写测试失败：%s" % e}
    finally:
        try:
            cli.delete_object(bucket, probe_key)
        except Exception:
            pass
    return {"ok": True, "message": "连接正常（%s / %s）" % (cfg.get("s3_endpoint"), bucket)}


def _s3_list(cfg):
    """列出前缀下的备份对象。返回 [{file,size,time_str,...}]，按文件名倒序。"""
    ok, msg = s3_ready(cfg)
    if not ok:
        return []
    try:
        cli = _client(cfg)
        rows = cli.list_all(str(cfg.get("s3_bucket")), str(cfg.get("s3_prefix") or ""))
    except Exception as e:
        log_s3_error("列举失败", e)
        return []

    out = []
    for r in rows:
        name = _name_of(cfg, r.get("key") or "")
        if not NAME_RE.match(name):
            continue
        nt = _name_time(name)
        out.append({
            "file": name,
            "size": r.get("size") or 0,
            "time_str": (nt or now_dt(cfg)).strftime("%Y-%m-%d %H:%M:%S"),
            "reason": "",
            "items": [],
            "version": "",
            "readable": True,
            "source": "s3",
        })
    out.sort(key=lambda x: x["file"], reverse=True)
    return out


def log_s3_error(what, exc):
    """对象存储的错不该把整个页面打挂，但要留下痕迹。"""
    try:
        print("[backup] 对象存储%s：%s" % (what, exc))
    except Exception:
        pass


def _s3_prune(cfg, cli=None, exclude=""):
    """云端只留最近 N 份（s3_keep）。返回被删掉的 key 列表。"""
    try:
        keep = int(cfg.get("s3_keep") or 0)
    except Exception:
        return []
    if keep <= 0:
        return []
    cli = cli or _client(cfg)
    bucket = str(cfg.get("s3_bucket"))
    prefix = str(cfg.get("s3_prefix") or "")
    rows = [r for r in cli.list_all(bucket, prefix) if NAME_RE.match(_name_of(cfg, r.get("key") or ""))]
    rows.sort(key=lambda r: r.get("key") or "", reverse=True)
    removed = []
    for r in rows[keep:]:
        key = r.get("key") or ""
        if key and _name_of(cfg, key) == exclude:
            continue
        try:
            cli.delete_object(bucket, key)
            removed.append(key)
        except Exception as e:
            log_s3_error("清理失败 %s" % key, e)
    return removed


# ------------------------------------------------------------------ 采集

def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def _collect_extra(cfg):
    """按用户填的绝对路径收集额外文件；读不了就跳过并记一条警告。"""
    out, warns = [], []
    for raw in (cfg.get("backup_extra_files") or []):
        raw = str(raw or "").strip()
        if not raw:
            continue
        p = Path(raw).expanduser()
        if not p.is_absolute():
            warns.append("跳过（不是绝对路径）：%s" % raw)
            continue
        if not p.is_file():
            warns.append("跳过（文件不存在）：%s" % raw)
            continue
        try:
            size = p.stat().st_size
            if size > MAX_EXTRA_BYTES:
                warns.append("跳过（超过 %d KB）：%s" % (MAX_EXTRA_BYTES // 1024, raw))
                continue
            blob = p.read_bytes()
        except Exception as e:
            warns.append("读取失败 %s：%s" % (raw, e))
            continue

        item = {"path": str(p), "size": size}
        try:
            text = blob.decode("utf-8")
        except UnicodeDecodeError:
            item.update({"kind": "binary", "data": base64.b64encode(blob).decode("ascii")})
        else:
            try:
                item.update({"kind": "json", "data": json.loads(text)})
            except Exception:
                item.update({"kind": "text", "data": text})
        out.append(item)
    return out, warns


# ------------------------------------------------------------------ 备份

def run_backup(cfg, state=None, reason="manual", version="", now=None):
    """写一份备份。reason: manual / scheduled / pre-restore。

    v1.2.5 起落点可选（backup_target）：
      local —— 只写本地目录（老行为，默认）
      s3    —— 只传对象存储；本地目录退化成临时暂存，传完即删
      both  —— 两边都写

    both 模式下云端失败仍返回 ok=True，原因写进 warnings：本地那份是完好的，
    不该因为一次网络抖动就让用户以为整次备份白做；但 s3 模式失败就是真失败，
    必须返回 ok=False —— 「以为在备份，其实没传上去」是最坏的结果。
    """
    to_local, to_s3 = want_local(cfg), want_s3(cfg)

    if to_s3:
        ready, why = s3_ready(cfg)
        if not ready:
            return {"ok": False, "error": "对象存储未配置好：%s" % why}

    staging = None
    if to_local:
        ok, detail = dir_status(cfg, create=True)
        if not ok:
            return {"ok": False, "error": detail}
        d = Path(detail)
    else:
        # 只上云：本地目录只是拼 JSON 用的暂存区，不占用户的盘
        staging = tempfile.mkdtemp(prefix="erm-backup-")
        d = Path(staging)

    now = now or now_dt(cfg)
    files = {}
    if cfg.get("backup_include_config", True):
        obj = _read_json(C.CONFIG_FILE)
        if obj is not None:
            files["config.json"] = obj
    if cfg.get("backup_include_state", False):
        obj = _read_json(C.STATE_FILE)
        if obj is not None:
            files["state.json"] = obj

    extra, warns = _collect_extra(cfg)
    if not files and not extra:
        return {"ok": False, "error": "没有可备份的内容：配置和运行状态都没勾，额外文件也没读到"}

    items = list(files) + [e["path"] for e in extra]
    doc = {
        "app": C.APP_NAME,
        "kind": "erm-backup",
        "version": version or "",
        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "created_ts": int(now.timestamp()),
        "reason": reason,
        "items": items,
        "files": files,
        "extra": extra,
    }
    text = json.dumps(doc, ensure_ascii=False, indent=2)

    stamp = now.strftime("%Y%m%d-%H%M%S")
    name = PREFIX + stamp + SUFFIX
    n = 2
    while _name_taken(cfg, d, name):           # 同一秒连点两下也不覆盖
        name = "%s%s-%d%s" % (PREFIX, stamp, n, SUFFIX)
        n += 1
    path = d / name

    tmp = path.with_suffix(".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception as e:
        try:
            tmp.unlink()
        except Exception:
            pass
        return {"ok": False, "error": "写备份失败：%s" % e}
    # 备份里含 webhook / 加签密钥 / SMTP 授权码，别让同机其他账号读到
    _tighten(path)

    s3_res = None
    if to_s3:
        try:
            cli = _client(cfg)
            key = _key_of(cfg, name)
            cli.put_object(str(cfg.get("s3_bucket")), key,
                           text.encode("utf-8"), content_type="application/json")
            s3_res = {"ok": True, "bucket": str(cfg.get("s3_bucket")), "key": key,
                      "removed": _s3_prune(cfg, cli, exclude=name)}
        except Exception as e:
            s3_res = {"ok": False, "error": str(e)}
            if not to_local:
                _drop_staging(staging)
                return {"ok": False, "error": "上传对象存储失败：%s" % e}
            warns.append("上传对象存储失败：%s" % e)

    removed = prune(cfg, exclude=name) if to_local else []
    if staging:
        _drop_staging(staging)
    if isinstance(state, dict):
        state["last_backup_day"] = today_str(cfg, now)
        state["last_backup_ts"] = int(now.timestamp())
        state["last_backup_file"] = name
    return {
        "ok": True,
        "file": name,
        "path": str(path) if to_local else "",
        "size": len(text.encode("utf-8")),
        "items": items,
        "removed": removed,
        "warnings": warns,
        "created_at": doc["created_at"],
        "reason": reason,
        "target": target(cfg),
        "s3": s3_res,
    }


def _name_taken(cfg, d, name):
    """这个文件名是否已被占用（本地或云端任一存在即算占用）。

    只查本地会漏掉一种情况：本地那份被删了、云端还留着同名对象。
    此时再生成一份同名备份（典型场景是「删了本地 → 同一秒从云端恢复」触发的
    pre-restore 快照），列表里就会出现两条同名记录、内容还不一样，
    删起来也会互相打架。多一次 HEAD 换掉这个坑，值。
    """
    try:
        if (d / name).exists():
            return True
    except Exception:
        pass
    if want_s3(cfg) and s3_ready(cfg)[0]:
        try:
            _client(cfg).head_object(str(cfg.get("s3_bucket")), _key_of(cfg, name))
            return True
        except Exception:
            return False
    return False


def _drop_staging(staging):
    """删掉只上云模式下的临时目录；删不掉也不该让备份失败。"""
    if not staging:
        return
    try:
        import shutil
        shutil.rmtree(staging, ignore_errors=True)
    except Exception:
        pass


def _peek(path):
    try:
        if path.stat().st_size > PEEK_MAX_BYTES:
            return {}
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _hsize(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def _name_time(name):
    """从备份文件名里取时间（erm-backup-YYYYMMDD-HHMMSS[-n].json）。

    列表用文件名而不是 mtime：手动导入的备份会沿用原始 created_at 当文件名时间戳，
    它的 mtime 是「导入那一刻」，直接拿 mtime 显示会和文件名/内容自相矛盾。
    """
    m = re.match(r"^erm-backup-(\d{8})-(\d{6})", str(name or ""))
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    except Exception:
        return None


def _list_local(cfg, limit=100):
    d = dir_of(cfg)
    if not dir_usable(d):
        return []
    rows = []
    for p in d.glob(PREFIX + "*" + SUFFIX):
        if not NAME_RE.match(p.name) or not p.is_file():
            continue
        rows.append(p)
    rows.sort(key=lambda p: p.name, reverse=True)      # 文件名里的时间戳就是时间序
    out = []
    for p in rows[:max(1, int(limit))]:
        try:
            st = p.stat()
        except Exception:
            continue
        meta = _peek(p)
        nt = _name_time(p.name)
        out.append({
            "file": p.name,
            "size": st.st_size,
            "time_str": (nt or now_dt(cfg, st.st_mtime)).strftime("%Y-%m-%d %H:%M:%S"),
            "reason": meta.get("reason") or "",
            "items": meta.get("items") or [],
            "version": meta.get("version") or "",
            "readable": bool(meta),
            "source": "local",
        })
    return out


def _merge_s3(cfg, local_rows):
    """本地清单与云端清单按文件名合并。

    source 字段：local=只在本地｜s3=只在云端（本地被删/换机后拉回用）｜both=两边都有。
    云端条目的 reason/items 是空的 —— 每份都拉下来解析一遍太贵，
    要细节点「恢复」或「导出」时再按需取。
    """
    by = {r["file"]: r for r in local_rows}
    for r in _s3_list(cfg):
        hit = by.get(r["file"])
        if hit is None:
            by[r["file"]] = r
        else:
            hit["source"] = "both"
            hit["readable"] = True
    return list(by.values())


def list_backups(cfg, limit=100):
    rows = _list_local(cfg, limit)
    if want_s3(cfg):
        rows = _merge_s3(cfg, rows)
    rows.sort(key=lambda r: r["file"], reverse=True)
    return rows[:max(1, int(limit))]


def count_backups(cfg):
    """只数份数，不解析内容 —— status 每 15 秒调一次，不必每次都把几十份备份读一遍。

    云端计数走 60 秒缓存：每次列举都是一次真实网络请求，状态页 15 秒刷一次
    会把对象存储打成筛子，而备份份数本来也不可能 15 秒变一次。
    """
    d = dir_of(cfg)
    local = 0
    if dir_usable(d):
        try:
            local = sum(1 for p in d.glob(PREFIX + "*" + SUFFIX)
                        if NAME_RE.match(p.name) and p.is_file())
        except Exception:
            local = 0
    if not want_s3(cfg):
        return local
    return _count_merged(cfg, local)


_COUNT_CACHE = {"ts": 0.0, "n": 0, "sig": ""}


def _count_merged(cfg, local):
    sig = "%s|%s|%s" % (cfg.get("s3_endpoint"), cfg.get("s3_bucket"), cfg.get("s3_prefix"))
    now = time.time()
    c = _COUNT_CACHE
    if c["sig"] == sig and now - c["ts"] < 60:
        return c["n"]
    try:
        cli = _client(cfg)
        keys = {_name_of(cfg, r.get("key") or "")
                for r in cli.list_all(str(cfg.get("s3_bucket")), str(cfg.get("s3_prefix") or ""))}
        keys = {k for k in keys if NAME_RE.match(k)}
        # 并集：本地有的云端不一定有（both 之前的历史份），反之亦然
        n = len(keys | _local_names(cfg))
    except Exception as e:
        log_s3_error("计数失败", e)
        return c["n"] if c["sig"] == sig else local
    _COUNT_CACHE.update({"ts": now, "n": n, "sig": sig})
    return n


def _local_names(cfg):
    d = dir_of(cfg)
    if not dir_usable(d):
        return set()
    try:
        return {p.name for p in d.glob(PREFIX + "*" + SUFFIX)
                if NAME_RE.match(p.name) and p.is_file()}
    except Exception:
        return set()


def prune(cfg, keep=None, exclude=""):
    """只保留最近 N 份。返回被删掉的文件名。"""
    d = dir_of(cfg)
    if not dir_usable(d):
        return []
    try:
        keep = int(keep if keep is not None else (cfg.get("backup_keep") or 0))
    except Exception:
        return []
    if keep <= 0:
        return []
    rows = [p for p in d.glob(PREFIX + "*" + SUFFIX)
            if NAME_RE.match(p.name) and p.is_file()]
    rows.sort(key=lambda p: p.name, reverse=True)
    removed = []
    for p in rows[keep:]:
        if p.name == exclude:
            continue
        try:
            p.unlink()
            removed.append(p.name)
        except Exception:
            pass
    return removed


# ------------------------------------------------------------------ 导入

def import_file(cfg, name, text, version=""):
    """把用户从本机选上来的备份 JSON 收进备份目录。

    两条原则：
      · 不信任上传方的文件名 —— 一律按自己的命名规则重新生成，避免覆盖已有快照、
        或借文件名把文件写到备份目录之外。
      · 只做校验和落盘，不顺手恢复 —— 导入和套用分开，用户还能在列表里核对一眼。
    文件名时间戳取备份内容里的 created_at（导进来的是三天前的份，就还显示三天前），
    取不到才退回当前时间。
    """
    ok, detail = dir_status(cfg, create=True)
    if not ok:
        return {"ok": False, "error": detail}
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "error": "文件是空的"}
    n = len(text.encode("utf-8"))
    if n > MAX_IMPORT_BYTES:
        return {"ok": False, "error": "文件太大（%s，上限 %s）" % (_hsize(n), _hsize(MAX_IMPORT_BYTES))}
    try:
        doc = json.loads(text)
    except Exception as e:
        return {"ok": False, "error": "不是合法 JSON：%s" % e}
    if not isinstance(doc, dict) or doc.get("kind") != "erm-backup":
        return {"ok": False, "error": "不是本应用的备份文件（缺 kind=erm-backup）"}
    files = doc.get("files")
    files = files if isinstance(files, dict) else {}
    extra = doc.get("extra") or []
    if not isinstance(files.get("config.json"), dict) and not extra:
        return {"ok": False, "error": "这份备份里既没有 config.json，也没有额外文件，导进来也没用"}

    d = Path(detail)
    stamp_dt = None
    ca = str(doc.get("created_at") or "").strip()
    if ca:
        try:
            stamp_dt = datetime.strptime(ca, "%Y-%m-%d %H:%M:%S")
        except Exception:
            stamp_dt = None
    stamp = (stamp_dt or now_dt(cfg)).strftime("%Y%m%d-%H%M%S")
    base = PREFIX + stamp + SUFFIX
    fname, k = base, 2
    while _name_taken(cfg, d, fname):
        fname = "%s%s-%d%s" % (PREFIX, stamp, k, SUFFIX)
        k += 1
    path = d / fname

    tmp = path.with_suffix(".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError as e:
        try:
            tmp.unlink()
        except Exception:
            pass
        hint = ""
        if e.errno in (errno.EPERM, errno.EACCES, errno.EROFS):
            hint = "（该磁盘不可写：外接存储、只读挂载，或存储空间异常）"
        return {"ok": False, "error": "写入备份目录失败：%s%s" % (e, hint)}
    # 先落盘再收紧权限：文件系统的权限位与内容无关，chmod 失败不能连累这次导入
    _tighten(path)

    items = list(files) + [str(e.get("path")) for e in extra if isinstance(e, dict) and e.get("path")]
    removed = prune(cfg, exclude=fname)
    return {
        "ok": True,
        "file": fname,
        "original": str(name or ""),
        "size": n,
        "items": items,
        "reason": doc.get("reason") or "imported",
        "version": doc.get("version") or version,
        "created_at": doc.get("created_at") or "",
        "removed": removed,
    }


# ------------------------------------------------------------------ 恢复 / 删除

def _load_text(cfg, name):
    """按文件名取一份备份原文：本地优先，本地没有就从对象存储拉。

    换机重装后本地目录是空的，但云端还有历史份 —— 这正是加对象存储的意义，
    所以恢复/导出都不能只认本地文件。
    """
    ok, detail = dir_status(cfg, create=False)
    if ok:
        p = Path(detail) / name
        if p.is_file():
            try:
                return p.read_text(encoding="utf-8"), "local"
            except Exception as e:
                raise ValueError("备份文件读不出来：%s" % e)
    if want_s3(cfg):
        ready, why = s3_ready(cfg)
        if not ready:
            raise ValueError("本地没有这份备份，且对象存储未配置好：%s" % why)
        try:
            raw = _client(cfg).get_object(str(cfg.get("s3_bucket")), _key_of(cfg, name))
            return raw.decode("utf-8"), "s3"
        except S3.S3Error as e:
            if e.code in ("NoSuchKey", "NoSuchBucket") or e.status == 404:
                raise ValueError("备份不存在：%s（本地和对象存储都没有）" % name)
            raise ValueError("从对象存储读取失败：%s" % e)
        except Exception as e:
            raise ValueError("从对象存储读取失败：%s" % e)
    raise ValueError("备份不存在：%s" % name)


def restore(cfg, name, state=None, version=""):
    name = str(name or "").strip()
    if not NAME_RE.match(name):
        return {"ok": False, "error": "备份文件名不合法"}
    try:
        text, from_where = _load_text(cfg, name)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    try:
        doc = json.loads(text)
    except Exception as e:
        return {"ok": False, "error": "备份文件读不出来：%s" % e}

    files = doc.get("files") or {}
    saved = files.get("config.json")
    if not isinstance(saved, dict):
        return {"ok": False, "error": "这份备份里没有 config.json，恢复不了配置"}

    # 先把当前配置存一份，恢复错了还能回去
    pre = run_backup(cfg, state, reason="pre-restore", version=version)

    cur = C.load_config()
    merged = dict(cur)
    for k, v in saved.items():
        if k in PROTECTED_ON_RESTORE:
            continue
        merged[k] = v
    new_cfg = C.normalize(merged)
    C.save_config(new_cfg)

    # 运行状态（备份时勾了「运行状态」才有）：只填回去，不整体覆盖 ——
    # last_backup_* 是备份自身的水位线，跟着回退会造成重复备份，跳过。
    restored_files = []
    st_saved = files.get("state.json")
    if isinstance(st_saved, dict) and isinstance(state, dict):
        for k, v in st_saved.items():
            if k.startswith("last_backup_"):
                continue
            state[k] = v
        restored_files.append("state.json")
    restored_files.append("config.json")

    restored_keys = sorted(k for k in saved if k not in PROTECTED_ON_RESTORE)
    skipped = sorted(k for k in saved if k in PROTECTED_ON_RESTORE)
    return {
        "ok": True,
        "restored_from": name,
        "restored_files": restored_files,
        "restored_keys": restored_keys,
        "skipped_keys": skipped,
        "pre_backup": pre.get("file") or "",
        "extra_files": [e.get("path") for e in (doc.get("extra") or [])],
        "config": new_cfg,
        "created_at": doc.get("created_at") or "",
        "source": from_where,
    }


def remove(cfg, name):
    """删一份备份。本地有删本地，云端有删云端，两边都删干净才算删完。

    为什么两边都删：用户点「删除」的意思是这份备份别再留着，不是「先删本地那份」。
    留在云端的份会在列表里继续出现（source=s3），看起来像删不掉。
    """
    name = str(name or "").strip()
    if not NAME_RE.match(name):
        return {"ok": False, "error": "备份文件名不合法"}
    hit = []

    ok, detail = dir_status(cfg, create=False)
    if ok:
        p = Path(detail) / name
        if p.is_file():
            try:
                p.unlink()
                hit.append("local")
            except Exception as e:
                return {"ok": False, "error": "删除失败：%s" % e}

    if want_s3(cfg) and s3_ready(cfg)[0]:
        bucket = str(cfg.get("s3_bucket"))
        key = _key_of(cfg, name)
        try:
            cli = _client(cfg)
            cli.delete_object(bucket, key)      # S3 的 DELETE 本身幂等，不存在也返回 204
            hit.append("s3")
        except S3.S3Error as e:
            if not (e.code in ("NoSuchKey", "NoSuchBucket") or e.status == 404):
                return {"ok": False, "error": "对象存储删除失败：%s" % e}
        except Exception as e:
            return {"ok": False, "error": "对象存储删除失败：%s" % e}

    if not hit:
        return {"ok": False, "error": "备份不存在：%s" % name}
    return {"ok": True, "deleted": name, "where": hit}


def export_text(cfg, name):
    """读出一份备份的原文，交给浏览器存成本地文件。

    不重新序列化：导出的字节和磁盘上那份完全一致 —— 拿去 diff、再导回来、
    或者贴给别人排查，都不会因为重新排版看出假差异。
    """
    name = str(name or "").strip()
    if not NAME_RE.match(name):
        return {"ok": False, "error": "备份文件名不合法"}
    try:
        text, _src = _load_text(cfg, name)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    size = len(text.encode("utf-8"))
    if size > MAX_IMPORT_BYTES:
        return {"ok": False, "error": "文件太大（%s），不通过页面导出" % _hsize(size)}
    return {"ok": True, "file": name, "content": text, "size": size}


# ------------------------------------------------------------------ 定时

def ready_to_backup(cfg):
    """定时备份的前置条件：本地落点要目录，云端落点要连接参数齐备。"""
    if want_local(cfg) and not str(cfg.get("backup_dir") or "").strip():
        return False
    if want_s3(cfg) and not s3_ready(cfg)[0]:
        return False
    return True


def backup_due(cfg, state=None, now=None):
    """到点该不该自动备份。与日报同款判定：当天该跑、时间已过、今天还没跑过。"""
    if not cfg.get("backup_enabled"):
        return False
    if not ready_to_backup(cfg):
        return False
    days = cfg.get("backup_weekdays") or list(C.WEEKDAY_ALL)
    now = now or now_dt(cfg)
    if now.isoweekday() not in [int(x) for x in days]:
        return False
    hh, mm = _hm(cfg)
    if (now.hour, now.minute) < (hh, mm):
        return False
    st = state if isinstance(state, dict) else {}
    return st.get("last_backup_day") != today_str(cfg, now)


def next_backup_str(cfg, state=None, now=None):
    if not cfg.get("backup_enabled"):
        return "未启用"
    if want_local(cfg) and not str(cfg.get("backup_dir") or "").strip():
        return "未设置备份目录"
    if want_s3(cfg):
        ready, why = s3_ready(cfg)
        if not ready:
            return "对象存储未配置好：%s" % why
    days = [int(x) for x in (cfg.get("backup_weekdays") or list(C.WEEKDAY_ALL))]
    hh, mm = _hm(cfg)
    now = now or now_dt(cfg)
    for i in range(0, 15):
        day = now + timedelta(days=i)
        if day.isoweekday() not in days:
            continue
        cand = day.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand > now:
            return cand.strftime("%Y-%m-%d %H:%M")
    return "—"
