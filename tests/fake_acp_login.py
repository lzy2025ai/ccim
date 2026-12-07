"""测试用的登录命令（tests/test_acp.py）：paste 模式打印登录链接、读授权码；device 模式打印链接和确认码，过一会儿自己结束。"""
import sys, time

if sys.argv[1] == "paste":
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
