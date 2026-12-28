"""测试用的登录命令（tests/test_acp.py）：paste 模式打印登录链接、读授权码；device 模式打印链接和确认码，过一会儿自己结束。"""
import os, sys, time

if sys.argv[1] == "callback":                  # 像 claude auth login：给浏览器的链接授权后回到本机，另打印一条要贴码的
    import http.server, subprocess

    class Back(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Back)
    subprocess.run([os.environ["BROWSER"],
                    f"https://example.com/auth?redirect_uri=http%3A%2F%2Flocalhost%3A{srv.server_port}%2Fcallback"])
    print("If the browser didn't open, visit: https://example.com/auth?x=1", flush=True)
    srv.handle_request()
    print("Login successful.", flush=True)
elif sys.argv[1] == "paste":
    print("Open this link in a browser to log in:\n\n  https://example.com/auth?x=1\n\nThen paste the authorization code:", flush=True)
    code = sys.stdin.readline().strip()
    if code == "good":
        print("Logged in as someone", flush=True)
        time.sleep(30)                         # 登录后不退出（像 agy acp --login 那样接着跑）
    sys.exit(1)
else:
    print("Opening browser: https://example.com/device?user_code=AB12-CD34\nenter code: AB12-CD34", flush=True)
    time.sleep(1)
    sys.exit(0)
