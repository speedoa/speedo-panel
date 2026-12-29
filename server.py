#!/usr/bin/env python3
"""Speedo Panel - container management panel. Stdlib only."""
import hashlib, hmac, json, os, re, secrets, subprocess, threading, time
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote
import urllib.request

PANEL_VERSION = "1.0.9"
PORT = int(os.environ.get("PANEL_PORT", "18088"))
HOST_NAME = os.environ.get("PANEL_HOST_NAME", "本机")
PRIORITY = [x for x in os.environ.get("PANEL_PINNED", "").split(",") if x]
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")
INSTANCE_ID = secrets.token_hex(6)  # changes every process start; frontend uses it to detect panel restart

_cache = {"ts": 0, "data": None}
_lock = threading.Lock()
_update_jobs = {}  # (host,name) -> {state,msg,ts}

# Own update probe (stage 3): pull image, recreate container with original
# config via Docker socket API, rollback on failure. Prints JSON {ok,msg}.
OWN_UPDATE_PROBE = r"""
import http.client, json, socket, sys, time, urllib.parse

class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(120)
        self.sock.connect("/var/run/docker.sock")

def api(method, path, body=None, timeout=120):
    conn = UnixHTTP("localhost", timeout=timeout)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, raw

def api_json(method, path, body=None):
    status, raw = api(method, path, body)
    try:
        return status, json.loads(raw or b"{}")
    except Exception:
        return status, {}

def split_ref(ref):
    if "@" in ref:
        return None, None
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        repo, tag = ref.rsplit(":", 1)
        return repo, tag
    return ref, "latest"

def emit(**kw):
    print(json.dumps(kw), flush=True)

def main():
    name = sys.argv[2]
    q = urllib.parse.quote(name, safe="")
    status, old = api_json("GET", f"/containers/{q}/json")
    if status != 200:
        print(json.dumps({"ok": False, "msg": "container not found"})); return
    ref = (old.get("Config") or {}).get("Image") or ""
    repo, tag = split_ref(ref)
    if not repo or ref.startswith("sha256:"):
        print(json.dumps({"ok": False, "msg": "本地构建镜像，无法拉取更新"})); return
    # 1) pull first, no downtime yet
    path = "/images/create?fromImage=" + urllib.parse.quote(repo, safe="") + "&tag=" + urllib.parse.quote(tag, safe="")
    emit(progress="拉取镜像…")
    conn = UnixHTTP("localhost", timeout=900)
    conn.request("POST", path)
    resp = conn.getresponse()
    err = None
    layers = {}
    last_pct = -1
    while True:
        line = resp.readline()
        if not line:
            break
        try:
            d = json.loads(line)
            if d.get("error"):
                err = str(d["error"])[:200]
            pd = d.get("progressDetail") or {}
            if d.get("id") and pd.get("total"):
                layers[d["id"]] = (pd.get("current") or 0, pd["total"])
                cur = sum(v[0] for v in layers.values())
                tot = sum(v[1] for v in layers.values())
                pct = int(cur * 100 / tot) if tot else 0
                if pct != last_pct:
                    last_pct = pct
                    emit(progress="拉取镜像 %d%%" % pct)
        except Exception:
            pass
    conn.close()
    if resp.status != 200 or err:
        print(json.dumps({"ok": False, "msg": "拉取镜像失败：" + (err or str(resp.status))})); return
    if sys.argv[1] == "pull":
        print(json.dumps({"ok": True, "msg": "pulled", "image": ref})); return
    # 2) build create body from inspect
    config = dict(old.get("Config") or {})
    config.pop("OnBuild", None)
    if config.get("Hostname") == (old.get("Id") or "")[:12]:
        config.pop("Hostname", None)  # default hostname = old container id
    config["Image"] = ref
    host_config = dict(old.get("HostConfig") or {})
    for k in ("ContainerIDFile", "MaskedPaths", "ReadonlyPaths"):
        host_config.pop(k, None)
    body = dict(config)
    body["HostConfig"] = host_config
    net_mode = host_config.get("NetworkMode") or ""
    if not (net_mode in ("host", "none") or net_mode.startswith("container:")):
        endpoints = {}
        old_id = (old.get("Id") or "")[:12]
        for net_name, ep in ((old.get("NetworkSettings") or {}).get("Networks") or {}).items():
            aliases = [a for a in (ep.get("Aliases") or []) if a != old_id]
            entry = {}
            if aliases:
                entry["Aliases"] = aliases
            ipam = ep.get("IPAMConfig") or {}
            if ipam.get("IPv4Address") or ipam.get("IPv6Address"):
                entry["IPAMConfig"] = {k: v for k, v in ipam.items() if v}
            endpoints[net_name] = entry
        if endpoints:
            body["NetworkingConfig"] = {"EndpointsConfig": endpoints}
    emit(progress="重建容器…")
    was_running = bool((old.get("State") or {}).get("Running"))
    bak = name + "-speedo-bak"
    api("DELETE", f"/containers/{urllib.parse.quote(bak, safe='')}?force=1")
    # 3) stop + rename old, create + start new, rollback on failure
    if was_running:
        api("POST", f"/containers/{q}/stop?t=20", timeout=60)
    status, _ = api("POST", f"/containers/{q}/rename?name=" + urllib.parse.quote(bak, safe=""))
    if status not in (200, 204):
        if was_running:
            api("POST", f"/containers/{q}/start")
        print(json.dumps({"ok": False, "msg": "重命名旧容器失败"})); return
    def rollback(msg):
        api("DELETE", f"/containers/{q}?force=1")
        api("POST", f"/containers/{urllib.parse.quote(bak, safe='')}/rename?name=" + q)
        if was_running:
            api("POST", f"/containers/{q}/start")
        print(json.dumps({"ok": False, "msg": msg + "，已回滚旧容器"}))
    status, created = api_json("POST", f"/containers/create?name={q}", body)
    if status not in (200, 201):
        rollback("创建新容器失败：" + str(created.get("message") or status)[:160]); return
    status, _ = api("POST", f"/containers/{q}/start")
    if status not in (200, 204, 304):
        rollback("启动新容器失败"); return
    time.sleep(2)
    status, new = api_json("GET", f"/containers/{q}/json")
    state = (new.get("State") or {})
    if was_running and not state.get("Running"):
        rollback("新容器启动后退出（exit " + str(state.get("ExitCode")) + "）"); return
    api("DELETE", f"/containers/{urllib.parse.quote(bak, safe='')}?force=1")
    print(json.dumps({"ok": True, "msg": "updated"}))

try:
    main()
except Exception as e:
    print(json.dumps({"ok": False, "msg": str(e)[:200]}))
"""

# --- Independent update check (stage 3: badges + update action own;
# --- DockerCopilot no longer used by the panel) ---
# Probe runs on each host: local RepoDigests vs registry manifest digest
# for the same tag (Docker Hub via daemon.json mirrors when direct hub is
# unreachable, GHCR/lscr.io direct, platform manifest picked from index).
# haveUpdate=null means unknown (local build / registry error), never a
# guessed update. Cached 30 min per host, refreshed in background so the
# hosts list never waits on registries.
SELFCHECK_PROBE = r'''
"""Speedo Panel self update-check probe (stage 1: compare-only).

Runs ON a Docker host, stdlib only.
For each container: local image RepoDigests vs remote registry manifest
digest for the same tag. Prints JSON:
  {name: {"haveUpdate": true|false|null, "image": ref,
          "local": [short digests], "remote": short|null, "note": str}}
haveUpdate=null means unknown (local build, pinned, registry error) --
never report an update we could not verify.
"""
import json, re, subprocess, sys, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor

ACCEPT = ", ".join([
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
])
# Registry aliases that serve another registry's namespace.
ALIASES = {"lscr.io": ("ghcr.io", "linuxserver/"),
           "registry-1.docker.io": ("registry-1.docker.io", ""),
           "docker.io": ("registry-1.docker.io", ""),
           "index.docker.io": ("registry-1.docker.io", "")}
_tokens = {}


def parse_ref(ref):
    """-> (registry_host, repo, tag) or None if digest-pinned/unparseable."""
    if "@" in ref:
        return None
    # split tag: colon after last slash
    last = ref.rfind("/")
    colon = ref.rfind(":")
    if colon > last:
        name, tag = ref[:colon], ref[colon + 1:]
    else:
        name, tag = ref, "latest"
    parts = name.split("/")
    first = parts[0]
    if len(parts) == 1 or ("." not in first and ":" not in first and first != "localhost"):
        registry, repo = "registry-1.docker.io", name
        if "/" not in repo:
            repo = "library/" + repo
    else:
        registry, repo = first, "/".join(parts[1:])
    if registry in ALIASES:
        host, prefix = ALIASES[registry]
        # lscr.io/linuxserver/emby -> ghcr.io/linuxserver/emby (prefix only
        # when the repo does not already carry it)
        if prefix and not repo.startswith(prefix):
            repo = prefix + repo
        registry = host
    return registry, repo, tag


def fetch_token(challenge, repo, opener):
    m = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = m.get("realm")
    if not realm:
        return None
    key = (realm, m.get("service", ""), repo)
    if key in _tokens:
        return _tokens[key]
    qs = []
    if m.get("service"):
        qs.append("service=" + urllib.request.quote(m["service"], safe=""))
    scope = m.get("scope") or ("repository:%s:pull" % repo)
    qs.append("scope=" + urllib.request.quote(scope, safe=""))
    url = realm + ("&" if "?" in realm else "?") + "&".join(qs)
    try:
        with opener.open(url, timeout=10) as r:
            d = json.load(r)
        tok = d.get("token") or d.get("access_token")
    except Exception:
        tok = None
    _tokens[key] = tok
    return tok


_DOCKER_INFO = None
def _docker_info():
    """daemon.json is unreadable inside the release container; the Docker
    API still reports mirrors and proxy."""
    global _DOCKER_INFO
    if _DOCKER_INFO is None:
        try:
            out = subprocess.run(["docker", "info", "--format", "{{json .}}"],
                                 capture_output=True, text=True, timeout=10).stdout
            _DOCKER_INFO = json.loads(out)
        except Exception:
            _DOCKER_INFO = {}
    return _DOCKER_INFO

def _proxy_opener():
    env_proxy = __import__("os").environ.get("PANEL_PROXY") or __import__("os").environ.get("HTTPS_PROXY")
    if env_proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler(
            {"https": env_proxy, "http": env_proxy}))
    try:
        with open("/etc/docker/daemon.json") as f:
            proxies = json.load(f).get("proxies") or {}
        https = proxies.get("https-proxy") or proxies.get("httpsProxy")
        http = proxies.get("http-proxy") or proxies.get("httpProxy")
        if https or http:
            return urllib.request.build_opener(urllib.request.ProxyHandler(
                {"https": https or http, "http": http or https}))
    except Exception:
        pass
    info = _docker_info()
    https = info.get("HttpsProxy"); http = info.get("HttpProxy")
    if https or http:
        return urllib.request.build_opener(urllib.request.ProxyHandler(
            {"https": https or http, "http": http or https}))
    return None

_PROXY = _proxy_opener()
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def docker_hub_hosts():
    """Mirror hosts from daemon.json (direct hub is unreachable from some
    networks), then the real registry as last resort."""
    hosts = [h.strip() for h in __import__("os").environ.get("PANEL_REGISTRY_MIRRORS", "").split(",") if h.strip()]
    try:
        with open("/etc/docker/daemon.json") as f:
            for m in json.load(f).get("registry-mirrors") or []:
                h = re.sub(r"^https?://", "", m).strip("/")
                if h:
                    hosts.append(h)
    except Exception:
        pass
    for m in (_docker_info().get("RegistryConfig") or {}).get("Mirrors") or []:
        h = re.sub(r"^https?://", "", m).strip("/")
        if h and h not in hosts:
            hosts.append(h)
    hosts.append("registry-1.docker.io")
    return hosts


_MANIFEST_CACHE = {}

def remote_digests(registry, repo, tag, arch, osname, variant):
    key = (registry, repo, tag, arch, osname, variant)
    if key in _MANIFEST_CACHE:
        return _MANIFEST_CACHE[key]
    result = _remote_digests(registry, repo, tag, arch, osname, variant)
    _MANIFEST_CACHE[key] = result
    return result

def _remote_digests(registry, repo, tag, arch, osname, variant):
    """-> (set of acceptable digests, error). Index digest + platform
    manifest digest both count as 'current' (local RepoDigest may be
    either depending on how the image was pulled)."""
    if registry == "registry-1.docker.io":
        attempts = [(h, _DIRECT) for h in docker_hub_hosts()[:-1]]
        if _PROXY:
            attempts.append(("registry-1.docker.io", _PROXY))
        attempts.append(("registry-1.docker.io", _DIRECT))
    else:
        attempts = [(registry, _DIRECT)] + ([(registry, _PROXY)] if _PROXY else [])
    last_err = "no host"
    if registry == "registry-1.docker.io" and _PROXY:
        digests, err = _hub_api(repo, tag)
        if digests:
            return digests, None
        last_err = "hub.docker.com: %s" % err
    for host, opener in attempts:
        digests, err = _manifest(host, repo, tag, arch, osname, variant, opener)
        if digests:
            return digests, None
        last_err = "%s: %s" % (host, err)
        if err and err.startswith("HTTP 404"):
            break  # repo/tag really absent; mirrors won't invent it
    return set(), last_err


def _hub_api(repo, tag):
    name = repo if "/" in repo else "library/" + repo
    url = "https://hub.docker.com/v2/repositories/%s/tags/%s" % (name, tag)
    try:
        with _PROXY.open(url, timeout=10) as r:
            d = json.load(r)
    except Exception as e:
        return set(), type(e).__name__
    out = set()
    if d.get("digest"):
        out.add(d["digest"])
    for img in d.get("images") or []:
        if img.get("digest"):
            out.add(img["digest"])
    return out, None if out else "no digest"

def _manifest(registry, repo, tag, arch, osname, variant, opener):
    url = "https://%s/v2/%s/manifests/%s" % (registry, repo, tag)
    headers = {"Accept": ACCEPT}
    for attempt in (0, 1):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with opener.open(req, timeout=8) as r:
                digest = r.headers.get("Docker-Content-Digest")
                body = r.read()
                ctype = r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                tok = fetch_token(e.headers.get("WWW-Authenticate", ""), repo, opener)
                if tok:
                    headers["Authorization"] = "Bearer " + tok
                    continue
                return set(), "auth failed"
            return set(), "HTTP %d" % e.code
        except Exception as e:
            return set(), type(e).__name__
        out = set()
        if digest:
            out.add(digest)
        if "manifest.list" in ctype or "image.index" in ctype:
            try:
                idx = json.loads(body)
                cands = []
                for m in idx.get("manifests", []):
                    p = m.get("platform") or {}
                    if p.get("os") in (osname, None) and p.get("architecture") == arch:
                        # prefer exact variant match, keep others as fallback
                        score = 0 if (p.get("variant") or "") == (variant or "") else 1
                        cands.append((score, m.get("digest")))
                for _, d in sorted(cands):
                    if d:
                        out.add(d)
            except Exception:
                pass
        return out, None
    return set(), "auth loop"


def docker_json(args):
    out = subprocess.check_output(["docker"] + args, text=True, timeout=30)
    return json.loads(out)


def main():
    ids = subprocess.check_output(
        ["docker", "ps", "-aq"], text=True, timeout=20).split()
    if not ids:
        print("{}"); return
    containers = docker_json(["inspect"] + ids)
    image_ids = sorted({c["Image"] for c in containers})
    images = {im["Id"]: im for im in docker_json(["inspect"] + image_ids)}

    jobs = {}   # (registry, repo, tag, arch) -> result slot
    per_container = {}
    for c in containers:
        name = c["Name"].lstrip("/")
        ref = (c.get("Config") or {}).get("Image", "")
        im = images.get(c["Image"], {})
        local = [rd.split("@", 1)[1] for rd in (im.get("RepoDigests") or [])
                 if "@" in rd]
        entry = {"haveUpdate": None, "image": ref, "cid": c["Id"][:12],
                 "local": [d[7:19] for d in local], "remote": None, "note": ""}
        per_container[name] = entry
        if not local:
            entry["note"] = "local build / no RepoDigest"
            continue
        parsed = parse_ref(ref)
        if not parsed:
            entry["note"] = "digest-pinned"
            continue
        registry, repo, tag = parsed
        arch = im.get("Architecture") or "amd64"
        key = (registry, repo, tag, arch, im.get("Os") or "linux",
               im.get("Variant") or "")
        jobs.setdefault(key, []).append((name, set(local)))

    def check(key):
        registry, repo, tag, arch, osname, variant = key
        digests, err = remote_digests(registry, repo, tag, arch, osname, variant)
        return key, digests, err

    if jobs:
        with ThreadPoolExecutor(max_workers=12) as ex:
            for key, digests, err in ex.map(check, list(jobs)):
                for name, local in jobs[key]:
                    e = per_container[name]
                    if err or not digests:
                        e["note"] = "registry: " + (err or "no digest")
                    else:
                        e["remote"] = sorted(digests)[0][7:19]
                        e["haveUpdate"] = not bool(local & digests)
                        if e["haveUpdate"]:
                            e["note"] = "remote digest differs"
    print(json.dumps(per_container, ensure_ascii=False))


if __name__ == "__main__":
    main()
'''

_selfcheck_cache = {}   # host -> (ts, {name: {haveUpdate, note, ...}})
_selfcheck_loaded = False

def _selfcheck_file():
    base = os.path.dirname(globals().get("SETTINGS_FILE", "/data/settings.json")) or "."
    return os.path.join(base, "selfcheck-cache.json")

def _selfcheck_load():
    global _selfcheck_loaded
    if _selfcheck_loaded:
        return
    _selfcheck_loaded = True
    try:
        with open(_selfcheck_file()) as f:
            raw = json.load(f)
        for hid, (ts, data) in raw.items():
            _selfcheck_cache[hid] = (float(ts), data)
    except Exception:
        pass

def _selfcheck_save():
    try:
        path = _selfcheck_file()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({k: [v[0], v[1]] for k, v in _selfcheck_cache.items()}, f)
        os.replace(tmp, path)
    except Exception:
        pass
_selfcheck_running = set()
_selfcheck_lock = threading.Lock()
_selfcheck_last_try = {}   # host -> ts of last probe start (force throttle)

def get_selfcheck(host_id, force=False):
    _selfcheck_load()
    now = time.time()
    cached = _selfcheck_cache.get(host_id)
    if cached and now - cached[0] < 10800 and not force:
        return cached[1]
    with _selfcheck_lock:
        if host_id in _selfcheck_running:
            return cached[1] if cached else {}
        # Forced recheck (container recreated outside the panel) at most
        # once a minute per host, so a failing registry is not hammered
        # on every collect while the stale entry stays suppressed.
        if force and cached and now - cached[0] < 10800 \
                and now - _selfcheck_last_try.get(host_id, 0) < 60:
            return cached[1]
        _selfcheck_running.add(host_id)
        _selfcheck_last_try[host_id] = now
    def work():
        try:
            p = subprocess.run(["python3", "-"], input=SELFCHECK_PROBE,
                               capture_output=True, text=True, timeout=180)
            data = json.loads(p.stdout.strip() or "{}")
            if not isinstance(data, dict):
                data = {}
            # registry hiccup -> unknown; keep previous known verdict
            if cached:
                for name, old in cached[1].items():
                    new = data.get(name)
                    if new is not None and new.get("haveUpdate") is None \
                            and old.get("haveUpdate") is not None \
                            and new.get("local") == old.get("local"):
                        # keep verdict, but adopt current cid/image or the
                        # entry would read as stale on every collect
                        data[name] = dict(old, cid=new.get("cid"),
                                          image=new.get("image", old.get("image")))
        except Exception:
            data = cached[1] if cached else {}
        _selfcheck_cache[host_id] = (time.time(), data)
        _selfcheck_save()
        with _selfcheck_lock:
            _selfcheck_running.discard(host_id)
    threading.Thread(target=work, daemon=True).start()
    return cached[1] if cached else {}

def run(cmd, timeout=20):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr

def parse_json_lines(text):
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            try: out.append(json.loads(line))
            except json.JSONDecodeError: pass
    return out

# --- Container icons ---
ICON_ALIASES = {
    "embytwo": "emby", "fastemby": "emby", "embyserver": "emby",
    "clouddrive2": "clouddrive", "portainer-ce": "portainer",
    "openresty": "nginx", "frpc": "frp", "frps": "frp",
    "php-runtime": "php", "xiaoya": "alist", "xiaoya-tvbox": "alist",
    "xiaoyakeeper": "alist", "xiaoya-emd": "alist",
    "xiaoya-115cleaner": "alist", "xiaoya-glue": "alist",
    "alipan-tv-auth": "aliyun", "ncm-api": "music",
    "dockercopilot": "docker", "speedo-panel": "docker",
    "speedo-panel-test": "docker", "worker-host": "cloudflare",
    "worker-host-hgc": "cloudflare",
}
def _icon_slug(name, image):
    cands = []
    base = (image or "").split("@")[0]
    base = base.rsplit("/", 1)[-1].rsplit(":", 1)[0].lower()
    for raw in (base, (name or "").lower()):
        t = re.sub(r"[^a-z0-9-]", "-", raw).strip("-")
        if not t: continue
        variants = [t]
        if t.startswith("1panel-"): variants.append("1panel")
        for suf in ("-ce", "-server", "-api", "-app", "-web", "-latest", "-amd", "-amd64"):
            if t.endswith(suf): variants.append(t[:-len(suf)])
        if t.startswith("xiaoya"): variants.append("alist")
        for v in variants:
            cands.append(ICON_ALIASES.get(v, v))
    seen = []
    for c in cands:
        if c and c not in seen: seen.append(c)
    return seen[0] if seen else ""

def _label_icons():
    """name -> icon label value (URL or icon name); one inspect call."""
    fmt = ('{{.Name}}|{{index .Config.Labels "icon"}}|'
           '{{index .Config.Labels "dashboard.icon"}}|'
           '{{index .Config.Labels "homepage.icon"}}|'
           '{{index .Config.Labels "com.docker.desktop.extension.icon"}}')
    try:
        rc, out, _ = run(["sh", "-c",
            "docker inspect $(docker ps -aq) --format '" + fmt + "' 2>/dev/null"], 15)
        if rc != 0: return {}
        res = {}
        for line in out.splitlines():
            parts = line.split("|")
            if len(parts) != 5: continue
            val = next((x.strip() for x in parts[1:] if x.strip()), "")
            if val: res[parts[0].lstrip("/")] = val
        return res
    except Exception:
        return {}


import ipaddress, socket as _socket, urllib.request as _urlreq
def _icon_url_ok(url):
    try:
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        for info in _socket.getaddrinfo(u.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
                return False
        return True
    except Exception:
        return False
class _IconRedirect(_urlreq.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _icon_url_ok(newurl):
            raise ValueError("blocked redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _sniff_icon(data):
    """Bitmap type by magic bytes; SVG/XML and anything else -> '' (reject).
    Serving remote SVG from the panel origin would let its script run with
    panel privileges when an admin opens the icon URL directly."""
    if data[:8] == b"\x89PNG\r\n\x1a\n": return "image/png"
    if data[:3] == b"\xff\xd8\xff": return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"): return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP": return "image/webp"
    if data[:4] in (b"\x00\x00\x01\x00", b"\x00\x00\x02\x00"): return "image/x-icon"
    return ""

_icon_lock = threading.Lock()
def fetch_icon(slug="", url=""):
    """Fetch+cache an icon PNG; returns (bytes, ctype) or (None, '')."""
    if url:
        if not _icon_url_ok(url): return None, ""
        key = "url-" + hashlib.sha256(url.encode()).hexdigest()[:24]
        src = url
    else:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,60}", slug or ""): return None, ""
        key = slug
        src = f"https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/png/{slug}.png"
    base = os.path.join(os.path.dirname(os.environ.get("PANEL_SETTINGS", "/data/settings.json")) or ".", "icons")
    os.makedirs(base, exist_ok=True)
    path = os.path.join(base, key + ".png")
    miss = path + ".miss"
    if os.path.exists(path):
        with open(path, "rb") as f: data = f.read()
        ctype = _sniff_icon(data)
        if ctype: return data, ctype
        try: os.remove(path)
        except Exception: pass
        return None, ""
    if os.path.exists(miss) and time.time() - os.path.getmtime(miss) < 86400:
        return None, ""
    with _icon_lock:
        if os.path.exists(path):
            with open(path, "rb") as f: data = f.read()
            ctype = _sniff_icon(data)
            if ctype: return data, ctype
            try: os.remove(path)
            except Exception: pass
            return None, ""
        try:
            req = _urlreq.Request(src, headers={"User-Agent": "SpeedoPanel/1.0"})
            opener = _urlreq.build_opener(_IconRedirect)
            with opener.open(req, timeout=10) as r:
                data = r.read(2 * 1024 * 1024 + 1)
                ctype = r.headers.get_content_type()
            ctype = _sniff_icon(data)
            if len(data) > 2 * 1024 * 1024 or not ctype:
                raise ValueError("bad icon")
            tmp = path + ".tmp"
            with open(tmp, "wb") as f: f.write(data)
            os.replace(tmp, path)
            return data, ctype
        except Exception:
            try: open(miss, "w").close()
            except Exception: pass
            return None, ""


def collect(host_id):
    """Return (containers, error) for the local Docker host."""
    timeout = 20
    try:
        cmds = {
            # Explicit fields only: {{json .}} includes Size, which makes
            # the daemon stat every container's writable layer (33s on a
            # 59-container HDD NAS) and blows the timeout. Size is unused.
            "ps": ["docker", "ps", "-a", "--format",
                   '{"Names":{{json .Names}},"ID":{{json .ID}},"Image":{{json .Image}},'
                   '"State":{{json .State}},"Status":{{json .Status}},'
                   '"Ports":{{json .Ports}}}'],
            "stats": ["docker", "stats", "--no-stream", "--format", "{{json .}}"],
        }
        outs = {}
        def fetch(key):
            try: outs[key] = run(cmds[key], timeout)
            except Exception as e: outs[key] = (1, "", str(e))
        def fetch_stats():
            # Old Docker (e.g. 20.10 on Synology) has no precpu sample on
            # the first stats read, so CPUPerc approximates the average
            # since container start and reads far too high for a container
            # that was busy earlier. The daemon caches the first sample,
            # so a second read ~1s later yields a true interval value.
            # Works on cgroup v1/v2 alike, unlike reading cgroup files.
            fetch("stats")
            time.sleep(1)
            first = outs.get("stats")
            fetch("stats")
            if outs["stats"][0] != 0 and first and first[0] == 0:
                outs["stats"] = first
        label_icons = {}
        def fetch_labels():
            label_icons.update(_label_icons())
        ts = [threading.Thread(target=fetch, args=("ps",)),
              threading.Thread(target=fetch_stats),
              threading.Thread(target=fetch_labels)]
        for t in ts: t.start()
        for t in ts: t.join()
        rc, ps_out, ps_err = outs["ps"]
        if rc != 0:
            return [], (ps_err or "docker ps failed").strip()[-300:]
        stats = {}
        rc2, st_out, _ = outs["stats"]
        if rc2 == 0:
            for s in parse_json_lines(st_out):
                stats[s.get("Name", "")] = s
        selfcheck = get_selfcheck(host_id)
        _self_name, _self_id = self_container()
        rows = parse_json_lines(ps_out)
        # A container recreated outside the panel (manual pull + compose
        # up, panel self-upgrade) keeps the old cached verdict for up to
        # 3h, so its update badge sticks after updating. The cache entry
        # records the container id + image it was checked against; on
        # mismatch (or a pre-fix entry without cid) drop the verdict to
        # unknown at once and recheck in the background instead of
        # waiting out the TTL. Recheck failure stays unknown, never a
        # guessed update.
        def _stale(c):
            e = selfcheck.get(c.get("Names", ""))
            if not e:
                return False
            return e.get("cid") != c.get("ID", "") or e.get("image") != c.get("Image", "")
        if any(_stale(c) for c in rows):
            get_selfcheck(host_id, force=True)
        containers = []
        for c in rows:
            name = c.get("Names", "")
            s = stats.get(name, {})
            sc = {} if _stale(c) else (selfcheck.get(name) or {})
            containers.append({
                "name": name, "image": c.get("Image", ""),
                "isSelf": bool(_self_id) and c.get("ID", "") == _self_id,
                "state": c.get("State", ""), "status": c.get("Status", ""),
                "ports": c.get("Ports", ""),
                "cpu": s.get("CPUPerc", ""), "mem": s.get("MemUsage", ""),
                "memPerc": s.get("MemPerc", ""),
                "icon": label_icons.get(name) or _icon_slug(name, c.get("Image", "")),
                "haveUpdate": sc.get("haveUpdate") is True,
                "selfUpdate": sc.get("haveUpdate"),
                "selfNote": sc.get("note", ""),
            })
        def sort_key(c):
            pri = PRIORITY.index(c["name"]) if c["name"] in PRIORITY else 99
            return (0 if c["state"] == "running" else 1, pri, c["name"].lower())
        containers.sort(key=sort_key)
        return containers, None
    except Exception as e:
        return [], str(e)[-300:]

def get_hosts(force=False):
    with _lock:
        # Serve cache instantly; a background thread keeps it fresh.
        if not force and _cache["data"]:
            return _cache["data"]
    results = {"local": collect("local")}
    hosts = []
    for hid, name, meta in [("local", HOST_NAME, "")]:
        containers, err = results[hid]
        if err and not containers:
            # Query failed (e.g. slow NAS): keep the last known list
            # instead of zeroing it, but surface the error.
            with _lock:
                old = (_cache["data"] or {}).get("hosts") or []
            for oh in old:
                if oh.get("id") == hid and oh.get("containers"):
                    containers = oh["containers"]
                    break
        running = sum(1 for c in containers if c["state"] == "running")
        hosts.append({"id": hid, "name": name, "meta": meta,
                      "online": err is None, "error": err,
                      "total": len(containers), "running": running,
                      "containers": containers})
    data = {"hosts": hosts, "ts": int(time.time())}
    with _lock:
        _cache.update(ts=time.time(), data=data)
    return data

def do_action(host, container, action):
    if action not in ("start", "stop", "restart") or not NAME_RE.match(container):
        return False, "invalid request"
    if host != "local":
        return False, "unknown host"
    if action == "stop" and container == self_container()[0]:
        return False, "不能停止面板自身，停了就没法再启动了"
    cmd = ["docker", action, container]
    try:
        rc, out, err = run(cmd, timeout=60)
        with _lock: _cache["ts"] = 0
        return rc == 0, (out or err).strip()[-300:]
    except Exception as e:
        return False, str(e)[-300:]

DEFAULT_BLACKLIST = []
SETTINGS_FILE = os.environ.get("PANEL_SETTINGS", "/data/settings.json")
_settings_lock = threading.Lock()

def _read_settings_file():
    try:
        with open(SETTINGS_FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def _write_settings_file(data):
    with _settings_lock:
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, SETTINGS_FILE)

def get_settings():
    d = _read_settings_file()
    if isinstance(d.get("updateBlacklist"), list):
        return {"updateBlacklist": [str(x) for x in d["updateBlacklist"]]}
    return {"updateBlacklist": list(DEFAULT_BLACKLIST)}

def save_settings(d):
    bl = [str(x) for x in d.get("updateBlacklist", []) if NAME_RE.match(str(x))]
    data = _read_settings_file()
    data["updateBlacklist"] = sorted(set(bl))
    _write_settings_file(data)
    return {"updateBlacklist": data["updateBlacklist"]}

def _hash_pw(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200000).hex()

def ensure_auth():
    data = _read_settings_file()
    if isinstance(data.get("auth"), dict) and data["auth"].get("passwordHash"):
        return data["auth"]
    password = os.environ.get("PANEL_ADMIN_PASSWORD") or secrets.token_urlsafe(9)
    salt = secrets.token_hex(16)
    auth = {"username": os.environ.get("PANEL_ADMIN_USER", "admin"), "salt": salt, "passwordHash": _hash_pw(password, salt),
            "secret": secrets.token_hex(32)}
    data["auth"] = auth
    _write_settings_file(data)
    if not os.environ.get("PANEL_ADMIN_PASSWORD"):
        # Only a randomly generated password needs a plaintext hand-off file;
        # a password the user set themselves must not be copied to disk.
        init_file = os.path.join(os.path.dirname(SETTINGS_FILE) or ".", "initial-password.txt")
        with open(init_file, "w") as f:
            f.write(password)
        os.chmod(init_file, 0o600)
    return auth

def check_login(username, password):
    auth = ensure_auth()
    return (hmac.compare_digest(str(username), auth["username"]) and
            hmac.compare_digest(_hash_pw(str(password), auth["salt"]), auth["passwordHash"]))

def make_session():
    auth = ensure_auth()
    exp = str(int(time.time()) + 30 * 86400)
    sig = hmac.new(auth["secret"].encode(), f"{auth['username']}.{exp}".encode(),
                   hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"

def cookie_name(host_header):
    """Cookies are not port-scoped: two panels on one host would overwrite
    each other's session. Suffix the cookie name with the external port."""
    m = re.search(r":(\d+)$", (host_header or "").strip())
    return "speedo_session_" + (m.group(1) if m else "80")

def valid_session(cookie_header, host_header=""):
    try:
        auth = ensure_auth()
        m = re.search(cookie_name(host_header) + r"=([0-9]+\.[0-9a-f]+)", cookie_header or "")
        if not m:
            return False
        exp, sig = m.group(1).split(".", 1)
        if int(exp) < time.time():
            return False
        want = hmac.new(auth["secret"].encode(), f"{auth['username']}.{exp}".encode(),
                        hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, want)
    except Exception:
        return False

def change_account(current_password, new_username, new_password):
    auth = ensure_auth()
    if not hmac.compare_digest(_hash_pw(str(current_password), auth["salt"]), auth["passwordHash"]):
        return False, "当前密码不对"
    new_username = str(new_username or auth["username"]).strip()
    if not re.match(r"^[A-Za-z0-9_.-]{2,32}$", new_username):
        return False, "用户名只能是字母数字和 _ . -，2-32 位"
    if new_password and len(str(new_password)) < 8:
        return False, "新密码至少 8 位"
    data = _read_settings_file()
    auth["username"] = new_username
    if new_password:
        auth["salt"] = secrets.token_hex(16)
        auth["passwordHash"] = _hash_pw(str(new_password), auth["salt"])
    auth["secret"] = secrets.token_hex(32)
    data["auth"] = auth
    _write_settings_file(data)
    # The initial-password hand-off file is stale once the account changes.
    try:
        os.remove(os.path.join(os.path.dirname(SETTINGS_FILE) or ".", "initial-password.txt"))
    except OSError:
        pass
    return True, "账号已更新，请用新账号重新登录"


_login_fails = {}


# Home-screen icon (180x180 PNG, full-bleed; iOS rounds the corners itself)
APPLE_TOUCH_ICON = (
    "iVBORw0KGgoAAAANSUhEUgAAALQAAAC0CAIAAACyr5FlAAAWUklEQVR4nO2dW4wlxXnH/191n9vM7OwO7MJigncNWeK1jUkskkAc"
    "KSZEkYIS+ckSiniIlbeQPESKIkuJZAWkPODIElJAiRLkSJGMEwVBRBIJB1vYmFsMCyxG7Hq5GcOyLMvuzO7M7sw53fXlobr63ucy"
    "py8151RpWKq7qr76qup36qvurgvd/LNnwATlGABlPAAo4ym4GYnKesYVTtMlnyT3AjnlCK8ieUIObUPOJLqJ6DpMnPAU3xy32Fm9"
    "40GUupMkIzf52CUcXYps6DDdEsKn1G2bYEUK5xVjG0XL1S34v7sdFW2fMet9hrovdGDpfUajZIwoRXGo+WREfcaEXf5EugEAuZFm"
    "29TbSDJK1a3p5EkyatTNTUspQbQlo8TkjZEBzpoVS8ZoObUlb5KMrFmZUrQlo8TkDZOBpFmZUrQlo8TkzZMRNytTirZklJjcCDIA"
    "uLbPsGQUJXfTUiYWbckoMblBZCizEqvoiUVbMkpMbhYZyDMr44u2ZJSY3DgysmZlfNGWjBKTm0hGyqyML9qSUWJyQ8lAzKyML9qS"
    "UWJyc8lA9MnekmHJyHjEJKItGSUmN5kMaLNiybBk5Ho4/ihrybBkhM2ne46Roi0ZJSbfAWSAc8yKJaPq5DuADK0ViOOPspYMS4bu"
    "M5RHZCRaMqpIvvPIQDDmsGRYMpJkEFTPYcmwZGT6DDDA0aImS0YVyXceGarPUB4xZR6WjFklAwVmZdw8LBkzTAaYs2Zl3DwsGTNM"
    "BjFDm5Uw13HzsGTMMBlgVkJc22eUmnzHk0GaDIq9BBs3D0vGnJCBmFmxZFgyEmRAf1uxZFgyEmSE31YsGZaMdJ+hIrvj5GHJmB8y"
    "gsjBG9JIjwLRJZbQkrEjyAgaPbsFgyXDkqE7D3dIHpaMuSVDP8paMiZOPuNkBKI4PcHYEDK0oiOFj6cbT5ecitSYkAzeCWSEDyzE"
    "eetWmiaDHAIzPNWowX9xOfp/xWClVBJELsAEyRMUTRCB4TP8CIJYFrk3EzITwpkhCKpoSVgNJQPIrFtplgwCATjflwAua7ttGpen"
    "fJXAzCDQhserfekKWnSEHEOO6iouDhjArpZoETEreQTtocCTzV0FpGkm0KaP9T5cQtclKcepojHKWBkZ4MT21g2TIYj6PgP43SsW"
    "b79y8TO7OgtOKG1MR1q5SD4DZ/v+S2cHj723+eLZwaJLxPo3n1c0QRhIAuMLl7d+da97zZLTEWCmQDYF1V2cOwWeiFEAIML6gN9c"
    "5edPyTdWueuAdGONrJn6yQhu3nz0J4aQccnjPS3xt4f3/fpKF9W477xz6d7X1jsOCaRGABEZfZ8WHHz1UO+Gy1xmDCQzYozmYxE6"
    "GhJHEFqCPB/ff89/+ITfFhSwbBgZabPSuDXp+7zbFX9/w5WHd7V9DqqyLKfMPAF3HOz1HPqboxe6gnKtyUDSgoO7Di8cWnbOD5iQ"
    "PJ1gBBkj4viS+h4I+L2DTkfQQ8f9ljCOjOQb0qbJCG4w3fvZfYd3tT1mh+BQ0DuX8qdGgoLgSXz5mu5d1y+ue3AyIwYGgfmrh3qH"
    "lp21ATsEQUSg8XIZGZOUJkRY28RtnxS3H3Q2BxT8BowiI0BC/T4bfTYRoAsDeeu+3k17uh6zm3uQSEnOEZCMO69dOLjobHmgWNEE"
    "0abHn19p3bDinh+wS1rJ0A3rNmhUnPgDMITAeh+/fY3Yt4CBDzKNjMDDU00wTqTaFhn6gn7/yiUGBCokQ+XFQMfBbfvbGx4Lioqm"
    "qvGmvS5rlRIpyyNDJfAZSx3cuE9sedpymUQGgUnmLIccX8UyyGAMGHvbzuGldtrAV+NUDl+4vOWK8GGBiCEldrXENYvOQHJajVLJ"
    "iKRK/OJuctRzsklkAAwJbHuCMVACGYGll2gT9SZ+ap3KLbVI/ywoHHC0iDpOZHMDVw0ZAJip65IG0RQyVJ+hLrczwRgojQxE5arV"
    "+XlFY1bVWwcZqmZM6zNI9xn6w1tUwibIYNQOhsqYcopWizUB4hUIY8kA58wEq5kM5anVpsQUQ7oUHA8qciWSEcoxiwx1c4IJxsmC"
    "lUhGpvrqc7llHJVkRLQdT0Zo5jNnvM05GSOTKFcWGaFMY8hIvyFtmgw2zqzkuyrIyNWkaTIQSBZNkzG01qpzOX3G8Jcs80RGnlnJ"
    "VXEWyUBGjfjMndyYypVLBplLBgGQQycYJwtWJRnDGqYylyUjX41K+4xhVdRgn6FCszsYN0JGk5Yl1mdk1aiMjFC2YWSoPkNd5k8w"
    "ThasUjKaMyuEYLafushp4yrJQNDYSTkGkQGotbKNk9GMWQlHoLnvviomA2aTwcCIjfHrI6OB/qOgz0hqUikZeWbFCDIQZFe8Mf5M"
    "kxGpkdBNPT/EvzfluvL6DHXBJpERdqJctDF+zWTUblYo/CeuEvMY+pRLRkyuGWTE8xUmkMGArJcPT+boxiA58iVpqWSEi6wMJAM5"
    "G+PXSwYzWoLObMm3NjwGeFjDlONUDq+f8/tSaRBUiAO6sIXTF6UritQomQyH8O4aPAlhJBkAJ3cwbsCaEAF9n584tUl1mRcGvn9y"
    "0BFgGelGBE/ipTO+S5QHR8lkELDl4+hptISJZBDUHNJGyQAgJZZc8d8nL31wyXconKNVifMYDuHJk4OjZ/wFN7E0khldBy+clic3"
    "ZK+VUqNkMjyJXR28dArvrKIjINk4MmJzSFUJmyBDDThcQWt9/torqxc8dkgvoS7VSYYn4RKOrfr3vLjZcUTQPYQDDoYj6OIA33p9"
    "sDFA14GfXZ6fdROSwQxPYrmDn36Mf3sNbdKtax4ZFB0dmi1tLWSoVFJiyaUjZwd/9uNzH29JV69LlVzOHwBBcAWOnvXveurihT5a"
    "amCR1E1KdB28fZ7vPzo43+flNikTU/gnh4YGcZQnaOu2gz1dHPsY97+AzT5ckTTzJpEBgG557o1myQg9DnDB46t7zh8eWLhtf3d/"
    "T/dqUzuf8dZ5+V8/Gzz8Vn/go+2oRe75ugnC5gArXbr1F9wb99JlHXJjj3SRm7DPUIOMUxv48ft46l1IiZYAS1PJYFAER1hBaIYM"
    "6N9336OLvtzbca5bchcc4iBBbnLtoXw1whHu2U1++4K80OflliACF5OhPGqh/ZaH5TauWhQdEVt1PbJo4NwyCqLzmzi1gUt9LLog"
    "AowlI4yj4WieDJWKAEEY+LQlWfJEydNyQjVcoo6AQ+THBQ7VjRhE8CUNfMigygrUCG+mKiEZk5kcgRbBIUhp7jgjHuomK6thMlS4"
    "L8khLLpUChkqlWSK1qqMoRsDzERAxx2PjHF0YzDvGDIoZ4Jxsk5rJiP0MGKd/0RkgGjqTcDiHjWcnKJoZn03GZ8MRG9ITSJje7Wv"
    "/GSkbjuRDCo2K7VVX35yAgXjSdLJSafK9yCwJqTlkM6dAPUwObluAnotKxP0YyeEjjBcN61GkDGB9HP1jiADBWZl2qadJrkAGLQl"
    "2ZPK6sc212Iu8CgyWMvhWO5q/Su5Auqhg8fTTRBY0oaHgVQGbtKi5fQZAug46Dk6ndlkINowzhgyLnlwiK9dcq9dcnqukMzE+qVY"
    "9ItUPgJz8Bwb6z+CiyAyBNG5LX5zTb6/zi5RW6if7wgy1vvUEvjlfXTjPrHUUrlqbaG7tPATPzK66dyjXBgfruOVUzhxBm2BngPf"
    "bDIocZb91E07PRkXPdyw4t5+defAottxko2RdsNDEzGZsTHg18/Jx972Ptjgnkv6ITlHN4ewtkm3flL88eecG/ZSkdC0DiNuBq7v"
    "49l38Q/P440zvNyGL80lAwDd8vTb6joqWENkrA/wpf3tO6/tAdj0Y9/NpyNDxRGEBZfW+vL+o95ba7zg6v4jQ8bZS3TnYfG1X3OV"
    "7GiUML0jKOAvbOHPH+NXTmJ3R/NhGhkMSsLRcJ/xxSvaf3Rdb9OH5NhWgulWSf4uh7UZpSL4jI6DTQ/3vTx4b53bsZ19oj5ji75y"
    "SPz1za5kMFDFjjK+hCOwvoU/fYR/+hF6bjCmMYgMHUeAGyaDgL5PV3bFVw50+zLYBjomOe4mJCPpHMKWj6U27rjeFUiTQcDmgK7d"
    "TX9xk6t2Hq1oryFHBBuC/dXvkINkc5pEBqKvsmlEUA8ZYBCoL/nmfa1dLTGQsRWr05ORieMQLg7wqWXx6RWx5UPEdBOgix6+fJ3o"
    "upBc7e5kDsGXOLQXNx/ARh8OTCSDEJ7xBjRCBkCS0RX4zJ7WQMbavwIywggO4bOXCylj95gkY6mFL35CMOrYtw4AA7/5KfJ9EEwk"
    "A4l1K2iADAJ8iSXXWWkLnzm26WLclUkGGJKxf4Gc8G0qEwGexEqHrlrUb9IqdkQg4OBlaAv9HsUwMij2+rwBMkJPoikrJiOIousl"
    "rhsPF1+Bk5mmMoYMBniSLRgqf7leExl5qfR7tnpdkL1xZASh8X1I54yMlG6hPjU7E8lgbVaMICPbeFX3GToJj0xerTOWDGCcLRhm"
    "lYx08oa6DQTNA6PIiB5l55OMfN1qd8mmMoIMBDezZqURMgp+tVWTwXm61etMJEOHZrYbaIqMIDTWPDX0Gencm3BsKBmEoi0Yap4S"
    "xki/lazbmjRmVnJa1wwy4malOTIQNXcs4bDKHBpnu31GI2QEEOgp0SaRQTlbMDQ1jVQXoy4yskoiA2ktjoNXs6aRgeBR1oD52bE4"
    "Ra56MhroPMwlQ5kVM8gY4comI5TZJBlaDyPJyDUraKLPGP9VVUGEicmICxz1RF2lM5YMlHPG29QrkYbXXkx4QYRJyaDw/Ky0SjV3"
    "H6zbxkAySJuVbIvWSAYnZhwlXVV9RjAFkBMqCapqamChGgKU7DzMIQPJl2ANkUHY9LDhZc8nr4oMQVjdIpncwVitVTm3WSywVKcm"
    "lJw5j2gmmGFkIO8wnvrIUKo4oI0Bv3HebyW28atsnAEw49jH4Tq2wJq4gs5t4sgpAEjMIKzSvfAmmA0lgzKH8dRNhkriCHr+Q9+P"
    "5pBWRYZktB18dBGvnuauC46ZFWa0BP7zeLHY8pxkOALn1vGjY7zYhjSSDETmvikyGGqC8Ztr8nvve7va5EsdsQIyiOAKPHocGwM4"
    "yXUrkrHk4shJ/PtrcAQ8OSyTaZzkoIN84Lt8fgOuGh2bRwYh5+hQ1EmGri/qOHj4Ta8j6LZrWut99uIz0RNu+9ak7cAV+NdX8X8f"
    "8GKLZMysACCGBJZauPdp9Fz8wS8BgC/LnImumHAEQLjvf/i7L/NyV+/lYhoZzED66FDUT4aSSUBb4KET3loft17tLLdIph8s47nk"
    "1v2wESgDH13Eo8cLyQg8QNfBPU/io3Xc8XkstIqz24YjAPhwDQ9+jx9/mZd7ppIBHXrLEx8oX7yyaiYjUAXEjEserligGy93rtst"
    "ek64vojAFGSTC0EBGWr93OoWHf8Yr57m9T4WhpARq76NLRzYg986iF/5BJba0OUM5UJpE9ZjyhGrUG0hGQA+WsORt/HscV7bwJLq"
    "M4y0JsFOFQEczZMRyRFEAx9bPjtENK5KI3TzmcDoOnDEWGSA4RI2PWz2WW2Kmv/7zm2z6Can2kZKMGOxBdeB9E3tMzg+h9QQMnRM"
    "KeESWi0B1vtfTKRG3k2Vu+RxySDAl+gI7nX1o2a2QkdUd+KLWugRDCkNtiacSFvRBOPJyQhlKuW13qmXmNvTjfN0G0KG0oABn7WB"
    "YFXnII5w4aJQMKS+TIb6DILp1iS8WcUE4ynIGC28HN1GkjGsHkfUsolzurZBBlD+BGNLhr7c4WRQYguG8mpf+S0ZO5oMJM2KJcOS"
    "kQiNbRhnyRhSj/NGBgMoZ4KxJUNfzgYZupKTZ7xZMiwZMTWmnGBsydCXM0cG5FQTjC0Z+nIWySCkzcrEta/8lozZIwPJdSsT177y"
    "WzJmkgxgOxOMLRn6cqbJIJ54grElQ1/OOhmYcIKxJUNfzgEZlHMYjyXDkqHzzZqVYbWv/JaMGScDQb7jTDAumQyaLnmRbhT7N3HJ"
    "WjTrUO2JqqwoVKnFkcB4aLCyYfbI0BMcR+5gXDIZPoOjc18BDo/oip3VhQKZQ8hIFTtRoTx2Y2SrmynWZwShDAJYwhF6xsNskQEN"
    "fbhuZUTtl0KGZOxuE0HNpQt/5CPlDNUtaoxEDcZ/BFxkEYbWctRnZOqX1QzkPrb6EHm571wySJNBQycYl29NBpL2L4j7vtQiZJdN"
    "l+MoaNYQvcmz4VBQflp16OCH5/gv/4WJEZ30MFtkoHiCcfkjUAb1HBw5Lb99zPuTG8NTKXequ/txXtvAYid9/PjMkIGCHYyrejaR"
    "jN1t/ONR+eTPJQC1LNa4Px7250kA+Kfv8nPH9MKkWSSDGMTD161U8dQK6rm45znv+pXWVUuUONHNEFesjy/hCjxzjL/zQ15Z1AuT"
    "Zo6MwGUmGFf+PoMZbYGzl/D1Z3x1KmeUodlOMoTAqVV88xHuuFFXM2NkqD5DeQrWrVT5psuXtNyhZ0/yAy9JQfXtlDKNU4usWOIb"
    "D8vVdbQdsJxNMuLZ5a1bqf4dqCex0sGDr8of/JzVUZqGO9VtfOsJfuEEdnUh/dknAzkb49f1dpxBXQd3P+OfXIcgffCzkU4dE/zM"
    "6/ztJ3nPAvw5IIMYpJ9WwjFYfd9NosHHj6TJg49oqPEod1rJ9ptRMqBDYxvj1/5FzWda7tCz7/MDR9jMwYcaakjGN/5Drl5AxwHL"
    "GSeDYmmjCcY1k6E8no+VLh48yj94FwYOPoKhxv/yiyewqxdsCznbZMRDg0dZ3XoNfIVnUFfg7qelaYOPcKjxkBpqePNFBtS6lUb6"
    "jDAVS7RdnL2Er/+QzRl8BEONc/jmI2pTyvkigxgUvZ/kJmfu+JKW2/Ts+3jgRQiCLyG50T8ZvCz/u4fl6gW0nbDq54KMsNUyH8Aa"
    "mtPlMVa69ODL+Nw+3HogrVTdjgDgnx/nF05AvSafHzLiofQbj5yPKqXR2X4EDHzsbuPTl8eKjRjOjGhf2fBOIjR2M3knUa3xCs2G"
    "MgBIiZ+8wzR/1iQWyrrnCBtvm007LRlgMNAWWN/CU+9CBJtrpaojfxe2YdUd3eRExeXFiUsgoNeaazIQMysNk6F0ZYZDWG7ltgEP"
    "q8cRtczpJimq5Zgo/fVkHslQcmITjLfZtKWRAa2f2iiedTmZofb2U6qzxgjao24WhoJZt25eKKLQZL5zSwZ0dpl1K42SUdAG0/UZ"
    "87aqoIw+Q0XTb0gtGal8554McHxPsMma1pIx42QgZ93KWE1ryZhxMlRoaFbGb1pLxoyTEbZpbILxWE1ryZhxMqLsctatDGtaS8Yc"
    "kQEkjnS1ZFgyEtGyZiW3aS0Z80WGuhkbkFoyLBk6mgoduQWDJWO+yIiHhjv75DatJWN+yQDnLGqyZFgyAk+1Z7xZMnYoGSq0wjPe"
    "LBk7lAzo0OwWDJaMuSYjrkwlZ7xZMmaADDCXf8abJWM2yACXfcabJWM2yFBxwtnnlgxLRqQzIjgsGZaMVL4AcUlnvFkyZooMDkJL"
    "OOPNkjGTZACJbysTkaGDkvmFd3TGCTLSkZPFzohKkJGTkSzMd+eSERYtjJyuosLQaKyQrpPRLcUJUTqaG/QZYdtjHDJmuM/I03lc"
    "MvS6uu2SYU6fkTQrE5CR4C6eMRIZJ2o5HTn7g0iI2n6fkUi7nT5j22SM3Rg7oc9Qof8P/zueoaLNYFYAAAAASUVORK5CYII=")

LOGIN_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Speedo Panel 登录</title>
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="apple-mobile-web-app-title" content="Speedo Panel">
<meta name="theme-color" content="#0f1420"><style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;min-height:100dvh;display:grid;place-items:center;overflow:hidden;color:#eef2fb;
font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
.bg{position:fixed;inset:-6%;opacity:0;transition:opacity 2.2s ease;animation:drift 26s ease-in-out infinite alternate}
.bg.on{opacity:1}
.bg1{background:radial-gradient(60% 50% at 20% 15%,#0ea5a4 0,transparent 60%),radial-gradient(55% 45% at 85% 20%,#2563eb 0,transparent 60%),radial-gradient(70% 60% at 50% 95%,#7c3aed 0,transparent 65%),linear-gradient(160deg,#071224,#0b1b33 55%,#12082b)}
.bg2{background:radial-gradient(55% 45% at 80% 10%,#f59e0b 0,transparent 58%),radial-gradient(60% 50% at 15% 30%,#db2777 0,transparent 60%),radial-gradient(70% 60% at 55% 100%,#4338ca 0,transparent 65%),linear-gradient(155deg,#160a24,#2b1030 55%,#0a1230)}
.bg3{background:radial-gradient(55% 45% at 25% 10%,#22c55e 0,transparent 58%),radial-gradient(60% 50% at 85% 35%,#0891b2 0,transparent 60%),radial-gradient(70% 60% at 45% 100%,#1d4ed8 0,transparent 65%),linear-gradient(165deg,#04181c,#07293a 55%,#081a3d)}
.bg4{background:radial-gradient(55% 45% at 75% 15%,#e11d48 0,transparent 58%),radial-gradient(60% 50% at 15% 25%,#f97316 0,transparent 60%),radial-gradient(70% 60% at 50% 100%,#6d28d9 0,transparent 65%),linear-gradient(150deg,#1c0a18,#2a1033 55%,#0d0a2e)}
@keyframes drift{from{transform:scale(1) translate(0,0)}to{transform:scale(1.08) translate(-1.5%,1.5%)}}
.orb{position:fixed;border-radius:50%;filter:blur(2px);opacity:.5;animation:float 11s ease-in-out infinite alternate;pointer-events:none}
@keyframes float{from{transform:translateY(0)}to{transform:translateY(-34px)}}
.box{position:relative;width:min(360px,90vw);padding:34px 30px 28px;border-radius:26px;
background:rgba(13,20,36,.58);border:1px solid rgba(255,255,255,.16);
box-shadow:0 24px 70px rgba(0,0,0,.5),inset 0 1px 0 rgba(255,255,255,.14);
backdrop-filter:blur(18px) saturate(1.4);-webkit-backdrop-filter:blur(18px) saturate(1.4)}
.brand{display:flex;align-items:center;gap:13px;margin-bottom:4px}
h1{margin:0;font-size:25px;letter-spacing:.3px}
.sub{color:#aeb9cf;font-size:13px;margin:2px 0 22px 53px}
label{display:block;font-size:12px;color:#9fb0ca;margin:0 0 6px 2px}
input{width:100%;background:rgba(8,13,25,.55);border:1px solid rgba(255,255,255,.14);color:#eef2fb;
border-radius:13px;padding:13px 14px;font-size:16px;margin-bottom:14px;outline:none;transition:.2s}
input::placeholder{color:#71809c}
input:-webkit-autofill,input:-webkit-autofill:hover,input:-webkit-autofill:focus,input:-webkit-autofill:active{-webkit-box-shadow:0 0 0 60px #101a2e inset!important;-webkit-text-fill-color:#eef2fb!important;caret-color:#eef2fb;transition:background-color 9999s ease-in-out 0s}
input:focus{border-color:#38bdf8;box-shadow:0 0 0 3px rgba(56,189,248,.22);background:rgba(8,13,25,.75)}
button.go{width:100%;border:0;border-radius:13px;padding:14px;font-size:15px;font-weight:700;color:#fff;cursor:pointer;
background:linear-gradient(135deg,#06b6d4,#3b82f6 55%,#8b5cf6);box-shadow:0 10px 26px rgba(59,130,246,.4);transition:.2s}
button.go:hover{filter:brightness(1.1);transform:translateY(-1px)}
button.go:active{transform:translateY(0)}
.err{color:#fda4af;font-size:13px;min-height:18px;margin-bottom:6px}
.pwrow{position:relative}.pwrow input{padding-right:46px}.pwrow button{z-index:2;position:absolute;right:6px;top:50%;transform:translateY(-58%);border:0;background:transparent;color:#8fa3c4;cursor:pointer;padding:8px;display:grid;place-items:center}.pwrow button:hover{color:#eef2fb}
.dots{display:flex;gap:7px;justify-content:center;margin-top:20px}
.dots i{width:7px;height:7px;border-radius:50%;background:rgba(255,255,255,.3);transition:.4s;cursor:pointer}
.dots i.on{background:#fff;width:20px;border-radius:4px}
@media(max-width:760px){body{place-items:center;padding-bottom:6dvh}}
.foot{position:fixed;bottom:18px;left:0;right:0;text-align:center;color:rgba(255,255,255,.55);font-size:12px}
</style></head><body>
<div class="bg bg1 on"></div><div class="bg bg2"></div><div class="bg bg3"></div><div class="bg bg4"></div>
<div class="orb" style="width:90px;height:90px;left:8%;top:16%;background:radial-gradient(circle at 35% 35%,rgba(255,255,255,.7),rgba(56,189,248,.15) 70%)"></div>
<div class="orb" style="width:52px;height:52px;right:12%;top:24%;background:radial-gradient(circle at 35% 35%,rgba(255,255,255,.65),rgba(167,139,250,.15) 70%);animation-delay:-4s"></div>
<div class="orb" style="width:64px;height:64px;right:20%;bottom:14%;background:radial-gradient(circle at 35% 35%,rgba(255,255,255,.6),rgba(45,212,191,.15) 70%);animation-delay:-7s"></div>
<div class="box">
<div class="brand"><svg width="40" height="40" viewBox="0 0 48 48" aria-hidden="true"><defs><linearGradient id="lg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#38e1c6"/><stop offset=".55" stop-color="#3aa0ff"/><stop offset="1" stop-color="#7b2ff7"/></linearGradient></defs><rect x="2" y="2" width="44" height="44" rx="12" fill="url(#lg)"/><g fill="#fff"><rect x="12" y="12" width="10" height="8" rx="2"/><rect x="24" y="12" width="10" height="8" rx="2" opacity=".7"/><rect x="12" y="22" width="10" height="8" rx="2" opacity=".7"/><rect x="24" y="22" width="10" height="8" rx="2"/></g><path d="M10 36h18l-3 4H13z" fill="#fff"/><path d="M30 36h8l-3 4h-5z" fill="#fff" opacity=".55"/></svg><h1>Speedo Panel</h1></div>
<div class="sub">容器管理面板 · 请登录</div>
<div class="err" id="err"></div>
<label>用户名</label><input id="u" placeholder="用户名" autocomplete="username">
<label>密码</label><div class="pwrow"><input id="p" type="password" placeholder="密码" autocomplete="current-password"><button type="button" id="eye" aria-label="显示密码" title="显示密码"><svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0"/><circle cx="12" cy="12" r="3"/></svg></button></div>
<button class="go" onclick="login()">登 录</button>
<div class="dots" id="dots"></div>
</div>
<div class="foot">Speedo Panel v__PANEL_VERSION__ · 作者 Speedo</div>
<script>
const bgs=[...document.querySelectorAll('.bg')],dotsEl=document.getElementById('dots');
let cur=0,timer;
bgs.forEach((_,i)=>{const d=document.createElement('i');if(i===0)d.className='on';
  d.onclick=()=>{show(i);restart()};dotsEl.appendChild(d)});
const dots=[...dotsEl.children];
function show(i){bgs[cur].classList.remove('on');dots[cur].classList.remove('on');
  cur=i;bgs[cur].classList.add('on');dots[cur].classList.add('on')}
function restart(){clearInterval(timer);timer=setInterval(()=>show((cur+1)%bgs.length),7000)}
restart();
async function login(){
  const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({username:u.value,password:p.value})});
  const d=await r.json();
  if(d.ok)location.reload();else{err.textContent=d.msg||'登录失败';}
}
eye.onclick=()=>{const show=p.type==='password';p.type=show?'text':'password';
  eye.innerHTML=show?'<svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49"/><path d="M14.084 14.158a3 3 0 0 1-4.242-4.242"/><path d="M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143"/><path d="m2 2 20 20"/></svg>':'<svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0"/><circle cx="12" cy="12" r="3"/></svg>';eye.title=show?'隐藏密码':'显示密码';eye.setAttribute('aria-label',eye.title);p.focus()};
p.addEventListener('keydown',e=>{if(e.key==='Enter')login()});
u.addEventListener('keydown',e=>{if(e.key==='Enter')p.focus()});
</script></body></html>"""

# --- Panel self-update -------------------------------------------------
# Updating the panel container from inside itself cannot work in-process:
# the updater stops its own container and nothing recreates it. Instead
# the panel pulls the new image first (old panel untouched on failure),
# then launches a short-lived helper container (same image, docker.sock
# mounted) which stops/renames the old panel, recreates it with the
# original inspect parameters, health-checks it, and rolls back on
# failure. Only the panel's own container can take this path.
_self_cache = {"ts": 0, "name": None, "id": ""}
def self_container():
    """(name, short_id) of the container this process runs in, or (None, '').
    Host installs (systemd) have no own container -> (None, '')."""
    now = time.time()
    if now - _self_cache["ts"] < 300:
        return _self_cache["name"], _self_cache["id"]
    name, cid = None, ""
    try:
        in_docker = os.path.exists("/.dockerenv")
        cand = ""
        try:
            for line in open("/proc/self/cgroup"):
                m = re.search(r"([0-9a-f]{64})", line)
                if m:
                    cand = m.group(1)[:12]; in_docker = True; break
        except Exception:
            pass
        if not cand:
            import socket as _sock
            hn = os.environ.get("HOSTNAME") or _sock.gethostname()
            if re.fullmatch(r"[0-9a-f]{12}", hn or ""):
                cand = hn
        if in_docker and cand:
            rc, out, _ = run(["docker", "inspect", cand, "--format",
                              "{{.Id}}|{{.Name}}"], 15)
            if rc == 0 and "|" in out:
                full, nm = out.strip().split("|", 1)
                if full.startswith(cand):
                    name, cid = nm.lstrip("/"), cand
        if in_docker and not name:
            # Stale hostname (container recreated by an older panel that
            # carried the old default hostname over): find ourselves by
            # the data-dir bind mount source from mountinfo.
            data_dst = os.path.dirname(SETTINGS_FILE) or "/data"
            src = ""
            try:
                for line in open("/proc/self/mountinfo"):
                    parts = line.split(" - ")
                    if len(parts) == 2 and parts[0].split()[4] == data_dst:
                        src = parts[0].split()[3]  # bind source (root field)
                        break
            except Exception:
                pass
            if src:
                rc, out, _ = run(["sh", "-c",
                                  "docker inspect $(docker ps -q) 2>/dev/null"], 30)
                if rc == 0:
                    for c in json.loads(out or "[]"):
                        for m in c.get("Mounts") or []:
                            if m.get("Destination") == data_dst and m.get("Source") == src:
                                name = (c.get("Name") or "").lstrip("/")
                                cid = (c.get("Id") or "")[:12]
                                break
                        if name:
                            break
    except Exception:
        name, cid = None, ""
    _self_cache.update(ts=now, name=name, id=cid)
    return name, cid

SELF_UPDATE_HELPER = r"""
import http.client, json, os, socket, sys, time, urllib.parse, urllib.request

name, ref, data_dir = sys.argv[1], sys.argv[2], sys.argv[3]
q = urllib.parse.quote(name, safe="")

class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(120)
        self.sock.connect("/var/run/docker.sock")

def api(method, path, body=None, timeout=120):
    conn = UnixHTTP("localhost", timeout=timeout)
    data = json.dumps(body).encode() if body is not None else None
    conn.request(method, path, body=data,
                 headers={"Content-Type": "application/json"} if data else {})
    resp = conn.getresponse(); raw = resp.read(); conn.close()
    return resp.status, raw

def api_json(method, path, body=None):
    status, raw = api(method, path, body)
    try:
        return status, json.loads(raw or b"{}")
    except Exception:
        return status, {}

def record(ok, msg):
    # Leave a trace in the panel data dir: result file for the frontend
    # plus an operation-record line the new panel will show.
    if not data_dir:
        return
    try:
        rec = {"ok": ok, "msg": msg, "ts": int(time.time()), "container": name}
        tmp = os.path.join(data_dir, "self-update-result.json.tmp")
        with open(tmp, "w") as f:
            json.dump(rec, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(data_dir, "self-update-result.json"))
        line = {"time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "action": "面板自更新", "target": name,
                "ok": ok, "msg": "" if ok else msg[:200]}
        with open(os.path.join(data_dir, "events.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except Exception:
        pass

def main():
    status, old = api_json("GET", f"/containers/{q}/json")
    if status != 200:
        record(False, "找不到面板容器"); return
    config = dict(old.get("Config") or {})
    config.pop("OnBuild", None)
    if config.get("Hostname") == (old.get("Id") or "")[:12]:
        config.pop("Hostname", None)  # default hostname = old container id
    config["Image"] = ref
    host_config = dict(old.get("HostConfig") or {})
    for k in ("ContainerIDFile", "MaskedPaths", "ReadonlyPaths"):
        host_config.pop(k, None)
    body = dict(config); body["HostConfig"] = host_config
    net_mode = host_config.get("NetworkMode") or ""
    if not (net_mode in ("host", "none") or net_mode.startswith("container:")):
        endpoints = {}; old_id = (old.get("Id") or "")[:12]
        for net_name, ep in ((old.get("NetworkSettings") or {}).get("Networks") or {}).items():
            aliases = [a for a in (ep.get("Aliases") or []) if a != old_id]
            entry = {}
            if aliases: entry["Aliases"] = aliases
            ipam = ep.get("IPAMConfig") or {}
            if ipam.get("IPv4Address") or ipam.get("IPv6Address"):
                entry["IPAMConfig"] = {k: v for k, v in ipam.items() if v}
            endpoints[net_name] = entry
        if endpoints:
            body["NetworkingConfig"] = {"EndpointsConfig": endpoints}
    panel_port = 18088
    for e in config.get("Env") or []:
        if e.startswith("PANEL_PORT="):
            try: panel_port = int(e.split("=", 1)[1])
            except Exception: pass
    bak = name + "-speedo-bak"
    api("DELETE", f"/containers/{urllib.parse.quote(bak, safe='')}?force=1")
    api("POST", f"/containers/{q}/stop?t=20", timeout=60)
    status, _ = api("POST", f"/containers/{q}/rename?name=" + urllib.parse.quote(bak, safe=""))
    if status not in (200, 204):
        api("POST", f"/containers/{q}/start")
        record(False, "重命名旧面板容器失败，已恢复旧版"); return
    def rollback(msg):
        api("DELETE", f"/containers/{q}?force=1")
        api("POST", f"/containers/{urllib.parse.quote(bak, safe='')}/rename?name=" + q)
        api("POST", f"/containers/{q}/start")
        record(False, msg + "，已回滚旧版")
    status, created = api_json("POST", f"/containers/create?name={q}", body)
    if status not in (200, 201):
        rollback("创建新面板容器失败：" + str(created.get("message") or status)[:160]); return
    status, _ = api("POST", f"/containers/{q}/start")
    if status not in (200, 204, 304):
        rollback("启动新面板容器失败"); return
    # Health: running + /health answers (container IP, or 127.0.0.1 when
    # the panel uses host networking and this helper joined it too).
    deadline = time.time() + 120
    while time.time() < deadline:
        time.sleep(2)
        status, new = api_json("GET", f"/containers/{q}/json")
        state = new.get("State") or {}
        if (new.get("RestartCount") or 0) >= 2 or state.get("Status") == "restarting":
            rollback("新面板启动后反复退出"); return
        if not state.get("Running"):
            if state.get("Status") == "exited":
                rollback("新面板启动后退出（exit " + str(state.get("ExitCode")) + "）"); return
            continue
        ips = []
        if net_mode == "host":
            ips = ["127.0.0.1"]
        else:
            for ep in ((new.get("NetworkSettings") or {}).get("Networks") or {}).values():
                if ep.get("IPAddress"): ips.append(ep["IPAddress"])
        for ip in ips:
            try:
                with urllib.request.urlopen(f"http://{ip}:{panel_port}/health", timeout=3) as r:
                    if r.status == 200:
                        api("DELETE", f"/containers/{urllib.parse.quote(bak, safe='')}?force=1")
                        record(True, "updated"); return
            except Exception:
                pass
    rollback("新面板健康检查超时")

try:
    main()
except Exception as e:
    record(False, "自更新辅助容器异常：" + str(e)[:160])
"""

def _image_id(ref):
    rc, out, _ = run(["docker", "image", "inspect", ref, "--format", "{{.Id}}"], 30)
    return out.strip() if rc == 0 else ""

def _run_probe_streaming(mode, container, key, cmd=None):
    """Run OWN_UPDATE_PROBE, streaming progress into the update job.
    Returns (ok, msg)."""
    p = subprocess.Popen(cmd or ["python3", "-", mode, container],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True)
    p.stdin.write(OWN_UPDATE_PROBE); p.stdin.close()
    ok, msg = False, ""
    deadline = time.time() + 1200
    for line in p.stdout:
        if time.time() > deadline:
            p.kill(); return False, "更新超时"
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("progress"):
            job = _update_jobs.get(key)
            if job and job["state"] == "running":
                job["progress"] = str(d["progress"])[:80]
        elif "ok" in d:
            ok, msg = bool(d.get("ok")), str(d.get("msg") or "")[:200]
    p.wait()
    return ok, msg

def _self_update(container, key):
    """Pull, then hand over to a helper container. Runs in a thread;
    this process is expected to be stopped by the helper on success."""
    job = _update_jobs[key]
    try:
        rc, out, _ = run(["docker", "inspect", container], 30)
        if rc != 0:
            raise RuntimeError("找不到面板容器")
        old = json.loads(out)[0]
        ref = (old.get("Config") or {}).get("Image") or ""
        if not ref or ref.startswith("sha256:") or "@" in ref:
            raise RuntimeError("面板镜像是本地构建或 digest 固定，无法自更新，请手动更新")
        before = _image_id(ref)
        ok, msg = _run_probe_streaming("pull", container, key)
        if not ok:
            job.update(state="failed", msg=msg or "拉取镜像失败", ts=time.time())
            return
        after = _image_id(ref)
        if before and after and before == after:
            job.update(state="done", msg="已是最新镜像", ts=time.time())
            return
        # Data dir source (for the helper to leave a result + event).
        data_src, data_dst = "", os.path.dirname(SETTINGS_FILE) or "/data"
        for m in old.get("Mounts") or []:
            if m.get("Destination") == data_dst and m.get("Source"):
                data_src = m["Source"]; break
        net_mode = (old.get("HostConfig") or {}).get("NetworkMode") or ""
        helper_name = "speedo-panel-updater-%d" % int(time.time())
        cmd = ["docker", "run", "-d", "--rm", "--name", helper_name,
               "-v", "/var/run/docker.sock:/var/run/docker.sock"]
        if data_src:
            cmd += ["-v", data_src + ":/panel-data"]
        if net_mode == "host":
            cmd += ["--network", "host"]
        elif net_mode and net_mode not in ("bridge", "default", "none") \
                and not net_mode.startswith("container:"):
            cmd += ["--network", net_mode]
        # Argument array only, no shell: container/ref never interpolated.
        cmd += ["--entrypoint", "python3", after or ref, "-c",
                SELF_UPDATE_HELPER, container, ref,
                "/panel-data" if data_src else ""]
        job["progress"] = "启动自更新辅助容器…"
        rc, out, err = run(cmd, 60)
        if rc != 0:
            job.update(state="failed",
                       msg="启动自更新辅助容器失败：" + (err or out).strip()[-160:],
                       ts=time.time())
            return
        job.update(state="restarting", progress="面板重建中，稍后自动重连…",
                   ts=time.time())
    except Exception as e:
        job.update(state="failed", msg=str(e)[-200:], ts=time.time())


def do_update(host, container):
    if host not in ("local",):
        return False, "unknown host"
    if not NAME_RE.match(container):
        return False, "invalid container"
    if container in get_settings()["updateBlacklist"]:
        return False, "该容器在禁更名单里，请手动处理"
    key = (host, container)
    job = _update_jobs.get(key)
    if job and job["state"] in ("running", "restarting"):
        return False, "该容器正在更新中"
    self_name, _ = self_container()
    is_self = bool(self_name) and container == self_name
    _update_jobs[key] = {"state": "running", "msg": "", "progress": "准备更新…",
                         "ts": time.time(), "self": is_self}
    if is_self:
        threading.Thread(target=_self_update, args=(container, key),
                         daemon=True).start()
        return True, "self-update started"
    def work():
        try:
            ok, msg = _run_probe_streaming("update", container, key)
        except Exception as e:
            ok, msg = False, str(e)[-200:]
        _update_jobs[key] = {"state": "done" if ok else "failed", "msg": msg,
                             "ts": time.time()}
        with _lock: _cache["ts"] = 0
        if host in _selfcheck_cache:
            ts, data = _selfcheck_cache[host]
            if ok and container in data:
                data = dict(data)
                data[container] = dict(data[container], haveUpdate=False, note="")
            _selfcheck_cache[host] = (0, data)
            _selfcheck_save()
        _img_cache["ts"] = 0
    threading.Thread(target=work, daemon=True).start()
    return True, "started"


# --- One-click batch update: queue runs server-side so closing the
# page / locking the phone cannot stop it halfway. ---
BATCH_HOSTS = ("local",)
_batch_job = {"state": "none", "total": 0, "done": 0, "current": None,
              "results": [], "msg": "", "ts": 0}
_batch_lock = threading.Lock()

def do_update_all(items):
    if not isinstance(items, list) or not items:
        return False, "没有可更新的容器"
    if len(items) > 50:
        return False, "一次最多更新 50 个容器"
    blacklist = get_settings()["updateBlacklist"]
    self_name, _ = self_container()
    queue, seen = [], set()
    for it in items:
        if not (isinstance(it, (list, tuple)) and len(it) == 2):
            return False, "参数格式不对"
        host, name = str(it[0]), str(it[1])
        if host not in BATCH_HOSTS or not NAME_RE.match(name):
            return False, f"无效的容器：{host} {name}"
        if (host, name) in seen or name in blacklist:
            continue
        if self_name and name == self_name and host == BATCH_HOSTS[0]:
            continue  # panel self-update is a separate flow
        seen.add((host, name))
        queue.append([host, name])
    if not queue:
        return False, "没有可更新的容器（已排除禁更和面板自身）"
    with _batch_lock:
        if _batch_job["state"] == "running":
            return False, "一键更新正在进行中，请等它完成"
        _batch_job.update(state="running", total=len(queue), done=0,
                          current=None, results=[], msg="", ts=time.time())
    def work():
        for host, name in queue:
            _batch_job["current"] = [host, name]
            ok, msg = do_update(host, name)
            log_event("/api/update", {"host": host, "container": name}, ok, msg)
            if ok:
                deadline = time.time() + 900
                while time.time() < deadline:
                    job = _update_jobs.get((host, name), {})
                    if job.get("state") in ("done", "failed"):
                        ok = job["state"] == "done"
                        msg = job.get("msg", "")
                        break
                    time.sleep(2)
                else:
                    ok, msg = False, "更新超时未确认"
            _batch_job["results"].append(
                {"host": host, "container": name, "ok": ok, "msg": msg})
            _batch_job["done"] += 1  # processed count; failures are skipped, queue continues
        failed = [r for r in _batch_job["results"] if not r["ok"]]
        ok_n = _batch_job["total"] - len(failed)
        if failed:
            detail = "；".join(f"{r['container']}：{r['msg']}" for r in failed)
            _batch_job.update(
                state="done" if ok_n else "failed", current=None,
                msg=f"更新完成 {ok_n} 个，失败 {len(failed)} 个（{detail}）",
                ts=time.time())
        else:
            _batch_job.update(state="done", current=None,
                              msg=f"全部更新完成（{ok_n} 个）",
                              ts=time.time())
    threading.Thread(target=work, daemon=True).start()
    return True, f"已开始后台更新 {len(queue)} 个容器"

def update_all_status():
    st = dict(_batch_job)
    if st["state"] == "running" and st["current"]:
        job = _update_jobs.get(tuple(st["current"]), {})
        st["progress"] = job.get("progress", "")
    return st

def get_logs(host, container, tail=200):
    if not NAME_RE.match(container):
        return "invalid container"
    tail = max(10, min(int(tail), 1000))
    cmd = ["docker", "logs", "--tail", str(tail), container]
    try:
        rc, out, err = run(cmd, timeout=30)
        text = out + err
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
        return text[-60000:] or "(no logs)"
    except Exception as e:
        return f"error: {e}"

HTML = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="theme-color" media="(prefers-color-scheme: light)" content="#f4f6fb">
<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#0f1420">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Speedo Panel · 容器管理面板</title>
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="apple-mobile-web-app-title" content="Speedo Panel">
<link rel="icon" href="data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%27%20viewBox%3D%270%200%2048%2048%27%3E%3Cdefs%3E%3ClinearGradient%20id%3D%27g%27%20x1%3D%270%27%20y1%3D%270%27%20x2%3D%271%27%20y2%3D%271%27%3E%3Cstop%20offset%3D%270%27%20stop-color%3D%27%2338e1c6%27%2F%3E%3Cstop%20offset%3D%27.55%27%20stop-color%3D%27%233aa0ff%27%2F%3E%3Cstop%20offset%3D%271%27%20stop-color%3D%27%237b2ff7%27%2F%3E%3C%2FlinearGradient%3E%3C%2Fdefs%3E%3Crect%20x%3D%272%27%20y%3D%272%27%20width%3D%2744%27%20height%3D%2744%27%20rx%3D%2712%27%20fill%3D%27url%28%23g%29%27%2F%3E%3Cg%20fill%3D%27%23fff%27%3E%3Crect%20x%3D%2712%27%20y%3D%2712%27%20width%3D%2710%27%20height%3D%278%27%20rx%3D%272%27%2F%3E%3Crect%20x%3D%2724%27%20y%3D%2712%27%20width%3D%2710%27%20height%3D%278%27%20rx%3D%272%27%20opacity%3D%27.7%27%2F%3E%3Crect%20x%3D%2712%27%20y%3D%2722%27%20width%3D%2710%27%20height%3D%278%27%20rx%3D%272%27%20opacity%3D%27.7%27%2F%3E%3Crect%20x%3D%2724%27%20y%3D%2722%27%20width%3D%2710%27%20height%3D%278%27%20rx%3D%272%27%2F%3E%3C%2Fg%3E%3Cpath%20d%3D%27M10%2036h18l-3%204H13z%27%20fill%3D%27%23fff%27%2F%3E%3C%2Fsvg%3E">
<style>
:root{--bg:#f4f6fb;--card:#fff;--text:#17202e;--muted:#5f6b7d;--border:#e3e8f2;--accent:#5865f2;
--shadow:0 2px 14px rgba(23,32,46,.06)}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#0f1420;--card:#1a2233;--text:#e8edf7;
--muted:#8b97ad;--border:#27334a;--shadow:0 2px 14px rgba(0,0,0,.35)}}
:root[data-theme=dark]{--bg:#0f1420;--card:#1a2233;--text:#e8edf7;--muted:#8b97ad;--border:#27334a;
--shadow:0 2px 14px rgba(0,0,0,.35)}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
button{font-family:inherit}
nav{position:fixed;left:0;top:0;bottom:0;width:196px;background:var(--card);border-right:1px solid var(--border);
padding:22px 14px;display:flex;flex-direction:column;gap:4px;z-index:20}
nav .logo{display:flex;align-items:center;gap:10px;font-size:17.5px;white-space:nowrap;font-weight:800;padding:2px 6px 16px;letter-spacing:-.3px}
nav .logo small{display:block;font-size:12px;color:var(--muted);font-weight:400;margin-top:3px}
nav button{display:flex;align-items:center;gap:10px;border:0;background:transparent;color:var(--muted);
font-size:15px;padding:11px 12px;border-radius:12px;cursor:pointer;text-align:left}
nav button.on{background:rgba(88,101,242,.14);color:var(--accent);font-weight:700}
main{margin-left:196px;padding:22px 22px 40px}
.wrap{max-width:1180px;margin:0 auto}
.top{display:flex;justify-content:space-between;align-items:flex-end;gap:14px;flex-wrap:wrap}
h1{margin:0;font-size:26px}.sub{color:var(--muted);font-size:13px;margin-top:5px}
.tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.tools input,.tools>button{background:var(--card);color:var(--text);border:1px solid var(--border);
border-radius:999px;padding:9px 16px;font-size:14px;outline:none}
.tools input{width:170px}.tools>button{cursor:pointer}
.seg{display:flex;background:var(--card);border:1px solid var(--border);border-radius:999px;padding:3px;gap:2px}
.seg button{border:0;background:transparent;color:var(--muted);border-radius:999px;padding:5px 11px;font-size:13px;cursor:pointer}
.seg button.on{background:rgba(88,101,242,.18);color:var(--accent);font-weight:700}
.statsbar{display:grid;grid-template-columns:repeat(4,1fr);background:var(--card);border:1px solid var(--border);
border-radius:16px;overflow:hidden;margin-top:16px;box-shadow:var(--shadow)}
.stat{padding:13px 6px 11px;text-align:center;cursor:pointer;border-right:1px solid var(--border);background:transparent;border-top:0;border-bottom:0;border-left:0;border-radius:0;color:var(--text)}
.stat:last-child{border-right:0}.stat .num{font-variant-numeric:tabular-nums;font-size:24px;font-weight:800;line-height:1.1}
.stat .lbl{font-size:12px;color:var(--muted);margin-top:3px}
.stat.active{background:rgba(88,101,242,.13)}
.stat .num.blue{color:#3aa0ff}.stat .num.green{color:#2ecc71}.stat .num.red{color:#ff5a5a}.stat .num.yellow{color:#f5b301}
.host{margin-top:24px}.host-head{display:flex;align-items:center;gap:9px;margin-bottom:12px}
.host-head h2{margin:0;font-size:18px}.host-meta{color:var(--muted);font-size:13px}
.dot{width:10px;height:10px;border-radius:50%;background:#2ecc71;box-shadow:0 0 0 4px rgba(46,204,113,.18)}
.dot.bad{background:#ff5a5a;box-shadow:0 0 0 4px rgba(255,90,90,.18)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:13px}
.card{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:15px;box-shadow:var(--shadow)}
.card .head{display:flex;gap:11px;align-items:center}
.avatar{width:42px;height:42px;border-radius:12px;color:#fff;font-weight:800;font-size:18px;
display:grid;place-items:center;flex:none}
.name{font-weight:700;font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.state{font-size:12px;color:#147a42;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.state.off{color:var(--muted)}
.badge{font-size:12px;font-weight:700;color:#fff;background:rgba(230,126,34,.16);color:#e67e22;border:1px solid rgba(230,126,34,.4);
border-radius:999px;padding:2px 8px;margin-left:7px;vertical-align:2px;white-space:nowrap}
.bar{height:6px;background:var(--border);border-radius:99px;margin:13px 0 7px;overflow:hidden}
.bar i{display:block;height:100%;background:linear-gradient(90deg,#38e1c6,#3aa0ff);border-radius:99px}
.meta{display:flex;justify-content:space-between;font-size:12px;color:var(--muted)}
.mrow2{display:flex;align-items:center;gap:8px;margin-top:9px;font-size:12px;font-variant-numeric:tabular-nums;color:var(--muted)}
.mrow2 .bar{flex:1;margin:0}
.mrow2 .val{white-space:nowrap;min-width:104px;text-align:right}
.actions{display:flex;gap:8px;margin-top:13px;flex-wrap:wrap}
.btn{flex:1;border:1px solid var(--border);background:transparent;color:var(--text);border-radius:10px;
padding:8px 4px;font-size:13.5px;cursor:pointer;min-width:56px}
.btn.main{color:var(--accent);border-color:var(--accent)}
.btn{white-space:nowrap}.btn.upd{color:#e67e22;border-color:#e67e22;font-weight:700}
.btn:disabled{opacity:.55}
.err{background:rgba(255,90,90,.1);border:1px solid rgba(255,90,90,.4);color:#ff5a5a;
border-radius:12px;padding:12px 15px;font-size:13.5px}
.loading{color:var(--muted);text-align:center;padding:50px 0;font-size:14px}
.empty{color:var(--muted);font-size:13.5px;padding:4px 0 8px}
.modal{position:fixed;inset:0;background:rgba(8,12,20,.55);display:none;align-items:flex-end;justify-content:center;z-index:50}
.modal.open{display:flex}
.modal-box{background:var(--card);color:var(--text);width:min(760px,100%);max-height:86vh;border-radius:18px 18px 0 0;
display:flex;flex-direction:column;overflow:hidden}
@media(min-width:700px){.modal{align-items:center}.modal-box{border-radius:18px}}
.modal-head{display:flex;justify-content:space-between;align-items:center;padding:14px 16px;border-bottom:1px solid var(--border)}
.modal-head button{border:1px solid var(--border);background:transparent;color:var(--text);border-radius:999px;padding:6px 14px;cursor:pointer}
pre{margin:0;padding:14px 16px;overflow:auto;font-size:12px;line-height:1.55;white-space:pre-wrap;word-break:break-all}
.detail{padding:16px}.detail .meta{font-size:13px;margin:6px 0}
#toast{position:fixed;left:50%;bottom:86px;transform:translateX(-50%) translateY(20px);background:#17202e;color:#fff;
padding:10px 18px;border-radius:999px;font-size:13.5px;opacity:0;pointer-events:none;transition:.25s;z-index:60;max-width:90vw;text-align:center}
#toast.show{opacity:1;transform:translateX(-50%)}
.panel{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:6px 18px;box-shadow:var(--shadow);margin-top:16px}
.panel .row{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:13px 0;border-bottom:1px solid var(--border);font-size:14px}
.panel .row:last-child{border-bottom:0}.panel .k{color:var(--muted);flex:none;white-space:nowrap}
.panel .ver{font-weight:800;font-size:17px;background:linear-gradient(90deg,#3aa0ff,#a06bff);
-webkit-background-clip:text;background-clip:text;color:transparent}
.stylepick{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-top:14px}
.stylepick button{border:2px solid var(--border);background:var(--card);color:var(--text);border-radius:16px;
padding:16px 12px;cursor:pointer;font-size:15px;font-weight:700}
.stylepick button small{display:block;color:var(--muted);font-weight:400;font-size:12px;margin-top:5px;line-height:1.5}
.stylepick button.on{border-color:var(--accent)}
.stylegrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px;margin-top:16px}
.stylecard{border:2px solid var(--border);background:var(--card);color:var(--text);border-radius:18px;
padding:14px;cursor:pointer;text-align:left;box-shadow:var(--shadow)}
.stylecard.on{border-color:var(--accent)}
.stylecard b{font-size:16px}.stylecard small{display:block;color:var(--muted);font-size:12.5px;margin:4px 0 12px;line-height:1.5}
.stylecard .cur{float:right;color:var(--accent);font-weight:700;font-size:12.5px}
.mock{border-radius:12px;padding:12px;overflow:hidden;pointer-events:none}
.mock-poster{background:linear-gradient(160deg,#14181f,#1d2431)}
.mock-poster .rail{padding:0}
.mock-poster .poster{flex-basis:64px;border-radius:9px;padding:7px}
.mock-poster .poster .ini{font-size:13px;top:6px;left:6px;width:24px;height:24px;border-radius:8px}
.ini img,.avatar img,.cicon img{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;padding:4px;box-sizing:border-box;background:#fff;border-radius:inherit}
.avatar{position:relative;overflow:hidden}
.cicon{position:relative;width:30px;height:30px;border-radius:9px;flex:none;display:grid;place-items:center;font-weight:800;color:#fff;overflow:hidden}
.mock-poster .poster .sd{top:8px;right:8px;width:7px;height:7px}
.mock-poster .poster{flex-basis:76px}
.mock-poster .poster b{font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mock-poster .poster .meta{margin-top:4px;gap:4px}
.mock-poster .poster .pill{font-size:9px;padding:1px 6px}
.mock-poster .poster .usage{font-size:9px}
.mock-poster .poster .wm{font-size:52px;right:-6px;top:16px}
.mock-command{background:radial-gradient(120% 170% at 15% 0%,#1d3a5f,#0b1220 65%);color:#e8f2ff;text-align:center}
.mock-command .ring{width:58px;height:58px;font-size:13px;margin:2px auto 6px}
.mock-command .nl{font-size:11.5px;opacity:.9}
.mock-minimal{background:#f5f6f8;color:#191919}
.mock-minimal .mrow{display:flex;justify-content:space-between;padding:6px 2px;border-bottom:2px solid #191919;font-size:12px}
.mock-minimal .big{font-size:22px;font-weight:900}
.mock-classic{background:#141a26}
.mock-classic .mcard{background:#1c2536;border:1px solid #2a3850;border-radius:11px;padding:10px;color:#e8edf7}
.mock-classic .mbar{height:5px;background:#2a3850;border-radius:99px;margin:9px 0 6px;overflow:hidden}
.mock-classic .mbar i{display:block;height:100%;width:42%;background:linear-gradient(90deg,#38e1c6,#3aa0ff)}
.mock-classic .mmeta{display:flex;justify-content:space-between;font-size:10.5px;color:#8b97ad}
.dl{display:inline-block;background:var(--accent);color:#fff;text-decoration:none;border-radius:999px;
padding:9px 18px;font-size:14px;font-weight:700;border:0;cursor:pointer}
.dl.warn{font-size:13px;padding:6px 14px;background:transparent;border:1px solid rgba(230,126,34,.55);color:#e67e22}
.imgrow{display:flex;justify-content:space-between;gap:12px;padding:11px 0;border-bottom:1px solid var(--border);font-size:13.5px}
.imgrow:last-child{border-bottom:0}.imgrow .sz{color:var(--muted);white-space:nowrap}
.imgrow .nm{min-width:0;word-break:break-all}
@media(max-width:760px){
 .imgrow{flex-direction:column;gap:5px;padding:12px 0}
 .imgrow .sz{display:flex;align-items:center;gap:10px;white-space:normal}
 .host-head{flex-wrap:wrap;gap:8px}
 .host-head .dl{white-space:nowrap;padding:8px 14px}
}
.metric-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:12px}
.metric{background:var(--surface2,rgba(88,101,242,.06));border:1px solid var(--border);border-radius:14px;padding:13px 15px;min-width:0}
.metric .mh{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:13px}
.metric .mh .hb{margin-left:auto;width:9px;height:9px;border-radius:50%;background:#2ecc71;animation:hb 1.6s ease-in-out infinite}
@keyframes hb{0%,100%{box-shadow:0 0 0 0 rgba(46,204,113,.5)}50%{box-shadow:0 0 0 6px rgba(46,204,113,0)}}
@media (prefers-reduced-motion:reduce){.metric .mh .hb{animation:none}}
.metric .big{font-size:30px;font-weight:800;line-height:1.15;margin-top:6px;font-variant-numeric:tabular-nums}
.metric .big small{font-size:14px;color:var(--muted);font-weight:600}
.metric .bar{height:6px;border-radius:3px;background:rgba(128,140,160,.25);margin-top:9px;overflow:hidden}
.metric .bar i{display:block;height:100%;border-radius:3px;background:linear-gradient(90deg,#38e1c6,#3aa0ff);transition:width .6s}
.metric .bar.warn i{background:linear-gradient(90deg,#f5a623,#e67e22)}
.metric .sub2{color:var(--muted);font-size:12.5px;margin-top:8px;font-variant-numeric:tabular-nums}
.metric svg.spark{width:100%;height:34px;margin-top:6px;display:block}
.host-up{color:var(--muted);font-size:12.5px;margin-top:4px}
.health{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:13px;margin-top:16px}
.health .card h3{margin:0 0 10px;font-size:16px}
.health .line{display:flex;justify-content:space-between;font-size:13px;padding:5px 0;color:var(--muted)}
.health .line b{color:var(--text);font-variant-numeric:tabular-nums}
/* poster style */
.rail{display:flex;gap:14px;overflow-x:auto;padding:10px 4px 20px;scrollbar-width:none}
.rail::-webkit-scrollbar{display:none}
.poster{--g1:#3aa0ff;--g2:#7b2ff7;flex:0 0 132px;aspect-ratio:2/3;border-radius:18px;padding:14px;color:#fff;cursor:pointer;position:relative;overflow:hidden;
display:flex;flex-direction:column;justify-content:flex-end;
background:radial-gradient(120% 80% at 15% 0%,color-mix(in srgb,var(--g1) 72%,#fff 10%) 0,transparent 55%),
radial-gradient(130% 90% at 90% 100%,var(--g2) 0,transparent 60%),
linear-gradient(165deg,color-mix(in srgb,var(--g1) 82%,#141c2c),var(--g2) 90%);
box-shadow:0 10px 26px rgba(0,0,0,.28),inset 0 1px 0 rgba(255,255,255,.35),inset 0 0 0 1px rgba(255,255,255,.14);
transition:transform .22s ease,box-shadow .22s ease}
.poster::after{content:"";position:absolute;inset:0;background:linear-gradient(180deg,rgba(0,0,0,0) 42%,rgba(0,0,0,.42) 100%);pointer-events:none}
.poster:hover{transform:translateY(-5px) scale(1.02);box-shadow:0 18px 38px rgba(0,0,0,.38),inset 0 1px 0 rgba(255,255,255,.4),inset 0 0 0 1px rgba(255,255,255,.2)}
.poster .wm{position:absolute;right:-14px;top:26px;font-size:118px;font-weight:900;line-height:1;color:rgba(255,255,255,.16);pointer-events:none}
.poster .ini{position:absolute;top:12px;left:12px;width:38px;height:38px;border-radius:12px;display:grid;place-items:center;
font-size:19px;font-weight:800;background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.32);box-shadow:0 6px 16px rgba(0,0,0,.22)}
.poster .sd{position:absolute;top:14px;right:14px;width:10px;height:10px;border-radius:50%;background:#2ecc71;z-index:2;
box-shadow:0 0 0 3px rgba(255,255,255,.35),0 0 10px rgba(46,204,113,.8)}
.poster .sd.off{background:#9aa5b5;box-shadow:0 0 0 3px rgba(255,255,255,.3)}
.poster .sd.upd{background:#f5b301;box-shadow:0 0 0 3px rgba(255,255,255,.35),0 0 10px rgba(245,179,1,.85)}
.poster b{position:relative;z-index:1;font-size:14.5px;line-height:1.3;display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-shadow:0 1px 6px rgba(0,0,0,.35)}
.poster .meta{position:relative;z-index:1;display:flex;align-items:center;gap:6px;margin-top:7px;font-size:12px}
.poster .pill{white-space:nowrap;padding:2px 9px;border-radius:99px;background:rgba(255,255,255,.22);border:1px solid rgba(255,255,255,.3);font-weight:600}
.poster .pill.upd{background:rgba(245,179,1,.9);color:#3a2a00;border-color:transparent}
.poster .usage{white-space:nowrap;opacity:.92;font-variant-numeric:tabular-nums}
.poster span{font-size:12px;opacity:.9;margin-top:3px}
.poster:focus-visible{outline:3px solid var(--accent,#3aa0ff);outline-offset:3px}
body[data-theme=dark] .poster{filter:brightness(.96)}
@media (prefers-reduced-motion:reduce){.poster{transition:none}.poster:hover{transform:none}}
@media (prefers-reduced-transparency:reduce){.poster .ini{background:rgba(20,28,44,.55)}}
/* command style */
body[data-style=command]{--bg:#0b1220;--card:#121e33;--text:#e8f2ff;--muted:#8fb3d9;--border:#1f3a5c}
body[data-style=command] nav{background:#0d1830}
.nodes{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:13px;margin-top:16px}
.node{background:radial-gradient(120% 170% at 15% 0%,#1d3a5f,#0e1a30 65%);border:1px solid rgba(120,200,255,.3);
border-radius:18px;padding:18px;color:#e8f2ff;text-align:center}
.ring{width:86px;height:86px;border-radius:50%;margin:6px auto 10px;display:grid;place-items:center;
font-weight:800;font-size:17px;position:relative}
.ring::before{content:"";position:absolute;inset:0;border-radius:50%;
background:conic-gradient(#38e1c6 var(--p,0%),rgba(255,255,255,.14) 0);
-webkit-mask:radial-gradient(circle,transparent 60%,#000 61%);mask:radial-gradient(circle,transparent 60%,#000 61%)}
.node .nl{font-size:13px;opacity:.9;line-height:1.6}
.clist{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:4px 16px;margin-top:6px}
.crow{display:flex;align-items:center;gap:11px;padding:11px 0;border-bottom:1px solid var(--border);cursor:pointer;font-size:14px}
.crow:last-child{border-bottom:0}
.crow .grow{flex:1;min-width:0}.crow .nm{font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.crow .st{font-size:12px;font-variant-numeric:tabular-nums;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.crow>.st:last-child{flex:none;width:138px;text-align:right}
.sdot{width:9px;height:9px;border-radius:50%;background:#2ecc71;flex:none}
.sdot.off{background:#9aa5b5}.sdot.upd{background:#f5b301}
/* minimal style */
body[data-style=minimal]{--bg:#f5f6f8;--card:#ffffff;--text:#1a1d23;--muted:#646b78;--border:#e2e5ea;--accent:#2563eb;
--shadow:0 1px 6px rgba(60,50,30,.05)}
:root[data-theme=dark] body[data-style=minimal]{--bg:#131519;--card:#1b1e24;--text:#eceef2;--muted:#9aa1ad;--border:#2c3038;--accent:#5b8cff}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]) body[data-style=minimal]{
--bg:#131519;--card:#1b1e24;--text:#eceef2;--muted:#9aa1ad;--border:#2c3038;--accent:#5b8cff}}
body[data-style=minimal] .statsbar,body[data-style=minimal] .panel,body[data-style=minimal] .clist,
body[data-style=minimal] .card{border:1px solid var(--border);border-radius:14px;box-shadow:var(--shadow)}
body[data-style=minimal] .stat .num{color:var(--text);font-size:30px;font-weight:900;letter-spacing:-.5px}
body[data-style=minimal] .stat.active{background:rgba(37,99,235,.10)}
body[data-style=minimal] nav button.on{background:rgba(37,99,235,.12);color:var(--accent)}
body[data-style=minimal] .crow{padding:13px 2px}
body[data-style=minimal] .crow:hover{background:rgba(37,99,235,.05)}
body[data-style=minimal] h1{font-weight:900;letter-spacing:-.5px}
body[data-style=minimal] .host-head h2{letter-spacing:.5px}
body[data-style=minimal] .bar i{background:var(--accent)}
@media(max-width:760px){
 .poster{flex-basis:104px;border-radius:14px;padding:11px}
 .poster b{font-size:13px}
 .poster .ini{width:30px;height:30px;font-size:14px;top:9px;left:9px}
 .rail{gap:9px}
 nav{left:0;right:0;top:auto;bottom:0;width:auto;flex-direction:row;padding:6px 8px calc(6px + env(safe-area-inset-bottom));
 border-right:0;border-top:1px solid var(--border);justify-content:space-around}
 nav .logo{display:none}
 nav button{flex-direction:column;gap:2px;font-size:12px;padding:7px 10px}
 main{margin-left:0;padding:16px 14px 96px}
 .tools input{width:130px}
}
:root[data-theme=dark] .state{color:#2ecc71}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]) .state{color:#2ecc71}}
button:focus-visible,input:focus-visible,.crow:focus-visible,.card .head:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
@media (prefers-reduced-motion:reduce){#toast{transition:none}}
.side-foot{margin-top:auto;display:flex;align-items:center;justify-content:space-between;padding:10px 12px 2px}
.side-ver{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}
.collapse-mini{border:0;background:transparent;color:var(--muted);cursor:pointer;padding:6px;border-radius:8px;display:grid;place-items:center}
.collapse-mini:hover{color:var(--text);background:rgba(88,101,242,.12)}
body.nav-collapsed .side-foot{justify-content:center;padding:10px 0 2px}
.side-ver + button{margin-top:0!important}
@media(max-width:760px){.side-foot{display:none}}
body.single-host .rail{flex-wrap:wrap;overflow-x:visible}
body.single-host .health{grid-template-columns:1fr}
body.single-host .poster{flex:1 1 132px;max-width:168px}
.rail.wrap{flex-wrap:wrap;overflow-x:visible}
.rail.wrap .poster{flex:1 1 132px;max-width:168px}
@media(max-width:760px){.rail.wrap .poster,body.single-host .rail .poster{flex:1 1 calc(33.333% - 9px);max-width:calc(33.333% - 9px)}}
.expand-btn{margin-left:auto;display:inline-flex;align-items:center;gap:4px;border:1px solid var(--border);
background:var(--card);color:var(--muted);border-radius:999px;padding:6px 13px;font-size:12.5px;cursor:pointer}
.expand-btn:hover{color:var(--text)}
.upd-btn{margin-left:auto;color:#e67e22;border-color:rgba(230,126,34,.45)}
.upd-btn+.expand-btn{margin-left:0}
.expand-btn .ic{transition:transform .2s}
.expand-btn[aria-expanded=true] .ic{transform:rotate(180deg)}
@media (prefers-reduced-motion:reduce){.expand-btn .ic{transition:none}}
.chipbar{display:flex;gap:8px;flex-wrap:wrap;margin-top:16px}
.chip{border:1px solid var(--border);background:var(--card);color:var(--muted);border-radius:999px;
padding:7px 15px;font-size:13px;cursor:pointer;font-variant-numeric:tabular-nums}
.chip.on{background:rgba(88,101,242,.16);color:var(--accent);border-color:var(--accent);font-weight:700}
.imgdel{border:1px solid var(--border);background:transparent;color:#ff5a5a;border-radius:8px;
padding:4px 11px;font-size:12.5px;cursor:pointer;margin-left:10px}
.batchbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:16px}
.batchbar .sp{flex:1}
.selbox{position:absolute;top:10px;right:10px;width:22px;height:22px;border-radius:7px;z-index:3;
border:2px solid rgba(255,255,255,.75);background:rgba(0,0,0,.25);display:grid;place-items:center;color:#fff}
.selbox.on{background:var(--accent);border-color:var(--accent)}
.poster .selbox{top:auto;bottom:52px}
.crow .selbox,.card .selbox{position:static;border-color:var(--border);background:transparent;color:#fff;flex:none}
.card{position:relative}
nav{transition:width .22s ease}
main{transition:margin-left .22s ease}
nav .logo{cursor:pointer}nav .logo>svg{flex:none}
nav .logo .collapse-btn{margin-left:auto;border:0;background:transparent;color:var(--muted);
cursor:pointer;padding:6px;border-radius:8px;display:grid;place-items:center}
nav .logo .collapse-btn:hover{color:var(--text);background:rgba(88,101,242,.12)}
@media(min-width:761px){
 body.nav-collapsed nav{width:68px;padding:22px 10px}
 body.nav-collapsed main{margin-left:68px}
 body.nav-collapsed nav .logo{justify-content:center;padding:2px 0 16px}
 body.nav-collapsed nav .logo>svg{width:34px;height:34px;flex:none}
 body.nav-collapsed nav .logo>div,body.nav-collapsed nav .logo .collapse-btn,
 body.nav-collapsed nav button span,body.nav-collapsed .side-ver{display:none}
 body.nav-collapsed nav button{justify-content:center;padding:12px 0;position:relative}
 body.nav-collapsed nav button:hover::after{content:attr(data-tip);position:absolute;left:calc(100% + 14px);
  top:50%;transform:translateY(-50%);background:#17202e;color:#fff;font-size:12.5px;padding:5px 11px;
  border-radius:8px;white-space:nowrap;z-index:40;box-shadow:0 4px 16px rgba(0,0,0,.3)}
}
@media (prefers-reduced-motion:reduce){nav,main{transition:none}}
.ic{vertical-align:-3px;flex:none}
nav button .ic{margin-right:2px}
.host-head h2 .ic{color:var(--accent,#3aa0ff)}
.updbar{position:fixed;left:50%;transform:translateX(-50%);bottom:86px;z-index:60;width:min(420px,92vw);
background:var(--card,#16213a);border:1px solid var(--line,rgba(255,255,255,.14));border-radius:16px;
padding:13px 16px;box-shadow:0 16px 44px rgba(0,0,0,.45);color:var(--text,#eef2fb)}
.updbar .t{display:flex;justify-content:space-between;font-size:13px;margin-bottom:8px}
.updbar .t b{font-size:14px}
.updbar .track{height:8px;border-radius:5px;background:rgba(127,150,200,.25);overflow:hidden}
.updbar .fill{height:100%;border-radius:5px;background:linear-gradient(90deg,#06b6d4,#3b82f6,#8b5cf6);transition:width .4s}
.updbar .fill.ind{width:40%!important;animation:updslide 1.2s ease-in-out infinite alternate}
@keyframes updslide{from{margin-left:0}to{margin-left:60%}}
@media(min-width:761px){.updbar{bottom:26px}}
.badge.ok{background:rgba(46,204,113,.14);color:#2ecc71;border-color:rgba(46,204,113,.4)}
.badge.lock{background:#5b6b82}
@media(max-width:760px){#logoutTop{font-size:0;padding:10px 12px}}
.mbrand{display:none}
@media(max-width:760px){.mbrand{display:flex;align-items:center;gap:10px;margin:2px 0 14px}.mbrand b{font-size:19px;letter-spacing:-.3px}.mbrand small{display:block;font-size:12px;color:var(--muted);font-weight:400}}
.themeRow{display:flex;align-items:center;gap:12px;margin:16px 0 4px}.themeRow .seg{display:flex}
.stylegrid{align-items:stretch}.stylecard{display:flex;flex-direction:column}.stylecard .mock{flex:1;display:flex;flex-direction:column;justify-content:center;min-height:168px}
body.single-host .mock-poster .rail,.mock-poster .rail{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;overflow:visible;padding:0}
body.single-host .mock-poster .poster,.mock-poster .poster{flex:none;width:auto;max-width:none;aspect-ratio:2/3;padding:6px}
.bar.warn i{background:linear-gradient(90deg,#f5a623,#e67e22)!important}.bar.crit i{background:linear-gradient(90deg,#ff5a5a,#e03131)!important}
.diskcard{display:flex;gap:18px;align-items:center;flex-wrap:wrap}.diskcard .big{font-size:26px;font-weight:800}.diskcard .bar{flex:1;min-width:140px;margin:0}
#modalBody{overflow:auto;overscroll-behavior:contain}.modal{overscroll-behavior:contain}
::-webkit-scrollbar{width:8px;height:8px}::-webkit-scrollbar-thumb{background:rgba(128,140,160,.5);border-radius:99px}::-webkit-scrollbar-track{background:transparent}
.hint{color:var(--muted);font-size:13px;line-height:1.6;margin:2px 2px 14px}
@media(max-width:760px){.top{align-items:flex-start;flex-wrap:wrap}.tools{justify-content:flex-end;margin-left:auto;flex-wrap:wrap;flex:1;min-width:0}.tools #q{order:2;flex:1 1 100%;width:auto}.seg button{padding:6px 8px}.tools>button{padding:8px 12px;font-size:13px}}
@media(max-width:760px){input,select,textarea{font-size:16px!important}}

@media(max-width:760px){
 nav{left:12px;right:12px;bottom:calc(10px + env(safe-area-inset-bottom));border:1px solid var(--border);
 border-radius:26px;padding:6px 6px;box-shadow:0 14px 40px rgba(0,0,0,.35);
 background:color-mix(in srgb,var(--card) 82%,transparent);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px)}
 nav button{border-radius:18px;padding:7px 6px;flex:1}
 main{padding-bottom:112px}
 .mbrand .seg{margin-left:auto}
}

#themeCycle{display:none}
@media(max-width:760px){
 #themeSeg{display:none!important}
 #themeCycle{display:grid;place-items:center;width:40px;height:40px;border-radius:50%;
  border:1px solid var(--border);background:var(--card);color:var(--text);cursor:pointer;margin-left:auto}
 .mbrand #refreshBtn,.mbrand #logoutTop{width:40px;height:40px;border-radius:50%;padding:0;
  display:grid;place-items:center;font-size:0}
 .mbrand{gap:8px}
}

@media(max-width:760px){
 .mbrand #themeCycle,.mbrand #refreshBtn,.mbrand #logoutTop{flex:none;width:40px;height:40px;
  border-radius:50%;border:1px solid var(--border);background:var(--card);color:var(--text);
  display:grid;place-items:center;padding:0;cursor:pointer}
 .mbrand #themeCycle{margin-left:auto}
 nav button span{white-space:nowrap}
 nav button{font-size:11.5px}
}

@media(max-width:760px){
 .mbrand #refreshBtn,.mbrand #logoutTop{display:none!important}
 .mbrand #themeCycle{border:1.5px solid var(--border);background:var(--card);color:var(--accent)}
}

@media(max-width:760px){.mbrand #themeCycle svg{display:block;vertical-align:0;margin:0}}
@media(max-width:760px){nav button.nav-extra{display:none}}
</style></head><body>
<nav>
  <div class="logo" onclick="toggleNav()" title="收起 / 展开侧边栏"><svg width="40" height="40" viewBox="0 0 48 48" aria-hidden="true"><defs><linearGradient id="lg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#38e1c6"/><stop offset=".55" stop-color="#3aa0ff"/><stop offset="1" stop-color="#7b2ff7"/></linearGradient></defs><rect x="2" y="2" width="44" height="44" rx="12" fill="url(#lg)"/><g fill="#fff"><rect x="12" y="12" width="10" height="8" rx="2"/><rect x="24" y="12" width="10" height="8" rx="2" opacity=".7"/><rect x="12" y="22" width="10" height="8" rx="2" opacity=".7"/><rect x="24" y="22" width="10" height="8" rx="2"/></g><path d="M10 36h18l-3 4H13z" fill="#fff"/><path d="M30 36h8l-3 4h-5z" fill="#fff" opacity=".55"/></svg><div>Speedo Panel<small>容器管理面板</small></div><button id="themeCycle" onclick="cycleTheme()" aria-label="切换主题"></button></div>
  <button data-page="overview" data-tip="概览" class="on"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m3 9 9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M9 22V12h6v10"/></svg><span>概览</span></button>
  <button data-page="containers" data-tip="容器"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/><path d="m3.3 7 8.7 5 8.7-5"/><path d="M12 22V12"/></svg><span>容器</span></button>
  <button data-page="images" data-tip="镜像"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="2"/></svg><span>镜像</span></button>
  <button data-page="resources" data-tip="资源"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14a9 3 0 0 0 18 0V5"/><path d="M3 12a9 3 0 0 0 18 0"/></svg><span>资源</span></button>
  <button data-page="backup" data-tip="备份" class="nav-extra"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="20" height="5" x="2" y="3" rx="1"/><path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8"/><path d="M10 12h4"/></svg><span>备份</span></button>
  <button data-page="styles" data-tip="风格" class="nav-extra"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="13.5" cy="6.5" r=".5" fill="currentColor"/><circle cx="17.5" cy="10.5" r=".5" fill="currentColor"/><circle cx="8.5" cy="7.5" r=".5" fill="currentColor"/><circle cx="6.5" cy="12.5" r=".5" fill="currentColor"/><path d="M12 2C6.5 2 2 6.5 2 12s4.5 10 10 10c.926 0 1.648-.746 1.648-1.688 0-.437-.18-.835-.437-1.125-.29-.289-.438-.652-.438-1.125a1.64 1.64 0 0 1 1.668-1.668h1.996c3.051 0 5.555-2.503 5.555-5.554C21.965 6.012 17.461 2 12 2z"/></svg><span>风格</span></button>
  <button data-page="about" data-tip="设置"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/></svg><span>设置</span></button>
  <div class="side-foot"><span class="side-ver">v__PANEL_VERSION__</span></div>
  <button data-tip="退出登录" class="nav-extra" onclick="logout()"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" x2="9" y1="12" y2="12"/></svg><span>退出登录</span></button>
</nav>
<main><div class="wrap">
  <div class="mbrand"><svg width="34" height="34" viewBox="0 0 48 48" aria-hidden="true"><defs><linearGradient id="lgm" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#38e1c6"/><stop offset=".55" stop-color="#3aa0ff"/><stop offset="1" stop-color="#7b2ff7"/></linearGradient></defs><rect x="2" y="2" width="44" height="44" rx="12" fill="url(#lgm)"/><g fill="#fff"><rect x="12" y="12" width="10" height="8" rx="2"/><rect x="24" y="12" width="10" height="8" rx="2" opacity=".7"/><rect x="12" y="22" width="10" height="8" rx="2" opacity=".7"/><rect x="24" y="22" width="10" height="8" rx="2"/></g><path d="M10 36h18l-3 4H13z" fill="#fff"/><path d="M30 36h8l-3 4h-5z" fill="#fff" opacity=".55"/></svg><div><b>Speedo Panel</b><small>容器管理面板</small></div></div>
  <div class="top">
    <div><h1 id="pageTitle">概览</h1><div class="sub" id="summary">加载中…</div></div>
    <div class="tools">
      <input type="search" id="q" placeholder="搜索容器" style="display:none">
      <div class="seg" id="themeSeg">
        <button data-theme-val="light" title="浅色"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg></button>
        <button data-theme-val="dark" title="深色"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg></button>
        <button data-theme-val="auto" title="跟随系统"><svg class="ic" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="20" height="14" x="2" y="3" rx="2"/><line x1="8" x2="16" y1="21" y2="21"/><line x1="12" x2="12" y1="17" y2="21"/></svg></button>
      </div>
      <button id="refreshBtn"><svg class="ic" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg> 刷新</button>
      <button id="logoutTop" onclick="logout()" title="退出登录"><svg class="ic" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" x2="9" y1="12" y2="12"/></svg> 退出</button>
    </div>
  </div>
  <div class="statsbar" id="statsbar">
    <button class="stat active" data-filter="all"><div class="num blue" id="stTotal">–</div><div class="lbl">总容器</div></button>
    <button class="stat" data-filter="running"><div class="num green" id="stRunning">–</div><div class="lbl">运行中</div></button>
    <button class="stat" data-filter="stopped"><div class="num red" id="stStopped">–</div><div class="lbl">已停止</div></button>
    <button class="stat" data-filter="update"><div class="num yellow" id="stUpdate">–</div><div class="lbl">有更新</div></button>
  </div>
  <div id="app"><div class="loading">正在读取容器…</div></div>
</div></main>
<div class="modal" id="modal"><div class="modal-box">
  <div class="modal-head"><b id="modalTitle">详情</b><button onclick="closeModal()">关闭</button></div>
  <div id="modalBody"></div>
</div></div>
<div id="toast"></div>
<script>
const $=s=>document.querySelector(s);
let DATA=null,IMAGES=null,OVERVIEW=null,FILTER='all',PAGE='overview';
let ICON_MODE=localStorage.getItem('iconMode')||'letter';
function setIconMode(v){ICON_MODE=v;localStorage.setItem('iconMode',v);render();toast(v==='real'?'已切换真实图标':'已切换首字母图标')}
let STYLE=localStorage.getItem('style')||'poster';
function toggleNav(){document.body.classList.toggle('nav-collapsed');
  localStorage.setItem('navCollapsed',document.body.classList.contains('nav-collapsed')?'1':'')}
if(localStorage.getItem('navCollapsed'))document.body.classList.add('nav-collapsed');
document.addEventListener('keydown',e=>{
  if(e.key==='['&&!/INPUT|TEXTAREA/.test(document.activeElement.tagName)&&!e.metaKey&&!e.ctrlKey)toggleNav()});
let IMGFILTER='all';
let BATCH=false;const SELECTED=new Set();
function selKey(h,c){return h.id+':'+c.name}
function toggleSel(hid,name){const k=hid+':'+name;SELECTED.has(k)?SELECTED.delete(k):SELECTED.add(k);render()}
function iconImg(c){if(ICON_MODE!=='real'||!c.icon)return'';const src=/^https?:\/\//.test(c.icon)?'/api/icon?url='+encodeURIComponent(c.icon):'/api/icon?slug='+encodeURIComponent(c.icon);return `<img src="${src}" alt="" loading="lazy" onerror="this.remove()">`}
function cardClick(hid,name){BATCH?toggleSel(hid,name):openDetail(hid,name)}
function selBox(h,c){return BATCH?`<span class="selbox${SELECTED.has(selKey(h,c))?' on':''}" aria-hidden="true">${SELECTED.has(selKey(h,c))?ic('check',13):''}</span>`:''}
let EXPANDED=new Set(JSON.parse(localStorage.getItem('expanded')||'[]'));
function toggleExpand(id){EXPANDED.has(id)?EXPANDED.delete(id):EXPANDED.add(id);
  localStorage.setItem('expanded',JSON.stringify([...EXPANDED]));render()}
function expandBtn(id){return STYLE==='poster'?`<button class="expand-btn" aria-expanded="${EXPANDED.has(id)}" onclick="toggleExpand('${id}')">${EXPANDED.has(id)?'收起':'展开全部'}${ic('chev',14)}</button>`:''}
document.body.dataset.style=STYLE;
let BLACKLIST=new Set();
async function loadSettings(){try{const d=await (await fetch('/api/settings')).json();BLACKLIST=new Set(d.updateBlacklist||[]);render()}catch(e){}}
async function saveBlacklist(){try{await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({updateBlacklist:[...BLACKLIST]})})}catch(e){}}
async function toggleBlacklist(name){if(BLACKLIST.has(name)){BLACKLIST.delete(name);toast(name+' 已允许更新')}else{BLACKLIST.add(name);toast(name+' 已禁止更新')}await saveBlacklist();closeModal();render()}
const UPDATING=new Map();
function updEligible(c){return c.haveUpdate&&c.state==='running'&&!BLACKLIST.has(c.name)&&!c.isSelf}
const PINNED=[]; // release: overview shows top running containers
const TITLES={overview:'概览',containers:'容器',images:'镜像',backup:'备份',resources:'资源',styles:'风格',about:'设置'};
function gotoPage(p){
  if(!TITLES[p])p='overview';
  PAGE=p;
  if(location.hash!=='#'+p)history.replaceState(null,'','#'+p);
  document.querySelectorAll('nav button[data-page]').forEach(x=>x.classList.toggle('on',x.dataset.page===p));
  $('#pageTitle').textContent=TITLES[p];
  if(p==='images'&&!IMAGES)loadImages();
  if(p==='overview'&&!OVERVIEW)loadOverview();
  if(p==='about'){EVENTS=null;EVENTS_EXPANDED=false}
  render();
}
document.querySelectorAll('nav button[data-page]').forEach(b=>b.onclick=()=>gotoPage(b.dataset.page));
window.addEventListener('hashchange',()=>gotoPage(location.hash.slice(1)));
document.querySelectorAll('.stat').forEach(el=>el.onclick=()=>{
  FILTER=el.dataset.filter;
  document.querySelectorAll('.stat').forEach(e=>e.classList.toggle('active',e===el));
  if(PAGE!=='containers'){PAGE='containers';history.replaceState(null,'','#containers');
    document.querySelectorAll('nav button').forEach(x=>x.classList.toggle('on',x.dataset.page==='containers'));
    $('#pageTitle').textContent='容器';}
  render();
});
function applyTheme(v){
  if(v==='auto'){delete document.documentElement.dataset.theme;localStorage.setItem('theme','auto')}
  else{document.documentElement.dataset.theme=v;localStorage.setItem('theme',v)}
  document.querySelectorAll('#themeSeg button').forEach(b=>b.classList.toggle('on',b.dataset.themeVal===v));
}
applyTheme(localStorage.getItem('theme')||'dark');
document.querySelectorAll('#themeSeg button').forEach(b=>b.onclick=()=>{THEME_STATE=b.dataset.themeVal;applyTheme(THEME_STATE);syncThemeCycle()});
const GRADS=[['#00a4dc','#0b3d5c'],['#7b2ff7','#2a0a4a'],['#f7971e','#5c3400'],['#11998e','#063d2e'],
['#fc4a1a','#5c1a00'],['#5865f2','#101a5c'],['#3a4a5c','#10161f'],['#c31432','#3d0a2e'],['#0f9b8e','#063d33']];
function grad(name){let h=0;for(const c of name)h=(h*31+c.charCodeAt(0))>>>0;const g=GRADS[h%GRADS.length];
  return `--g1:${g[0]};--g2:${g[1]}`}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}

const ICONS={"home": "<path d=\"m3 9 9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z\"/><path d=\"M9 22V12h6v10\"/>", "box": "<path d=\"M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z\"/><path d=\"m3.3 7 8.7 5 8.7-5\"/><path d=\"M12 22V12\"/>", "disc": "<circle cx=\"12\" cy=\"12\" r=\"10\"/><circle cx=\"12\" cy=\"12\" r=\"2\"/>", "archive": "<rect width=\"20\" height=\"5\" x=\"2\" y=\"3\" rx=\"1\"/><path d=\"M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8\"/><path d=\"M10 12h4\"/>", "palette": "<circle cx=\"13.5\" cy=\"6.5\" r=\".5\" fill=\"currentColor\"/><circle cx=\"17.5\" cy=\"10.5\" r=\".5\" fill=\"currentColor\"/><circle cx=\"8.5\" cy=\"7.5\" r=\".5\" fill=\"currentColor\"/><circle cx=\"6.5\" cy=\"12.5\" r=\".5\" fill=\"currentColor\"/><path d=\"M12 2C6.5 2 2 6.5 2 12s4.5 10 10 10c.926 0 1.648-.746 1.648-1.688 0-.437-.18-.835-.437-1.125-.29-.289-.438-.652-.438-1.125a1.64 1.64 0 0 1 1.668-1.668h1.996c3.051 0 5.555-2.503 5.555-5.554C21.965 6.012 17.461 2 12 2z\"/>", "gear": "<path d=\"M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z\"/><circle cx=\"12\" cy=\"12\" r=\"3\"/>", "logout": "<path d=\"M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4\"/><polyline points=\"16 17 21 12 16 7\"/><line x1=\"21\" x2=\"9\" y1=\"12\" y2=\"12\"/>", "sun": "<circle cx=\"12\" cy=\"12\" r=\"4\"/><path d=\"M12 2v2\"/><path d=\"M12 20v2\"/><path d=\"m4.93 4.93 1.41 1.41\"/><path d=\"m17.66 17.66 1.41 1.41\"/><path d=\"M2 12h2\"/><path d=\"M20 12h2\"/><path d=\"m6.34 17.66-1.41 1.41\"/><path d=\"m19.07 4.93-1.41 1.41\"/>", "moon": "<path d=\"M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z\"/>", "monitor": "<rect width=\"20\" height=\"14\" x=\"2\" y=\"3\" rx=\"2\"/><line x1=\"8\" x2=\"16\" y1=\"21\" y2=\"21\"/><line x1=\"12\" x2=\"12\" y1=\"17\" y2=\"21\"/>", "star": "<polygon points=\"12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2\"/>", "upcircle": "<circle cx=\"12\" cy=\"12\" r=\"10\"/><path d=\"m16 12-4-4-4 4\"/><path d=\"M12 16V8\"/>", "zap": "<polygon points=\"13 2 3 14 12 14 11 22 21 10 12 10 13 2\"/>", "check": "<circle cx=\"12\" cy=\"12\" r=\"10\"/><path d=\"m9 12 2 2 4-4\"/>", "users": "<path d=\"M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2\"/><circle cx=\"9\" cy=\"7\" r=\"4\"/><path d=\"M22 21v-2a4 4 0 0 0-3-3.87\"/><path d=\"M16 3.13a4 4 0 0 1 0 7.75\"/>", "hammer": "<path d=\"m15 12-8.373 8.373a1 1 0 1 1-3-3L12 9\"/><path d=\"m18 15 4-4\"/><path d=\"m21.5 11.5-1.914-1.914A2 2 0 0 1 19 8.172V7l-2.26-2.26a6 6 0 0 0-4.202-1.756L9 2.96l.92.82A6.18 6.18 0 0 1 12 8.4V10l2 2h1.172a2 2 0 0 1 1.414.586L18.5 14.5\"/>", "user": "<path d=\"M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2\"/><circle cx=\"12\" cy=\"7\" r=\"4\"/>", "lock": "<rect width=\"18\" height=\"11\" x=\"3\" y=\"11\" rx=\"2\" ry=\"2\"/><path d=\"M7 11V7a5 5 0 0 1 10 0v4\"/>", "unlock": "<rect width=\"18\" height=\"11\" x=\"3\" y=\"11\" rx=\"2\" ry=\"2\"/><path d=\"M7 11V7a5 5 0 0 1 9.9-1\"/>", "film": "<rect width=\"18\" height=\"18\" x=\"3\" y=\"3\" rx=\"2\"/><path d=\"M7 3v18\"/><path d=\"M3 7.5h4\"/><path d=\"M3 12h18\"/><path d=\"M3 16.5h4\"/><path d=\"M17 3v18\"/><path d=\"M17 7.5h4\"/><path d=\"M17 16.5h4\"/>", "satellite": "<path d=\"M13 7 9 3 5 7l4 4\"/><path d=\"m17 11 4 4-4 4-4-4\"/><path d=\"m8 12 4 4 6-6-4-4Z\"/><path d=\"m16 8 3-3\"/><path d=\"M9 21a6 6 0 0 0-6-6\"/>", "news": "<path d=\"M4 22h16a2 2 0 0 0 2-2V4a2 2 0 0 0-2-2H8a2 2 0 0 0-2 2v16a2 2 0 0 1-4 0V9\"/><path d=\"M18 14h-8\"/><path d=\"M15 18h-5\"/><path d=\"M10 6h8v4h-8V6Z\"/>", "layers": "<path d=\"m12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83Z\"/><path d=\"m22 17.65-9.17 4.16a2 2 0 0 1-1.66 0L2 17.65\"/><path d=\"m22 12.65-9.17 4.16a2 2 0 0 1-1.66 0L2 12.65\"/>", "download": "<path d=\"M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4\"/><polyline points=\"7 10 12 15 17 10\"/><line x1=\"12\" x2=\"12\" y1=\"15\" y2=\"3\"/>", "chev": "<path d=\"m6 9 6 6 6-6\"/>", "panel": "<rect width=\"18\" height=\"18\" x=\"3\" y=\"3\" rx=\"2\"/><path d=\"M9 3v18\"/>"};
Object.assign(ICONS,{"cpu": "<rect x=\"4\" y=\"4\" width=\"16\" height=\"16\" rx=\"2\"/><rect x=\"9\" y=\"9\" width=\"6\" height=\"6\"/><path d=\"M9 2v2M15 2v2M9 20v2M15 20v2M2 9h2M2 15h2M20 9h2M20 15h2\"/>", "swap": "<path d=\"M7 4v13\"/><path d=\"m3 13 4 4 4-4\"/><path d=\"M17 20V7\"/><path d=\"m13 11 4-4 4 4\"/>", "disk": "<ellipse cx=\"12\" cy=\"5\" rx=\"9\" ry=\"3\"/><path d=\"M3 5v14a9 3 0 0 0 18 0V5\"/><path d=\"M3 12a9 3 0 0 0 18 0\"/>", "activity": "<path d=\"M22 12h-4l-3 9L9 3l-3 9H2\"/>"});
function ic(n,s){return '<svg class="ic" width="'+(s||17)+'" height="'+(s||17)+'" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'+ICONS[n]+'</svg>'}
function toast(msg){const t=$('#toast');t.textContent=msg;t.classList.add('show');
  clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('show'),2800)}
function renderUpdBar(){
  let el=document.getElementById('updbar');
  if(!UPDATING.size){if(el)el.remove();return}
  if(!el){el=document.createElement('div');el.id='updbar';el.className='updbar';document.body.appendChild(el)}
  el.innerHTML=[...UPDATING.entries()].map(([k,prog])=>{
    const name=k.slice(k.indexOf(':')+1);
    const m=String(prog).match(/(\d+)%/);
    const pct=m?+m[1]:null;
    return `<div class="t"><b>${esc(name)} 更新中</b><span>${esc(prog)}</span></div>
      <div class="track"><div class="fill${pct===null?' ind':''}" style="width:${pct===null?40:pct}%"></div></div>`;
  }).join('<div style="height:10px"></div>');
}
async function load(force){
  try{const r=await fetch('/api/hosts'+(force?'?force=1':''));
    const d=await r.json();
    if(!d||!Array.isArray(d.hosts))throw new Error(d&&d.error||'数据异常');
    DATA=d;render();return true}
  catch(e){if(DATA&&DATA.hosts){toast('刷新失败，显示上次数据');render()}
    else $('#app').innerHTML='<div class="err">读取失败：'+esc(e.message)+'，稍后点刷新重试</div>';
    return false}
}
async function loadImages(force){
  try{IMAGES=await (await fetch('/api/images'+(force?'?force=1':''))).json();if(PAGE==='images')render()}catch(e){}
}
async function loadOverview(){
  try{OVERVIEW=await (await fetch('/api/overview')).json();if(PAGE==='overview')render()}catch(e){}
}
$('#refreshBtn').onclick=async()=>{
  const btn=$('#refreshBtn');btn.disabled=true;btn.textContent='刷新中…';
  IMAGES=null;OVERVIEW=null;BACKUPS=null;
  const ok=await load(true);
  if(PAGE==='images')await loadImages(true);
  if(PAGE==='overview')await loadOverview();
  if(PAGE==='backup')await loadBackups();
  btn.disabled=false;btn.textContent='刷新';
  if(ok)toast('✓ 已刷新 '+new Date().toLocaleTimeString());
};
$('#q').oninput=()=>{if(PAGE!=='containers'){PAGE='containers';history.replaceState(null,'','#containers');
  document.querySelectorAll('nav button').forEach(x=>x.classList.toggle('on',x.dataset.page==='containers'));
  $('#pageTitle').textContent='容器'}render()};
function filtered(h){
  const q=$('#q').value.trim().toLowerCase();
  return h.containers.filter(c=>
    (FILTER==='all'||(FILTER==='running'&&c.state==='running')||
     (FILTER==='stopped'&&c.state!=='running')||(FILTER==='update'&&c.haveUpdate))&&
    (!q||c.name.toLowerCase().includes(q)||c.image.toLowerCase().includes(q)));
}
function sdCls(c){return c.haveUpdate?'upd':(c.state==='running'?'':'off')}
function posterHTML(h,c){
  const ini=esc(c.name[0].toUpperCase());
  const usage=c.state==='running'&&c.cpu?esc(c.cpu):'';
  return `<div class="poster" tabindex="0" role="button" aria-label="${esc(c.name)}，${c.haveUpdate?(c.state==='running'?'有更新':'有更新·已停止'):(c.state==='running'?'运行中':'已停止')}" style="${grad(c.name)}" onclick="cardClick('${h.id}','${esc(c.name)}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();cardClick('${h.id}','${esc(c.name)}')}">
    <div class="wm">${ini}</div>${selBox(h,c)}<div class="ini">${ini}${iconImg(c)}</div><div class="sd ${sdCls(c)}"></div>
    <b>${esc(c.name)}</b>
    <div class="meta"><span class="pill${c.haveUpdate?' upd':''}">${c.haveUpdate?'有更新':(c.state==='running'?'运行中':'已停止')}</span>
    ${usage?`<span class="usage">${usage}</span>`:''}</div></div>`;
}
function rowHTML(h,c){
  return `<div class="crow" tabindex="0" role="button" aria-label="${esc(c.name)}" onclick="cardClick('${h.id}','${esc(c.name)}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();cardClick('${h.id}','${esc(c.name)}')}">
    ${selBox(h,c)}<div class="cicon" style="${grad(c.name)}">${esc(c.name[0].toUpperCase())}${iconImg(c)}</div><div class="sdot ${sdCls(c)}"></div>
    <div class="grow"><div class="nm">${esc(c.name)}${c.haveUpdate?(BLACKLIST.has(c.name)?'<span class="badge lock">有更新·禁更</span>':(c.state!=='running'?'<span class="badge lock">有更新·已停止</span>':'<span class="badge">有更新</span>')):''}</div>
    <div class="st">${esc(c.status)} · ${esc(c.image)}</div></div>
    <div class="st">${c.cpu?('CPU '+esc(c.cpu)):'—'}<br>${esc(c.mem||'—')}</div></div>`;
}
function cardHTML(h,c){
  const pct=parseFloat(c.memPerc)||0;
  return `<div class="card"><div class="head" tabindex="0" role="button" aria-label="${esc(c.name)} 详情" style="cursor:pointer" onclick="cardClick('${h.id}','${esc(c.name)}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();cardClick('${h.id}','${esc(c.name)}')}" title="查看详情">
    ${selBox(h,c)}<div class="avatar" style="${grad(c.name)}">${esc(c.name[0].toUpperCase())}${iconImg(c)}</div>
    <div style="min-width:0"><div class="name" title="${esc(c.image)}">${esc(c.name)}${c.haveUpdate?(BLACKLIST.has(c.name)?'<span class="badge lock">有更新·禁更</span>':(c.state!=='running'?'<span class="badge lock">有更新·已停止</span>':'<span class="badge">有更新</span>')):''}</div>
    <div class="state ${c.state==='running'?'':'off'}">${esc(c.status)}</div></div></div>
    <div class="mrow2"><span>CPU</span><div class="bar${barLvl(parseFloat(c.cpu)||0)}"><i style="width:${Math.min(parseFloat(c.cpu)||0,100)}%"></i></div><span class="val">${esc(c.cpu||'—')}</span></div>
    <div class="mrow2"><span>内存</span><div class="bar${barLvl(pct)}"><i style="width:${Math.min(pct,100)}%"></i></div><span class="val">${esc(c.mem||'—')}</span></div>
    <div class="actions">${actionBtns(h,c)}</div>
    </div>`;
}
function actionBtns(h,c){
  let b=`<button class="btn main" onclick="showLogs('${h.id}','${esc(c.name)}')">日志</button>`;
  if(c.haveUpdate&&c.state==='running'&&!BLACKLIST.has(c.name))
    b+=`<button class="btn upd" ${UPDATING.has(h.id+':'+c.name)?'disabled':''} onclick="updateContainer('${h.id}','${esc(c.name)}',this)">${UPDATING.has(h.id+':'+c.name)?'更新中':'更新'}</button>`;
  if(c.state==='running'){
    b+=`<button class="btn" onclick="act('${h.id}','${esc(c.name)}','restart')">重启</button>`;
    if(!c.isSelf)b+=`<button class="btn" onclick="act('${h.id}','${esc(c.name)}','stop')">停止</button>`;
  }
  else b+=`<button class="btn" onclick="act('${h.id}','${esc(c.name)}','start')">启动</button>`;
  return b;
}
function hostSection(h,list){
  let inner='';
  if(!list.length)inner='<div class="empty">这一类没有容器</div>';
  else if(STYLE==='poster')inner=`<div class="rail${EXPANDED.has(h.id)?' wrap':''}">${list.map(c=>posterHTML(h,c)).join('')}</div>`;
  else if(STYLE==='classic')inner=`<div class="grid">${list.map(c=>cardHTML(h,c)).join('')}</div>`;
  else inner=`<div class="clist">${list.map(c=>rowHTML(h,c)).join('')}</div>`;
  return `<section class="host"><div class="host-head"><div class="dot ${h.error?'bad':''}"></div>
    <h2>${esc(h.name)}</h2><span class="host-meta">${esc(h.desc)} · ${h.running}/${h.total} 运行中</span>${(()=>{const u=h.containers.filter(updEligible).length;return u?`<button class="expand-btn upd-btn" onclick="updateAll('${h.id}')">${ic('zap',13)} 一键更新 ${u} 个</button>`:''})()}${expandBtn(h.id)}</div>
    ${h.error?`<div class="err">连接失败：${esc(h.error)}</div>`:inner}</section>`;
}

const HIST={};
function fmtRate(b){if(b==null)return '—';if(b<1024)return b+' B/s';if(b<1048576)return (b/1024).toFixed(b<10240?1:0)+' KB/s';return (b/1048576).toFixed(2)+' MB/s'}
function spark(vals,color){
  if(!vals||vals.length<2)return '<svg class="spark"></svg>';
  const max=Math.max(...vals,1),w=100,hh=34;
  const pts=vals.map((v,i)=>`${(i/(vals.length-1)*w).toFixed(1)},${(hh-3-(v/max)*(hh-7)).toFixed(1)}`).join(' ');
  return `<svg class="spark" viewBox="0 0 ${w} ${hh}" preserveAspectRatio="none"><polyline points="${pts}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/></svg>`;
}
const barLvl=v=>v>=90?' crit':v>=75?' warn':'';
function metricCard(o){
  const hist=HIST[o.id]||(HIST[o.id]={cpu:[],net:[],ts:0});
  if(OVERVIEW.ts!==hist.ts){hist.ts=OVERVIEW.ts;
    if(o.cpu_pct!=null){hist.cpu.push(o.cpu_pct);if(hist.cpu.length>30)hist.cpu.shift()}
    if(o.rx_rate!=null){hist.net.push(o.rx_rate+o.tx_rate);if(hist.net.length>30)hist.net.shift()}}
  const cpu=o.cpu_pct,mem=o.mem_pct,disk=o.disk_pct;
  return `<div class="card"><h3>${esc(o.name)}</h3>
  ${o.error?`<div class="err">${esc(o.error)}</div>`:`
  <div class="host-up">运行 ${esc(o.uptime)} · 负载 ${esc(o.load)}</div>
  <div class="metric-grid">
   <div class="metric"><div class="mh">${ic('cpu',16)} CPU / 内存</div>
    <div class="big">${cpu==null?'—':cpu}<small> %</small></div>
    <div class="sub2">CPU${o.iowait_pct>1?' · 等待磁盘 '+o.iowait_pct+'%':''}</div><div class="bar${barLvl(cpu||0)}"><i style="width:${cpu||0}%"></i></div>
    <div class="sub2">内存 ${esc(o.mem)}${mem!=null?' · '+mem+'%':''}</div>
    <div class="bar${barLvl(mem||0)}"><i style="width:${mem||0}%"></i></div></div>
   <div class="metric"><div class="mh">${ic('swap',16)} 实时流量<span class="hb"></span></div>
    <div class="big">${fmtRate(o.rx_rate==null?null:o.rx_rate+o.tx_rate).replace(' ','<small> ')+'</small>'}</div>
    ${spark(hist.net,'#3aa0ff')}
    <div class="sub2"><span style="color:#2ecc71">↑ ${fmtRate(o.tx_rate)}</span> · <span style="color:#3aa0ff">↓ ${fmtRate(o.rx_rate)}</span></div></div>
   <div class="metric"><div class="mh">${ic('disk',16)} 磁盘占用</div>
    <div class="big">${disk||0}<small> %</small></div>
    <div class="bar${barLvl(disk||0)}"><i style="width:${disk||0}%"></i></div>
    <div class="sub2">${esc(o.disk)}</div></div>
   <div class="metric"><div class="mh">${ic('activity',16)} CPU 曲线</div>
    <div class="big">${cpu==null?'—':cpu}<small> %</small></div>
    ${spark(hist.cpu,'#38e1c6')}
    <div class="sub2">最近 ${hist.cpu.length} 次采样 · 负载 ${esc(o.load)}</div></div>
  </div>`}</div>`;
}
function renderOverview(){
  let html='';
  if(STYLE==='command'&&DATA.hosts.length>1){
    html+='<div class="nodes">'+DATA.hosts.map(h=>{
      const p=h.total?Math.round(h.running/h.total*100):0;
      return `<div class="node"><div class="ring" style="--p:${p}%">${h.running}/${h.total}</div>
      <div class="nl"><b>${esc(h.name)}</b> · ${esc(h.desc)}<br>${h.containers.filter(updEligible).length} 个有更新</div></div>`}).join('')+'</div>';
  }
  if(OVERVIEW){
    html+='<div class="health">'+OVERVIEW.hosts.map(metricCard).join('')+'</div>';
  }
  let pinned=[];
  for(const h of DATA.hosts)for(const c of h.containers)if(c.state==='running')pinned.push([h,c]);
  pinned.sort((a,b)=>(parseFloat(b[1].cpu)||0)-(parseFloat(a[1].cpu)||0));pinned=pinned.slice(0,innerWidth<=760?12:8);
  pinned.sort((a,b)=>PINNED.indexOf(a[1].name)-PINNED.indexOf(b[1].name));
  
  if(pinned.length){
    html+=`<section class="host"><div class="host-head"><h2>${ic('star')} 常用</h2></div>`+
      (STYLE==='poster'?`<div class="rail">${pinned.map(([h,c])=>posterHTML(h,c)).join('')}</div>`:
       STYLE==='classic'?`<div class="grid">${pinned.map(([h,c])=>cardHTML(h,c)).join('')}</div>`:
       `<div class="clist">${pinned.map(([h,c])=>rowHTML(h,c)).join('')}</div>`)+'</section>';
  }
  const upd=[];
  for(const h of DATA.hosts)for(const c of h.containers)if(updEligible(c))upd.push([h,c]);
  const updAllowed=upd.filter(([h,c])=>!BLACKLIST.has(c.name));
  html+=`<section class="host"><div class="host-head"><h2>${ic('upcircle')} 待更新</h2>
    <span class="host-meta">${upd.length} 个</span>
    ${updAllowed.length>1?`<button class="dl warn" onclick="updateAll()">${ic('zap',15)} 一键更新全部（${updAllowed.length} 个，逐个进行）</button>`:''}</div>`+
    (upd.length?`<div class="clist">${upd.map(([h,c])=>rowHTML(h,c)).join('')}</div>`
               :'<div class="empty">'+ic('check')+' 全部最新，没有待更新的容器</div>')+'</section>';
  return html;
}
function batchBar(){
  if(!BATCH)return `<div class="batchbar"><span class="sp"></span>
    <button class="expand-btn" onclick="BATCH=true;render()">批量操作</button></div>`;
  const n=SELECTED.size;
  return `<div class="batchbar"><b>已选 ${n} 个</b>
    <button class="chip" onclick="selectAll()">全选</button>
    <button class="chip" onclick="SELECTED.clear();render()">取消选择</button><span class="sp"></span>
    <button class="chip" ${n?'':'disabled'} onclick="batchAct('start')">启动</button>
    <button class="chip" ${n?'':'disabled'} onclick="batchAct('stop')">停止</button>
    <button class="chip" ${n?'':'disabled'} onclick="batchAct('restart')">重启</button>
    <button class="chip" ${n?'':'disabled'} onclick="batchAct('update')">更新</button>
    <button class="chip on" onclick="BATCH=false;SELECTED.clear();render()">退出批量</button></div>`;
}
function selectAll(){for(const h of DATA.hosts)for(const c of filtered(h))SELECTED.add(selKey(h,c));render()}
async function batchAct(action){
  const items=[...SELECTED].map(k=>{const i=k.indexOf(':');return[k.slice(0,i),k.slice(i+1)]});
  const label={start:'启动',stop:'停止',restart:'重启',update:'更新'}[action];
  let list=items;
  if(action==='update'){
    list=items.filter(([hid,name])=>{const h=DATA.hosts.find(x=>x.id===hid);
      const c=h&&h.containers.find(x=>x.name===name);
      return c&&updEligible(c)});
    if(!list.length){toast('所选容器里没有可更新的（无更新或在禁更名单）');return}
  }
  if(action==='stop')list=list.filter(([hid,name])=>!isSelfContainer(hid,name));
  if(!list.length){toast('所选容器里没有可'+label+'的');return}
  if(!await askConfirm(`确定${label}这 ${list.length} 个容器？\n${list.map(x=>x[1]).join('、')}`))return;
  let ok=0,fail=[];
  for(const[hid,name]of list){
    toast(`正在${label} ${name}（${ok+fail.length+1}/${list.length}）…`);
    try{
      const r=await fetch(action==='update'?'/api/update':'/api/action',
        {method:'POST',headers:{'Content-Type':'application/json'},
         body:JSON.stringify(action==='update'?{host:hid,container:name}:{host:hid,container:name,action})});
      const d=await r.json();
      if(!d.ok){fail.push(name);continue}
      if(action==='update'){
        UPDATING.set(hid+':'+name,'…');render();renderUpdBar();
        const done=await waitUpdated(hid,name);
        UPDATING.delete(hid+':'+name);render();renderUpdBar();
        done?ok++:fail.push(name);
      }else ok++;
    }catch(e){fail.push(name)}
  }
  toast(`${label}完成：成功 ${ok} 个${fail.length?'，失败 '+fail.join('、'):''}`);
  BATCH=false;SELECTED.clear();setTimeout(()=>load(true),1200);
}
function renderImages(){
  if(!IMAGES)return '<div class="loading">正在读取镜像…</div>';
  const tot={all:0,used:0,unused:0,untagged:0};
  for(const h of IMAGES.hosts){tot.all+=h.images.length;tot.used+=h.used||0;
    tot.unused+=h.unused||0;tot.untagged+=h.untagged||0}
  const chips=[['all','全部'],['used','使用中'],['unused','未使用'],['untagged','无 Tag']]
    .map(([k,l])=>`<button class="chip${IMGFILTER===k?' on':''}" onclick="IMGFILTER='${k}';render()">${l} ${tot[k]}</button>`).join('');
  const match=i=>IMGFILTER==='all'||(IMGFILTER==='used'&&i.used)||
    (IMGFILTER==='unused'&&!i.used)||(IMGFILTER==='untagged'&&i.untagged);
  return `<div class="chipbar">${chips}</div>`+IMAGES.hosts.map(h=>{
    const list=h.images.filter(match);
    return `<section class="host"><div class="host-head"><h2>${esc(h.name)}</h2>
    <span class="host-meta">${h.images.length} 个镜像 · 使用中 ${h.used||0} · 未使用 ${h.unused||0} · 无 Tag ${h.untagged||0}</span>
    ${h.unused?`<button class="dl warn" onclick="cleanImages('${h.id}','unused')">一键清理未使用（${h.unused}）</button>`:''}
    ${h.untagged?`<button class="dl warn" onclick="cleanImages('${h.id}','untagged')">清理无 Tag（${h.untagged}）</button>`:''}</div>
    ${h.disk&&h.disk.total?`<div class="panel diskcard" style="margin:0 0 14px">
      <span><b>磁盘</b> <span class="big">${h.disk.pct}%</span></span>
      <div class="bar${barLvl(h.disk.pct)}"><i style="width:${h.disk.pct}%"></i></div>
      <span style="color:var(--muted);font-size:13px">已用 ${h.disk.used}G / ${h.disk.total}G${h.img_df&&h.img_df.size?` · 镜像占用 ${esc(h.img_df.size)} · 可回收 ${esc(h.img_df.reclaimable)}`:''}</span>
    </div>`:''}
    ${h.error?`<div class="err">${esc(h.error)}</div>`:
    list.length?`<div class="panel" style="margin-top:0">${list.map(i=>`<div class="imgrow">
      <span class="nm" style="cursor:pointer" title="查看详情" onclick="showImageDetail('${h.id}','${esc(i.id)}','${esc(i.name)}')">${esc(i.name)}${i.untagged?'<span class="badge">无 Tag</span>':''}${i.used?'':'<span class="badge">未使用</span>'}</span>
      <span class="sz">${esc(i.size)} · ${esc(i.created)}${i.used?'':`<button class="imgdel" onclick="deleteImage('${h.id}','${esc(i.id)}','${esc(i.name)}')">删除</button>`}</span></div>`).join('')}</div>`
    :'<div class="empty">这一类没有镜像</div>'}
    </section>`}).join('');
}
async function showImageDetail(host,id,name){
  $('#modalTitle').textContent='镜像详情 · '+name;
  $('#modalBody').innerHTML='<div class="empty">正在读取…</div>';
  $('#modal').classList.add('open');
  try{
    const d=await (await fetch(`/api/image-detail?host=${host}&image=${encodeURIComponent(id)}`)).json();
    if(d.error){$('#modalBody').innerHTML=`<div class="err">读取失败：${esc(d.error)}</div>`;return}
    const row=(k,v)=>v?`<div class="meta"><span>${k}</span><b style="word-break:break-all">${esc(v)}</b></div>`:'';
    $('#modalBody').innerHTML=`<div class="detail">
      ${row('标签',(d.tags||[]).join('、'))}${row('ID',d.id)}${row('创建时间',d.created)}
      ${row('大小',d.size)}${row('系统/架构',[d.os,d.arch].filter(Boolean).join(' / '))}
      ${row('入口',d.entrypoint)}${row('默认命令',d.cmd)}
      ${row('环境变量',d.env_count?d.env_count+' 个':'')}
      ${row('被容器引用',(d.used_by||[]).join('、')||'没有容器在用')}
      <div class="meta"><span>镜像层</span><b>${(d.layers||[]).length} 层</b></div>
      <div style="max-height:38vh;overflow:auto;margin-top:8px">${(d.layers||[]).map(l=>
        `<div class="imgrow"><span class="nm" style="font-size:12px">${esc(l.by)}</span>
         <span class="sz">${esc(l.size)} · ${esc(l.since)}</span></div>`).join('')}</div>
    </div>`;
  }catch(e){$('#modalBody').innerHTML=`<div class="err">请求失败：${esc(e.message)}</div>`}
}
function cleanImages(host,kind){
  const h=IMAGES.hosts.find(x=>x.id===host);
  const list=h.images.filter(i=>kind==='unused'?!i.used:i.untagged&&!i.used);
  if(!list.length){toast('没有可清理的');return}
  $('#modalTitle').textContent=(kind==='unused'?'清理未使用的镜像':'清理无 Tag 镜像')+' · '+h.name;
  $('#modalBody').innerHTML=`<div class="detail">
    <div class="meta"><span>将删除</span><b>${list.length} 个镜像，不可恢复（需要时重新拉取）</b></div>
    <div style="max-height:46vh;overflow:auto;margin:10px 0">${list.map(i=>
      `<div class="imgrow"><span class="nm" style="cursor:pointer" title="查看详情" onclick="showImageDetail('${h.id}','${esc(i.id)}','${esc(i.name)}')">${esc(i.name)}</span><span class="sz">${esc(i.size)}</span></div>`).join('')}</div>
    <div class="actions"><button class="btn" onclick="closeModal()">取消</button>
    <button class="btn upd" onclick="doCleanImages('${host}','${kind}')">确认删除 ${list.length} 个</button></div></div>`;
  $('#modal').classList.add('open');
}
async function doCleanImages(host,kind){
  const h=IMAGES.hosts.find(x=>x.id===host);
  const ids=h.images.filter(i=>kind==='unused'?!i.used:i.untagged&&!i.used).map(i=>i.id);
  closeModal();toast(`正在清理 ${ids.length} 个镜像…`);
  try{
    const r=await fetch('/api/delete-images',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({host,images:ids})});
    const d=await r.json();toast(d.msg||(d.ok?'清理完成':'清理失败'));
  }catch(e){toast('请求失败：'+e.message)}
  IMAGES=null;loadImages(true);
}
async function deleteImage(host,id,name){
  if(!await askConfirm(`确定删除镜像 ${name}？\n删了需要时要重新拉取。`))return;
  try{
    const r=await fetch('/api/delete-image',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({host,image:id})});
    const d=await r.json();toast(d.ok?'镜像已删除':'删除失败：'+d.msg);
  }catch(e){toast('请求失败：'+e.message)}
  IMAGES=null;loadImages(true);
}
let BACKUPS=null;
async function loadBackups(){try{BACKUPS=(await (await fetch('/api/backups')).json()).backups||[]}catch(e){BACKUPS=[]}
  if(PAGE==='backup')render()}
async function createBackup(host){
  toast('正在创建备份…');
  try{const d=await (await fetch('/api/backup-create',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({host})})).json();
    toast(d.ok?`备份完成：${d.containers} 个容器`:'备份失败：'+d.msg);
  }catch(e){toast('请求失败：'+e.message)}
  loadBackups();
}
async function deleteBackup(file){
  if(!await askConfirm('删除这个备份？'))return;
  await fetch('/api/backup-delete',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({file})});
  toast('备份已删除');loadBackups();
}
async function restoreBackup(file){
  if(!await askConfirm('恢复这个备份？已存在的容器会跳过，只重建缺失的。'))return;
  toast('正在恢复…');
  try{const d=await (await fetch('/api/backup-restore',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({file})})).json();
    toast(d.ok?`恢复完成：新建 ${d.created.length} 个，跳过 ${d.skipped.length} 个${d.failed.length?'，失败 '+d.failed.length+' 个':''}`:'恢复失败：'+d.msg);
  }catch(e){toast('请求失败：'+e.message)}
  load(true);
}
let VOLUMES=null,NETWORKS=null,EVENTS=null,EVENTS_LOADING=false,EVENTS_EXPANDED=false,RESTAB='volumes';
async function loadVolumes(){try{VOLUMES=await (await fetch('/api/volumes')).json()}catch(e){VOLUMES={hosts:[]}}
  if(PAGE==='resources')render()}
async function loadNetworks(){try{NETWORKS=await (await fetch('/api/networks')).json()}catch(e){NETWORKS={hosts:[]}}
  if(PAGE==='resources')render()}
async function deleteVolume(host,name){
  if(!await askConfirm(`删除卷 ${name}？\n卷里的数据会一起删掉，不可恢复。`,'删除'))return;
  try{const r=await fetch('/api/delete-volume',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({host,name})});const d=await r.json();
    toast(d.ok?'卷已删除':'删除失败：'+d.msg)}catch(e){toast('请求失败：'+e.message)}
  VOLUMES=null;loadVolumes();
}
async function pruneAnonVolumes(host,count){
  if(!await askConfirm(`清理 ${count} 个无主匿名卷？\n只删随机名的匿名卷，有名字的卷不动。数据不可恢复。`,'清理'))return;
  try{const r=await fetch('/api/prune-volumes',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({host})});const d=await r.json();toast(d.msg||(d.ok?'已清理':'清理失败'))}
  catch(e){toast('请求失败：'+e.message)}
  VOLUMES=null;loadVolumes();
}
async function deleteNetwork(host,name){
  if(!await askConfirm(`删除空网络 ${name}？\n没有容器在用，删掉不影响服务。`,'删除'))return;
  try{const r=await fetch('/api/delete-network',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({host,name})});const d=await r.json();toast(d.ok?'已删除':('删除失败：'+(d.msg||'')))}
  catch(e){toast('请求失败：'+e.message)}
  NETWORKS=null;loadNetworks();
}
function renderResources(){
  const tabs=`<div class="batchbar" style="justify-content:flex-start">
    <button class="chip${RESTAB==='volumes'?' on':''}" onclick="RESTAB='volumes';render()">卷</button>
    <button class="chip${RESTAB==='networks'?' on':''}" onclick="RESTAB='networks';render()">网络</button>
</div>
    <div class="hint">${RESTAB==='volumes'
      ?'卷是容器存数据的地方，类似硬盘分区。显示「无主」的没有容器在用，可以删除释放空间；「使用中」的不要动。名字是一串乱码的是匿名卷，清理按钮只删无主的匿名卷。'
      :'网络是容器之间通信的通道。没有容器的空网络是以前项目留下的，可以删除；有容器的不要动。bridge、host、none 是系统内置的，删不掉也不用删。'}</div>`;
  if(RESTAB==='volumes'){
    if(VOLUMES===null){loadVolumes();return tabs+'<div class="empty">正在读取卷…</div>'}
    return tabs+VOLUMES.hosts.map(h=>`<section class="host"><div class="host-head"><h2>${esc(h.name)}</h2>
      <span class="host-meta">${h.volumes.length} 个卷 · ${h.dangling} 个无主</span>
      ${(()=>{const n=h.volumes.filter(v=>v.dangling&&v.anonymous).length;return n?`<button class="expand-btn upd-btn" onclick="pruneAnonVolumes('${h.id}',${n})">清理无主匿名卷 ${n} 个</button>`:''})()}</div>
      ${h.error?`<div class="err">读取失败：${esc(h.error)}</div>`:
      h.volumes.length?`<div class="panel" style="margin-top:0">${h.volumes.map(v=>`
        <div class="row"><span style="min-width:0;overflow-wrap:anywhere"><b style="word-break:break-all">${esc(v.anonymous?v.name.slice(0,12)+'…（匿名卷）':v.name)}</b>
        <br><small style="color:var(--muted)">${esc(v.size||'大小未知')} · ${v.dangling?'无主（没有容器在用）':'使用中：'+esc(v.used_by.join('、')||'—')}</small></span>
        ${v.dangling?`<button class="btn danger" style="flex:none" onclick="deleteVolume('${h.id}','${esc(v.name)}')">删除</button>`:''}
        </div>`).join('')}</div>`:'<div class="empty">没有卷</div>'}</section>`).join('');
  }
  if(NETWORKS===null){loadNetworks();return tabs+'<div class="empty">正在读取网络…</div>'}
  return tabs+NETWORKS.hosts.map(h=>`<section class="host"><div class="host-head"><h2>${esc(h.name)}</h2>
    <span class="host-meta">${h.networks.length} 个网络</span></div>
    ${h.error?`<div class="err">读取失败：${esc(h.error)}</div>`:
    `<div class="panel" style="margin-top:0">${h.networks.map(n=>`
      <div class="row"><span style="min-width:0;overflow-wrap:anywhere"><b>${esc(n.name)}</b>
      <br><small style="color:var(--muted)">${esc(n.driver)}${n.subnets.length?' · '+esc(n.subnets.join('、')):''} · ${n.containers.length?n.containers.length+' 个容器：'+esc(n.containers.join('、')):'没有容器'}</small></span>
      ${!n.containers.length&&!['bridge','host','none'].includes(n.name)?`<button class="btn danger" style="flex:none" onclick="deleteNetwork('${h.id}','${esc(n.name)}')">删除</button>`:''}
      </div>`).join('')}</div>`}
    </section>`).join('');
}
async function loadDetailExtra(host,name){
  const el=document.getElementById('detailExtra');if(!el)return;
  try{
    const d=await (await fetch(`/api/container-detail?host=${host}&container=${encodeURIComponent(name)}`)).json();
    if(d.error){el.innerHTML=`<div class="meta"><span>详情</span><b>读取失败：${esc(d.error)}</b></div>`;return}
    const row=(k,v)=>v?`<div class="meta"><span>${k}</span><b style="word-break:break-all">${esc(v)}</b></div>`:'';
    const list=(k,arr)=>arr&&arr.length?`<div class="meta"><span>${k}</span><b style="word-break:break-all">${arr.map(esc).join('<br>')}</b></div>`:'';
    el.innerHTML=row('创建时间',d.created&&new Date(d.created).toLocaleString())
      +row('启动时间',d.started&&new Date(d.started).toLocaleString())
      +row('重启策略',d.restart)+row('网络模式',d.network_mode)
      +list('所在网络',d.networks)
      +(d.ports&&d.ports.length?`<div class="meta"><span>端口</span><b style="word-break:break-all">${d.ports.map(p=>{
        const w=webPorts(p)[0];return w?`<a target="_blank" rel="noopener" style="color:var(--accent)" href="${portUrl(w)}">${esc(p)}</a>`:esc(p)}).join('<br>')}</b></div>`:'')
      +list('挂载',d.mounts)
      +(d.mem_limit?row('内存上限',(d.mem_limit/1073741824).toFixed(1)+' GB'):'')
      +row('命令',(d.entrypoint+' '+d.cmd).trim())
      +(d.env&&d.env.length?`<details style="margin:8px 0"><summary style="cursor:pointer;color:var(--muted);font-size:13px">环境变量（${d.env.length} 个）</summary>
        <pre style="white-space:pre-wrap;word-break:break-all;font-size:12px;color:var(--muted)">${d.env.map(esc).join('\n')}</pre></details>`:'');
  }catch(e){el.innerHTML=`<div class="meta"><span>详情</span><b>读取失败</b></div>`}
}
function openTerminal(host,name){
  $('#modalTitle').textContent=name+' · 终端';
  $('#modalBody').innerHTML=`<div class="detail">
    <pre id="termOut" style="background:#0b0f16;color:#d6e2f0;border-radius:10px;padding:12px;min-height:220px;max-height:50vh;overflow:auto;white-space:pre-wrap;word-break:break-all;font-size:12.5px">在容器里执行命令，例如 ls /、env、cat /etc/os-release。命令在 sh 里运行，单次最长 60 秒。</pre>
    <div style="display:flex;gap:8px;margin-top:10px">
      <input id="termCmd" placeholder="输入命令，回车执行" style="flex:1;padding:10px 12px;border-radius:10px;border:1px solid var(--border);background:var(--card);color:var(--text);font-size:14px">
      <button class="btn main" style="flex:none;padding:10px 18px" onclick="runTerm('${host}','${esc(name)}')">执行</button>
    </div></div>`;
  $('#modal').classList.add('open');
  const inp=document.getElementById('termCmd');inp.focus();
  inp.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.isComposing)runTerm(host,name)});
}
async function runTerm(host,name){
  const inp=document.getElementById('termCmd'),out=document.getElementById('termOut');
  const cmd=inp.value.trim();if(!cmd)return;
  inp.value='';out.textContent+='\n$ '+cmd+'\n执行中…';
  try{
    const r=await fetch('/api/exec',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({host,container:name,cmd})});const d=await r.json();
    out.textContent=out.textContent.replace(/\n执行中…$/,'')+'\n'+(d.msg||'');
  }catch(e){out.textContent+='\n请求失败：'+e.message}
  out.scrollTop=out.scrollHeight;inp.focus();
}
function renderBackup(){
  if(BACKUPS===null){loadBackups();return '<div class="empty">正在读取备份…</div>'}
  const fmtT=ts=>new Date(ts*1000).toLocaleString();
  const fmtS=n=>n>1048576?(n/1048576).toFixed(1)+' MB':Math.max(1,Math.round(n/1024))+' KB';
  return `<div class="panel">
    <div class="row"><span class="k">备份内容</span><span>全部容器的完整创建参数（镜像、环境变量、端口、挂载、网络、重启策略）</span></div>
    <div class="row"><span class="k">恢复方式</span><span>备份存为 JSON 快照，点「恢复」重建缺失容器；YAML 是点按钮时从备份现导出的 compose 文件，不单独保存</span></div>
    <div class="row"><span class="k">敏感信息</span><span>备份含环境变量值，只存面板本机（权限 600），请勿外传</span></div></div>
  ${DATA.hosts.map(h=>`<section class="host"><div class="host-head"><h2>${esc(h.name)}</h2>
    <span class="host-meta">${h.total} 个容器</span>
    <button class="btn main" style="flex:none;margin-left:auto;padding:8px 20px" onclick="createBackup('${h.id}')">创建备份</button></div></section>`).join('')}
  <section class="host"><div class="host-head"><h2>已有备份</h2>
    <span class="host-meta">${BACKUPS.length} 个</span></div>
  ${BACKUPS.length?`<div class="panel" style="margin-top:0">${BACKUPS.map(b=>`
    <div class="row"><span><b>${esc(b.file)}</b><br><small style="color:var(--muted)">${fmtT(b.created_at)} · ${b.containers} 个容器 · ${fmtS(b.size)}</small></span>
    <span style="display:flex;gap:8px;flex:none">
      <button class="btn" onclick="restoreBackup('${esc(b.file)}')">恢复</button>
      <a class="btn" href="/api/backup-yaml?file=${encodeURIComponent(b.file)}" download style="text-decoration:none">YAML</a>
      <button class="btn danger" onclick="deleteBackup('${esc(b.file)}')">删除</button>
    </span></div>`).join('')}</div>`:'<div class="empty">还没有备份，点上面「创建备份」</div>'}
  </section>`;
}
function eventsSection(){
  if(EVENTS===null){
    if(!EVENTS_LOADING){EVENTS_LOADING=true;
      fetch('/api/events').then(r=>r.json()).then(d=>{EVENTS=d.events||[];EVENTS_LOADING=false;if(PAGE==='about')render()})
      .catch(()=>{EVENTS=[];EVENTS_LOADING=false;if(PAGE==='about')render()});}
    return '<div class="empty">正在读取记录…</div>'}
  if(!EVENTS.length)return '<div class="panel" style="margin-top:0"><div class="row"><span class="k">还没有操作记录</span></div></div>';
  const shown=EVENTS_EXPANDED?EVENTS:EVENTS.slice(0,10);
  return '<div class="panel" style="margin-top:0">'+shown.map(e=>`
    <div class="row"><span style="min-width:0;overflow-wrap:anywhere"><b>${esc(e.action)}</b> <small style="color:var(--muted)">${esc(e.target||'')}</small>
    <br><small style="color:var(--muted)">${esc(e.time)}${e.ok?'':' · 失败：'+esc(e.msg||'')}</small></span>
    <span class="badge ${e.ok?'ok':'warn'}" style="flex:none">${e.ok?'成功':'失败'}</span></div>`).join('')
    +(EVENTS.length>10?`<div class="row" style="justify-content:center"><button class="btn" style="flex:none;padding:6px 22px" onclick="EVENTS_EXPANDED=!EVENTS_EXPANDED;render()">${EVENTS_EXPANDED?'收起，只看最近 10 条':'查看全部 '+EVENTS.length+' 条'}</button></div>`:'')
    +'</div>';
}
function renderAbout(){
  const styles=[['poster','海报墙','分组横排，像选片一样选容器'],
    ['command','指挥舱','深空蓝节点光环，晚上看最舒服'],
    ['minimal','极简排版','黑白粗线大数字，信息密度最高'],
    ['classic','经典卡片','最初的卡片列表']];
  return `<div class="panel">
    <div class="row"><span class="k">面板版本</span><span class="ver">v__PANEL_VERSION__</span></div>
    <div class="row"><span class="k">${ic('news',15)} 更新日志</span><button class="btn" style="flex:none;padding:6px 16px" onclick="showChangelog(CHANGELOG)">查看</button></div>
    <div class="row"><span class="k">${ic('users',15)} 作者</span><b>Speedo</b></div>
    <div class="row"><span class="k">${ic('hammer',15)} 构建日期</span><b>2026-12-14</b></div>
    <div class="row"><span class="k">${ic('disk',15)} 容器备份</span><button class="btn" style="flex:none;padding:6px 16px" onclick="gotoPage('backup')">备份管理</button></div>
    <div class="row"><span class="k">${ic('star',15)} 界面风格</span><button class="btn" style="flex:none;padding:6px 16px" onclick="gotoPage('styles')">选择风格</button></div>
    <div class="row"><span class="k">${ic('star',15)} 容器图标</span><span style="display:flex;gap:8px"><button class="btn${ICON_MODE!=='real'?' main':''}" style="flex:none;padding:6px 16px" onclick="setIconMode('letter')">首字母</button><button class="btn${ICON_MODE==='real'?' main':''}" style="flex:none;padding:6px 16px" onclick="setIconMode('real')">真实图标</button></span></div>
    <div class="row"><span class="k">${ic('user',15)} 登录状态</span><button class="btn" style="flex:none;padding:6px 16px" onclick="logout()">退出登录</button></div></div>
  <section class="host"><div class="host-head"><h2>${ic('user')} 账号管理</h2>
    <span class="host-meta">改完需要用新账号重新登录</span></div>
  <div class="panel" style="margin-top:0">
    <div class="row"><span class="k">当前密码</span><input id="acc-cur" type="password" autocomplete="current-password" placeholder="必填，确认是你本人" style="background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:9px;padding:8px 12px;font-size:14px;width:190px"></div>
    <div class="row"><span class="k">新用户名</span><input id="acc-user" autocomplete="username" placeholder="不改就留空" style="background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:9px;padding:8px 12px;font-size:14px;width:190px"></div>
    <div class="row"><span class="k">新密码</span><input id="acc-new" type="password" autocomplete="new-password" placeholder="不改就留空，至少 8 位" style="background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:9px;padding:8px 12px;font-size:14px;width:190px"></div>
    <div class="row"><span class="k"></span><button class="btn main" style="flex:none;padding:8px 26px" onclick="changeAccount()">保存账号</button></div>
  </div></section>
  <section class="host"><div class="host-head"><h2>${ic('lock')} 禁止更新名单</h2>
    <span class="host-meta">名单里的容器不出现更新按钮，一键更新也会跳过；在容器详情里可添加</span></div>
  <div class="panel" style="margin-top:0">${BLACKLIST.size?[...BLACKLIST].sort().map(n=>
    `<div class="row"><b>${esc(n)}</b><button class="btn" style="flex:none;padding:6px 16px" onclick="toggleBlacklist('${esc(n)}')">移除</button></div>`).join('')
    :'<div class="row"><span class="k">名单为空，所有容器都可更新</span></div>'}</div></section>
  <section class="host"><div class="host-head"><h2>${ic('news')} 操作记录</h2>
    <span class="host-meta">面板里做过的操作：更新、删除、清理、备份、终端、登录等，最近 200 条</span></div>
  ${eventsSection()}</section>
`;
}

function renderStyles(){
  const cards=[
   ['poster','海报墙','分组横排，像选片一样选容器',
    `<div class="mock mock-poster"><div class="rail">
      ${[['myapp','0.02%',0],['database','0.87%',1],['web','0.03%',3],['files','0.11%',2]].map(([n,u,gi])=>`<div class="poster" style="--g1:${GRADS[gi][0]};--g2:${GRADS[gi][1]}">
      <div class="wm">${n[0].toUpperCase()}</div><div class="ini">${n[0].toUpperCase()}</div><div class="sd"></div><b>${n}</b>
      <div class="meta"><span class="pill">运行中</span><span class="usage">${u}</span></div></div>`).join('')}
     </div></div>`],
   ['command','指挥舱','深空蓝节点光环，晚上看最舒服',
    `<div class="mock mock-command"><div class="ring" style="--p:98%">50/51</div>
     <div class="nl"><b>本机</b><br>0 个有更新</div></div>`],
   ['minimal','极简排版','黑白粗线大数字，信息密度最高',
    `<div class="mock mock-minimal">
     <div class="mrow"><span class="big">51</span><span>运行中 50 · 更新 0</span></div>
     <div class="mrow"><span>● myapp</span><span>CPU 0.02%</span></div>
     <div class="mrow"><span>● database</span><span>CPU 0.86%</span></div></div>`],
   ['classic','经典卡片','最初的卡片列表，按钮都在卡上',
    `<div class="mock mock-classic"><div class="mcard"><b>myapp</b>
     <div style="color:#2ecc71;font-size:12px;margin-top:2px">Up 2 days</div>
     <div class="mbar"><i></i></div>
     <div class="mmeta"><span>CPU 0.02%</span><span>1.66GiB / 4GiB</span></div></div></div>`],
  ];
  return `<div class="sub" style="margin-top:14px">点选即切换，自动记住；四种风格共用同一套数据和操作</div>
  <div class="stylegrid">${cards.map(([v,title,desc,mock])=>
    `<button class="stylecard ${STYLE===v?'on':''}" onclick="setStyle('${v}')">
     ${STYLE===v?'<span class="cur">✓ 当前</span>':''}<b>${ic({poster:'film',command:'satellite',minimal:'news',classic:'layers'}[v])} ${title}</b><small>${desc}</small>${mock}</button>`).join('')}
  </div>`;
}
function setStyle(v){STYLE=v;document.body.dataset.style=v;localStorage.setItem('style',v);render();toast('已切换样式')}
function render(){
  if(!DATA)return;
  let totalRun=0,totalAll=0,totalUpd=0;
  for(const h of DATA.hosts){totalRun+=h.running;totalAll+=h.total;
    totalUpd+=h.containers.filter(updEligible).length}
  $('#stTotal').textContent=totalAll;$('#stRunning').textContent=totalRun;
  $('#stStopped').textContent=totalAll-totalRun;$('#stUpdate').textContent=totalUpd;
  document.body.classList.toggle('single-host',DATA.hosts.length===1);
  $('#summary').textContent=`${DATA.hosts.map(x=>x.name).join(' + ')} · 数据更新于 ${new Date(DATA.ts*1000).toLocaleTimeString()}`;
  $('#statsbar').style.display=(PAGE==='overview'||PAGE==='containers')?'grid':'none';
  $('#q').style.display=PAGE==='containers'?'':'none';
  let html='';
  if(PAGE==='overview')html=renderOverview();
  else if(PAGE==='containers'){const secs=DATA.hosts.map(h=>[h,filtered(h)]).filter(([,l])=>l.length);html=batchBar()+(secs.length?secs.map(([h,l])=>hostSection(h,l)).join(''):'<div class="empty">没有符合条件的容器</div>')}
  else if(PAGE==='images')html=renderImages();
  else if(PAGE==='backup')html=renderBackup();
  else if(PAGE==='resources')html=renderResources();
  else if(PAGE==='styles')html=renderStyles();
  else html=renderAbout();
  $('#app').innerHTML=html;
}

function webPorts(s){
  const seen=new Set(),out=[];
  for(const m of String(s||'').matchAll(/:(\d+)(?:->|\s*→)/g)){
    const p=+m[1];if(seen.has(p))continue;seen.add(p);
    out.push({port:p,https:[443,8443,9443].includes(p)});
  }
  return out;
}
function portUrl(w){return `${w.https?'https':'http'}://${location.hostname}:${w.port}`}
function openDetail(host,name){
  const h=DATA.hosts.find(x=>x.id===host),c=h&&h.containers.find(x=>x.name===name);
  if(!c)return;
  $('#modalTitle').textContent=c.name;
  $('#modalBody').innerHTML=`<div class="detail">
    <div class="meta"><span>状态</span><b>${esc(c.status)}</b></div>
    <div class="meta"><span>镜像</span><b>${esc(c.image)}</b></div>
    <div class="meta"><span>CPU</span><b>${esc(c.cpu||'—')}</b></div>
    <div class="meta"><span>内存</span><b>${esc(c.mem||'—')}</b></div>
    ${c.haveUpdate?'<div class="meta"><span>更新</span><b style="color:#e67e22">有新版本</b></div>':''}
    <div class="meta"><span>更新自查</span><b>${c.selfUpdate===true?'<span style="color:#e67e22">有新版本</span>':c.selfUpdate===false?'已最新':'未知'+(c.selfNote?'（'+esc(c.selfNote)+'）':'')}</b></div>
    <div id="detailExtra"><div class="meta"><span>详情</span><b>读取中…</b></div></div>
    <div class="actions">${actionBtns(h,c)}</div>
    ${webPorts(c.ports).length?`<div class="actions">${webPorts(c.ports).map(w=>
      `<a class="btn" style="text-decoration:none" target="_blank" rel="noopener" href="${portUrl(w)}">打开网页 :${w.port}</a>`).join('')}</div>`:''}
    <div class="actions"><button class="btn" onclick="openTerminal('${host}','${esc(c.name)}')">终端</button></div>
    <div class="actions"><button class="btn" onclick="toggleBlacklist('${esc(c.name)}')">${BLACKLIST.has(c.name)?ic('unlock',15)+' 允许更新（当前已禁止）':ic('lock',15)+' 禁止更新这个容器'}</button></div></div>`;
  $('#modal').classList.add('open');
  loadDetailExtra(host,name);
}
async function act(host,name,action){
  const label={start:'启动',stop:'停止',restart:'重启'}[action];
  if(action!=='start'&&!await askConfirm(`确定${label} ${name}？`))return;
  toast(`正在${label} ${name}…`);
  try{
    const r=await fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({host,container:name,action})});
    const d=await r.json();
    toast(d.ok?`${name} 已${label}`:`${label}失败：${d.msg}`);
  }catch(e){toast('请求失败：'+e.message)}
  closeModal();setTimeout(()=>load(true),1200);
}
function isSelfContainer(host,name){
  const h=DATA&&DATA.hosts.find(x=>x.id===host);
  const c=h&&h.containers.find(x=>x.name===name);
  return !!(c&&c.isSelf);
}
async function selfUpdateFlow(host,name){
  // Panel will disconnect while the helper recreates it. Poll /health
  // (public) until a new process instance answers, then reload so the
  // new version + changelog popup show. No error toasts while down.
  let before=null;
  try{before=await (await fetch('/health')).json()}catch(e){}
  const ov=document.createElement('div');
  ov.style.cssText='position:fixed;inset:0;z-index:80;background:rgba(8,12,20,.55);display:grid;place-items:center;padding:20px';
  ov.innerHTML=`<div style="background:var(--card);color:var(--text);border:1px solid var(--border);border-radius:18px;padding:26px 28px;max-width:420px;width:100%;text-align:center;box-shadow:var(--shadow)">
    <div style="font-size:17px;font-weight:700;margin-bottom:8px">面板更新中</div>
    <div id="selfUpdMsg" style="color:var(--muted);font-size:14px;line-height:1.6">正在拉取新镜像，面板会短暂断开，完成后自动重连，请不要关闭页面。</div></div>`;
  document.body.appendChild(ov);
  const msg=t=>{const el=document.getElementById('selfUpdMsg');if(el)el.textContent=t};
  const t0=Date.now();let sawDown=false;
  const timer=setInterval(async()=>{
    try{
      const st=await (await fetch(`/api/update-status?host=${host}&container=${encodeURIComponent(name)}`)).json().catch(()=>null);
      if(st&&st.state==='failed'){clearInterval(timer);ov.remove();toast('面板自更新失败：'+(st.msg||''));load(true);return}
      if(st&&st.state==='done'){clearInterval(timer);ov.remove();toast('✓ '+(st.msg||'面板已是最新'));load(true);return}
      if(st&&st.progress)msg(st.progress+' 面板会短暂断开，完成后自动重连，请不要关闭页面。');
    }catch(e){sawDown=true;msg('面板重建中，正在等待重新连接…')}
    try{
      const h=await (await fetch('/health')).json();
      if(h&&before&&h.instance&&h.instance!==before.instance){
        clearInterval(timer);
        let result=null;
        try{result=await (await fetch('/api/self-update-status')).json()}catch(e){}
        if(result&&result.ok===false&&result.ts*1000>t0-60000){
          ov.remove();toast('面板自更新失败，已恢复旧版：'+(result.msg||''));
          setTimeout(()=>location.reload(),1600);return;
        }
        msg('已重连到新版本 v'+h.version+'，正在刷新…');
        setTimeout(()=>location.reload(),700);return;
      }
    }catch(e){sawDown=true;msg('面板重建中，正在等待重新连接…')}
    if(Date.now()-t0>600000){
      clearInterval(timer);ov.remove();
      toast('面板更新时间较长，请稍后手动刷新确认');load(true);
    }
  },2000);
}
async function updateContainer(host,name,btn){
  const self=isSelfContainer(host,name);
  if(!await askConfirm(self
    ?`确定更新面板自身？\n会拉取新镜像并由临时辅助容器按原参数重建面板，期间面板短暂断开，完成后自动重连。账号和数据保留，失败自动回滚旧版。`
    :`确定更新 ${name}？\n会拉取新镜像并按原参数重建容器，期间服务会短暂中断。`))return;
  btn.disabled=true;btn.textContent='更新中…';
  try{
    const r=await fetch('/api/update',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({host,container:name})});
    const d=await r.json();
    if(!d.ok){toast(`更新失败：${d.msg}`);btn.disabled=false;btn.textContent='更新';return}
    if(self){closeModal();selfUpdateFlow(host,name);return}
    toast(`${name} 更新中，完成后会提示你`);
    UPDATING.set(host+':'+name,'…');closeModal();render();renderUpdBar();
    const t0=Date.now();
    const timer=setInterval(async()=>{
      const st=await (await fetch(`/api/update-status?host=${host}&container=${encodeURIComponent(name)}`)).json().catch(()=>({}));
      if(st.state==='running'&&st.progress&&UPDATING.get(host+':'+name)!==st.progress){
        UPDATING.set(host+':'+name,st.progress);renderUpdBar();
      }
      if(st.state==='done'||st.state==='failed'){
        clearInterval(timer);
        if(st.state==='done'){UPDATING.set(host+':'+name,'验证中…');renderUpdBar();await waitBadgeClear(host,name)}
        UPDATING.delete(host+':'+name);renderUpdBar();await load();
        toast(st.state==='done'?`✓ ${name} 更新完成`:`${name} 更新失败：${st.msg||''}`);
      }else if(Date.now()-t0>900000){
        clearInterval(timer);UPDATING.delete(host+':'+name);render();renderUpdBar();
        toast(`${name} 更新时间较长，请稍后手动刷新确认`);
      }
    },2000);
  }catch(e){toast('请求失败：'+e.message);btn.disabled=false;btn.textContent='更新'}
}
async function waitBadgeClear(host,name){
  for(let i=0;i<15;i++){
    await load(true);
    const h=DATA&&DATA.hosts.find(x=>x.id===host);
    const c=h&&h.containers.find(x=>x.name===name);
    if(!c||!c.haveUpdate)return;
    await new Promise(r=>setTimeout(r,4000));
  }
}
async function waitUpdated(host,name){
  const t0=Date.now();
  while(Date.now()-t0<900000){
    await new Promise(r=>setTimeout(r,2000));
    const st=await (await fetch(`/api/update-status?host=${host}&container=${encodeURIComponent(name)}`)).json().catch(()=>({}));
    if(st.state==='running'&&st.progress&&UPDATING.get(host+':'+name)!==st.progress){
      UPDATING.set(host+':'+name,st.progress);renderUpdBar();
    }
    if(st.state==='done'){UPDATING.set(host+':'+name,'验证中…');renderUpdBar();await waitBadgeClear(host,name);await load();return true}
    if(st.state==='failed'){toast(`${name} 更新失败：${st.msg||''}`);return false}
  }
  return false;
}
let BATCH_POLL=null;
function pollBatch(sawRunning){
  if(BATCH_POLL)return;
  const tick=async()=>{
    let st;try{st=await (await fetch('/api/update-all-status')).json()}catch(e){return}
    if(st.state==='running'){
      sawRunning=true;
      const cur=st.current?st.current[1]:'';
      UPDATING.set('batch:一键更新',`第 ${st.done+1}/${st.total} 个：${cur}${st.progress?' · '+st.progress:''}`);
      renderUpdBar();return;
    }
    clearInterval(BATCH_POLL);BATCH_POLL=null;
    UPDATING.delete('batch:一键更新');renderUpdBar();
    if(sawRunning&&(st.state==='done'||st.state==='failed')){
      toast(st.state==='done'?`✓ ${st.msg}`:st.msg);
      load(true);
    }
  };
  BATCH_POLL=setInterval(tick,2000);tick();
}
async function updateAll(hid){
  const queue=[];let skippedSelf=0,skippedStopped=0,skippedBlack=0;
  for(const h of DATA.hosts)for(const c of h.containers)if(!hid||h.id===hid){
    if(!c.haveUpdate)continue;
    if(c.isSelf){skippedSelf++;continue}
    if(BLACKLIST.has(c.name)){skippedBlack++;continue}
    if(c.state!=='running'){skippedStopped++;continue}
    queue.push([h.id,c.name]);
  }
  if(!queue.length){toast(skippedSelf?'只有面板自身可更新，请单独点面板的更新':'没有可更新的运行中容器');return}
  const notes=[skippedStopped?`已停止的 ${skippedStopped} 个不更新`:'',
    skippedBlack?`禁更的 ${skippedBlack} 个不更新`:'',
    skippedSelf?'面板自身不在一键更新内，请单独更新':''].filter(Boolean);
  if(!await askConfirm(`一键更新 ${queue.length} 个容器？\n${queue.map(q=>q[1]).join('、')}\n后台逐个进行，关页面也不会中断，期间每个服务短暂中断。${notes.length?'\n'+notes.join('；')+'。':''}`))return;
  try{
    const r=await fetch('/api/update-all',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({items:queue})});
    const d=await r.json();
    if(!d.ok){toast(d.msg||'启动一键更新失败');return}
    toast(`已开始后台更新 ${queue.length} 个，关页面也会继续`);
    pollBatch(true);
  }catch(e){toast('请求失败：'+e.message)}
}
async function logout(){await fetch('/api/logout',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});location.reload()}
async function changeAccount(){
  const body={currentPassword:document.getElementById('acc-cur').value,
    newUsername:document.getElementById('acc-user').value.trim(),
    newPassword:document.getElementById('acc-new').value};
  if(!body.currentPassword){toast('先填当前密码');return}
  if(!body.newUsername&&!body.newPassword){toast('新用户名和新密码至少填一个');return}
  if(body.newPassword&&body.newPassword===body.currentPassword){toast('新密码和当前密码一样，换一个再提交');return}
  const r=await fetch('/api/account',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const d=await r.json();toast(d.ok?(body.newPassword?'密码已更新，请用新密码重新登录':'用户名已更新，请重新登录'):d.msg);
  if(d.ok)setTimeout(logout,900);
}
async function pruneImages(host){
  if(!await askConfirm('清理悬空镜像？只删没有标签、不被任何容器使用的镜像。'))return;
  toast('正在清理…');
  try{
    const r=await fetch('/api/prune-images',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({host})});
    const d=await r.json();
    toast(d.ok?('清理完成：'+d.msg):('清理失败：'+d.msg));
    IMAGES=null;loadImages(true);
  }catch(e){toast('请求失败：'+e.message)}
}
async function showLogs(host,name){
  $('#modalTitle').textContent=name+' · 日志';
  $('#modalBody').innerHTML='<pre>加载中…</pre>';
  $('#modal').classList.add('open');
  try{
    const r=await fetch(`/api/logs?host=${host}&container=${encodeURIComponent(name)}&tail=300`);
    $('#modalBody').innerHTML='<pre></pre>';
    const pre=$('#modalBody pre');pre.textContent=await r.text();pre.scrollTop=pre.scrollHeight;
  }catch(e){$('#modalBody').innerHTML='<pre>读取失败：'+esc(e.message)+'</pre>'}
}
let _confirmResolve=null;
function askConfirm(text,btnLabel){
  return new Promise(res=>{
    _confirmResolve=res;
    const lines=String(text).split('\n');
    $('#modalTitle').textContent=lines[0];
    $('#modalBody').innerHTML=`<div class="detail">
      ${lines.slice(1).map(l=>`<div class="meta"><span>${esc(l)}</span></div>`).join('')}
      <div class="actions"><button class="btn" onclick="answerConfirm(false)">取消</button>
      <button class="btn upd" onclick="answerConfirm(true)">${esc(btnLabel||'确定')}</button></div></div>`;
    $('#modal').classList.add('open');
  });
}
function answerConfirm(v){closeModal();if(_confirmResolve){_confirmResolve(v);_confirmResolve=null}}

const PANEL_VERSION='__PANEL_VERSION__';
const CHANGELOG=[
 ['1.0.9','2026-12-29',['一键更新队列改为后台运行：点一次后在服务器后台逐个更新，关闭页面、锁屏或切走 App 不会中断；重新打开页面自动恢复进度显示。','一键更新中某个容器更新失败时跳过并继续更新其余容器，结束汇总成功与失败个数及失败原因，不再一个失败拖住全部。','已停止容器不再计入一键更新数量和队列，角标显示「有更新·已停止」，也不提供单独更新按钮，避免回滚等停止容器被误更新启动。']],
 ['1.0.8','2026-12-26',['新增面板自更新：在面板里点面板自身的「更新」即可升级，临时辅助容器接手重建，期间面板短暂断开后自动重连，失败自动回滚旧版。面板自身不参与一键更新和批量更新，需单独更新。','修复镜像页外部删除不反映：点刷新强制重新拉取镜像列表，终端里 docker rmi 删掉的镜像刷新后即消失；面板内删除镜像后列表即时更新。']],
 ['1.0.7','2026-12-26',['修复手动更新后「有更新」角标残留：容器在面板外重建（手动 pull + compose up、面板自己升级）后，更新检查缓存立即失效并后台复查，不再等 3 小时缓存过期才消角标。']],
 ['1.0.6','2026-12-26',['安全修复：容器图标代理只允许位图（PNG/JPEG/WebP/GIF/ICO），拒绝 SVG 并按文件魔数校验，防止恶意 SVG 在面板源下执行脚本；图标响应增加 CSP sandbox 与 nosniff 头。']],
 ['1.0.5','2026-12-25',['新增容器图标：设置页可切换首字母 / 真实图标（默认首字母，轻量不加载图标；真实图标按容器 label 与镜像名匹配图标库，匹配不到回退首字母）。','新增更新日志：面板更新后首次进入弹出本次更新内容，设置页可随时查看。','去掉登录图形验证码，保留连续失败 5 次锁定 5 分钟；登录页手机端改为垂直居中。']],
 ['1.0.4','2026-12-25',['修复改密码可能无效：浏览器密码管理器不再把旧密码自动填充到新密码框；新密码与当前密码相同时阻止提交并提示。建议更新后在设置页重新修改一次密码并验证。']],
 ['1.0.3','2026-12-25',['新增主屏幕图标：把面板添加到主屏幕时显示渐变 Logo，不再是字母图标。','面板内更新容器成功后立即清除该容器的更新提示，不再等缓存过期。']],
 ['1.0.2','2026-12-25',['整机 CPU 改为真实占用，等待磁盘（iowait）单独标注。','单容器 CPU 改为两次采样，修复老版本 Docker 上虚高。','修复群晖等长文件系统名导致磁盘占用显示 0%。']],
 ['1.0.1','2026-12-25',['修复 NAS 机械盘上容器页、镜像页查询超时清零，查询失败保留上一份列表。','手机底栏精简为 5 个，备份、风格、退出登录收进设置页。','「关于」页改名「设置」。']],
 ['1.0.0','2026-12-25',['首个公开版本：概览、容器、镜像、资源、备份、设置，手机与电脑自适应，四种界面风格，amd64 + arm64 双架构。']],
];
function verCmp(a,b){const x=String(a).split('.').map(Number),y=String(b).split('.').map(Number);for(let i=0;i<3;i++){if((x[i]||0)!==(y[i]||0))return (x[i]||0)-(y[i]||0)}return 0}
function changelogHtml(entries){
  return entries.map(e=>`<div style="margin-bottom:10px"><span style="font-weight:500">v${e[0]}</span> <span style="opacity:.6;font-size:12px">${e[1]}</span><ul style="margin:3px 0 0;padding-left:18px;line-height:1.55">${e[2].map(t=>`<li>${esc(t)}</li>`).join('')}</ul></div>`).join('');
}
function showChangelog(entries,title,mode){
  const mt=$('#modalTitle');mt.textContent=title||'更新日志';
  mt.style.fontWeight='500';mt.style.fontSize='15px';
  let shown=entries,note='',moreBtn='';
  if(mode==='auto'){
    // 自动弹窗只显示最新版本；跨版本最多最近两个版本，条目总数封顶 6 条
    shown=[];let count=0;
    for(const e of entries.slice(0,2)){
      const items=e[2].slice(0,Math.max(0,6-count));
      if(items.length)shown.push([e[0],e[1],items]);
      count+=items.length;
    }
    const total=entries.reduce((n,e)=>n+e[2].length,0);
    if(entries.length>shown.length||total>count)
      note='<div style="opacity:.6;font-size:12.5px;margin-top:2px">更多更新内容可在设置页「更新日志」查看全部。</div>';
  }else if(mode!=='all'&&entries.length>3){
    // 设置页手动查看默认只展开最近 3 个版本，更早的点开再看
    shown=entries.slice(0,3);
    moreBtn='<button class="btn" style="width:100%;margin-top:2px" onclick="showChangelog(CHANGELOG,\'更新日志\',\'all\')">查看更早版本</button>';
  }
  $('#modalBody').innerHTML=`<div class="detail" style="font-size:14px"><div style="max-height:60vh;overflow-y:auto;padding-right:4px">${changelogHtml(shown)}${note}${moreBtn}</div><div class="actions"><button class="btn main" onclick="ackChangelog()">知道了</button></div></div>`;
  $('#modal').classList.add('open');
}
function ackChangelog(){localStorage.setItem('lastSeenVersion',PANEL_VERSION);closeModal()}
function checkWhatsNew(){
  const seen=localStorage.getItem('lastSeenVersion');
  if(!seen){localStorage.setItem('lastSeenVersion',PANEL_VERSION);return}
  if(verCmp(PANEL_VERSION,seen)>0){
    const fresh=CHANGELOG.filter(e=>verCmp(e[0],seen)>0&&verCmp(e[0],PANEL_VERSION)<=0);
    if(fresh.length)showChangelog(fresh,'面板已更新到 v'+PANEL_VERSION,'auto');
    else localStorage.setItem('lastSeenVersion',PANEL_VERSION);
  }
}

function closeModal(){$('#modal').classList.remove('open');const mt=$('#modalTitle');mt.style.fontWeight='';mt.style.fontSize=''}
$('#modal').onclick=e=>{if(e.target.id==='modal')closeModal()};
gotoPage(location.hash.slice(1)||'overview');load();loadOverview();loadSettings();checkWhatsNew();pollBatch(false);
setInterval(()=>{if(!document.hidden&&!$('#modal').classList.contains('open'))load()},20000);
setInterval(()=>{if(!document.hidden&&PAGE==='overview'&&!$('#modal').classList.contains('open'))loadOverview()},5000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&PAGE==='overview')loadOverview()});
let pinnedBucket=innerWidth<=760;addEventListener('resize',()=>{const b=innerWidth<=760;if(b!==pinnedBucket){pinnedBucket=b;if(DATA)render()}});

function placeTheme(){
  const seg=document.getElementById('themeSeg');if(!seg)return;
  const rb=document.getElementById('refreshBtn'),lb=document.getElementById('logoutTop');
  if(innerWidth<=760){const b=document.querySelector('.mbrand');
    if(b){const tc=document.getElementById('themeCycle');if(tc&&tc.parentElement!==b)b.appendChild(tc);if(rb&&rb.parentElement!==b)b.appendChild(rb);if(lb&&lb.parentElement!==b)b.appendChild(lb)}}
  else{const t=document.querySelector('.tools');
    if(t){if(seg.parentElement!==t)t.insertBefore(seg,rb);
      if(rb&&rb.parentElement!==t)t.appendChild(rb);if(lb&&lb.parentElement!==t)t.appendChild(lb)}}
  syncThemeCycle();
}

const THEME_SVG={"light": "<svg class=\"ic\" width=\"19\" height=\"19\" viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><circle cx=\"12\" cy=\"12\" r=\"4\"/><path d=\"M12 2v2\"/><path d=\"M12 20v2\"/><path d=\"m4.93 4.93 1.41 1.41\"/><path d=\"m17.66 17.66 1.41 1.41\"/><path d=\"M2 12h2\"/><path d=\"M20 12h2\"/><path d=\"m6.34 17.66-1.41 1.41\"/><path d=\"m19.07 4.93-1.41 1.41\"/></svg>", "dark": "<svg class=\"ic\" width=\"19\" height=\"19\" viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><path d=\"M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z\"/></svg>", "auto": "<svg class=\"ic\" width=\"19\" height=\"19\" viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><rect width=\"20\" height=\"14\" x=\"2\" y=\"3\" rx=\"2\"/><line x1=\"8\" x2=\"16\" y1=\"21\" y2=\"21\"/><line x1=\"12\" x2=\"12\" y1=\"17\" y2=\"21\"/></svg>"};
const THEME_ICONS={light:'sun',dark:'moon',auto:'monitor'};
let THEME_STATE=localStorage.getItem('theme')||'dark';
function curTheme(){return THEME_STATE}
function syncThemeCycle(){const b=document.getElementById('themeCycle');
  if(b){b.innerHTML=THEME_SVG[curTheme()]||THEME_SVG.dark;
    b.title={light:'浅色（点按切换）',dark:'深色（点按切换）',auto:'跟随系统（点按切换）'}[curTheme()]}}
function cycleTheme(){const order=['light','dark','auto'];
  THEME_STATE=order[(order.indexOf(THEME_STATE)+1)%3];applyTheme(THEME_STATE);syncThemeCycle();toast({light:'已切换到浅色',dark:'已切换到深色',auto:'已跟随系统'}[THEME_STATE])}
placeTheme();addEventListener('resize',placeTheme);
</script></body></html>
"""

_img_cache = {"ts": 0, "data": None}
_img_refreshing = threading.Lock()
_ov_cache = {"ts": 0, "data": None}
_ov_lock = threading.Lock()

def _host_cmd(host, cmd, timeout=30):
    # Single-server release: every command runs on the local Docker host.
    return run(["sh", "-c", cmd], timeout)

PANEL_HOSTS = (("local", HOST_NAME),)

# --- Volumes / networks / container detail / exec ---
def _panel_hosts():
    return PANEL_HOSTS

# docker system df stats every image/volume on disk: ~30s+ on HDD NAS.
# Never block a list on it. Refresh in background, serve stale cache,
# and never run two df at once (daemon rejects concurrent disk usage).
_df_lock = threading.Lock()
_df_cache = {"img": (0, {}), "vol": (0, {})}  # kind -> (ts, value)
_DF_TTL = 300

def _df_refresh(kind):
    ts, _ = _df_cache[kind]
    if time.time() - ts < _DF_TTL:
        return
    if not _df_lock.acquire(blocking=False):
        return
    def work():
        try:
            if kind == "img":
                rc, out, _ = _host_cmd("local",
                    "docker system df --format '{{json .}}' 2>/dev/null", 180)
                val = {}
                for line in out.splitlines():
                    try:
                        dd = json.loads(line)
                    except Exception:
                        continue
                    if dd.get("Type") == "Images":
                        val = {"size": dd.get("Size", ""),
                               "reclaimable": dd.get("Reclaimable", "")}
                if val:
                    _df_cache["img"] = (time.time(), val)
            else:
                rc, out, _ = _host_cmd("local",
                    "docker system df -v --format '{{json .}}' 2>/dev/null", 180)
                df = json.loads(out.strip() or "{}")
                sizes = {v.get("Name", ""): v.get("Size", "")
                         for v in df.get("Volumes") or []}
                if sizes:
                    _df_cache["vol"] = (time.time(), sizes)
        except Exception:
            pass
        finally:
            _df_lock.release()
    threading.Thread(target=work, daemon=True).start()

def get_volumes():
    _df_refresh("vol")
    sizes = _df_cache["vol"][1]
    cmd = ("docker volume ls --format '{{json .}}'; echo __DANG__; "
           "docker volume ls -f dangling=true -q; echo __USED__; "
           "docker inspect $(docker ps -aq) --format '{{.Name}}|{{range .Mounts}}{{.Name}},{{end}}' 2>/dev/null")
    results = {}
    def fetch(hid, name):
        try:
            rc, out, err = _host_cmd(hid, cmd, 30)
            if rc != 0:
                raise RuntimeError(err.strip()[-200:] or "docker volume ls failed")
            vol_part, rest = out.split("__DANG__", 1)
            dang_part, used_part = rest.split("__USED__", 1) if "__USED__" in rest else (rest, "")
            dangling = set(dang_part.split())
            used_by = {}
            for line in used_part.splitlines():
                if "|" not in line:
                    continue
                cname, vols = line.split("|", 1)
                for vn in vols.split(","):
                    if vn:
                        used_by.setdefault(vn, []).append(cname.lstrip("/"))
            volumes = []
            for line in vol_part.splitlines():
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                nm = d.get("Name", "")
                volumes.append({"name": nm, "driver": d.get("Driver", ""),
                                "mountpoint": d.get("Mountpoint", ""),
                                "size": sizes.get(nm, ""),
                                "anonymous": len(nm) == 64 and all(c in "0123456789abcdef" for c in nm),
                                "dangling": nm in dangling,
                                "used_by": used_by.get(nm, [])})
            volumes.sort(key=lambda x: (x["dangling"], x["anonymous"], x["name"]))
            results[hid] = {"id": hid, "name": name, "volumes": volumes,
                            "dangling": sum(1 for v in volumes if v["dangling"]), "error": ""}
        except Exception as e:
            results[hid] = {"id": hid, "name": name, "volumes": [], "dangling": 0,
                            "error": str(e)[-200:]}
    threads = [threading.Thread(target=fetch, args=(hid, name)) for hid, name in _panel_hosts()]
    for t in threads: t.start()
    for t in threads: t.join()
    return {"hosts": [results[hid] for hid, _ in _panel_hosts()], "ts": int(time.time())}

def delete_volume(host, name):
    if host not in dict(_panel_hosts()) or not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", name or ""):
        return False, "invalid volume"
    rc, out, err = _host_cmd(host, f"docker volume rm {name}", 30)
    return rc == 0, (out + err).strip()[-300:]

def prune_anon_volumes(host):
    if host not in dict(_panel_hosts()):
        return False, "unknown host"
    rc, out, err = _host_cmd(host, "docker volume ls -f dangling=true -q", 30)
    if rc != 0:
        return False, (err or out).strip()[-300:]
    names = [n for n in out.split()
             if len(n) == 64 and all(c in "0123456789abcdef" for c in n)]
    if not names:
        return True, "没有无主匿名卷"
    rc, out, err = _host_cmd(host, "docker volume rm " + " ".join(names), 120)
    removed = len([l for l in out.splitlines() if l.strip()])
    return rc == 0, f"已删除 {removed} 个无主匿名卷" + ("" if rc == 0 else "：" + (err or "").strip()[-200:])

def get_networks():
    cmd = ("docker network ls --format '{{json .}}'; echo __INSP__; "
           "docker network inspect $(docker network ls -q) --format "
           "'{{.Name}}|{{range .IPAM.Config}}{{.Subnet}},{{end}}|{{range $id,$c := .Containers}}{{$c.Name}},{{end}}' 2>/dev/null")
    results = {}
    def fetch(hid, name):
        try:
            rc, out, err = _host_cmd(hid, cmd, 40)
            if rc != 0:
                raise RuntimeError(err.strip()[-200:] or "docker network ls failed")
            net_part, insp_part = out.split("__INSP__", 1) if "__INSP__" in out else (out, "")
            extra = {}
            for line in insp_part.splitlines():
                parts = line.split("|")
                if len(parts) == 3:
                    extra[parts[0]] = {"subnets": [s for s in parts[1].split(",") if s],
                                       "containers": [s for s in parts[2].split(",") if s]}
            networks = []
            for line in net_part.splitlines():
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                nm = d.get("Name", "")
                networks.append({"name": nm, "driver": d.get("Driver", ""),
                                 "scope": d.get("Scope", ""), "internal": d.get("Internal", ""),
                                 **extra.get(nm, {"subnets": [], "containers": []})})
            networks.sort(key=lambda x: x["name"])
            results[hid] = {"id": hid, "name": name, "networks": networks, "error": ""}
        except Exception as e:
            results[hid] = {"id": hid, "name": name, "networks": [], "error": str(e)[-200:]}
    threads = [threading.Thread(target=fetch, args=(hid, name)) for hid, name in _panel_hosts()]
    for t in threads: t.start()
    for t in threads: t.join()
    return {"hosts": [results[hid] for hid, _ in _panel_hosts()], "ts": int(time.time())}

def delete_network(host, name):
    if host not in dict(_panel_hosts()):
        return False, "unknown host"
    if name in ("bridge", "host", "none") or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name or ""):
        return False, "内置网络不能删除" if name in ("bridge","host","none") else "网络名不合法"
    rc, out, err = _host_cmd(host, f"docker network rm {name}", 30)
    return rc == 0, "已删除" if rc == 0 else (err or out).strip()[-300:]


def image_detail(host, image):
    if host not in dict(_panel_hosts()):
        return {"error": "unknown host"}
    if not re.fullmatch(r"[A-Za-z0-9_.:/@-]{1,256}", image or ""):
        return {"error": "镜像名不合法"}
    rc, out, err = _host_cmd(host, f"docker image inspect {image} --format '{{{{json .}}}}'", 30)
    if rc != 0:
        return {"error": (err or out).strip()[-300:]}
    try:
        d = json.loads(out)
    except Exception:
        return {"error": "解析失败"}
    cfg = d.get("Config") or {}
    rc2, hist, _ = _host_cmd(host, f"docker history {image} --no-trunc --format '{{{{.CreatedSince}}}}|{{{{.Size}}}}|{{{{.CreatedBy}}}}'", 30)
    layers = []
    for line in hist.splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3:
            layers.append({"since": parts[0], "size": parts[1], "by": parts[2][:160]})
    rc3, used, _ = _host_cmd(host, f"docker ps -a --filter ancestor={image} --format '{{{{.Names}}}}'", 30)
    size = d.get("Size") or 0
    return {"id": (d.get("Id") or "")[:19], "tags": d.get("RepoTags") or [],
            "digests": d.get("RepoDigests") or [], "created": (d.get("Created") or "")[:19].replace("T", " "),
            "size": f"{size/1048576:.1f}MB" if size else "", "arch": d.get("Architecture", ""),
            "os": d.get("Os", ""), "entrypoint": " ".join(cfg.get("Entrypoint") or []),
            "cmd": " ".join(cfg.get("Cmd") or []), "env_count": len(cfg.get("Env") or []),
            "layers": layers[:30], "used_by": used.split() if rc3 == 0 else []}

def container_detail(host, name):
    if host not in dict(_panel_hosts()) or not NAME_RE.match(name or ""):
        return {"error": "invalid container"}
    rc, out, err = _host_cmd(host, f"docker inspect {name}", 30)
    if rc != 0:
        return {"error": (err or out).strip()[-300:]}
    try:
        d = json.loads(out)[0]
    except Exception as e:
        return {"error": str(e)}
    cfg, state, hc = d.get("Config") or {}, d.get("State") or {}, d.get("HostConfig") or {}
    ports = []
    for cport, binds in ((d.get("NetworkSettings") or {}).get("Ports") or {}).items():
        if binds:
            for b in binds:
                ports.append(f"{b.get('HostIp') or '0.0.0.0'}:{b.get('HostPort')} → {cport}")
        else:
            ports.append(cport + "（未映射）")
    mounts = [f"{m.get('Source','')} → {m.get('Destination','')}" + ("" if m.get("RW", True) else "（只读）")
              for m in d.get("Mounts") or []]
    networks = list(((d.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    env = cfg.get("Env") or []
    return {"name": (d.get("Name") or "").lstrip("/"), "image": cfg.get("Image", ""),
            "created": d.get("Created", ""), "status": state.get("Status", ""),
            "started": state.get("StartedAt", ""), "restart": (hc.get("RestartPolicy") or {}).get("Name", ""),
            "network_mode": hc.get("NetworkMode", ""), "networks": networks,
            "ports": ports, "mounts": mounts, "env": env,
            "cmd": " ".join(cfg.get("Cmd") or []), "entrypoint": " ".join(cfg.get("Entrypoint") or []),
            "mem_limit": hc.get("Memory") or 0, "labels": cfg.get("Labels") or {}}

def exec_in_container(host, name, cmd):
    if host not in dict(_panel_hosts()) or not NAME_RE.match(name or ""):
        return False, "invalid container"
    cmd = (cmd or "").strip()[:2000]
    if not cmd:
        return False, "empty command"
    import shlex
    full = (f"docker exec {name} sh -c {shlex.quote(cmd)} 2>&1 || "
            f"docker exec {name} bash -c {shlex.quote(cmd)} 2>&1")
    try:
        rc, out, err = _host_cmd(host, full, 60)
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out + err)
        return rc == 0, text[-20000:] or f"(exit {rc}, no output)"
    except Exception as e:
        return False, str(e)[-300:]

def get_images(force=False):
    if force:
        # Manual refresh must reflect external changes (docker rmi in a
        # terminal) at once, not serve the stale-while-revalidate copy.
        return _fetch_images()
    if _img_cache["data"]:
        if time.time() - _img_cache["ts"] >= 30 and _img_refreshing.acquire(blocking=False):
            def _bg():
                try: _fetch_images()
                finally: _img_refreshing.release()
            threading.Thread(target=_bg, daemon=True).start()
        return _img_cache["data"]
    return _fetch_images()

def _fetch_images():
    _df_refresh("img")
    cmd = ("docker images --format '{{json .}}'; echo __DANG__; "
           "docker images -f dangling=true -q; echo __USED__; "
           "docker inspect $(docker ps -aq) --format '{{.Image}}' 2>/dev/null; "
           "echo __DISK__; df -kP / | tail -1")
    results = {}
    def fetch(hid, name):
        try:
            rc, out, err = _host_cmd(hid, cmd, 40)
            if rc != 0:
                raise RuntimeError(err.strip()[-200:] or "docker images failed")
            img_part, rest = out.split("__DANG__", 1)
            dang_part, rest2 = rest.split("__USED__", 1)
            used_part, disk_part = rest2.split("__DISK__", 1) if "__DISK__" in rest2 else (rest2, "")
            img_df = _df_cache["img"][1]
            disk = {}
            parts = disk_part.split()
            if len(parts) >= 5:
                try:
                    total_k, used_k = int(parts[1]), int(parts[2])
                    disk = {"total": round(total_k / 1048576, 1),
                            "used": round(used_k / 1048576, 1),
                            "pct": int(parts[4].rstrip("%")) if parts[4].rstrip("%").isdigit() else 0}
                except Exception:
                    pass
            dang_ids = set(dang_part.split())
            used_ids = {u.replace("sha256:", "")[:12] for u in used_part.split()}
            images = []
            for line in img_part.splitlines():
                try: d = json.loads(line)
                except Exception: continue
                repo, tag = d.get("Repository", ""), d.get("Tag", "")
                images.append({
                    "id": d.get("ID", ""),
                    "name": f"{repo}:{tag}" if tag and tag != "<none>" else repo,
                    "size": d.get("Size", ""), "created": d.get("CreatedSince", ""),
                    "dangling": d.get("ID", "") in dang_ids or repo == "<none>",
                    "untagged": repo == "<none>" or tag == "<none>",
                    "used": d.get("ID", "") in used_ids,
                })
            images.sort(key=lambda x: (not x["dangling"], x["name"]))
            results[hid] = {"id": hid, "name": name, "images": images,
                            "dangling": sum(1 for i in images if i["dangling"]),
                            "used": sum(1 for i in images if i["used"]),
                            "unused": sum(1 for i in images if not i["used"]),
                            "untagged": sum(1 for i in images if i["untagged"]),
                            "img_df": img_df, "disk": disk,
                            "error": ""}
        except Exception as e:
            results[hid] = {"id": hid, "name": name, "images": [], "dangling": 0,
                            "error": str(e)[-200:]}
    threads = [threading.Thread(target=fetch, args=(hid, name))
               for hid, name in (("local", HOST_NAME),)]
    for t in threads: t.start()
    for t in threads: t.join()
    if results["local"].get("error") and _img_cache["data"]:
        # Keep the last good list instead of zeroing it on failure.
        return _img_cache["data"]
    data = {"hosts": [results["local"]], "ts": int(time.time())}
    _img_cache.update(ts=time.time(), data=data)
    return data

def delete_image(host, image_id):
    if host not in ("local",):
        return False, "unknown host"
    if not re.fullmatch(r"[0-9a-f]{12,64}", image_id or ""):
        return False, "bad image id"
    try:
        rc, out, err = _host_cmd(host, f"docker rmi {image_id}", 120)
        _img_cache.update(ts=0, data=None)
        return rc == 0, (out.strip().splitlines() or ["done"])[-1] if rc == 0 else err.strip()[-200:]
    except Exception as e:
        return False, str(e)[-200:]

def delete_images(host, ids):
    if host not in ("local",):
        return False, "unknown host"
    ids = [i for i in (ids or []) if re.fullmatch(r"[0-9a-f]{12,64}", i or "")]
    if not ids:
        return False, "no images"
    ok, fail = 0, []
    for i in ids:
        rc, out, err = _host_cmd(host, f"docker rmi {i}", 120)
        if rc == 0: ok += 1
        else: fail.append(i[:12])
    _img_cache.update(ts=0, data=None)
    return not fail, f"已删 {ok} 个" + (f"，失败 {len(fail)} 个" if fail else "")

def prune_images(host):
    if host not in ("local",):
        return False, "unknown host"
    try:
        rc, out, err = _host_cmd(host, "docker image prune -f", 120)
        _img_cache.update(ts=0, data=None)
        last = (out.strip().splitlines() or ["done"])[-1]
        return rc == 0, last if rc == 0 else (err.strip()[-200:] or last)
    except Exception as e:
        return False, str(e)[-200:]

_ov_prev = {}
def get_overview():
    # Serialize sampling so phone + PC opening the overview together
    # do not each resample; the second caller reuses the cache.
    if _ov_cache["data"] and time.time() - _ov_cache["ts"] < 4:
        return _ov_cache["data"]
    with _ov_lock:
        if _ov_cache["data"] and time.time() - _ov_cache["ts"] < 4:
            return _ov_cache["data"]
        return _get_overview_uncached()
def _get_overview_uncached():
    if _ov_cache["data"] and time.time() - _ov_cache["ts"] < 4:
        return _ov_cache["data"]
    proc = "/proc"
    netdev = "/proc/net/dev"
    try:
        if len(open("/proc/1/net/dev").readlines()) > 4:
            netdev = "/proc/1/net/dev"  # pid: host -> host netns counters
    except Exception:
        pass
    sample = ("awk 'NR==1{t=0;for(i=2;i<=NF;i++)t+=$i;printf \"cpu_total=%s\\ncpu_idle=%s\\ncpu_iowait=%s\\n\",t,$5,$6}' " + proc + "/stat; "
              "grep -v 'lo:' " + netdev + " | awk -F'[: ]+' 'NF>10 && $1!~/^(veth|br-|docker|tailscale)/{rx+=$2;tx+=$10}END{printf \"net_rx=%s\\nnet_tx=%s\\n\",rx,tx}'")
    cmd = ("echo uptime=$(awk '{d=int($1/86400);h=int($1%86400/3600);m=int($1%3600/60);printf \"%d 天 %d 小时 %d 分钟\",d,h,m}' " + ("/host/proc/uptime" if os.path.exists("/host/proc/uptime") else "/proc/uptime") + "); "
           "echo load=$(cut -d' ' -f1-3 /proc/loadavg); "
           "free -m | awk 'NR==2{printf \"mem=%sMB / %sMB\\nmem_used=%s\\nmem_total=%s\\n\", $3, $2, $3, $2}'; "
           # -P forces one line: long filesystem names (Synology) wrap
           # plain df -h output and NR==2 then reads an empty continuation.
           "df -hP ${PANEL_HOST_ROOT:-/} | awk 'NR==2{if(NF>=6)printf \"disk=%s / %s (%s)\\ndisk_pct=%s\\n\", $3, $2, $5, $5; else printf \"disk=—\\ndisk_pct=0\\n\"}'; "
           + sample.replace("cpu_total", "a_cpu_total").replace("cpu_idle", "a_cpu_idle")
                   .replace("cpu_iowait", "a_cpu_iowait")
                   .replace("net_rx", "a_net_rx").replace("net_tx", "a_net_tx")
           + "; sleep 1; " + sample)
    hosts = []
    now = time.time()
    for hid, name in (("local", HOST_NAME),):
        try:
            rc, out, err = _host_cmd(hid, cmd, 30)
            if rc != 0:
                raise RuntimeError(err.strip()[-200:] or "overview failed")
            kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
            def num(k):
                try: return float(kv.get(k, "") or 0)
                except Exception: return 0.0
            cpu_pct = iowait_pct = rx_rate = tx_rate = None
            prev = {"ts": now - 1, "cpu_total": num("a_cpu_total"), "cpu_idle": num("a_cpu_idle"),
                    "cpu_iowait": num("a_cpu_iowait"),
                    "net_rx": num("a_net_rx"), "net_tx": num("a_net_tx")}
            cur = {"ts": now, "cpu_total": num("cpu_total"), "cpu_idle": num("cpu_idle"),
                   "cpu_iowait": num("cpu_iowait"),
                   "net_rx": num("net_rx"), "net_tx": num("net_tx")}
            if prev["cpu_total"] and now > prev["ts"]:
                dt = 1.0
                dtot = cur["cpu_total"] - prev["cpu_total"]
                if dtot > 0:
                    # True CPU usage excludes iowait: on HDD NAS boxes
                    # iowait can be 40% and must not read as CPU saturated.
                    d_idle = cur["cpu_idle"] - prev["cpu_idle"]
                    d_iowait = max(0.0, cur["cpu_iowait"] - prev["cpu_iowait"])
                    cpu_pct = round(max(0.0, min(100.0, (1 - (d_idle + d_iowait) / dtot) * 100)), 1)
                    iowait_pct = round(max(0.0, min(100.0, d_iowait / dtot * 100)), 1)
                rx_rate = max(0, int((cur["net_rx"] - prev["net_rx"]) / dt))
                tx_rate = max(0, int((cur["net_tx"] - prev["net_tx"]) / dt))
            _ov_prev[hid] = cur
            mem_used, mem_total = num("mem_used"), num("mem_total")
            hosts.append({"id": hid, "name": name, "uptime": kv.get("uptime", "—"),
                          "load": kv.get("load", "—"), "mem": kv.get("mem", "—"),
                          "disk": kv.get("disk", "—"), "error": "",
                          "cpu_pct": cpu_pct, "iowait_pct": iowait_pct,
                          "mem_pct": round(mem_used / mem_total * 100, 1) if mem_total else None,
                          "disk_pct": num("disk_pct".replace("_pct", "_pct")) if False else (float(kv.get("disk_pct", "0").rstrip("%") or 0)),
                          "rx_rate": rx_rate, "tx_rate": tx_rate})
        except Exception as e:
            hosts.append({"id": hid, "name": name, "error": str(e)[-200:]})
    data = {"hosts": hosts, "ts": int(time.time())}
    _ov_cache.update(ts=time.time(), data=data)
    return data

BACKUP_PROBE = r'''
import subprocess, json
ids = subprocess.check_output(["docker", "ps", "-aq"], text=True).split()
out = []
if ids:
    raw = subprocess.check_output(["docker", "inspect"] + ids, text=True)
    for c in json.loads(raw):
        cfg, host = c.get("Config", {}), c.get("HostConfig", {})
        out.append({
            "name": c.get("Name", "").lstrip("/"),
            "image": cfg.get("Image", ""),
            "restart": host.get("RestartPolicy", {}),
            "network": host.get("NetworkMode", ""),
            "ports": host.get("PortBindings", {}),
            "mounts": [f"{m.get('Source','')}:{m.get('Destination','')}"
                       for m in c.get("Mounts", [])],
            "env_keys": [e.split("=", 1)[0] for e in cfg.get("Env", [])],
            "cmd": cfg.get("Cmd"), "entrypoint": cfg.get("Entrypoint"),
        })
print(json.dumps(out, ensure_ascii=False))
'''

def get_backup(host):
    if host != "local":
        return None
    p = subprocess.run(["python3", "-"], input=BACKUP_PROBE,
                       capture_output=True, text=True, timeout=60)
    items = json.loads(p.stdout.strip() or "[]")
    return {"host": host, "exported_at": int(time.time()),
            "note": "env values redacted; only keys kept", "containers": items}

# --- Backup management: full inspect snapshots stored panel-side ---
BACKUP_DIR = os.path.join(os.path.dirname(SETTINGS_FILE) or ".", "backups")
EVENTS_FILE = os.path.join(os.path.dirname(SETTINGS_FILE) or ".", "events.jsonl")
_EVENT_LABELS = {
    "/api/action": "容器操作", "/api/update": "更新容器", "/api/update-all": "一键更新", "/api/prune-images": "清理无用镜像",
    "/api/delete-image": "删除镜像", "/api/delete-images": "批量删除镜像",
    "/api/delete-volume": "删除卷", "/api/delete-network": "删除网络",
    "/api/prune-volumes": "清理无主匿名卷", "/api/exec": "容器终端",
    "/api/backup-create": "创建备份", "/api/backup-delete": "删除备份",
    "/api/backup-restore": "恢复备份", "/api/login": "登录", "/api/account": "修改账号",
    "/api/settings": "修改设置",
}
def log_event(path, d, ok, msg=""):
    try:
        target = " ".join(str(d.get(k, "")) for k in
                          ("host", "container", "action", "name", "image", "file")).strip()
        if path == "/api/exec":
            target += " $ " + str(d.get("cmd", ""))[:120]
        rec = {"time": time.strftime("%Y-%m-%d %H:%M:%S"),
               "action": _EVENT_LABELS.get(path, path), "target": target,
               "ok": bool(ok), "msg": str(msg)[:200] if not ok else ""}
        with open(EVENTS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if os.path.getsize(EVENTS_FILE) > 524288:
            lines = open(EVENTS_FILE, encoding="utf-8").read().splitlines()[-500:]
            with open(EVENTS_FILE, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
    except Exception:
        pass

def list_events(limit=200):
    try:
        lines = open(EVENTS_FILE, encoding="utf-8").read().splitlines()[-limit:]
        return [json.loads(x) for x in reversed(lines)]
    except Exception:
        return []


RESTORE_PROBE = r"""
import http.client, json, socket, sys, urllib.parse
class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(120); self.sock.connect("/var/run/docker.sock")
def api(method, path, body=None):
    conn = UnixHTTP("localhost", timeout=120)
    data = json.dumps(body).encode() if body is not None else None
    conn.request(method, path, body=data,
                 headers={"Content-Type": "application/json"} if data else {})
    resp = conn.getresponse(); raw = resp.read(); conn.close()
    try: parsed = json.loads(raw or b"{}")
    except Exception: parsed = {}
    return resp.status, parsed
data = json.load(open(sys.argv[1]))
created, skipped, failed = [], [], []
for old in data.get("containers", []):
    name = (old.get("Name") or "").lstrip("/")
    if not name: continue
    q = urllib.parse.quote(name, safe="")
    status, _ = api("GET", f"/containers/{q}/json")
    if status == 200:
        skipped.append(name); continue
    config = dict(old.get("Config") or {}); config.pop("OnBuild", None)
    host_config = dict(old.get("HostConfig") or {})
    for k in ("ContainerIDFile", "MaskedPaths", "ReadonlyPaths"):
        host_config.pop(k, None)
    body = dict(config); body["HostConfig"] = host_config
    net_mode = host_config.get("NetworkMode") or ""
    if not (net_mode in ("host", "none") or net_mode.startswith("container:")):
        endpoints = {}; old_id = (old.get("Id") or "")[:12]
        for net_name, ep in ((old.get("NetworkSettings") or {}).get("Networks") or {}).items():
            aliases = [a for a in (ep.get("Aliases") or []) if a != old_id]
            entry = {}
            if aliases: entry["Aliases"] = aliases
            ipam = ep.get("IPAMConfig") or {}
            if ipam.get("IPv4Address") or ipam.get("IPv6Address"):
                entry["IPAMConfig"] = {k: v for k, v in ipam.items() if v}
            endpoints[net_name] = entry
        if endpoints: body["NetworkingConfig"] = {"EndpointsConfig": endpoints}
    status, resp = api("POST", f"/containers/create?name={q}", body)
    if status not in (200, 201):
        failed.append(name + ": " + str(resp.get("message") or status)[:120]); continue
    if (old.get("State") or {}).get("Running"):
        api("POST", f"/containers/{q}/start")
    created.append(name)
print(json.dumps({"created": created, "skipped": skipped, "failed": failed},
                 ensure_ascii=False))
"""

def _backup_path(fname):
    if not re.fullmatch(r"backup-[\w.-]+\.json", fname or ""):
        return None
    return os.path.join(BACKUP_DIR, fname)

def list_backups():
    out = []
    try:
        for fname in sorted(os.listdir(BACKUP_DIR), reverse=True):
            path = _backup_path(fname)
            if not path or not os.path.isfile(path):
                continue
            try:
                with open(path) as f:
                    d = json.load(f)
                out.append({"file": fname, "host": d.get("host", ""),
                            "created_at": d.get("created_at", 0),
                            "containers": len(d.get("containers", [])),
                            "size": os.path.getsize(path)})
            except Exception:
                continue
    except FileNotFoundError:
        pass
    return out

def create_backup(host):
    if host != "local":
        return None
    p = subprocess.run(["sh", "-c", "docker inspect $(docker ps -aq)"],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip()[-200:] or "inspect failed")
    containers = json.loads(p.stdout or "[]")
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = int(time.time())
    fname = f"backup-{host}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(ts))}.json"
    path = os.path.join(BACKUP_DIR, fname)
    with open(path, "w") as f:
        json.dump({"host": host, "created_at": ts, "containers": containers},
                  f, ensure_ascii=False)
    os.chmod(path, 0o600)
    return {"file": fname, "containers": len(containers)}

def restore_backup(fname):
    path = _backup_path(fname)
    if not path or not os.path.isfile(path):
        return None
    with open(path) as f:
        data = json.load(f)
    p = subprocess.run(["python3", "-", path], input=RESTORE_PROBE,
                       capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip()[-300:] or "restore failed")
    return json.loads(p.stdout.strip().splitlines()[-1])

def backup_yaml(fname):
    path = _backup_path(fname)
    if not path or not os.path.isfile(path):
        return None
    with open(path) as f:
        data = json.load(f)
    def q(v):
        return json.dumps(str(v), ensure_ascii=False)
    lines = ["services:"]
    for c in data.get("containers", []):
        cfg, host = c.get("Config") or {}, c.get("HostConfig") or {}
        name = (c.get("Name") or "").lstrip("/")
        if not name:
            continue
        svc = re.sub(r"[^A-Za-z0-9_.-]", "-", name)
        lines.append(f"  {svc}:")
        lines.append(f"    image: {q(cfg.get('Image',''))}")
        lines.append(f"    container_name: {q(name)}")
        restart = (host.get("RestartPolicy") or {}).get("Name")
        if restart and restart != "no":
            lines.append(f"    restart: {q(restart)}")
        if host.get("NetworkMode") == "host":
            lines.append("    network_mode: host")
        ports = []
        for cport, binds in (host.get("PortBindings") or {}).items():
            for b in binds or []:
                hp = b.get("HostPort")
                if hp:
                    ports.append(f"{hp}:{cport.split('/')[0]}")
        if ports:
            lines.append("    ports:")
            lines += [f"      - {q(p)}" for p in ports]
        binds = host.get("Binds") or []
        if binds:
            lines.append("    volumes:")
            lines += [f"      - {q(b)}" for b in binds]
        env = cfg.get("Env") or []
        if env:
            lines.append("    environment:")
            lines += [f"      - {q(e)}" for e in env]
        if cfg.get("Entrypoint"):
            lines.append(f"    entrypoint: {json.dumps(cfg['Entrypoint'], ensure_ascii=False)}")
        if cfg.get("Cmd"):
            lines.append(f"    command: {json.dumps(cfg['Cmd'], ensure_ascii=False)}")
        mem = host.get("Memory") or 0
        if mem:
            lines.append(f"    mem_limit: {mem}")
    return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send_body(self, body, ctype="application/json; charset=utf-8", code=200, headers=None):
        if isinstance(body, str): body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path == "/health":
            return self.send_body(json.dumps({"ok": True, "version": PANEL_VERSION, "build": "2026-12-14", "instance": INSTANCE_ID}))
        if u.path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
            return self.send_body(base64.b64decode(APPLE_TOUCH_ICON), "image/png",
                                  headers={"Cache-Control": "public, max-age=86400"})
        if not valid_session(self.headers.get("Cookie"), self.headers.get("Host")):
            if u.path == "/":
                return self.send_body(LOGIN_HTML.replace("__PANEL_VERSION__", PANEL_VERSION), "text/html; charset=utf-8", headers={"Cache-Control": "no-store"})
            return self.send_body('{"error":"unauthorized"}', code=401)
        if u.path == "/":
            self.send_body(HTML.replace("__PANEL_VERSION__", PANEL_VERSION), "text/html; charset=utf-8", headers={"Cache-Control": "no-store"})
        elif u.path == "/api/icon":
            data, ctype = fetch_icon(q.get("slug", [""])[0], q.get("url", [""])[0])
            if data is None:
                return self.send_body('{"error":"no icon"}', code=404)
            return self.send_body(data, ctype, headers={"Cache-Control": "public, max-age=604800", "Content-Security-Policy": "default-src 'none'; sandbox", "X-Content-Type-Options": "nosniff", "Content-Disposition": 'inline; filename="icon"'})
        elif u.path == "/api/hosts":
            self.send_body(json.dumps(get_hosts(force=q.get("force") == ["1"]), ensure_ascii=False))
        elif u.path == "/api/logs":
            self.send_body(get_logs(q.get("host", ["local"])[0],
                                    q.get("container", [""])[0],
                                    q.get("tail", ["200"])[0]),
                           "text/plain; charset=utf-8")
        elif u.path == "/api/selfcheck":
            out = {}
            for hid in ("local",):
                ts, data = _selfcheck_cache.get(hid, (0, {}))
                get_selfcheck(hid)
                out[hid] = {"ts": int(ts), "containers": data}
            self.send_body(json.dumps(out, ensure_ascii=False))
        elif u.path == "/api/update-status":
            job = _update_jobs.get((q.get("host", ["local"])[0], q.get("container", [""])[0]))
            self.send_body(json.dumps(job or {"state": "none"}, ensure_ascii=False))
        elif u.path == "/api/update-all-status":
            self.send_body(json.dumps(update_all_status(), ensure_ascii=False))
        elif u.path == "/api/settings":
            self.send_body(json.dumps(get_settings(), ensure_ascii=False))
        elif u.path == "/api/image-detail":
            self.send_body(json.dumps(image_detail(q.get("host", [""])[0],
                                                  q.get("image", [""])[0]), ensure_ascii=False))
        elif u.path == "/api/events":
            self.send_body(json.dumps({"events": list_events()}, ensure_ascii=False))
        elif u.path == "/api/volumes":
            self.send_body(json.dumps(get_volumes(), ensure_ascii=False))
        elif u.path == "/api/networks":
            self.send_body(json.dumps(get_networks(), ensure_ascii=False))
        elif u.path == "/api/container-detail":
            self.send_body(json.dumps(container_detail(q.get("host", [""])[0],
                                                       q.get("container", [""])[0]), ensure_ascii=False))
        elif u.path == "/api/images":
            self.send_body(json.dumps(get_images(force=q.get("force") == ["1"]), ensure_ascii=False))
        elif u.path == "/api/self-update-status":
            result = {}
            try:
                with open(os.path.join(os.path.dirname(SETTINGS_FILE) or ".",
                                       "self-update-result.json")) as f:
                    result = json.load(f)
            except Exception:
                pass
            self.send_body(json.dumps(result, ensure_ascii=False))
        elif u.path == "/api/overview":
            self.send_body(json.dumps(get_overview(), ensure_ascii=False))
        elif u.path == "/api/backups":
            self.send_body(json.dumps({"backups": list_backups()}, ensure_ascii=False))
        elif u.path == "/api/backup-yaml":
            fname = q.get("file", [""])[0]
            y = backup_yaml(fname)
            if y is None:
                return self.send_body('{"error":"not found"}', code=404)
            self.send_body(y, "text/yaml; charset=utf-8",
                           headers={"Content-Disposition":
                                    f'attachment; filename="{fname[:-5]}.yml"'})
        elif u.path == "/api/backup":
            host = q.get("host", ["local"])[0]
            try:
                data = get_backup(host)
                if data is None:
                    return self.send_body('{"error":"unknown host"}', code=400)
                self.send_body(json.dumps(data, ensure_ascii=False, indent=2),
                               headers={"Content-Disposition":
                                        f'attachment; filename="speedocker-backup-{host}.json"'})
            except Exception as e:
                self.send_body(json.dumps({"error": str(e)[-200:]}), code=500)
        else:
            self.send_body('{"error":"not found"}', code=404)
    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/api/action", "/api/update", "/api/update-all", "/api/prune-images", "/api/delete-image", "/api/delete-images", "/api/settings",
                        "/api/login", "/api/logout", "/api/account", "/api/backup-create",
                        "/api/backup-delete", "/api/backup-restore", "/api/delete-volume", "/api/exec", "/api/prune-volumes", "/api/delete-network"):
            return self.send_body('{"error":"not found"}', code=404)
        try:
            length = int(self.headers.get("Content-Length", 0))
            d = json.loads(self.rfile.read(length) or b"{}")
            if path in ("/api/backup-create", "/api/backup-delete", "/api/backup-restore"):
                if not valid_session(self.headers.get("Cookie"), self.headers.get("Host")):
                    return self.send_body('{"error":"unauthorized"}', code=401)
                try:
                    if path == "/api/backup-create":
                        r = create_backup(d.get("host", "local"))
                        if r is None:
                            return self.send_body('{"ok":false,"msg":"unknown host"}', code=400)
                        log_event(path, d, True)
                        return self.send_body(json.dumps({"ok": True, **r}, ensure_ascii=False))
                    fname = d.get("file", "")
                    bpath = _backup_path(fname)
                    if not bpath or not os.path.isfile(bpath):
                        return self.send_body('{"ok":false,"msg":"backup not found"}', code=404)
                    if path == "/api/backup-delete":
                        os.remove(bpath)
                        log_event(path, d, True)
                        return self.send_body('{"ok":true}')
                    r = restore_backup(fname)
                    log_event(path, d, True)
                    return self.send_body(json.dumps({"ok": True, **r}, ensure_ascii=False))
                except Exception as e:
                    return self.send_body(json.dumps(
                        {"ok": False, "msg": str(e)[-300:]}, ensure_ascii=False), code=500)
            if path == "/api/login":
                ip = self.client_address[0]
                fails, until = _login_fails.get(ip, (0, 0))
                if time.time() < until:
                    return self.send_body(json.dumps(
                        {"ok": False, "msg": "尝试太多次，请 5 分钟后再试"}, ensure_ascii=False))
                if check_login(d.get("username", ""), d.get("password", "")):
                    log_event(path, {"host": ip}, True)
                    _login_fails.pop(ip, None)
                    secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
                    return self.send_body('{"ok":true}', headers={
                        "Set-Cookie": f"{cookie_name(self.headers.get('Host'))}={make_session()}; Path=/; "
                                      f"HttpOnly; SameSite=Lax; Max-Age=2592000{secure}"})
                fails += 1
                _login_fails[ip] = (fails, time.time() + 300 if fails >= 5 else 0)
                return self.send_body(json.dumps(
                    {"ok": False, "msg": "用户名或密码不对"}, ensure_ascii=False))
            if not valid_session(self.headers.get("Cookie"), self.headers.get("Host")):
                return self.send_body('{"ok":false,"msg":"未登录"}', code=401)
            if path == "/api/logout":
                return self.send_body('{"ok":true}', headers={
                    "Set-Cookie": f"{cookie_name(self.headers.get('Host'))}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"})
            if path == "/api/account":
                ok, msg = change_account(d.get("currentPassword", ""),
                                         d.get("newUsername", ""), d.get("newPassword", ""))
                return self.send_body(json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
            if path == "/api/settings":
                ok, msg = True, json.dumps(save_settings(d), ensure_ascii=False)
            elif path == "/api/prune-images":
                ok, msg = prune_images(d.get("host", ""))
            elif path == "/api/delete-image":
                ok, msg = delete_image(d.get("host", ""), d.get("image", ""))
            elif path == "/api/delete-images":
                ok, msg = delete_images(d.get("host", ""), d.get("images", []))
            elif path == "/api/delete-volume":
                ok, msg = delete_volume(d.get("host", ""), d.get("name", ""))
            elif path == "/api/delete-network":
                ok, msg = delete_network(d.get("host", ""), d.get("name", ""))
            elif path == "/api/prune-volumes":
                ok, msg = prune_anon_volumes(d.get("host", ""))
            elif path == "/api/exec":
                ok, msg = exec_in_container(d.get("host", ""), d.get("container", ""), d.get("cmd", ""))
            elif path == "/api/update":
                ok, msg = do_update(d.get("host", ""), d.get("container", ""))
            elif path == "/api/update-all":
                ok, msg = do_update_all(d.get("items"))
            else:
                ok, msg = do_action(d.get("host", ""), d.get("container", ""), d.get("action", ""))
            log_event(path, d, ok, msg)
            self.send_body(json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        except Exception as e:
            self.send_body(json.dumps({"ok": False, "msg": str(e)}), code=500)

def _background_refresh():
    while True:
        try:
            get_hosts(force=True)
            get_images()
        except Exception:
            pass
        time.sleep(25)

if __name__ == "__main__":
    ensure_auth()
    print(f"Speedo Panel on :{PORT}", flush=True)
    threading.Thread(target=_background_refresh, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
