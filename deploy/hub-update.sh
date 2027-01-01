#!/bin/bash
# 服务器上更新 ccim-hub（#19）。GitHub 部署钥匙在 authorized_keys 里被限定成只能跑这个脚本：
#   command="<这个脚本的完整路径>",restrict ssh-ed25519 AAAA… ccim-deploy
# 源码打包（git archive 的 tar）从标准输入进来；SSH_ORIGINAL_COMMAND 里只认一个提交编号，记下来看是哪个版本。
# 新版本起不来就装回上一个。部署成功后这个脚本自己换成新版本里的那份，下次部署生效（#929）。
set -euo pipefail

install() { venv/bin/pip install -q --no-deps --force-reinstall "./$1" 2>&1 | tail -3; }

# 新旧两版之间要不要重启（#929）：只有 Python 代码或依赖变了才重启。只改网页、文档、测试的合并装上就行
# （网页每次请求现读），不打断连着的网页和各台电脑。拿不准（没有上一版）就重启。
pysum() { (cd "$1" && find ccim -name '*.py' -type f -print0 | sort -z | xargs -0 cksum) 2>/dev/null || true; }
needs_restart() {
    [ -d "$1/ccim" ] || return 0
    cmp -s "$1/pyproject.toml" "$2/pyproject.toml" || return 0
    [ "$(pysum "$1")" = "$(pysum "$2")" ] && return 1   # 每个 .py 的路径和内容都一样（新加、删掉的也算变了）
    return 0
}

apply() {
    if needs_restart src.prev src; then
        sudo systemctl restart ccim-hub && sleep 4
    else
        echo "代码没变，不重启"
    fi
}

[ "${1:-}" = "--source-only" ] && return 0   # 测试只取上面的函数

cd "$HOME/ccim-hub"

sha="${SSH_ORIGINAL_COMMAND:-}"
[[ "$sha" =~ ^[0-9a-f]{7,40}$ ]] || { echo "需要提交编号"; exit 2; }

exec 9>deploy.lock
flock -w 300 9 || { echo "另一次部署还没完"; exit 3; }

rm -rf src.new && mkdir src.new
# 读上传的限时要比发起方（Actions 里每次 ssh 的 timeout）长，让发起方的限时说了算：到服务器的线路慢，传一次包常常要三到六分钟。
# 这里只兜底连接卡死、发起方又没断开的情况，不让它一直占着锁。
timeout 660 head -c 50000000 | tar -x -C src.new || { echo "上传没传完"; rm -rf src.new; exit 5; }
[ -f src.new/pyproject.toml ] && [ -f src.new/ccim/hubserver.py ] || { echo "包不对"; rm -rf src.new; exit 4; }

rm -rf src.prev
mv src src.prev
mv src.new src

if install src && apply && systemctl is-active --quiet ccim-hub \
    && curl -fsk -o /dev/null https://127.0.0.1/; then
    echo "$sha $(date '+%F %T')" > deployed.txt
    echo "已部署 $sha"
    me="$HOME/ccim-hub/hub-update.sh"
    if [ -f src/deploy/hub-update.sh ] && bash -n src/deploy/hub-update.sh && ! cmp -s src/deploy/hub-update.sh "$me"; then
        cp src/deploy/hub-update.sh "$me.new" && chmod +x "$me.new" && mv "$me.new" "$me" && echo "部署脚本已更新"
    fi
else
    echo "新版本没起来，装回上一个"
    rm -rf src.bad && mv src src.bad && mv src.prev src
    install src; sudo systemctl restart ccim-hub
    exit 1
fi
