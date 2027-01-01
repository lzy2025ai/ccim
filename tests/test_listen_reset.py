"""监听口被系统标成正在关闭之后，连接照常能用（#1130）。"""
import errno
import http.client
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler
from unittest.mock import patch

from ccim import peers, platform, registry

BIG = 4 << 20

# 不停地查父进程的子进程打开的那个描述符，和 lsof 做的一样，只是快得多
PEEK = """
import ctypes, os, sys
lib = ctypes.CDLL("/usr/lib/libproc.dylib")
parent, fd = int(sys.argv[1]), int(sys.argv[2])
buf, pids = ctypes.create_string_buffer(1024), (ctypes.c_int * 256)()
while os.getppid() == parent:
    for i in range(max(lib.proc_listchildpids(parent, pids, ctypes.sizeof(pids)), 0)):
        for _ in range(20):
            lib.proc_pidfdinfo(pids[i], fd, 3, buf, 1024)
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _reply(self, data):
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._reply(b"x" * BIG)

    def do_POST(self):
        self._reply(str(len(self.rfile.read(int(self.headers["Content-Length"])))).encode())


class ListenResetTests(unittest.TestCase):
    def serve(self):
        srv = peers.Server(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def use(self, srv):
        """一条连接上来回几次：中间空着、收大的、发大的。"""
        c = http.client.HTTPConnection("127.0.0.1", srv.socket.getsockname()[1], timeout=20)
        try:
            for _ in range(3):
                c.request("GET", "/")
                self.assertEqual(len(c.getresponse().read()), BIG)
                time.sleep(0.05)
                c.request("POST", "/", body=b"y" * BIG)
                self.assertEqual(c.getresponse().read(), str(BIG).encode())
                time.sleep(0.05)
        finally:
            c.close()

    def test_normal(self):
        self.use(self.serve())

    def test_connection_has_timeout(self):
        srv = peers.Server(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.server_close)
        with socket.create_connection(srv.server_address, timeout=10):
            conn, _ = srv.get_request()
            with conn:
                self.assertEqual(conn.gettimeout(), peers.Server.conn_timeout)

    def test_idle_connection_ends_at_timeout(self):
        srv = self.serve()
        srv.conn_timeout = 0.2
        with socket.create_connection(srv.server_address, timeout=10) as s:
            self.assertEqual(s.recv(1), b"")

    @unittest.skipUnless(sys.platform == "darwin", "只有 macOS 会这样")
    def test_works_after_listener_marked_closing(self):
        srv = self.serve()
        # 直接从监听口接一条不带超时的：一读就断，说明监听口已经是那个状态了
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        probe.listen(128)
        self.addCleanup(probe.close)

        def marked():
            with socket.create_connection(probe.getsockname(), timeout=5):
                conn, _ = probe.accept()
                with conn:
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, b"\0" * 8 + (50000).to_bytes(8, "little"))
                    try:
                        conn.recv(1)
                    except BlockingIOError:       # 等够了 50 毫秒没数据：正常
                        return False
                    except OSError as e:
                        if e.errno != errno.EBADF:
                            raise
                        return True
            return False

        srv.shutdown()                        # 换成 probe 这个监听口，好先确认它的状态
        srv.socket.close()
        srv.socket = probe
        peek = subprocess.Popen([sys.executable, "-I", "-c", PEEK, str(os.getpid()), str(probe.fileno())])
        try:
            end = time.time() + 20
            while not marked():
                if time.time() > end:
                    self.skipTest("这次没碰上")
                for _ in range(20):
                    subprocess.run(["/usr/bin/true"])
        finally:
            peek.kill()
            peek.wait()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        for _ in range(5):
            self.use(srv)


class UploadTests(unittest.TestCase):
    """上传到一半停住、断开：不留半个文件，连接不再接着用。"""

    def upload(self, *steps):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        h = object.__new__(platform._handler(types.SimpleNamespace(home=tmp.name)))
        h.headers, h.close_connection = {"Content-Length": "10", "X-Name": "a.bin"}, False
        steps = iter(steps)

        def read(n):
            x = next(steps)
            if isinstance(x, Exception):
                raise x
            return x
        h.rfile = types.SimpleNamespace(read=read)
        with patch.object(registry, "pdir", lambda p: tmp.name):
            try:
                out = h._upload()
            except platform.Problem:
                out = None
        return out, os.listdir(os.path.join(tmp.name, "uploads")), h.close_connection

    def test_broken_upload_leaves_nothing(self):
        for end in (TimeoutError("timed out"), ConnectionResetError(54, "reset"), b""):
            with self.subTest(end=end):
                self.assertEqual(self.upload(b"12345", end), (None, [], True))

    def test_full_upload_kept(self):
        out, files, closed = self.upload(b"12345", b"67890")
        self.assertEqual((out["size"], len(files), closed), (10, 1, False))


if __name__ == "__main__":
    unittest.main()
