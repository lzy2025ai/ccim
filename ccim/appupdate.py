"""安卓客户端的新版本（#1090）：查最新版本、下载安装包。

发版脚本（android/publish.sh）把安装包和 latest.json 放进 ccim 数据目录下的 android/，服务器总控和电脑上的平台都用这里的两个函数回给 App。
latest.json：versionCode、versionName、notes（更新说明）、size、sha256、file（同目录下的安装包文件名）。
先传安装包、最后换 latest.json，所以读到的 latest.json 指的安装包一定已经传完。
"""
import json, os

from . import registry

LATEST = "/api/android/latest"
APK = "/api/android/apk"
PATHS = (LATEST, APK)


def folder():
    return os.path.join(registry.HOME, "android")


def _info():
    try:
        with open(os.path.join(folder(), "latest.json"), encoding="utf-8") as f:
            d = json.load(f)
        name = os.path.basename(str(d.get("file") or ""))
        path = os.path.join(folder(), name)
        if not name.endswith(".apk") or not os.path.isfile(path) or int(d.get("versionCode") or 0) <= 0:
            return None, None
        return d, path
    except (OSError, ValueError, TypeError):
        return None, None


def latest():
    """最新版本；还没发过版回 versionCode 0。"""
    d, path = _info()
    if not d:
        return {"versionCode": 0}
    return {"versionCode": int(d["versionCode"]), "versionName": str(d.get("versionName") or ""),
            "notes": str(d.get("notes") or ""), "size": os.path.getsize(path), "sha256": str(d.get("sha256") or "")}


def apk():
    """最新安装包的路径，没有回 None。"""
    return _info()[1]


def serve(handler, send):
    """回这两个接口：send(code, body) 是各自服务的 _send。"""
    from urllib.parse import urlparse
    from .filesend import serve_local
    if urlparse(handler.path).path == LATEST:
        return send(200, latest())
    path = apk()
    if not path:
        return send(404, {"error": "还没有可下载的版本。"})
    return serve_local(handler, path, {"X-Content-Type-Options": "nosniff"})
