"""LM Studio 模型按需托管与回环反向代理（零第三方依赖）。

用途：
  在不关闭 LM Studio 桌面客户端的前提下，让 llama-swap 的 capacity
  显存池精确感知并控制 LM Studio 已加载模型：
  1. 启动时同步调用 `lms load <model_key> --identifier <identifier> --yes`；
  2. 加载完成后才监听 127.0.0.1:<port>，提供 /health 返回 200；
  3. 其他请求透传至 LM Studio 本地服务（默认 http://127.0.0.1:1234），支持流式响应；
  4. 收到 SIGTERM/SIGINT 时自动调用 `lms unload <identifier>` 释放显存。
"""
import argparse
import http.client
import os
import shutil
import signal
import subprocess
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_LMS_EXE = shutil.which("lms") or os.environ.get("LMS_EXE", "lms")
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
}


def run_lms(lms_exe: str, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    cmd = [lms_exe, *args]
    print(f"[lms-holder] exec: {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, check=check)


def make_handler(upstream_url: urllib.parse.SplitResult):
    upstream_host = upstream_url.hostname or "127.0.0.1"
    upstream_port = upstream_url.port or 1234

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            sys.stderr.write("[lms-holder] " + (fmt % args) + "\n")

        def _handle(self):
            if self.path == "/health" or self.path.startswith("/health?"):
                body = b'{"status":"ok"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            length = int(self.headers.get("Content-Length") or 0)
            req_body = self.rfile.read(length) if length > 0 else None
            headers = {
                k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP
            }
            headers["Connection"] = "close"

            conn = http.client.HTTPConnection(upstream_host, upstream_port, timeout=600)
            try:
                conn.request(self.command, self.path, body=req_body, headers=headers)
                resp = conn.getresponse()
                self.send_response(resp.status, resp.reason)
                cl = resp.getheader("Content-Length")
                for k, v in resp.getheaders():
                    if k.lower() not in HOP_BY_HOP and k.lower() != "content-length":
                        self.send_header(k, v)
                if cl is not None:
                    data = resp.read()
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if data:
                        self.wfile.write(data)
                else:
                    # 流式响应（如 SSE）无 Content-Length，直接按块转发并关闭连接以界定 EOF
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while True:
                        chunk = resp.read(4096)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
            except Exception as exc:
                msg = f'{{"error":"upstream error: {exc}"}}'.encode("utf-8")
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(msg)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(msg)
            finally:
                conn.close()

        do_GET = _handle
        do_POST = _handle
        do_PUT = _handle
        do_DELETE = _handle
        do_PATCH = _handle
        do_OPTIONS = _handle

    return ProxyHandler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True, help="LM Studio 模型 key")
    ap.add_argument("--identifier", required=True, help="加载后的唯一 identifier")
    ap.add_argument("--port", type=int, required=True, help="本地监听端口")
    ap.add_argument("--host", default="127.0.0.1", help="本地监听地址")
    ap.add_argument("--upstream", default="http://127.0.0.1:1234", help="LM Studio 服务地址")
    ap.add_argument("--context-length", type=int, default=0, help="可选上下文长度")
    ap.add_argument("--lms-exe", default=DEFAULT_LMS_EXE, help="lms CLI 路径（默认从 PATH 或 LMS_EXE 读取）")
    args = ap.parse_args()

    # 若仅用于卸载清理，也可直接调用 cmdStop，此处确保进程退出前释放模型
    unloaded = False

    def cleanup():
        nonlocal unloaded
        if unloaded:
            return
        unloaded = True
        try:
            run_lms(args.lms_exe, "unload", args.identifier, check=False)
        except Exception as exc:
            print(f"[lms-holder] unload error: {exc}", flush=True)

    load_cmd = ["load", args.model, "--identifier", args.identifier, "--yes"]
    if args.context_length > 0:
        load_cmd.extend(["-c", str(args.context_length)])

    # 先清理同名残留（幂等），再加载模型
    run_lms(args.lms_exe, "unload", args.identifier, check=False)
    res = run_lms(args.lms_exe, *load_cmd, check=False)
    if res.returncode != 0:
        sys.exit(res.returncode or 1)

    upstream_url = urllib.parse.urlsplit(args.upstream)
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(upstream_url))

    def on_signal(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    print(f"[lms-holder] ready on http://{args.host}:{args.port} -> {args.upstream}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        cleanup()


if __name__ == "__main__":
    main()
