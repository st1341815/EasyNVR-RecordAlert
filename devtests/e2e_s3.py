#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对象存储端到端验证（需要一台真的 S3 兼容服务，默认连本机 oneoss）。

跑法：
    S3_EP=http://127.0.0.1:9100 S3_AK=... S3_SK=... S3_BUCKET=backups \
        python3 devtests/e2e_s3.py

验证链路：both 双写 → 云端列举 → 删本地后仍能列出 → 从云端恢复 → 两边一起删 →
只上云模式不落本地盘。
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(os.path.dirname(HERE), "erm", "app")
sys.path.insert(0, APP)

TMP_VAR = tempfile.mkdtemp(prefix="erm-e2e-s3-")
os.environ["TRIM_PKGVAR"] = TMP_VAR

import backup as B      # noqa: E402
import config as C      # noqa: E402

EP = os.environ.get("S3_EP", "http://127.0.0.1:9100")
AK = os.environ.get("S3_AK", "")
SK = os.environ.get("S3_SK", "")
BUCKET = os.environ.get("S3_BUCKET", "backups")
PREFIX = os.environ.get("S3_PREFIX", "erm-e2e/")

FAILS = []


def check(cond, label, detail=""):
    if cond:
        print("[OK]   %s" % label)
    else:
        print("[FAIL] %s %s" % (label, detail))
        FAILS.append(label)


def main():
    if not AK or not SK:
        print("缺 S3_AK / S3_SK")
        return 2

    base = {"s3_endpoint": EP, "s3_bucket": BUCKET, "s3_prefix": PREFIX,
            "s3_access_key": AK, "s3_secret_key": SK, "backup_keep": 5, "s3_keep": 5}
    bkdir = os.path.join(TMP_VAR, "bk")

    # 先落一份真实配置：备份的就是 config.json，没有它备份会以「没有可备份的内容」拒绝
    C.save_config(C.normalize({"record_root": "/vol1/e2e-marker", "timezone": "Asia/Shanghai"}))

    # ① 连通性
    r = B.s3_test(C.normalize(dict(base, backup_target="s3")))
    check(r["ok"], "连通测试（写入/读回/删除探针）", r)
    if not r["ok"]:
        return 1

    # ② both 双写
    cfg = C.normalize(dict(base, backup_target="both", backup_dir=bkdir))
    res = B.run_backup(cfg, {}, reason="manual", version="e2e")
    check(res["ok"], "both 模式备份成功", res)
    name = res.get("file") or ""
    check(os.path.isfile(res.get("path") or ""), "本地文件已落盘")
    check(bool((res.get("s3") or {}).get("ok")), "云端上传成功", res.get("s3"))

    cli = B._client(cfg)
    key = B._key_of(cfg, name)
    head = cli.head_object(BUCKET, key)
    check(head["size"] == res["size"], "云端对象大小与本地一致",
          "%s vs %s" % (head["size"], res["size"]))

    # ③ 云端内容能解析成同一份备份
    doc = json.loads(cli.get_object(BUCKET, key).decode("utf-8"))
    check(doc.get("kind") == "erm-backup", "云端对象是合法的 erm 备份")

    # ④ 列表：两边都有时 source=both
    rows = B.list_backups(cfg)
    hit = [x for x in rows if x["file"] == name]
    check(bool(hit), "列表里能看到这份备份")
    check(hit and hit[0].get("source") == "both", "两边都有时 source=both",
          hit[0].get("source") if hit else "")

    # ⑤ 删掉本地那份：列表仍然看得到（source=s3），还能恢复
    os.unlink(res["path"])
    rows = B.list_backups(cfg)
    hit = [x for x in rows if x["file"] == name]
    check(bool(hit) and hit[0].get("source") == "s3", "删本地后仍从云端列出（source=s3）")

    got = B.export_text(cfg, name)
    check(got["ok"] and got["size"] == res["size"], "本地没有时能从云端导出原文", got)

    rs = B.restore(cfg, name, {}, version="e2e")
    check(rs["ok"], "本地没有时能从云端恢复", rs)
    check(rs.get("source") == "s3", "恢复来源标为 s3", rs.get("source"))

    # ⑥ 只上云：本地目录不留文件
    s3only_dir = os.path.join(TMP_VAR, "s3only")
    cfg2 = C.normalize(dict(base, backup_target="s3", backup_dir=s3only_dir))
    res2 = B.run_backup(cfg2, {}, reason="scheduled", version="e2e")
    check(res2["ok"], "只上云模式备份成功", res2)
    left = [p for p in os.listdir(s3only_dir)] if os.path.isdir(s3only_dir) else []
    check(not left, "只上云模式不在本地留文件", left)
    check(cli.head_object(BUCKET, B._key_of(cfg2, res2["file"]))["size"] > 0,
          "只上云模式的份也在云端")

    # ⑦ 删除：两边一起删干净
    rm = B.remove(cfg, name)
    check(rm["ok"], "删除成功", rm)
    check(set(rm.get("where") or []) == {"s3"}, "删除命中的是云端（本地已先删）", rm)
    try:
        cli.head_object(BUCKET, key)
        check(False, "云端对象已删除")
    except Exception:
        check(True, "云端对象已删除")

    # ⑧ 清理现场
    for r0 in B.list_backups(cfg):
        B.remove(cfg, r0["file"])
    print("\n%s（失败 %d 项）" % ("全部通过" if not FAILS else "有失败", len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
