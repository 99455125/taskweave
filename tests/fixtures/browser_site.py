"""Loopback pages for browser integration tests, isolated per server."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading


SEARCH_PAGE = """<!doctype html>
<title>Search</title>
<input id="old-query" hidden>
<textarea id="search-editor" aria-label="Search query"></textarea>
<button id="search-submit">Search</button>
<div id="results"></div>
<iframe id="embedded" srcdoc='<input aria-label="Frame query">'></iframe>
<script>
document.querySelector('#search-submit').onclick = () => {
    const query = document.querySelector('#search-editor').value;
    setTimeout(() => {
        document.title = query + ' - Results';
        document.querySelector('#results').textContent = query;
        history.pushState({}, '', '/search-results?query=' + encodeURIComponent(query));
    }, 150);
};
</script>"""


def make_site():
    state = {"count": 0}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, text, media_type="text/html", filename=None):
            body = text.encode()
            self.send_response(200)
            self.send_header("Content-Type", media_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            with lock:
                count = state["count"]
            if self.path == "/":
                self.reply(f"""<!doctype html>
                    <title>Browser test</title>
                    <form method="post" action="/submit">
                        <input id="name" aria-label="Name">
                        <button id="submit">Submit</button>
                    </form>
                    <div id="receipt">{count or ''}</div>
                    <a id="download" href="/download">Download</a>""")
            elif self.path == "/state":
                self.reply(json.dumps({"count": count}), "application/json")
            elif self.path == "/download":
                self.reply(f"count\n{count}\n", "text/csv", "count.csv")
            elif self.path == "/search":
                self.reply(SEARCH_PAGE)
            else:
                self.send_error(404)

        def do_POST(self):
            if self.path != "/submit":
                self.send_error(404)
                return
            with lock:
                state["count"] += 1
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler), state
