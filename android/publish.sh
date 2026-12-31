#!/bin/bash
# 发一个新版本到服务器（#1090）：定 versionCode → 编译 release → 上传安装包和 latest.json。
# 手机上的 App 打开时（一天一次）或在账号面板里点「检查更新」就能看到，点「升级」覆盖安装。
#
# 用法：android/publish.sh "这次改了什么"            更新说明可以不写
#       android/publish.sh --dry-run "说明"          只编译、不上传，看看会发成哪个版本
#
# 配置都在 android/local.properties（不进仓库）：
#   ccim.publish=用户@服务器        用 ssh / scp 上传，要能免密登录
#   ccim.publishDir=.ccim/android   服务器上放的地方，默认是 ccim 数据目录下的 android/
# 签名：release 用本机的调试签名，只有一直在同一台电脑上打包，手机上才能覆盖安装。
set -euo pipefail

cd "$(dirname "$0")"
DRY=0
if [ "${1:-}" = "--dry-run" ]; then DRY=1; shift; fi
NOTES="${1:-}"

prop() { [ -f local.properties ] && sed -n "s/^$1=//p" local.properties | tail -1; }
TARGET="${CCIM_PUBLISH:-$(prop ccim.publish)}"
RDIR="$(prop ccim.publishDir)"; RDIR="${RDIR:-.ccim/android}"
if [ -z "$TARGET" ]; then
  echo "local.properties 里还没写 ccim.publish=用户@服务器" >&2
  exit 1
fi

# JDK 17、gradle：没指定就找本机装好的
if [ -z "${JAVA_HOME:-}" ]; then
  JAVA_HOME="$(/usr/libexec/java_home -v 17 2>/dev/null || true)"; export JAVA_HOME
fi
GRADLE="${GRADLE:-$(ls -d "$HOME"/.ccim/tools/gradle-*/bin/gradle 2>/dev/null | tail -1)}"
GRADLE="${GRADLE:-gradle}"

# 新的 versionCode：2026 年起的分钟数（和平时直接编的同一个算法），至少比服务器上最新那个大 1
CUR="$(ssh -o BatchMode=yes "$TARGET" "cat '$RDIR/latest.json' 2>/dev/null || true" | python3 -c 'import json,sys
try: print(int(json.load(sys.stdin).get("versionCode") or 0))
except Exception: print(0)')"
NOW=$(( $(date +%s) / 60 - 29453760 ))
CODE=$(( CUR + 1 > NOW ? CUR + 1 : NOW ))
NAME="${CCIM_VERSION_NAME:-$(date +%Y.%m%d.%H%M)}"
echo "服务器上是 ${CUR}，这次发 ${CODE}（${NAME}）"

"$GRADLE" ${GRADLE_FLAGS:---offline} -q -Pccim.versionCode="$CODE" -Pccim.versionName="$NAME" \
  :app:assembleRelease -x lintVitalAnalyzeRelease -x lintVitalReportRelease -x lintVitalRelease
APK=app/build/outputs/apk/release/app-release.apk
SHA="$(shasum -a 256 "$APK" | cut -d' ' -f1)"
SIZE="$(stat -f %z "$APK" 2>/dev/null || stat -c %s "$APK")"
FILE="ccim-$CODE.apk"
JSON="$(mktemp)"
trap 'rm -f "$JSON"' EXIT
CODE="$CODE" NAME="$NAME" NOTES="$NOTES" SHA="$SHA" SIZE="$SIZE" FILE="$FILE" python3 -c 'import json,os,time
e=os.environ
print(json.dumps({"versionCode": int(e["CODE"]), "versionName": e["NAME"], "notes": e["NOTES"], "sha256": e["SHA"],
                  "size": int(e["SIZE"]), "file": e["FILE"], "published": int(time.time())}, ensure_ascii=False))' > "$JSON"
echo "编好了：${APK}（$((SIZE / 1024)) KB）"
if [ "$DRY" = 1 ]; then cat "$JSON"; exit 0; fi

# 先传安装包，最后换 latest.json：App 读到的版本信息指向的安装包一定是传完的
ssh -o BatchMode=yes "$TARGET" "mkdir -p '$RDIR'"
scp -q "$APK" "$TARGET:$RDIR/$FILE.tmp"
scp -q "$JSON" "$TARGET:$RDIR/latest.json.tmp"
ssh -o BatchMode=yes "$TARGET" "cd '$RDIR' && mv '$FILE.tmp' '$FILE' && mv latest.json.tmp latest.json && \
  ls -t ccim-*.apk 2>/dev/null | tail -n +4 | while read -r f; do rm -f -- \"\$f\"; done"
echo "已发布 ${NAME}（${CODE}）"
