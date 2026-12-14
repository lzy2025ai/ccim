"""跨机下载只保留预取窗口，发出的分块不能一直留在 Future 里。"""
import io
import unittest
import weakref
from unittest.mock import patch

from ccim import filesend


class Response:
    def __init__(self, **headers):
        self.headers, self.sent, self.wfile = headers, {}, io.BytesIO()
        self.close_connection = False

    def send_response(self, code):
        self.code = code

    def send_header(self, name, value):
        self.sent[name] = value

    def end_headers(self):
        pass


class RemoteDownload(unittest.TestCase):
    def setUp(self):
        self.content = bytes(range(251))
        self.meta = dict(size=len(self.content), etag='"v1"', mtime=0, name="a.bin", ctype="application/octet-stream")
        self.calls = []
        for key, n in (("FIRST", 3), ("PART", 8)):
            p = patch.object(filesend, key, n)
            p.start()
            self.addCleanup(p.stop)

    def fetch(self, off, n):
        self.calls.append((off, n))
        return self.meta, self.content[off:off + n]

    def test_completed_chunks_released(self):
        class Chunk(bytearray):
            pass

        refs = []
        def fetch(off, n):
            meta, data = self.fetch(off, n)
            chunk = Chunk(data)
            if n:
                refs.append(weakref.ref(chunk))
            return meta, chunk

        peaks = []
        class Sink(io.BytesIO):
            def write(self, data):
                peaks.append(sum(ref() is not None for ref in refs))
                return super().write(data)

        h = Response()
        h.wfile = Sink()
        filesend.serve_remote(h, fetch)
        self.assertEqual(h.wfile.getvalue(), self.content)
        self.assertEqual(h.code, 200)
        self.assertFalse(h.close_connection)
        self.assertLessEqual(max(peaks), filesend.AHEAD + 1)

    def test_range_and_revalidation(self):
        h = Response(Range="bytes=5-31")
        filesend.serve_remote(h, self.fetch)
        self.assertEqual((h.code, h.sent["Content-Range"]), (206, "bytes 5-31/251"))
        self.assertEqual(h.wfile.getvalue(), self.content[5:32])
        for headers, status in (({"If-None-Match": '"v1"'}, 304), ({"Range": "bytes=300-"}, 416)):
            self.calls.clear()
            h = Response(**headers)
            filesend.serve_remote(h, self.fetch)
            self.assertEqual((h.code, self.calls), (status, [(0, 0)]))

    def test_change_or_short_read_stops_before_wrong_bytes(self):
        for change in (True, False):
            def fetch(off, n):
                meta, data = self.fetch(off, n)
                if off == 3:
                    return (dict(meta, etag='"v2"'), data) if change else (meta, data[:-1])
                return meta, data

            h = Response()
            filesend.serve_remote(h, fetch)
            self.assertTrue(h.close_connection)
            self.assertEqual(h.wfile.getvalue(), self.content[:3])

    def test_client_disconnect_stops_prefetch(self):
        class Disconnected:
            def write(self, data):
                raise BrokenPipeError()

        h = Response()
        h.wfile = Disconnected()
        filesend.serve_remote(h, self.fetch)
        self.assertTrue(h.close_connection)
        self.assertLessEqual(len(self.calls), 1 + filesend.AHEAD + 1)  # 元数据 + 当前窗口

    def test_empty(self):
        h = Response()
        self.meta["size"] = 0
        filesend.serve_remote(h, self.fetch)
        self.assertEqual((h.code, h.sent["Content-Length"], self.calls), (200, "0", [(0, 0)]))
