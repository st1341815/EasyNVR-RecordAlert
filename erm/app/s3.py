#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""极简 S3 客户端：只用标准库（http.client + hmac + hashlib）实现 AWS SigV4。

为什么不装 boto3：
  本应用是 fnOS 原生 fpk 包（run_as: package），安装时不 pip、不带 venv，
  install_init 里写死了「只用 Python 标准库」。为了一个备份上传功能把 boto3
  及其依赖塞进包体（几十 MB）不划算，所以这里自己签。

为什么不用 urllib.request：
  它会在发请求前自己补 Host / Content-Length，而 SigV4 要求签名用的 header
  与实际发出的完全一致；一旦它改了 header 顺序或大小写，签名就对不上，
  报出来的还是看不懂的 403。用 http.client 逐字节控制更省心。

只实现备份需要的 5 个动作：PutObject / GetObject / HeadObject /
ListObjectsV2 / DeleteObject。够用就好，不做通用 SDK。
"""

import hashlib
import hmac
import http.client
import ssl
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

SERVICE = "s3"
ALGO = "AWS4-HMAC-SHA256"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

# HEAD 请求没有响应体，拿不到 S3 的 XML 错误码，只能按状态码给人话
_HINT_BY_STATUS = {
    400: "请求被拒绝（参数或签名格式不对）",
    401: "凭据无效（Access Key / Secret Key 不对）",
    403: "无权访问（检查密钥权限、bucket 名、或签名密钥是否与服务器一致）",
    404: "对象存储地址或 bucket 不存在",
    500: "对象存储内部错误",
    503: "对象存储暂不可用",
}


class S3Error(Exception):
    """带 S3 错误码的异常，便于上层区分「没配好」和「对象不存在」。"""

    def __init__(self, message, code="", status=0, op=""):
        super().__init__(message)
        self.code = code or ""
        self.status = int(status or 0)
        self.op = op or ""

    def __str__(self):
        base = super().__str__()
        bits = [b for b in (self.op, self.code, ("HTTP %d" % self.status) if self.status else "") if b]
        return ("%s（%s）" % (base, " · ".join(bits))) if bits else base


def _hmac(key, msg):
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sha256_hex(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode("utf-8")).hexdigest()


def _uri_encode(s):
    """RFC3986 编码：保留 A-Za-z0-9-_.~，其余全转义（含中文与空格）。

    必须用大写十六进制（%E4 而不是 %e4），S3 的签名比对是逐字节的。
    """
    return quote(s, safe="-_.~")


def _canonical_path(path):
    """/bucket/key → 逐段编码，保留分隔符 /（对象 key 里的 / 是层级，不能编成 %2F）。"""
    return quote(path, safe="/-_.~")


def _parse_error(body, status):
    """把 S3 的 XML 错误体拆成 (code, message)；不是 XML 就返回空码。"""
    try:
        root = ET.fromstring(body.decode("utf-8", "replace"))
    except Exception:
        # 不是 XML：可能是纯文本错误页，也可能空（HEAD 请求就没有响应体）。
        # 空的时候返回空串，让调用方回落到按状态码给的提示，别把 "HTTP 403" 直接甩给用户。
        return "", body.decode("utf-8", "replace").strip()[:200]
    code = msg = ""
    for node in root.iter():
        tag = node.tag.split("}")[-1]
        if tag == "Code":
            code = (node.text or "").strip()
        elif tag == "Message":
            msg = (node.text or "").strip()
    return code, msg


class S3Client(object):
    """一个 endpoint + 一组凭据 = 一个实例。线程安全（每次请求新建连接）。"""

    def __init__(self, endpoint, access_key, secret_key, region="us-east-1",
                 verify_ssl=True, timeout=20, path_style=True):
        raw = str(endpoint or "").strip()
        if not raw:
            raise S3Error("未填写对象存储地址（endpoint）")
        if "://" not in raw:
            raw = "http://" + raw
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https"):
            raise S3Error("对象存储地址只支持 http/https：%s" % endpoint)
        if not parts.hostname:
            raise S3Error("对象存储地址缺少主机名：%s" % endpoint)
        self.scheme = parts.scheme
        self.host = parts.hostname
        self.port = parts.port or (443 if parts.scheme == "https" else 80)
        # 网关前面挂了反代时 endpoint 可能带前缀路径，签名必须带上它
        self.base_path = parts.path.rstrip("/")
        self.access_key = str(access_key or "").strip()
        self.secret_key = str(secret_key or "").strip()
        self.region = str(region or "us-east-1").strip() or "us-east-1"
        self.verify_ssl = bool(verify_ssl)
        self.timeout = int(timeout or 20)
        self.path_style = bool(path_style)
        if not self.access_key or not self.secret_key:
            raise S3Error("缺少 Access Key / Secret Key")

    # ------------------------------------------------------------ 签名
    def _signing_key(self, datestamp):
        k = _hmac(("AWS4" + self.secret_key).encode("utf-8"), datestamp)
        k = _hmac(k, self.region)
        k = _hmac(k, SERVICE)
        return _hmac(k, "aws4_request")

    def _auth_headers(self, method, path, query, body, extra_headers=None):
        """算出一整套签名 header。path 是不含 endpoint 前缀的对象路径。"""
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        datestamp = now.strftime("%Y%m%d")
        payload_hash = _sha256_hex(body if body else b"")

        headers = {
            "host": self.host if self.port in (80, 443) else "%s:%d" % (self.host, self.port),
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        for k, v in (extra_headers or {}).items():
            if v is None:
                continue
            headers[k.lower()] = str(v)

        signed_names = sorted(headers)
        canonical_headers = "".join("%s:%s\n" % (k, str(headers[k]).strip()) for k in signed_names)
        signed_headers = ";".join(signed_names)

        # 查询串：按参数名排序，键值都做 RFC3986 编码
        q_items = sorted((_uri_encode(str(k)), _uri_encode(str(v))) for k, v in (query or {}).items())
        canonical_query = "&".join("%s=%s" % (k, v) for k, v in q_items)

        full_path = _canonical_path(self.base_path + path)
        canonical_request = "\n".join([
            method, full_path, canonical_query, canonical_headers, signed_headers, payload_hash,
        ])
        scope = "%s/%s/%s/aws4_request" % (datestamp, self.region, SERVICE)
        string_to_sign = "\n".join([ALGO, amz_date, scope, _sha256_hex(canonical_request)])
        signature = hmac.new(self._signing_key(datestamp), string_to_sign.encode("utf-8"),
                             hashlib.sha256).hexdigest()

        out = dict(headers)
        out["Authorization"] = "%s Credential=%s/%s, SignedHeaders=%s, Signature=%s" % (
            ALGO, self.access_key, scope, signed_headers, signature)
        # host 由 http.client 自己按连接目标写，这里传了反而可能重复
        out.pop("host", None)
        return out

    # ------------------------------------------------------------ 传输
    def _request(self, method, path, query=None, body=b"", extra_headers=None, op=""):
        headers = self._auth_headers(method, path, query or {}, body, extra_headers)
        qs = "&".join("%s=%s" % (_uri_encode(str(k)), _uri_encode(str(v)))
                      for k, v in sorted((query or {}).items()))
        target = _canonical_path(self.base_path + path) + (("?" + qs) if qs else "")
        if body:
            headers["Content-Length"] = str(len(body))

        if self.scheme == "https":
            ctx = ssl.create_default_context()
            if not self.verify_ssl:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=ctx)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method, target, body=body or None, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            status = resp.status
        except S3Error:
            raise
        except Exception as e:
            raise S3Error("连不上对象存储：%s" % e, op=op)
        finally:
            try:
                conn.close()
            except Exception:
                pass

        if status >= 400:
            code, msg = _parse_error(data, status)
            raise S3Error(msg or _HINT_BY_STATUS.get(status, "HTTP %d" % status),
                          code=code, status=status, op=op)
        # header 名大小写各家不一（oneoss 回 ETag、有些回 Etag），统一压成小写再给上层用
        return status, data, {k.lower(): v for k, v in resp.getheaders()}

    # ------------------------------------------------------------ 动作
    def head_bucket(self, bucket):
        self._request("HEAD", "/" + bucket, op="HeadBucket")
        return True

    def put_object(self, bucket, key, body, content_type="application/json"):
        if not isinstance(body, (bytes, bytearray)):
            body = str(body).encode("utf-8")
        self._request("PUT", "/%s/%s" % (bucket, key), body=bytes(body),
                      extra_headers={"content-type": content_type}, op="PutObject")
        return True

    def get_object(self, bucket, key):
        _, data, _ = self._request("GET", "/%s/%s" % (bucket, key), op="GetObject")
        return data

    def head_object(self, bucket, key):
        _, _, headers = self._request("HEAD", "/%s/%s" % (bucket, key), op="HeadObject")
        return {
            "size": int(headers.get("content-length") or 0),
            "etag": (headers.get("etag") or "").strip('"'),
            "last_modified": headers.get("last-modified") or "",
            "content_type": headers.get("content-type") or "",
        }

    def delete_object(self, bucket, key):
        self._request("DELETE", "/%s/%s" % (bucket, key), op="DeleteObject")
        return True

    def list_objects(self, bucket, prefix="", max_keys=1000):
        """列出一页对象。返回 (rows, next_token)；rows 里的 key 不含 bucket。

        只做单页 + 显式 token，不在这里循环翻页 —— 备份份数上限 999，
        调用方自己决定要不要继续翻，避免一个卡住的分页把线程拖死。
        """
        query = {"list-type": "2", "max-keys": str(int(max_keys or 1000))}
        if prefix:
            query["prefix"] = prefix
        _, data, _ = self._request("GET", "/" + bucket, query=query, op="ListObjectsV2")
        try:
            root = ET.fromstring(data.decode("utf-8", "replace"))
        except Exception as e:
            raise S3Error("返回的不是合法 XML：%s" % e, op="ListObjectsV2")
        rows, token, truncated = [], "", False
        for node in root.iter():
            tag = node.tag.split("}")[-1]
            if tag == "Contents":
                row = {}
                for child in node:
                    ct = child.tag.split("}")[-1]
                    if ct == "Key":
                        row["key"] = child.text or ""
                    elif ct == "Size":
                        row["size"] = int(child.text or 0)
                    elif ct == "LastModified":
                        row["last_modified"] = child.text or ""
                    elif ct == "ETag":
                        row["etag"] = (child.text or "").strip('"')
                if row.get("key"):
                    rows.append(row)
            elif tag == "NextContinuationToken":
                token = node.text or ""
            elif tag == "IsTruncated":
                truncated = (node.text or "").strip().lower() == "true"
        return rows, (token if truncated else "")

    def list_all(self, bucket, prefix="", limit=1000):
        """把分页翻完，最多收 limit 条。备份场景下调用方一般给 999。"""
        out, token, guard = [], "", 0
        while True:
            rows, token = self.list_objects(bucket, prefix=prefix, max_keys=min(1000, limit))
            out.extend(rows)
            guard += 1
            if not token or len(out) >= limit or guard >= 20:
                break
        return out[:limit]
