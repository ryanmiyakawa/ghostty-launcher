#!/usr/bin/env python3
"""Serve ~/view on :8800 (newest first). Files older than 30 days are deleted."""
import html, http.server, os, socket, time, urllib.parse
HOST = socket.gethostname().split(".")[0]
ROOT = os.path.expanduser("~/view"); PORT = 8800; MAX_AGE = 30 * 86400
IMG = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")
CSS = ("body{font:14px system-ui;margin:16px;background:#111;color:#ddd}a{color:#9cf;text-decoration:none}"
       ".g{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}"
       ".c{background:#1c1c1c;border-radius:6px;padding:8px;display:block}"
       ".c img{width:100%;background:#fff;border-radius:4px}")

def prune():
    cutoff = time.time() - MAX_AGE
    for dp, _, fs in os.walk(ROOT):
        for f in fs:
            p = os.path.join(dp, f)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
            except OSError:
                pass

class H(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=ROOT, **k)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def list_directory(self, path):
        prune()
        try:
            names = [n for n in os.listdir(path) if not n.startswith(".")]
        except OSError:
            self.send_error(404)
            return None
        names.sort(key=lambda n: os.path.getmtime(os.path.join(path, n)), reverse=True)
        rel = html.escape(urllib.parse.unquote(self.path))
        rows = []
        for n in names:
            full = os.path.join(path, n)
            slash = "/" if os.path.isdir(full) else ""
            href = urllib.parse.quote(n) + slash
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(full)))
            thumb = '<img src="%s" loading=lazy>' % href if n.lower().endswith(IMG) else ""
            rows.append('<a class=c href="%s">%s<div>%s%s<br><small>%s</small></div></a>'
                        % (href, thumb, html.escape(n), slash, ts))
        body = ("<!doctype html><meta charset=utf-8><title>%s:%s</title><style>%s</style>"
                "<h3>%s:~/view%s</h3><div class=g>%s</div>"
                % (HOST, rel, CSS, HOST, rel, "".join(rows) or "(empty)")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return None

    def log_message(self, *a):
        pass

http.server.ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
