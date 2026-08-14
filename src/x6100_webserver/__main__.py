import argparse
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import bottle
import bottle.ext.sqlite

from . import apps
from . import settings
from .exclusive import ExclusivePlugin


class ThreadedWSGIRefServer(bottle.ServerAdapter):
    """stdlib ThreadingMixIn WSGI server (no extra deps)."""

    def run(self, handler):
        class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
            daemon_threads = True
            allow_reuse_address = True

        server = make_server(
            self.host,
            self.port,
            handler,
            server_class=ThreadingWSGIServer,
            handler_class=WSGIRequestHandler,
        )
        server.serve_forever()


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", help="path to SQLite3 database", required=True)
    parser.add_argument("--host", help="ip address to listen", default="localhost")
    parser.add_argument("--port", type=int, help="port to listen", default=8080)
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--filebrowser-path", help="path file browser root", default="/mnt")
    args = parser.parse_args()
    # Install exclusive first; Bottle 0.12 applies plugins in reverse install
    # order, so ExclusivePlugin wraps outermost (STATE_LOCK around sqlite open/commit/close).
    apps.app.install(ExclusivePlugin())
    apps.app.install(bottle.ext.sqlite.Plugin(dbfile=args.db, keyword="dbcon"))
    settings.FILEBROWSER_PATH = args.filebrowser_path
    bottle.server_names["threaded"] = ThreadedWSGIRefServer
    apps.app.run(
        host=args.host,
        port=args.port,
        debug=args.debug,
        reloader=args.debug,
        server="threaded",
    )


run()
