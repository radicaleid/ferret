"""Send direct HTTPS connections through $https_proxy, for clients that ignore the proxy variables.

pyAMI, which Sim_tf uses for --AMIConfig, opens http.client.HTTPSConnection(host, port) itself and
never reads https_proxy. On a site whose compute nodes reach the internet only through a proxy (ALCF:
Crux, Polaris, Aurora) its AMI lookup then fails with "Network is unreachable" (Sim_tf error 72).

Python loads this file at start-up when its folder is on PYTHONPATH. It changes nothing when
https_proxy is unset, for hosts in no_proxy, or for connections already made to the proxy. Use it by
hand, for the jobs that need it: see README.md here.

Python loads only the first sitecustomize.py on sys.path, so this one would hide any that the
release itself ships. It therefore runs the next one it finds after its own folder (_run_next),
first, so whatever the release sets up there (paths to packages such as idna) still happens.
"""
import http.client
import os
import sys
import urllib.parse
import urllib.request


def _run_next() -> None:
    """Run the next sitecustomize.py on sys.path after this file's folder, as Python would have."""
    here = os.path.dirname(os.path.abspath(__file__))
    for folder in list(sys.path):
        if os.path.abspath(folder or os.curdir) == here:
            continue
        path = os.path.join(folder or os.curdir, "sitecustomize.py")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                code = compile(f.read(), path, "exec")
            exec(code, {"__name__": "sitecustomize", "__file__": path})   # noqa: S102  (the release's own file)
            return


_run_next()

_init = http.client.HTTPSConnection.__init__


def _proxied_init(self, host, port=None, *args, **kwargs):
    _init(self, host, port, *args, **kwargs)
    proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
    if not proxy:
        return
    p = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
    if not p.hostname or self.host == p.hostname or urllib.request.proxy_bypass(self.host):
        return
    self.set_tunnel(self.host, self.port)
    self.host, self.port = p.hostname, p.port or 80


http.client.HTTPSConnection.__init__ = _proxied_init
