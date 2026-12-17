"""
BEpusdt 后台接口小工具（只用标准库）。在能访问 BEpusdt 的容器里运行，凭据从权限 600 的 JSON 读，不打印任何密钥。

用法：
  python bep_admin.py <secrets.json> <base_url> wallets
  python bep_admin.py <secrets.json> <base_url> add-wallet <trade_type> <address> [名称]
  python bep_admin.py <secrets.json> <base_url> set-conf <key> <value-from-env:VAR>   # 值从环境变量读，避免进命令行
  python bep_admin.py <secrets.json> <base_url> get-conf <key>                        # 只输出「已设置 / 未设置」
  python bep_admin.py <secrets.json> <base_url> dashboard                              # 各链扫块情况
"""
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Admin:
    def __init__(self, secrets, base):
        self.s, self.base, self.token = secrets, base.rstrip("/"), None
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
                                                  NoRedirect())

    def req(self, path, data=None, method="POST"):
        body = json.dumps(data or {}).encode() if method == "POST" else None
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = self.token
        r = urllib.request.Request(self.base + path, data=body, method=method, headers=headers)
        try:
            with self.opener.open(r, timeout=15) as resp:
                text = resp.read().decode()
        except urllib.error.HTTPError as e:
            text = e.read().decode()
        try:
            return json.loads(text)
        except ValueError:
            return {"raw": text[:200]}

    def login(self):
        self.req(self.s["entrance"], method="GET")  # 安全入口：给会话打上 secure 标记
        r = self.req("/api/auth/login", {"username": self.s["username"], "password": self.s["password"]})
        if r.get("code") != 200:
            sys.exit(f"登录失败: {r.get('msg')}")
        self.token = r["data"]["token"]


def main():
    secrets = json.load(open(sys.argv[1]))
    a = Admin(secrets, sys.argv[2])
    a.login()
    cmd, args = sys.argv[3], sys.argv[4:]
    if cmd == "wallets":
        r = a.req("/api/wallet/list", {"page": 1, "size": 100, "sort": "asc"})
        for w in r.get("data") or []:
            print(f"{w['trade_type']:14} {w['address']} status={w['status']} other_notify={w['other_notify']} "
                  f"name={w.get('name')}")
    elif cmd == "add-wallet":
        tt, addr = args[0], args[1]
        name = args[2] if len(args) > 2 else tt
        r = a.req("/api/wallet/add", {"name": name, "address": addr, "trade_type": tt, "other_notify": 0})
        print(tt, r.get("code"), r.get("msg"))
    elif cmd == "set-conf":
        key, src = args[0], args[1]
        if not src.startswith("env:"):
            sys.exit("值必须写成 env:变量名")
        value = os.environ.get(src[4:], "")
        r = a.req("/api/conf/set", {"key": key, "value": value})
        print(key, r.get("code"), r.get("msg"))
    elif cmd == "get-conf":
        r = a.req("/api/conf/get", {"key": args[0]})
        v = (r.get("data") or {}) if isinstance(r.get("data"), dict) else r.get("data")
        print(args[0], "已设置" if v else "未设置")
    elif cmd == "dashboard":
        r = a.req("/api/dashboard/home", {})
        print(json.dumps(r.get("data"), ensure_ascii=False)[:3000])
    else:
        sys.exit(f"未知命令 {cmd}")


main()
