#!/bin/bash
# 一键构建 EasyNVR 录像监控 的 .fpk
# 用法：bash build.sh [fnpack路径]   （默认 /usr/local/bin/fnpack）
set -e
cd "$(dirname "$0")"

# 沙箱/宿主可能注入全局 PYTHONPATH（里面的 Pillow/pydantic 是坏的），一律清掉
export PYTHONPATH=

PKG=erm
FN="${1:-/usr/local/bin/fnpack}"
[ -x "$FN" ] || { echo "找不到 fnpack：$FN" >&2; exit 1; }

echo "[1/6] 清理 __pycache__ / *.pyc"
find "$PKG" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$PKG" -name '*.pyc' -delete 2>/dev/null || true

echo "[2/6] 校准权限"
find "$PKG" -type d -exec chmod 755 {} +
chmod 755 "$PKG"/cmd/*
chmod 755 "$PKG"/app/server.py "$PKG"/app/monitor.py "$PKG"/app/config.py \
          "$PKG"/app/notify.py "$PKG"/app/nvrhealth.py "$PKG"/app/s3.py \
          "$PKG"/app/scripts/*.py
find "$PKG" -type f ! -path "$PKG/cmd/*" ! -name '*.py' -exec chmod 644 {} +

echo "[3/6] 校验 JSON 文件（privilege / resource / wizard / ui/config）"
for f in "$PKG/config/privilege" "$PKG/config/resource" \
         "$PKG/wizard/install" "$PKG/wizard/config" "$PKG/wizard/uninstall" \
         "$PKG/app/ui/config"; do
    [ -f "$f" ] || { echo "缺少 $f" >&2; exit 1; }
    python3 -c "import json,sys;json.load(open(sys.argv[1],encoding='utf-8'))" "$f" \
        || { echo "JSON 非法：$f" >&2; exit 1; }
    echo "   ok  $f"
done
# 卸载向导写错字段名 = 界面上那个「保留 / 清除」选项直接不出现，装完才发现
python3 - "$PKG/wizard/uninstall" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
fields = {it.get("field") for step in d for it in step.get("items", [])}
assert "wizard_delete_data" in fields, "wizard/uninstall 缺少 field=wizard_delete_data"
vals = {o.get("value") for step in d for it in step.get("items", [])
        for o in (it.get("options") or [])}
assert vals == {"true", "false"}, "wizard_delete_data 的选项值必须是 true / false，实际 %s" % vals
PY
echo "   ok  wizard/uninstall（wizard_delete_data: true/false）"

echo "[4/6] 校验 manifest（飞牛是平铺 key = value，不能有 [section]）"
grep -q '^\[' "$PKG/manifest" && { echo "manifest 里出现 [section]，飞牛不认" >&2; exit 1; }
for k in appname version display_name desc source platform maintainer \
         desktop_uidir desktop_applaunchname ctl_stop checkport; do
    grep -qE "^${k}[[:space:]]*=" "$PKG/manifest" || { echo "manifest 缺少 $k" >&2; exit 1; }
done
echo "   ok  $PKG/manifest（$(grep -E '^version' "$PKG/manifest" | awk '{print $3}')）"

# v1.4.1：界面版本锚点必须与 manifest 版本一致。
# 顶栏版本号来自 API，界面文件被缓存时它会「说谎」—— 后端 1.4.1、页面还是 1.3.0，
# 悬停却显示「UI 1.4.1」。这条校验保证那个锚点本身不会写错，排查时才敢信它。
UI_VER="$(sed -n "s/^const UI_VER = '\([0-9][0-9.]*\)';.*/\1/p" "$PKG/app/www/index.html" | head -1)"
MAN_VER="$(awk '/^version[[:space:]]*=/{print $3; exit}' "$PKG/manifest")"
[ -n "$UI_VER" ] || { echo "index.html 里找不到 const UI_VER = 'x.y.z';" >&2; exit 1; }
[ "$UI_VER" = "$MAN_VER" ] || {
    echo "index.html 的 UI_VER=$UI_VER 与 manifest version=$MAN_VER 不一致" >&2; exit 1; }
echo "   ok  UI_VER=$UI_VER 与 manifest 版本一致"

echo "[5/6] 语法 + 导入自检"
python3 -m py_compile "$PKG"/app/*.py "$PKG"/app/scripts/*.py
find "$PKG" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
# 语法通过不等于能跑：模块级代码里的 NameError（引用顺序写错）只有真导入才会暴露，
# 这次实测就踩过（server.py 在 import config 之前引用了 C.VAR_DIR）。
TMPVAR="$(mktemp -d)"
# TRIM_APPVER 必须清掉：自检跑在 octop 这个 fpk 应用里，宿主环境带着自己的
# TRIM_APPVER（实测 1.0.2b6），不清就会把宿主版本当成包内版本报出来，
# 这条自检从此永远「通过」但什么也没验到。
TRIM_APPVER= TRIM_PKGVAR="$TMPVAR" python3 -c "
import sys
sys.path.insert(0, '$PKG/app')
import config, monitor, notify, nvrhealth, server
print('   import ok:', server.VERSION)
"
rm -rf "$TMPVAR"
find "$PKG" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

echo "[6/6] 打包"
mkdir -p dist
rm -f "$PKG.fpk"
# 本机没导入开发者证书（fnpack cert 为空）时 build 会直接失败：
#   Packing failed. Developer certificate is not configured.
# 内网自用装的是未签名包，平台允许；要正式分发再 ERM_SIGN=1 bash build.sh。
if [ "${ERM_SIGN:-0}" = "1" ]; then
    "$FN" build -d "$PKG"
else
    "$FN" build -d "$PKG" --nosign
fi
mv -f "$PKG.fpk" dist/
ls -la "dist/$PKG.fpk"
sha256sum "dist/$PKG.fpk"

VER="$(awk '/^version[[:space:]]*=/{print $3; exit}' "$PKG/manifest")"
echo
echo "构建完成：dist/$PKG.fpk（v${VER}）"
echo "安装（本机）：sudo appcenter-cli install-fpk $(pwd)/dist/$PKG.fpk --volume-id 1 --yes"
echo
echo "[发版] Release 标题：EasyNVR-RecordAlert v${VER}"
echo "[发版] Release 附件：EasyNVR-RecordAlert-${VER}.fpk（上传时用这个名字；dist/$PKG.fpk 保持不带版本号）"
