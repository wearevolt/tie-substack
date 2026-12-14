#!/usr/bin/env python3
"""tie-substack: local MCP server (stdio) for scheduling Substack posts, one server for
several client publications.

Substack has no official write API, so this server wraps the community
`python-substack` library (Substack's internal endpoints) to create drafts, pin the
post slug (=> the public URL is known BEFORE publication), and schedule publication.
It exists so the tie-social skill can run its Substack leg from Claude surfaces
(Cowork/Desktop) without any credential ever entering the model context.

0.5.0: ONE server entry serves every client.
  - A client registry (~/.tie-substack/clients.json, 0600) keys on the brand slug used
    by the tie-social plugin (brands/<slug>/brand.json -> substack.client) and holds the
    publication URL, the bound cookie source (a standard browser profile or a dedicated
    user-data dir) and the pinned identity (`act_as`).
  - One session per client (~/.tie-substack/sessions/<slug>.json, 0600). Values never
    leave this process: tools report cookie NAMES, handles and outcomes only (since 0.10.0
    export_session hands out the session sealed for the marketing server, never the value).
  - Every Substack-facing tool takes `client`; there is no "current client". Every
    publication-scoped tool also takes `expected_publication`: before the handler runs
    the dispatcher compares the canonical host of that value, the registry's publication
    for the client and the publication the live session actually reaches, and refuses on
    any mismatch, naming all three. Every response echoes client, publication and identity.
  - Three tool scopes, each handed only its own facade (structural, not a convention):
      registry    local only, no network: list_clients, add_client, list_browser_profiles,
                  open_client_browser
      probe       identity and access probes: clients_status, bind_client, refresh_session
      publication the full python-substack client, only after the check above
  - Sessions switch per call; an expired session is re-read once from the client's bound
    cookie source, then the call fails with the fix named.

0.6.0: Substack Notes, through Substack's own Notes scheduler (a note draft with a
trigger_at is published by Substack, so nothing here runs at publish time):
create_note_draft, schedule_note, unschedule_note, update_note_draft, list_note_drafts,
delete_note_draft, publish_note. Notes belong to the logged-in user, not the publication, so
every note tool also requires that user's primary publication to be the client's.

0.6.1: every request to Substack on a client's session that is refused with 429 (Too Many
Requests) is retried up to 4 times after a growing pause or its Retry-After (a write is never
retried after a read error, so nothing doubles), and named plainly when it still fails, also
by the session tools (clients_status, refresh_session, bind_client), which no longer report it
as an expired session; schedule_note warns about another scheduled note less than 10 minutes away.

0.7.0: read-only stats as the author sees them: get_note_stats, list_post_stats,
get_post_stats, get_reading_times. Owner's login only; nothing stored.

0.8.0: a dedicated browser window per client, read through Chrome DevTools (cookie source
`cdp`): bind_client dedicated=true opens ~/.tie-substack/browsers/<client> for a one-time
Substack login, and every later read (refresh_session, the automatic re-read) starts that
profile headless for a second, takes the substack.com cookies and closes it. Nothing is
decrypted, so it works where the Cookies DB cannot be read (Chrome on Windows); the default
there, opt-in on macOS (needs websocket-client).

0.8.1: the login window has no debugging port (Substack sent no sign-in email to it); log in,
close it, bind again.

0.9.0: one Claude Desktop extension for macOS and Windows (uv runtime). bind_client with no
source opens the dedicated window on macOS too (the standard-profile scan is gone); an explicit
profile or cookie file still binds on macOS. `remove-entry` drops the installer's config entry
so it does not run beside the extension.

0.9.1: client isolation. bind_client refuses an account already pinned to another client
(confirm_shared_identity overrides); `client` asks the model to ask when none is named;
refresh_session reopens a dedicated window that lost its login (login_needed + tell_user).

0.10.0: export_session seals a client's live session for the marketing server's session store
(`v1.<key id>.<sealed box>`, opened only by the server's private key); a dead session is never
sealed. Needs pynacl.

Env:
  TIE_SUBSTACK_HOME        registry home (default ~/.tie-substack); tests point it at a temp dir
  TIE_SUBSTACK_SEAL_KEY    "<key id>:<base64 public key>" of another session store (a test
                           server's), in place of the built-in key
  TIE_SUBSTACK_CLIENT +    an explicit substack.sid for exactly that client (CI-style setups);
  SUBSTACK_SESSION_TOKEN   ignored for every other client

CLI (used by install.command for the 0.4 -> 0.5 migration; offline except check-clients):
  server.py migrate --desktop-config PATH [--default-slug tie] [--installed-server PATH]
  server.py check-clients
  server.py switch --desktop-config PATH --command PY --server SERVER [--failed a,b]
  server.py rollback --desktop-config PATH [--last]
  server.py remove-entry --desktop-config PATH    (install.command --to-extension, 0.9.0)

Protocol: MCP over stdio, newline-delimited JSON-RPC 2.0. Requires: python-substack,
websocket-client (the dedicated window, cookie source `cdp`), pynacl (export_session);
pycookiecheat optional, macOS (an explicit browser profile or cookie file).
"""

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime, timezone

SERVER_NAME = "tie-substack"
SERVER_VERSION = "0.10.0"
# Public keys of the marketing server's session store, by key id; export_session seals for
# SEAL_KEY_ID. Public by nature: they seal, only the server's private key opens.
SEAL_KEYS = {"k1": "2GHsrTLDSzgBGcAva5VkVbHFmSw2LgmtCYHQ98nwOC8="}
SEAL_KEY_ID = "k1"
SEAL_KEY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
SEAL_VALID_SECONDS = 300  # the server refuses an older sealed session
CONFIG_FORMAT_VERSION = 1

AUDIENCE_VALUES = ("everyone", "only_free", "only_paid", "founding")
COMMENT_VALUES = ("none", "only_paid", "everyone")  # "none" == comments disabled
PAID_AUDIENCE_VALUES = ("only_free", "only_paid", "founding")
FALLBACK_PROTOCOL = "2025-06-18"
SESSION_TTL_SECONDS = 600  # a validated session is trusted this long between probes
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
CLIENT_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
NOTE_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://(?:[^\s()]|\([^\s()]*\))+)\)"
                          r"|(https?://(?:[^\s<>()]|\([^\s<>()]*\))*(?:[^\s<>().,;:!?'\"]|\([^\s<>()]*\)))")
NOTE_DRAFTS_PAGE = 20  # feed/drafts page size, as the Notes editor requests it
NOTE_CLASH_WINDOW = 10 * 60  # seconds; schedule_note warns about another scheduled note this close
RESERVED_NAMES = ("clients.json", "migration.json")
RESERVED_DIR_PREFIXES = ("sessions", "backup-", "legacy", "venv", "python", "cache", "bin")

_write_lock = threading.Lock()
_bind_lock = threading.Lock()  # shared-account check + pin, atomically
_api_lock = threading.Lock()
_api_cache = {}  # slug -> {"api", "handle", "email", "sid", "validated_at"}


def home():
    return os.path.expanduser(os.environ.get("TIE_SUBSTACK_HOME", "~/.tie-substack"))


def on_windows():
    """The one platform switch (tests pin it to check either OS's behaviour anywhere)."""
    return sys.platform == "win32"


def close_hint():
    """How a user releases the login window's profile: closing the last window ends Chrome on
    Windows, not on macOS, where it keeps running (and holding the profile) until quit."""
    return "close it" if on_windows() else "quit that Chrome (Cmd+Q in its window; closing the window leaves it running)"


def login_tell_user(subdomain=None, browser="chrome", release=True):
    """The sentence the model relays word for word when a login window opens: what to do and what
    to answer, so the next step (bind again / refresh) has a cue. release=False: the profile is
    read from its Cookies DB (macOS user_data_dir), so the window may stay open."""
    app = BROWSER_APPS.get(browser or "chrome", "Google Chrome")
    who = " as a user of %s.substack.com" % subdomain if subdomain else ""
    if not release:
        done = ""
    elif on_windows():
        done = " close that window and"
    else:
        done = " quit %s with Cmd+Q (closing the window is not enough) and" % app
    return "Log in to Substack in the separate %s window that opened%s, then%s reply done." % (app, who, done)


def clients_path():
    return os.path.join(home(), "clients.json")


def sessions_dir():
    return os.path.join(home(), "sessions")


def session_path(slug):
    return os.path.join(sessions_dir(), "%s.json" % slug)


def journal_path():
    return os.path.join(home(), "migration.json")


def log(msg):
    sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stderr.flush()


def send(obj):
    line = json.dumps(obj, separators=(",", ":"))
    with _write_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def reply(req_id, result):
    send({"jsonrpc": "2.0", "id": req_id, "result": result})


def reply_error(req_id, code, message):
    send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


class ClientError(RuntimeError):
    """A refusal the caller can act on (unknown client, unbound, mismatch)."""


class NoLoginInWindow(ClientError):
    """The dedicated window has no Substack login."""


class PublicationMismatch(ClientError):
    def __init__(self, client, expected, registry, live):
        self.client, self.expected, self.registry, self.live = client, expected, registry, live
        super().__init__(
            "publication mismatch for client %r: expected_publication=%r, registry=%r, "
            "live session reaches=%r. Nothing was done. Fix the brand (publication.domain), the "
            "registry (add_client / bind_client) or the session (refresh_session) so all three "
            "agree." % (client, expected, registry, live if live is not None else "(not probed)")
        )


# ---------------------------------------------------------------- private storage


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("%s is unreadable: %s" % (path, e))


def write_private_json(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    try:
        os.chmod(d, stat.S_IRWXU)
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)  # 0600: sessions hold cookies
    os.replace(tmp, path)


def load_clients():
    data = read_json(clients_path(), {"version": CONFIG_FORMAT_VERSION, "clients": {}})
    if not isinstance(data, dict) or not isinstance(data.get("clients"), dict):
        raise RuntimeError("%s has an unexpected shape" % clients_path())
    return data


def save_clients(data):
    data["version"] = CONFIG_FORMAT_VERSION
    write_private_json(clients_path(), data)


def validate_client_slug(slug):
    s = (slug or "").strip().lower()
    if not CLIENT_RE.match(s):
        raise ClientError(
            "client %r is not a valid slug (lowercase letters, digits, hyphens; the brand's "
            "identity.slug)" % slug
        )
    return s


def client_record(slug):
    s = validate_client_slug(slug)
    clients = load_clients()["clients"]
    rec = clients.get(s)
    if rec is None:
        raise ClientError(
            "unknown client %r; configured clients: %s. Add it with add_client, then "
            "bind_client." % (s, ", ".join(sorted(clients)) or "(none)")
        )
    return s, rec


def update_client(slug, **fields):
    data = load_clients()
    rec = data["clients"].setdefault(slug, {})
    rec.update(fields)
    save_clients(data)
    return rec


def load_session(slug):
    return read_json(session_path(slug), {})


def save_session(slug, cookies, probe=None, source_path=None):
    write_private_json(session_path(slug), {
        "cookies": cookies,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "handle": (probe or {}).get("handle"),
        "source_path": source_path,
    })


def session_cookies(slug):
    """The client's stored cookies. An env token applies to exactly the client named by
    TIE_SUBSTACK_CLIENT (CI-style setups) and never to anyone else."""
    if env_override_for(slug):
        return {"substack.sid": os.environ["SUBSTACK_SESSION_TOKEN"]}
    return load_session(slug).get("cookies") or {}


def env_override_for(slug):
    """Does SUBSTACK_SESSION_TOKEN override this client's session?"""
    return bool(os.environ.get("SUBSTACK_SESSION_TOKEN")) and \
        os.environ.get("TIE_SUBSTACK_CLIENT", "").strip().lower() == slug


# ---------------------------------------------------------------- URLs


def normalize_publication_url(url):
    """Force the https://<name>.substack.com form python-substack's resolver requires."""
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if u.lower().startswith("http://"):
        u = "https://" + u[len("http://"):]
    elif not u.lower().startswith("https://"):
        u = "https://" + u
    return u


SUBDOMAIN_RE = re.compile(r"^https://([^./]+)\.substack\.com$", re.I)


def subdomain_of(url):
    m = SUBDOMAIN_RE.match(normalize_publication_url(url))
    return m.group(1).lower() if m else None


def canonical_host(value):
    """Lower-case host of a publication given as URL, host, or host/path."""
    v = (value or "").strip().lower()
    v = re.sub(r"^https?://", "", v)
    v = v.split("/")[0].split("?")[0]
    return v[4:] if v.startswith("www.") else v


def cookies_string(cookies):
    return "; ".join("%s=%s" % (k, v) for k, v in cookies.items())


# ---------------------------------------------------------------- browsers (macOS)

CHROME_FAMILY_DATA_DIRS = {
    "chrome": "~/Library/Application Support/Google/Chrome",
    "chromium": "~/Library/Application Support/Chromium",
    "brave": "~/Library/Application Support/BraveSoftware/Brave-Browser",
}
BROWSER_APPS = {"chrome": "Google Chrome", "chromium": "Chromium", "brave": "Brave Browser"}
WINDOWS_DATA_DIRS = {"chrome": ("Google", "Chrome", "User Data"), "chromium": ("Chromium", "User Data"),
                     "brave": ("BraveSoftware", "Brave-Browser", "User Data")}


def browser_data_dir(browser):
    """The browser's STANDARD data dir (holds Local State and the profiles), per OS."""
    if on_windows():
        base, rel = os.environ.get("LOCALAPPDATA"), WINDOWS_DATA_DIRS.get(browser)
        return os.path.join(base, *rel) if base and rel else None
    return CHROME_FAMILY_DATA_DIRS.get(browser)


def chrome_profile_cookie_files(browser, root=None):
    """(profile_name, cookie_file) for every profile of the browser's STANDARD data dir
    (Default, Profile 1, ...). A dedicated --user-data-dir lives elsewhere and is bound
    explicitly (bind_client user_data_dir=)."""
    base = root or browser_data_dir(browser)
    if not base:
        return []
    base = os.path.expanduser(base)
    if not os.path.isdir(base):
        return []
    out = []
    for name in sorted(os.listdir(base)):
        if name == "Default" or name.startswith("Profile "):
            cf = os.path.join(base, name, "Cookies")
            if os.path.isfile(cf):
                out.append((name, cf))
    return out


def standard_install_browser(path):
    """Which browser family's STANDARD install contains this cookie path, else None."""
    if not path:
        return None
    p = os.path.expanduser(path)
    for b in CHROME_FAMILY_DATA_DIRS:
        root = browser_data_dir(b)
        if root and p.startswith(os.path.expanduser(root) + os.sep):
            return b
    return None


def local_state_path(browser, root=None):
    base = root or browser_data_dir(browser)
    if not base:
        return None
    return os.path.join(os.path.expanduser(base), "Local State")


def local_state_profiles(browser, root=None):
    """[{dir, name, email}] from the browser's plaintext 'Local State' (profile.info_cache).
    Names/emails only; never touches the Cookies DB or the Keychain."""
    path = local_state_path(browser, root)
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("could not parse %s: %s" % (path, e))
    info = (data.get("profile") or {}).get("info_cache") or {}
    out = []
    for d in sorted(info):
        meta = info[d] or {}
        out.append({
            "dir": d,
            "name": meta.get("name") or meta.get("gaia_name") or "",
            "email": meta.get("user_name") or "",
        })
    return out


def resolve_profile_selector(selector, browser, root=None):
    """The one profile a human-friendly selector means: directory name, display name or
    email, case-insensitive, exact first, substring only when nothing matches exactly."""
    profiles = local_state_profiles(browser, root)
    if not profiles:
        raise RuntimeError(
            'no browser profiles found: no "Local State" file under %s (is %s installed?)'
            % (root or browser_data_dir(browser), browser)
        )
    sel = (selector or "").strip().lower()
    if not sel:
        raise ValueError("profile selector is empty")

    def fields(p):
        return (p["dir"].lower(), p["name"].lower(), p["email"].lower())

    cands = [p for p in profiles if sel in fields(p)]
    if not cands:
        cands = [p for p in profiles if any(sel in f for f in fields(p) if f)]
    if len(cands) == 1:
        return cands[0]
    if not cands:
        raise ValueError(
            "profile %r does not match any %s profile; available: %s (see list_browser_profiles)"
            % (selector, browser, profiles)
        )
    raise ValueError(
        "profile %r matches %d profiles: %s; use the exact directory name, display name or "
        "email (see list_browser_profiles)" % (selector, len(cands), cands)
    )


def read_browser_cookies(pycookiecheat, browser, cookie_file, errors):
    """One profile's substack.com cookies, or None (pycookiecheat's API moved between
    versions; try the new form, then the old)."""
    url = "https://substack.com"
    try:
        bt = pycookiecheat.BrowserType(browser)
        return pycookiecheat.chrome_cookies(url, browser=bt, cookie_file=cookie_file) \
            if browser != "firefox" else pycookiecheat.firefox_cookies(url)
    except Exception as e:  # noqa: BLE001
        errors.append(str(e))
        try:
            return pycookiecheat.chrome_cookies(url, cookie_file=cookie_file)
        except Exception as e2:  # noqa: BLE001
            errors.append(str(e2))
    return None


def import_pycookiecheat():
    try:
        import pycookiecheat  # noqa: PLC0415
    except ImportError:
        raise RuntimeError(
            "pycookiecheat is not installed in the server's environment, so a browser profile or "
            "cookie file cannot be read; bind_client with dedicated: true (a window of its own) instead"
        )
    return pycookiecheat


# ---------------------------------------------------------------- dedicated window (DevTools)

CDP_TIMEOUT = 30  # seconds for a started profile to open DevTools (a cold first start took 14), and for one answer
WINDOWS_BROWSERS = {"chrome": ("Google", "Chrome", "Application", "chrome.exe"),
                    "chromium": ("Chromium", "Application", "chrome.exe"),
                    "brave": ("BraveSoftware", "Brave-Browser", "Application", "brave.exe")}


def import_websocket():
    try:
        import websocket  # noqa: PLC0415  (websocket-client)
    except ImportError:
        raise RuntimeError(
            "websocket-client is not installed in the server's environment; a dedicated window is "
            "read through it (the Windows extension bundles it; elsewhere: pip install websocket-client)"
        )
    return websocket


def dedicated_profile_dir(slug):
    return os.path.join(home(), "browsers", slug)


def chrome_executable(browser):
    """The browser binary, launched directly so its flags and process are ours."""
    if on_windows():
        rel = WINDOWS_BROWSERS.get(browser)
        roots = [r for r in (os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")) if r]
        for r in roots if rel else ():
            if os.path.isfile(os.path.join(r, *rel)):
                return os.path.join(r, *rel)
        raise ClientError("%s is not installed in the standard places (%s)" % (browser, ", ".join(roots)))
    app = BROWSER_APPS.get(browser, "Google Chrome")
    path = "/Applications/%s.app/Contents/MacOS/%s" % (app, app)
    if not os.path.isfile(path):
        raise ClientError("%s is not installed at %s" % (app, path))
    return path


def devtools_endpoint(user_data_dir):
    """The browser websocket of a running profile with DevTools on, else None. Chrome writes
    <user_data_dir>/DevToolsActivePort (the port, then the browser's websocket path) when started
    with --remote-debugging-port; the path is checked so a port reused by another browser after
    this one quit is never taken for it."""
    try:
        with open(os.path.join(user_data_dir, "DevToolsActivePort")) as f:
            port, ws_path = int(f.readline().strip()), f.readline().strip()
    except (OSError, ValueError):
        return None
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=2) as r:
            ws_url = json.load(r).get("webSocketDebuggerUrl") or ""
    except Exception:  # noqa: BLE001  (a file left by a browser that has quit)
        return None
    return ws_url if ws_path and ws_url.endswith(ws_path) else None


def launch_dedicated(browser, user_data_dir, headless=False, url="about:blank", devtools=True):
    """Start the dedicated profile; devtools=False for the login window (Substack sends no
    sign-in email to a browser with a debugging port). Output to DEVNULL: stdout is JSON-RPC."""
    os.makedirs(user_data_dir, exist_ok=True)
    try:
        os.remove(os.path.join(user_data_dir, "DevToolsActivePort"))
    except OSError:
        pass
    cmd = ([chrome_executable(browser), "--user-data-dir=%s" % user_data_dir]
           + (["--remote-debugging-port=0"] if devtools else [])
           + ["--no-first-run", "--no-default-browser-check"] + (["--headless=new"] if headless else []) + [url])
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,  # noqa: S603
                            stderr=subprocess.DEVNULL)


def wait_devtools(user_data_dir, proc):
    deadline = time.time() + CDP_TIMEOUT
    while time.time() < deadline:
        ws_url = devtools_endpoint(user_data_dir)
        if ws_url:
            return ws_url
        if proc.poll() is not None:
            return None  # handed off to a window already open on this profile without DevTools
        time.sleep(0.25)
    return None


def cdp_call(ws_url, method):
    """One DevTools command on the browser target; its result."""
    websocket = import_websocket()
    ws = websocket.create_connection(ws_url, timeout=CDP_TIMEOUT, suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": method}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                if msg.get("error"):
                    raise RuntimeError("DevTools %s: %s" % (method, msg["error"].get("message")))
                return msg.get("result") or {}
    finally:
        ws.close()


def stop_browser(ws_url, proc):
    if ws_url:
        try:
            cdp_call(ws_url, "Browser.close")
        except Exception:  # noqa: BLE001  (the browser may go before it answers)
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        if on_windows():
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],  # noqa: S603, S607
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            proc.kill()
            proc.wait()


def cdp_cookies(user_data_dir, browser):
    """The substack.com cookies of a dedicated profile through DevTools: from its window when it
    is open with DevTools on, else from the profile started headless for the read and closed."""
    user_data_dir = os.path.expanduser(user_data_dir)
    with profile_lock(user_data_dir):
        ws_url, proc = devtools_endpoint(user_data_dir), None
        if not ws_url:
            proc = launch_dedicated(browser, user_data_dir, headless=True)
            ws_url = wait_devtools(user_data_dir, proc)
        try:
            if not ws_url:
                raise ClientError(
                    "the dedicated window %s did not open DevTools; if the login window is still running, "
                    "%s and retry" % (user_data_dir, close_hint()))
            cookies = cdp_call(ws_url, "Storage.getCookies").get("cookies") or []
        finally:
            if proc is not None:
                stop_browser(ws_url, proc)
    return {c["name"]: c["value"] for c in cookies if (c.get("domain") or "").lstrip(".") == "substack.com"}


def open_dedicated_window(source, url="https://substack.com/sign-in"):
    """Open the login window (no DevTools); the profile is read once it is closed."""
    path = os.path.expanduser(source["path"])
    with profile_lock(path):
        if devtools_endpoint(path):
            return "already open"
        proc = launch_dedicated(source.get("browser") or "chrome", path, url=url, devtools=False)
        # Held until the window owns the profile, so a concurrent headless read cannot take it.
        if not wait_claimed(path, proc):
            raise ClientError("the dedicated window %s did not start; if it is open, %s and retry" % (path, close_hint()))
    return "opened"


def wait_claimed(user_data_dir, proc):
    """Wait for Chrome's singleton marker; False if the process exited without one (a failed
    start, not a handoff to an open window)."""
    marker = os.path.join(user_data_dir, "lockfile" if on_windows() else "SingletonLock")
    deadline = time.time() + CDP_TIMEOUT
    while time.time() < deadline:
        if os.path.lexists(marker):
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.25)
    return True


_profile_locks = {}  # user_data_dir -> Lock: one launch/read/close of a profile at a time
_profile_locks_guard = threading.Lock()


def profile_lock(user_data_dir):
    with _profile_locks_guard:
        return _profile_locks.setdefault(os.path.normcase(os.path.abspath(user_data_dir)), threading.Lock())


# ---------------------------------------------------------------- probes


def probe_session(cookies):
    """(ok, info) for a cookie set WITHOUT depending on publication resolution, so
    'session expired' stays distinguishable from 'no access to this publication'."""
    import requests  # noqa: PLC0415  (a python-substack dependency)

    session = requests.Session()
    retry_rate_limits(session)
    r = session.get(
        "https://substack.com/api/v1/user/profile/self", cookies=cookies, timeout=30
    )
    if r.status_code in (401, 403):
        return False, {"reason": "session_invalid", "status": r.status_code}
    r.raise_for_status()
    data = r.json() or {}
    subdomains = []
    for pu in data.get("publicationUsers") or []:
        pub = pu.get("publication") or {}
        if pub.get("subdomain"):
            subdomains.append(pub["subdomain"].lower())
    return True, {
        "handle": data.get("handle") or data.get("name"),
        "email": data.get("email"),
        "user_id": data.get("id"),
        "subdomains": subdomains,
        "primary": (data.get("primaryPublication") or {}).get("subdomain"),
    }


def publication_accessible(probe, target):
    """Can this session act on publication `target`? The SINGLE access predicate."""
    if not target:
        return True
    t = target.lower()
    subs = [s.lower() for s in (probe.get("subdomains") or [])]
    prim = (probe.get("primary") or "").lower()
    return t in subs or t == prim


def accessible_publications(probe):
    out = [s.lower() for s in ((probe or {}).get("subdomains") or [])]
    prim = ((probe or {}).get("primary") or "").lower()
    if prim and prim not in out:
        out.append(prim)
    return sorted(out)


def same_account(probe, rec):
    """Is the probed login the account `rec` is pinned to? By user id when both have it
    (handles change), else by the pin (records bound before 0.9.1)."""
    pin = ((rec or {}).get("act_as") or "").strip()
    if not pin:
        return False
    pinned_id, live_id = (rec or {}).get("act_as_user_id"), (probe or {}).get("user_id")
    if pinned_id is not None and live_id is not None:
        return str(pinned_id) == str(live_id)
    return identity_matches(probe, pin)


def seal_key():
    """(key id, 32-byte public key) export_session seals for: TIE_SUBSTACK_SEAL_KEY when set,
    else the built-in one. Never taken from a tool argument."""
    raw = os.environ.get("TIE_SUBSTACK_SEAL_KEY", "").strip()
    if raw:
        key_id, _, encoded = raw.partition(":")
        where = "TIE_SUBSTACK_SEAL_KEY"
    elif SEAL_KEY_ID:
        key_id, encoded, where = SEAL_KEY_ID, SEAL_KEYS.get(SEAL_KEY_ID) or "", "the built-in key"
    else:
        raise ClientError(
            "this tie-substack carries no key of the marketing server's session store; update the "
            "extension (nothing was sealed)")
    try:
        key = base64.b64decode(encoded, validate=True)
    except ValueError:
        key = b""
    if not SEAL_KEY_ID_RE.fullmatch(key_id) or len(key) != 32:
        raise ClientError('%s is not "<key id>:<base64 of a 32-byte public key>"; nothing was sealed' % where)
    return key_id, key


def seal_session(key_id, key, client, sid, probe, publication):
    """`v1.<key id>.<base64url sealed box>` over the session, whose it is and the publication
    host it was checked for; the form the server's session store opens."""
    try:
        from nacl.public import PublicKey, SealedBox  # noqa: PLC0415
    except ImportError as e:
        raise RuntimeError(
            "pynacl is not installed in the server's environment, so a session cannot be sealed; "
            "update the tie-substack extension (or re-run install.command)") from e
    payload = json.dumps({
        "client": client, "user_id": probe.get("user_id"), "handle": probe.get("handle"),
        "publication": publication, "sid": sid,
        "issued_at": datetime.now(timezone.utc).isoformat(), "nonce": secrets.token_hex(16),
    }).encode("utf-8")
    sealed = SealedBox(PublicKey(key)).encrypt(payload)
    return "v1.%s.%s" % (key_id, base64.urlsafe_b64encode(sealed).decode("ascii"))


def backfill_user_id(slug, rec, probe):
    """Store act_as_user_id on a pre-0.9.1 record once a session matches its pin."""
    user_id = (probe or {}).get("user_id")
    if user_id is None or (rec or {}).get("act_as_user_id") is not None:
        return
    if not identity_matches(probe, ((rec or {}).get("act_as") or "").strip()) or not (rec or {}).get("act_as"):
        return
    update_client(slug, act_as_user_id=user_id)


def backfill_legacy_ids(except_slug):
    """Give other pre-0.9.1 records their user id from their own stored session, which always
    belongs to the pinned account (so no pin comparison, which a rename would break)."""
    for other, r in load_clients()["clients"].items():
        if other == except_slug or not (r.get("act_as") or "").strip() or r.get("act_as_user_id") is not None:
            continue
        cookies = load_session(other).get("cookies") or {}  # stored, not the env override
        if not cookies.get("substack.sid"):
            continue
        try:
            ok, p = probe_session(cookies)
        except Exception:  # noqa: BLE001  (the pin decides)
            continue
        if ok and p.get("user_id") is not None:
            update_client(other, act_as_user_id=p["user_id"])


def identity_matches(probe, act_as):
    """Does the probed session belong to the pinned identity (handle, or email as a
    hand-typed convenience)? An unset pin matches everything."""
    if not act_as:
        return True
    a = act_as.strip().lower()
    return (
        ((probe or {}).get("handle") or "").strip().lower() == a
        or ((probe or {}).get("email") or "").strip().lower() == a
    )


# ---------------------------------------------------------------- cookie sources


def cookie_source_file(source):
    """The Cookies DB a registry cookie_source points at, or None."""
    if not source:
        return None
    kind = source.get("type")
    if kind == "profile":
        files = dict(chrome_profile_cookie_files(source.get("browser") or "chrome"))
        return files.get(source.get("profile"))
    if kind == "user_data_dir":
        return os.path.join(os.path.expanduser(source.get("path") or ""), "Default", "Cookies")
    if kind == "cookie_file":
        return os.path.expanduser(source.get("path") or "")
    return None  # cdp: read through DevTools, never from the Cookies DB


def describe_source(source):
    if not source:
        return "(unbound)"
    kind = source.get("type")
    if kind == "profile":
        return "%s profile %r" % (source.get("browser") or "chrome", source.get("profile"))
    if kind == "user_data_dir":
        return "dedicated browser %s" % source.get("path")
    if kind == "cdp":
        return "dedicated window %s" % source.get("path")
    return "cookie file %s" % source.get("path")


def read_source_cookies(source):
    """Cookies from the bound source. Raises with the fix named."""
    kind = (source or {}).get("type")
    if kind == "cdp" or (kind == "user_data_dir" and on_windows()):  # no Cookies DB read on Windows
        cookies = cdp_cookies(source.get("path") or "", source.get("browser") or "chrome")
        if "substack.sid" not in cookies:
            raise NoLoginInWindow(
                "no Substack login in %s; open it (open_client_browser), log in to Substack there, "
                "%s, then refresh_session" % (describe_source(source), close_hint()))
        return cookies, None
    pycookiecheat = import_pycookiecheat()
    cf = cookie_source_file(source)
    if not cf or not os.path.isfile(cf):
        raise ClientError(
            "the bound cookie source %s has no Cookies database at %s; launch that browser, "
            "log in to Substack there once, then refresh_session" % (describe_source(source), cf)
        )
    errors = []
    cookies = read_browser_cookies(pycookiecheat, source.get("browser") or "chrome", cf, errors)
    if not cookies:
        raise ClientError(
            "could not read cookies from %s (is the browser installed, are you logged in to "
            "substack.com there, was Keychain access granted?): %s"
            % (describe_source(source), " | ".join(errors)[:400])
        )
    if "substack.sid" not in cookies:
        raise ClientError(
            "no substack.sid among the cookies of %s; log in to Substack in that browser first"
            % describe_source(source)
        )
    return cookies, cf


# ---------------------------------------------------------------- session manager


def reset_api(slug=None):
    with _api_lock:
        if slug is None:
            _api_cache.clear()
        else:
            _api_cache.pop(slug, None)


def _context(slug, rec, probe):
    return {
        "client": slug,
        "publication": canonical_host(rec.get("publication_url")),
        "act_as": rec.get("act_as"),
        "logged_in_as": (probe or {}).get("handle"),
    }


def retry_rate_limits(session):
    """python-substack retries a 429 only on GET/DELETE. Substack refuses a rate-limited
    request without running it, so every method is retried the same way; read errors are not
    retried at all (a write may have run before the answer was lost). Used for the client's
    session and for the identity probe."""
    from requests.adapters import HTTPAdapter  # noqa: PLC0415  (python-substack dependencies)
    from urllib3.util.retry import Retry  # noqa: PLC0415

    class RateLimitRetry(Retry):
        def get_backoff_time(self):
            # urllib3 retries the first time with no pause, which a rate limit refuses again:
            # 2, 4, 8, 16 s instead of 0, 2, 4, 8 (a Retry-After from Substack still wins).
            return self.backoff_factor * 2 ** len(self.history)

    session.mount("https://", HTTPAdapter(max_retries=RateLimitRetry(
        total=4, connect=4, read=0, other=0, status=4, status_forcelist=(429,), allowed_methods=None,
        backoff_factor=1, respect_retry_after_header=True, raise_on_status=False)))


def get_api(slug, expected_publication, fresh=False, reread_source=False):
    """(api, context) for one client, after every check: registry entry, expected vs
    registry publication, a valid session (one auto-refresh from the bound source), the
    session reaching the publication, and the pinned identity. Nothing defaults.
    reread_source=True takes a fresh cookie from the bound browser before anything else,
    whatever the stored session's probe would say (a mid-call 401/403)."""
    slug, rec = client_record(slug)
    pub_url = normalize_publication_url(rec.get("publication_url"))
    sub = subdomain_of(pub_url)
    if not sub:
        raise ClientError(
            "client %r has publication_url %r, which is not a https://<name>.substack.com URL; "
            "python-substack resolves only that form (custom domains cannot be used)"
            % (slug, rec.get("publication_url"))
        )
    expected_host = canonical_host(expected_publication)
    registry_host = canonical_host(pub_url)
    if not expected_host:
        raise ClientError("expected_publication is required on every publication-scoped tool")
    if expected_host != registry_host:
        raise PublicationMismatch(slug, expected_host, registry_host, None)
    act_as = (rec.get("act_as") or "").strip()
    if not act_as:
        raise ClientError(
            "client %r is unbound (no act_as identity): run bind_client first, then retry" % slug
        )
    with _api_lock:
        cookies = session_cookies(slug)
        source = rec.get("cookie_source")
        refreshed = False
        if reread_source:
            # The stored cookie was refused mid-call although it may still pass the profile
            # probe below: the only useful move is a fresh cookie from the bound browser.
            if not source:
                raise ClientError(
                    "client %r: Substack refused the session mid-call and there is no bound cookie "
                    "source to re-read; run bind_client" % slug
                )
            cookies, cf = read_source_cookies(source)
            refreshed = True
        elif not cookies.get("substack.sid"):
            if not source:
                raise ClientError(
                    "client %r has no session and no bound cookie source: run bind_client" % slug
                )
            cookies, cf = read_source_cookies(source)
            refreshed = True
        entry = _api_cache.get(slug)
        if (entry and not fresh and not refreshed
                and entry.get("sid") == cookies.get("substack.sid")
                and time.time() - entry.get("validated_at", 0) < SESSION_TTL_SECONDS
                and identity_matches(entry, act_as)):
            return entry["api"], _context(slug, rec, entry)
        ok, probe = probe_session(cookies)
        if not ok and source and not refreshed:
            # One automatic re-read of the bound source, then fail with the fix named.
            cookies, cf = read_source_cookies(source)
            ok, probe = probe_session(cookies)
            refreshed = True
        if not ok:
            raise ClientError(
                "client %r: Substack session is invalid or expired (HTTP %s) and the bound "
                "source %s did not yield a valid one; log in to Substack in that browser, then "
                "refresh_session" % (slug, probe.get("status"), describe_source(source))
            )
        if not publication_accessible(probe, sub):
            raise PublicationMismatch(slug, expected_host, registry_host, accessible_publications(probe))
        if not identity_matches(probe, act_as):
            raise ClientError(
                "client %r: the session is logged in as %r, not the pinned act_as=%r; run "
                "refresh_session(client) (the bound source changed login?) or bind_client with "
                "confirm_switch to re-pin deliberately" % (slug, probe.get("handle"), act_as)
            )
        if refreshed and not os.environ.get("SUBSTACK_SESSION_TOKEN"):
            save_session(slug, cookies, probe, cf)
        if not env_override_for(slug):
            backfill_user_id(slug, rec, probe)
        from substack import Api  # noqa: PLC0415

        if not hasattr(Api, "create_draft_from_markdown"):
            raise RuntimeError(
                "the installed python-substack library is too old for this server (no "
                "Api.create_draft_from_markdown); re-run the installer, which requires Python "
                "3.10+ and a pinned library"
            )
        api = Api(cookies_string=cookies_string(cookies), publication_url=pub_url)
        retry_rate_limits(api._session)
        _api_cache[slug] = {
            "api": api, "handle": probe.get("handle"), "email": probe.get("email"),
            "sid": cookies.get("substack.sid"), "validated_at": time.time(),
        }
        return api, _context(slug, rec, probe)


class ProbeFacade:
    """What probe-scoped tools may do: look at one client's registry record, probe a
    session's identity and access, read the bound cookie source, persist a session or a
    binding. No drafts, no posts, no settings; there is no attribute for them."""

    def __init__(self, slug):
        self.slug, self.record = client_record(slug)

    def subdomain(self):
        return subdomain_of(self.record.get("publication_url"))

    def stored_cookies(self):
        return session_cookies(self.slug)

    def identity(self, cookies):
        if not cookies or "substack.sid" not in cookies:
            return False, {"reason": "no_session"}
        try:
            return probe_session(cookies)
        except Exception as e:  # noqa: BLE001
            if http_status(e) == 429:
                return False, {"reason": "rate_limited"}
            return False, {"reason": "unreachable", "error": str(e)[:200]}

    def reaches(self, probe):
        return publication_accessible(probe, self.subdomain())

    def read_source(self, source):
        return read_source_cookies(source)

    def read_dedicated(self, source):
        """A dedicated profile's cookies, {} when it has none yet (no error: bind asks for a login)."""
        if not os.path.isdir(os.path.expanduser(source["path"])):
            return {}
        return cdp_cookies(source["path"], source.get("browser") or "chrome")

    def open_window(self, source):
        return open_dedicated_window(source)

    def persist(self, cookies, probe, source_path, **record_fields):
        save_session(self.slug, cookies, probe, source_path)
        if record_fields:
            update_client(self.slug, **record_fields)
        reset_api(self.slug)
        self.slug, self.record = client_record(self.slug)


# ---------------------------------------------------------------- substack helpers


def publication_capabilities(api):
    """What this publication can actually do, so choices offered are real ones."""
    pub = api.get_user_primary_publication() or {}
    state = pub.get("payments_state")
    caps = {
        "publication": pub.get("subdomain"),
        "name": pub.get("name"),
        "publication_url": pub.get("publication_url"),
        "payments_state": state,
        "paid_enabled": bool(state) and state != "disabled",
        "pledges_enabled": pub.get("pledges_enabled"),
        "personal_mode": pub.get("is_personal_mode"),
    }
    try:
        sections = api.get_sections() or []
        caps["sections"] = [
            {"id": s.get("id"), "name": s.get("name")} for s in sections if isinstance(s, dict)
        ]
    except Exception as e:  # noqa: BLE001
        caps["sections"] = []
        caps["sections_note"] = "no sections on this publication (%s)" % str(e)[:120]
    try:
        tags = api.get_publication_post_tags() or []
        caps["existing_tags"] = [
            {"id": t.get("id"), "name": t.get("name")} for t in tags if isinstance(t, dict)
        ]
    except Exception as e:  # noqa: BLE001
        caps["existing_tags"] = []
        caps["tags_note"] = "could not list tags: %s" % str(e)[:120]
    if not caps["paid_enabled"]:
        caps["unavailable"] = {
            "audience": list(PAID_AUDIENCE_VALUES),
            "comment_permissions": ["only_paid"],
            "reason": "publication has no paid subscriptions (payments_state=%r)" % state,
        }
    caps["timezone"] = None  # Substack's payload carries none; every schedule passes an offset
    return caps


def validate_settings(audience, comments, caps):
    if audience not in AUDIENCE_VALUES:
        raise ValueError(
            "audience %r is invalid; choose one of %s" % (audience, list(AUDIENCE_VALUES))
        )
    if comments not in COMMENT_VALUES:
        raise ValueError(
            "comment_permissions %r is invalid; choose one of %s ('none' disables comments)"
            % (comments, list(COMMENT_VALUES))
        )
    if not caps.get("paid_enabled"):
        if audience in PAID_AUDIENCE_VALUES:
            raise ValueError(
                "audience %r needs paid subscriptions, which this publication does not have "
                "(payments_state=%r); use 'everyone'" % (audience, caps.get("payments_state"))
            )
        if comments == "only_paid":
            raise ValueError(
                "comment_permissions 'only_paid' needs paid subscriptions, which this "
                "publication does not have; use 'everyone' or 'none'"
            )


def resolve_tags(api, wanted, caps=None):
    """Split requested tags into existing vs new (tags are publication-level objects:
    applying an unknown one creates it permanently, so the caller opts in)."""
    existing = {
        (t.get("name") or "").strip().lower(): t
        for t in ((caps or {}).get("existing_tags") or [])
    }
    if caps is None:
        try:
            existing = {
                (t.get("name") or "").strip().lower(): t
                for t in (api.get_publication_post_tags() or [])
                if isinstance(t, dict)
            }
        except Exception:  # noqa: BLE001
            existing = {}
    norm, seen = [], set()
    for raw in wanted or []:
        t = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
        if t and t not in seen:
            seen.add(t)
            norm.append(t)
    return {
        "normalized": norm,
        "existing": [t for t in norm if t in existing],
        "new": [t for t in norm if t not in existing],
    }


def read_post_tags(api, post_id):
    """Tags actually attached, from the association endpoint (the draft payload has no
    postTags field)."""
    rows = api.call("post/%s/tag" % post_id, "GET") or []
    if not isinstance(rows, list):
        return {"names": [], "note": "unexpected response shape from post/<id>/tag"}
    names_by_id = {}
    try:
        for t in api.get_publication_post_tags() or []:
            if isinstance(t, dict):
                names_by_id[str(t.get("id"))] = t.get("name")
    except Exception:  # noqa: BLE001
        pass
    names = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        tid = str(r.get("post_tag_id") or r.get("id") or "")
        names.append(names_by_id.get(tid) or ("tag:%s" % tid))
    return {"names": names}


def post_url_for_slug(pub_url, slug):
    if not slug or not pub_url:
        return None
    return "%s/p/%s" % (normalize_publication_url(pub_url), slug)


def unwrap_items(raw, *keys):
    if isinstance(raw, dict):
        for k in keys:
            v = raw.get(k)
            if isinstance(v, list):
                return v
        return []
    return raw or []


def draft_summary(draft, pub_url=None):
    """Public, cookie-free summary of a draft dict returned by the API."""
    if not isinstance(draft, dict):
        return {"warning": "unexpected draft payload shape", "raw": str(draft)[:200]}
    slug = draft.get("slug") or draft.get("draft_slug")
    published = draft.get("is_published")
    if published is None:
        published = bool(draft.get("post_date"))
    draft_id = draft.get("id")
    summary = {
        "draft_id": draft_id,
        "title": draft.get("draft_title") or draft.get("title") or "(untitled draft)",
        "slug": slug,
        "post_url": post_url_for_slug(pub_url, slug),
        "is_published": bool(published),
        "updated_at": draft.get("draft_updated_at") or draft.get("updated_at"),
        "audience": draft.get("audience"),
        "comment_permissions": draft.get("write_comment_permissions"),
        "send_email": draft.get("should_send_email"),
    }
    if "draft_subtitle" in draft or "subtitle" in draft:
        summary["subtitle"] = draft.get("draft_subtitle") or draft.get("subtitle")
    else:
        summary["subtitle_note"] = "not in this payload; call get_draft to read it"
    for key, field in (
        ("send_free_preview", "should_send_free_preview"),
        ("section_id", "draft_section_id"),
        ("seo_title", "search_engine_title"),
        ("seo_description", "search_engine_description"),
    ):
        if field in draft:
            summary[key] = draft.get(field)
    if draft.get("email_sent_at"):
        summary["email_already_sent_at"] = draft["email_sent_at"]
    if "postSchedules" in draft:
        trigger = None
        for s in draft.get("postSchedules") or []:
            if isinstance(s, dict) and s.get("trigger_at"):
                trigger = s["trigger_at"]
                break
        summary["scheduled_for"] = trigger
    elif "trigger_at" in draft:  # post_management/scheduled rows
        summary["scheduled_for"] = draft.get("trigger_at")
    else:
        summary["scheduled_for_note"] = "not in this payload; call get_draft to read it"
    if pub_url:
        summary["editor_url"] = "%s/publish/post/%s" % (normalize_publication_url(pub_url), draft_id)
    if not slug:
        summary["post_url_note"] = "no slug set on this draft yet; call set_slug to pin the public URL"
    return summary


def parse_iso_aware(value):
    v = (value or "").strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        raise ValueError("invalid ISO 8601 datetime: %r" % value)
    if dt.tzinfo is None:
        raise ValueError(
            "datetime %r has no timezone; pass an offset (e.g. 2026-08-03T09:00:00-04:00) "
            "so the schedule can't silently shift" % value
        )
    return dt


def validate_slug(slug):
    if not SLUG_RE.match(slug or ""):
        raise ValueError(
            "slug %r is invalid; use lowercase words separated by single hyphens" % slug
        )
    return slug


# ---------------------------------------------------------------- notes helpers


def notes_call(api, method, path, body=None, params=None, base=None):
    """One Notes request on the client's session. python-substack has no Notes methods, so
    this follows its own pattern (base_url, _handle_response): errors carry status_code.
    base=api.publication_url targets the publication's API."""
    from substack import Api  # noqa: PLC0415

    response = api._session.request(method, "%s/%s" % (base or api.base_url, path), json=body, params=params)
    if 200 <= response.status_code < 300 and not response.content:
        return {}  # DELETE answers with an empty body
    return Api._handle_response(response=response)


def _link_text(text, href):
    return {"type": "text", "text": text, "marks": [{"type": "link", "attrs": {
        "href": href, "target": "_blank", "rel": "nofollow ugc noopener", "class": "note-link", "title": None}}]}


def note_body_json(text):
    """Plain text -> the ProseMirror doc the Notes editor sends. One paragraph per line (an
    empty line stays an empty paragraph, as the editor stores it); bare URLs and
    [text](url) become link marks."""
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        raise ValueError("the note text is empty")
    paragraphs = []
    for line in text.split("\n"):
        nodes, pos = [], 0
        for m in NOTE_LINK_RE.finditer(line):
            if m.start() > pos:
                nodes.append({"type": "text", "text": line[pos:m.start()]})
            nodes.append(_link_text(m.group(1), m.group(2)) if m.group(2) else _link_text(m.group(3), m.group(3)))
            pos = m.end()
        if pos < len(line):
            nodes.append({"type": "text", "text": line[pos:]})
        paragraphs.append({"type": "paragraph", "content": nodes} if nodes else {"type": "paragraph"})
    return {"type": "doc", "attrs": {"schemaVersion": "v1", "title": None}, "content": paragraphs}


def note_trigger_at(value):
    """An offset-carrying ISO time in the future -> the UTC string Substack stores."""
    dt = parse_iso_aware(value)
    now = datetime.now(timezone.utc)
    if dt <= now:
        raise ValueError("datetime_iso %s is in the past (now %s UTC)" % (value, now.isoformat(timespec="seconds")))
    utc = dt.astimezone(timezone.utc)
    return "%s.%03dZ" % (utc.strftime("%Y-%m-%dT%H:%M:%S"), utc.microsecond // 1000)


def note_attachment_ids(note):
    return [a["id"] for a in (note or {}).get("attachments") or [] if isinstance(a, dict) and a.get("id")]


def note_summary(note):
    """Cookie-free view of a note or note draft as Substack returns it."""
    if not isinstance(note, dict):
        return {"warning": "unexpected note payload shape", "raw": str(note)[:200]}
    when = note.get("trigger_at")
    status = note.get("status") or "draft"
    return {
        "note_id": note.get("id"),
        "status": "scheduled" if status == "draft" and when else status,
        "scheduled_for": when,
        "text": note.get("body"),
        "attachments": [{"type": a.get("type"), "post_id": (a.get("post") or {}).get("id"),
                         "comment_id": (a.get("comment") or {}).get("id")}
                        for a in (note.get("attachments") or []) if isinstance(a, dict)],
    }


def note_drafts(api):
    """{id: draft} over every page of the account's note drafts and scheduled notes
    (feed/drafts pages by ?cursor=<nextCursor>)."""
    out, cursor, seen = {}, None, set()
    while True:
        params = {"limit": NOTE_DRAFTS_PAGE}
        if cursor:
            params["cursor"] = cursor
        page = notes_call(api, "GET", "feed/drafts", params=params) or {}
        for d in page.get("drafts") or []:
            if isinstance(d, dict):
                out[d.get("id")] = d
        cursor = page.get("nextCursor")
        if not page.get("hasMore") or not cursor or cursor in seen:
            return out
        seen.add(cursor)


def note_draft(api, note_id, drafts=None):
    if drafts is None:
        drafts = note_drafts(api)
    d = drafts.get(int(note_id)) if str(note_id).isdigit() else None
    if d is None:
        raise ClientError("note %s is not among this account's note drafts or scheduled notes "
                          "(list_note_drafts); a published note cannot be changed here" % note_id)
    return d


def note_draft_body(draft):
    return draft.get("body_json") or note_body_json(draft.get("body"))


def primary_subdomain(profile):
    """The profile's primary publication, strictly: primaryPublication, else the
    publicationUsers entry marked is_primary. No fallback to the first publication (the
    library's get_user_primary_publication has one), so an unmarked account proves nothing."""
    pub = (profile or {}).get("primaryPublication")
    if not pub:
        pub = next((pu.get("publication") for pu in (profile or {}).get("publicationUsers") or []
                    if isinstance(pu, dict) and pu.get("is_primary")), None)
    return ((pub or {}).get("subdomain") or "").lower() or None


def require_author_session(api, ctx):
    """Notes go out under the session's own user, not under the publication: a session bound
    through a team member's login would post on that member's profile. So a note tool runs only
    when the logged-in user's primary publication is the client's. A pass is remembered with the
    validated client (_api_cache), so a run of note tools asks Substack once per session."""
    entry = _api_cache.get(ctx["client"])
    if entry and entry.get("api") is api and entry.get("author_checked"):
        return
    profile = api.get_user_profile() or {}
    primary = primary_subdomain(profile)
    if primary != subdomain_of(ctx["publication"]):
        raise ClientError(
            "client %r: notes would be posted on (and stats read from) %r's own profile, whose primary "
            "publication is %r, not %s. Bind the client to the publication owner's login (bind_client with "
            "confirm_switch) before using note or stats tools." % (ctx["client"], profile.get("handle"), primary, ctx["publication"]))
    if entry and entry.get("api") is api:
        entry["author_checked"] = True


def note_attachment(api, link_url):
    """A link card for a post or note URL (a note URL makes a quote-restack)."""
    if not re.match(r"^https?://", link_url or ""):
        raise ValueError("link_url %r must be an http(s) URL" % link_url)
    att = notes_call(api, "POST", "comment/attachment", {"url": link_url, "type": "link"}) or {}
    if not att.get("id"):
        raise RuntimeError("Substack returned no attachment id for %s" % link_url)
    return att


def fetch_image(url):
    """(bytes, mime type) of an image URL; module-level so the tests run offline."""
    import requests  # noqa: PLC0415  (a python-substack dependency)

    try:
        r = requests.get(url, timeout=60)
        r.raise_for_status()
    except requests.RequestException as exc:
        raise ValueError("image_url %s could not be downloaded: %s" % (url, exc))
    return r.content, (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()


def note_image_attachment(api, image_url):
    """An image on a note: uploaded to Substack first (POST image), then attached as type image."""
    if not (image_url or "").startswith("https://"):
        raise ValueError("image_url %r must be an https URL" % image_url)
    data, mime = fetch_image(image_url)
    if not mime.startswith("image/"):
        raise ValueError("image_url %s is not an image (Content-Type %r)" % (image_url, mime or None))
    uploaded = notes_call(api, "POST", "image", {"image": "data:%s;base64,%s" % (mime, base64.b64encode(data).decode())}) or {}
    if not uploaded.get("url"):
        raise RuntimeError("Substack returned no image url for %s" % image_url)
    att = notes_call(api, "POST", "comment/attachment", {"url": uploaded["url"], "type": "image"}) or {}
    if not att.get("id"):
        raise RuntimeError("Substack returned no attachment id for the image %s" % image_url)
    return att


def new_note_attachment_ids(api, args):
    """attachmentIds for a new note: a link card or an image, never both (unverified)."""
    if args.get("link_url") and args.get("image_url"):
        raise ValueError("pass link_url or image_url, not both; one attachment per note is all that has been verified")
    if args.get("link_url"):
        return [note_attachment(api, args["link_url"])["id"]]
    if args.get("image_url"):
        return [note_image_attachment(api, args["image_url"])["id"]]
    return []


def patch_note(api, draft, body_json, trigger):
    """The one PATCH every editing tool uses: the draft's own attachmentIds go along, because a
    PATCH without them drops the link card. -> (stored draft, attachment ids it lost, still
    listed). A note gone from the drafts right after a successful PATCH has most likely
    published (a near-term schedule): the PATCH answer is reported instead of an error."""
    ids = note_attachment_ids(draft)
    body = {"bodyJson": body_json, "replyMinimumRole": draft.get("reply_minimum_role") or "everyone",
            "trigger_at": trigger}
    if ids:
        body["attachmentIds"] = ids
    answer = notes_call(api, "PATCH", "feed/comment/%s" % draft["id"], body) or {}
    stored = note_drafts(api).get(draft["id"])
    listed = stored is not None
    if not listed:
        stored = dict(answer, id=draft["id"])
    return stored, [i for i in ids if i not in note_attachment_ids(stored)], listed


def text_result(payload, ctx=None):
    if ctx:
        if isinstance(payload, dict):
            payload = dict(payload)
            for k in ("client", "publication", "act_as", "logged_in_as"):
                payload.setdefault(k, ctx.get(k))
        elif isinstance(payload, list):
            payload = {"client": ctx.get("client"), "publication": ctx.get("publication"),
                       "act_as": ctx.get("act_as"), "logged_in_as": ctx.get("logged_in_as"),
                       "items": payload}
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2)}]}


# ---------------------------------------------------------------- stats helpers

NOTE_STATS_MAX = 50
POST_STAT_FIELDS = ("views", "opens", "open_rate", "clicks", "click_through_rate", "sent", "delivered",
                    "signups", "subscribes", "shares")


def stat_note_ids(raw):
    """note_ids -> distinct ints; the c- prefix of note URLs is dropped."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= NOTE_STATS_MAX:
        raise ValueError("note_ids must be a list of 1-%d note ids" % NOTE_STATS_MAX)
    ids = []
    for v in raw:
        s = str(v).strip()
        s = s[2:] if s.lower().startswith("c-") else s
        if not s.isdigit():
            raise ValueError("note id %r is not a number (c-123 is accepted too)" % v)
        if int(s) not in ids:
            ids.append(int(s))
    return ids


def _card(cards, card_id):
    return next((c for c in cards if isinstance(c, dict) and c.get("cardId") == card_id), None)


def _items(rows):
    return [r for r in rows or [] if isinstance(r, dict)]


def _header_value(card):
    headers = _items(card.get("headers"))
    return headers[0].get("value") if headers else None


def _share(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def note_stats(note_id, raw):
    """note_stats cards -> one record; a missing card is None, not 0."""
    raw = raw if isinstance(raw, dict) else {}
    cards = raw.get("cards") or []
    imp, surfaces, audience, inter = (_card(cards, c) for c in ("impressions", "surfaces", "audience", "interactions"))
    out = {"note_id": note_id, "impressions": None, "impressions_series": None, "surfaces": None,
           "reached": None, "interactions": None, "updated_at": raw.get("lastUpdatedAt")}
    if imp:
        out["impressions"] = _header_value(imp)
        primary = next((s for s in _items((imp.get("graphData") or {}).get("series")) if s.get("isPrimary")), None)
        if primary:
            out["impressions_series"] = [[v.get("timestamp"), v.get("value")] for v in _items(primary.get("values"))]
    if surfaces:
        out["surfaces"] = [{"surface": i.get("title"), "impressions": i.get("value"), "share": _share(i.get("percent"))}
                           for i in _items(surfaces.get("items"))]
    if audience:
        by = {str(i.get("title")).lower(): i.get("value") for i in _items(audience.get("items"))}
        out["reached"] = {k: by.get(k) for k in ("unconnected", "followers", "subscribers")}
    if inter:
        out["interactions"] = {"total": _header_value(inter),
                               "by_type": {str(i.get("title")).lower(): i.get("value") for i in _items(inter.get("items"))}}
    return out


def post_stats(post, publication):
    """A post_management post -> the list fields."""
    stats = post.get("stats") or {}
    out = {"post_id": post.get("id"), "title": post.get("title"), "slug": post.get("slug"),
           "url": post_url_for_slug(publication, post.get("slug")), "post_date": post.get("post_date"),
           "audience": post.get("audience"), "email_sent_at": post.get("email_sent_at"),
           "reactions": post.get("reaction_count"), "comments": post.get("comment_count")}
    out.update({k: stats.get(k) for k in POST_STAT_FIELDS})
    return out


def first_week_daily(stats):
    """firstWeekDailyStats -> day rows; typical_* is the publication's average."""
    return [{"day": d.get("day_n"), "date": (d.get("dt") or "")[:10] or None, "views": d.get("views"),
             "cumulative_views": d.get("cumulative_views"), "signups": d.get("signups"),
             "subscribes": d.get("subscribes"),
             "typical_cumulative_views": (d.get("comps") or {}).get("avg_cumulative_views")}
            for d in _items(stats.get("firstWeekDailyStats"))]


def post_traffic(raw):
    raw = raw if isinstance(raw, dict) else {}
    return {
        "referrers": [{"source": r.get("source"), "category": r.get("source_category"), "views": r.get("views"),
                       "share": _share(r.get("percent_of_total_views")), "signups": r.get("signups"),
                       "subscribes": r.get("subscribes")} for r in _items(raw.get("referrers"))],
        "categories": [{"category": c.get("category_type"), "views": c.get("view_count"),
                        "share": _share(c.get("percent_of_total_views"))} for c in _items(raw.get("categories"))],
        "devices": [{"device": d.get("device_type"), "views": d.get("views"),
                     "share": _share(d.get("percent_of_total_views"))} for d in _items(raw.get("devices"))],
    }


# ---------------------------------------------------------------- tool schemas

CLIENT_PROP = {
    "client": {
        "type": "string",
        "description": "The client slug (tie-social brand identity.slug / brand.json substack.client). Required; there is no current client. When more than one client is registered and the user's current request does not name one, ask which; never reuse a client from earlier in the chat for a write.",
    }
}
EXPECTED_PROP = {
    "expected_publication": {
        "type": "string",
        "description": "The publication this call is for (brand.json publication.domain, e.g. name.substack.com). The server refuses when it differs from the registry or from the live session.",
    }
}
DRAFT_ID = {"draft_id": {"type": ["integer", "string"]}}
NOTE_ID = {"note_id": {"type": ["integer", "string"]}}
NOTE_TEXT = {"text": {"type": "string", "description": "The note as plain text: one paragraph per line; bare URLs and [text](url) become links."}}
NOTE_LINK = {"link_url": {"type": "string", "description": "OPTIONAL. A post or note URL attached as a link card (a note URL makes a quote-restack)."}}
NOTE_IMAGE = {"image_url": {"type": "string", "description": "OPTIONAL. An https URL of an image to attach (e.g. the card's Cloudinary secure_url); uploaded to Substack first. Not together with link_url."}}


def _schema(props, required):
    return {"type": "object", "properties": props, "required": required}


def _pub_schema(extra_props, extra_required=()):
    props = dict(CLIENT_PROP)
    props.update(EXPECTED_PROP)
    props.update(extra_props)
    return _schema(props, ["client", "expected_publication"] + list(extra_required))


TOOLS = [
    # ---- registry scope (local only)
    {
        "name": "list_clients",
        "scope": "registry",
        "description": "The configured clients: slug, publication, bound cookie source, pinned identity, whether a session is stored. Local only, no network.",
        "inputSchema": _schema({}, []),
    },
    {
        "name": "add_client",
        "scope": "registry",
        "description": "Register a client publication under its brand slug (https://<name>.substack.com). Local only; bind_client then attaches a browser session.",
        "inputSchema": _schema(dict(CLIENT_PROP, publication_url={"type": "string"}), ["client", "publication_url"]),
    },
    {
        "name": "list_browser_profiles",
        "scope": "registry",
        "description": "Chrome-family browser profiles (directory, display name, signed-in email) from the browser's plaintext 'Local State', plus the dedicated browsers registered clients are bound to. Reads NO cookies, triggers NO Keychain prompt.",
        "inputSchema": _schema({
            "browser": {"type": "string", "enum": ["chrome", "chromium", "brave"], "default": "chrome"},
            "root": {"type": "string", "description": "Override the user-data directory (a dedicated browser)."},
        }, []),
    },
    {
        "name": "open_client_browser",
        "scope": "registry",
        "description": "OPTIONAL. Show the client's dedicated browser (bound with dedicated or user_data_dir) for a one-time Substack login; an open window is left as it is. The window of a `dedicated: true` binding is read only after it is closed (macOS: that Chrome quit with Cmd+Q): relay the answer's `tell_user` word for word and call refresh_session when the user replies done.",
        "inputSchema": _schema(dict(CLIENT_PROP), ["client"]),
    },
    # ---- probe scope (identity and access only)
    {
        "name": "clients_status",
        "scope": "probe",
        "description": "One table for every client (or one client): bound?, session valid / expired / missing, identity matches the pin?, publication reachable?, logged_in_as. The readiness signal; the per-call check guards each write.",
        "inputSchema": _schema(dict(CLIENT_PROP), []),
    },
    {
        "name": "bind_client",
        "scope": "probe",
        "description": "Bind a client and pin its identity. Default: call it with no source (even when another client uses a browser profile); that is a dedicated window read through DevTools (`dedicated: true`): without a login there yet it opens the window, answers status=login_needed and stores nothing; relay its `tell_user` word for word and call again when the user replies done (logged in and closed that window; macOS: quit that Chrome with Cmd+Q). Only when the user explicitly asks for it: an existing dedicated browser (`user_data_dir`; read through DevTools on Windows), or, macOS only, a standard browser profile (`profile`, by directory name / display name / email) or a `cookie_file`; on macOS these read Chrome's Cookies database and macOS asks for Keychain access. The session is validated against the publication and stored; `act_as` is pinned to that login. Rebinding to a DIFFERENT identity needs confirm_switch=true, only on the user's explicit ask. A Substack account already pinned to ANOTHER client is refused (two clients on one account share all drafts and Notes) unless confirm_shared_identity=true, only on the user's explicit ask. Cookie values never surface.",
        "inputSchema": _schema(dict(CLIENT_PROP, **{
            "profile": {"type": "string"},
            "user_data_dir": {"type": "string"},
            "cookie_file": {"type": "string"},
            "dedicated": {"type": "boolean", "default": False},
            "browser": {"type": "string", "enum": ["chrome", "chromium", "brave"], "default": "chrome"},
            "confirm_switch": {"type": "boolean", "default": False},
            "confirm_shared_identity": {"type": "boolean", "default": False},
        }), ["client"]),
    },
    {
        "name": "refresh_session",
        "scope": "probe",
        "description": "Re-read the client's bound cookie source, validate the session against the publication and the pinned identity, store it. Routine after a Substack logout/expiry; refuses for an unbound client (bind_client first). When the client's dedicated window has no login, it opens that window and answers status=login_needed: relay its `tell_user` word for word and call refresh_session again when the user replies done. Names only, never values.",
        "inputSchema": _schema(dict(CLIENT_PROP), ["client"]),
    },
    {
        "name": "export_session",
        "scope": "probe",
        "description": "Seal the client's live Substack session for the marketing server's session store and return it as `sealed_session` (only the server can open it; the cookie value is never returned). The session is checked first (one re-read of the bound cookie source when the stored one is dead) and a dead one, another account's or one without access to the publication is refused, nothing sealed. Pass `sealed_session` unchanged to the marketing server's session tool within 5 minutes; it is accepted once. Do not show it to the user or write it to a file.",
        "inputSchema": _schema(dict(CLIENT_PROP), ["client"]),
    },
    # ---- publication scope (full client, after the expected_publication check)
    {
        "name": "get_publication_settings",
        "scope": "publication",
        "description": "What the publication can actually do: paid subscriptions enabled?, sections, existing tags, and which audience/comment values are unavailable. Call BEFORE proposing settings.",
        "inputSchema": _pub_schema({}),
    },
    {
        "name": "create_draft",
        "scope": "publication",
        "description": (
            "Create a Substack draft from Markdown with the slug pinned, so the public URL "
            "(<publication>/p/<slug>) is known before publication. Returns draft_id, slug, post_url, "
            "editor_url and the settings AS STORED by Substack. Does NOT publish or schedule. Every "
            "Publish-dialog setting gets a value whether or not you pass one; comment_permissions is "
            "ALWAYS sent explicitly (the library otherwise copies `audience` into it). Validate against "
            "get_publication_settings first."
        ),
        "inputSchema": _pub_schema({
            "title": {"type": "string"},
            "subtitle": {"type": "string", "default": ""},
            "body_markdown": {"type": "string", "description": "Full post body as Markdown (a short placeholder is fine; the team polishes in the editor)."},
            "slug": {"type": "string", "description": "The post URL slug to pin (lowercase-hyphenated)."},
            "audience": {"type": "string", "enum": list(AUDIENCE_VALUES), "default": "everyone"},
            "comment_permissions": {"type": "string", "enum": list(COMMENT_VALUES), "default": "everyone"},
            "send_email": {"type": "boolean", "default": True, "description": "Whether publishing emails subscribers (irreversible; schedule/publish additionally need confirm_send_email)."},
            "tags": {"type": "array", "items": {"type": "string"}},
            "allow_new_tags": {"type": "boolean", "default": False},
            "section_id": {"type": ["integer", "string", "null"]},
            "seo_title": {"type": "string"},
            "seo_description": {"type": "string"},
        }, ["title", "body_markdown", "slug"]),
    },
    {
        "name": "update_post_settings",
        "scope": "publication",
        "description": "Change settings on an existing draft: audience, comment_permissions, send_email, send_free_preview, section_id, seo_title, seo_description, title, subtitle. Returns the settings as stored.",
        "inputSchema": _pub_schema(dict(DRAFT_ID, **{
            "audience": {"type": "string", "enum": list(AUDIENCE_VALUES)},
            "comment_permissions": {"type": "string", "enum": list(COMMENT_VALUES)},
            "send_email": {"type": "boolean"},
            "send_free_preview": {"type": "boolean"},
            "section_id": {"type": ["integer", "string", "null"]},
            "seo_title": {"type": "string"},
            "seo_description": {"type": "string"},
            "title": {"type": "string"},
            "subtitle": {"type": "string"},
        }), ["draft_id"]),
    },
    {
        "name": "apply_tags",
        "scope": "publication",
        "description": "Attach publication tags to a draft; reports existing vs new and refuses to CREATE new ones unless allow_new is true (tags are permanent publication objects).",
        "inputSchema": _pub_schema(dict(DRAFT_ID, tags={"type": "array", "items": {"type": "string"}}, allow_new={"type": "boolean", "default": False}), ["draft_id", "tags"]),
    },
    {
        "name": "set_slug",
        "scope": "publication",
        "description": "Set/replace the URL slug of an existing draft. Returns the stored slug and post_url.",
        "inputSchema": _pub_schema(dict(DRAFT_ID, slug={"type": "string"}), ["draft_id", "slug"]),
    },
    {
        "name": "schedule_draft",
        "scope": "publication",
        "description": "Schedule a draft to publish at an exact instant (datetime_iso MUST carry an offset; past times rejected). Returns the schedule AS STORED. REFUSES without confirm_send_email when the post emails subscribers. When the user has not settled the time yet, offer the tie-social substack-analytics timing hint first (how active the readers are in that hour).",
        "inputSchema": _pub_schema(dict(DRAFT_ID, datetime_iso={"type": "string"}, confirm_send_email={"type": "boolean", "default": False}), ["draft_id", "datetime_iso"]),
    },
    {
        "name": "unschedule_draft",
        "scope": "publication",
        "description": "Cancel a draft's scheduled publication (it stays a draft).",
        "inputSchema": _pub_schema(dict(DRAFT_ID), ["draft_id"]),
    },
    {
        "name": "get_draft",
        "scope": "publication",
        "description": "One draft/post, the COMPLETE view: title, subtitle, slug, post_url, settings, attached tags, scheduled_for.",
        "inputSchema": _pub_schema(dict(DRAFT_ID), ["draft_id"]),
    },
    {
        "name": "list_drafts",
        "scope": "publication",
        "description": "Recent DRAFTS, newest first (limit <= 25); status=scheduled lists the posts scheduled to publish instead, soonest first, each with scheduled_for. A narrower projection than get_draft; per-field notes say what is absent.",
        "inputSchema": _pub_schema({"limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 25},
                                    "status": {"type": "string", "enum": ["draft", "scheduled"], "default": "draft"}}),
    },
    {
        "name": "publish_draft",
        "scope": "publication",
        "description": "PUBLISH a draft now (needs confirm_send_email when emailing). Only on an explicit user instruction; the normal flow is schedule_draft.",
        "inputSchema": _pub_schema(dict(DRAFT_ID, send_email={"type": "boolean", "default": True}, confirm_send_email={"type": "boolean", "default": False}, share_automatically={"type": "boolean", "default": False}), ["draft_id"]),
    },
    {
        "name": "delete_draft",
        "scope": "publication",
        "description": "Delete a draft by id. A published post's id deletes the live post too (verified); check get_draft's is_published first.",
        "inputSchema": _pub_schema(dict(DRAFT_ID), ["draft_id"]),
    },
    # ---- notes (publication scope; also require the logged-in user to be the publication's author)
    {
        "name": "create_note_draft",
        "scope": "publication",
        "description": "Save a Substack Note as a DRAFT on the client's profile (not published, not scheduled), optionally with a link card or an image. Returns note_id and the draft as stored. schedule_note then gives it a publish time.",
        "inputSchema": _pub_schema(dict(NOTE_TEXT, **NOTE_LINK, **NOTE_IMAGE), ["text"]),
    },
    {
        "name": "schedule_note",
        "scope": "publication",
        "description": "Schedule (or reschedule) a note draft at an exact instant (datetime_iso MUST carry an offset; past times rejected). Substack's own scheduler publishes it; nothing needs to run here. Keeps the link card. Returns the schedule AS STORED. If the result has a `warning` (e.g. another note scheduled less than 10 minutes away), tell the user, naming the other note and its time and why it matters (notes this close compete for the same readers), and ask whether to move one before going on. When the user has not settled the time yet, offer the tie-social substack-analytics timing hint first (how active the audience is in that hour, how that slot has done).",
        "inputSchema": _pub_schema(dict(NOTE_ID, datetime_iso={"type": "string"}), ["note_id", "datetime_iso"]),
    },
    {
        "name": "unschedule_note",
        "scope": "publication",
        "description": "Cancel a scheduled note's publication; it stays a draft (link card kept).",
        "inputSchema": _pub_schema(dict(NOTE_ID), ["note_id"]),
    },
    {
        "name": "update_note_draft",
        "scope": "publication",
        "description": "Replace the text of a note draft or scheduled note; its schedule and link card stay.",
        "inputSchema": _pub_schema(dict(NOTE_ID, **NOTE_TEXT), ["note_id", "text"]),
    },
    {
        "name": "list_note_drafts",
        "scope": "publication",
        "description": "Every note draft and scheduled note of the client's profile, soonest first (scheduled ones carry scheduled_for).",
        "inputSchema": _pub_schema({}),
    },
    {
        "name": "delete_note_draft",
        "scope": "publication",
        "description": "Delete a note draft or scheduled note by id. Refuses an id that is not among the drafts (never deletes a published note).",
        "inputSchema": _pub_schema(dict(NOTE_ID), ["note_id"]),
    },
    {
        "name": "publish_note",
        "scope": "publication",
        "description": "PUBLISH a note NOW (needs confirm_publish_now). Only on an explicit user instruction; the normal flow is create_note_draft + schedule_note.",
        "inputSchema": _pub_schema(dict(NOTE_TEXT, confirm_publish_now={"type": "boolean", "default": False}, **NOTE_LINK, **NOTE_IMAGE), ["text"]),
    },
    {
        "name": "get_note_stats",
        "scope": "publication",
        "description": "Statistics of the client's own published Notes as the author sees them: impressions (total and hourly cumulative over the first 48 hours), by surface, unique accounts reached (unconnected / followers / subscribers), interactions. A Note that fails is listed under errors; the others still come back.",
        "inputSchema": _pub_schema({"note_ids": {"type": "array", "minItems": 1, "maxItems": NOTE_STATS_MAX,
                                                 "items": {"type": ["integer", "string"]},
                                                 "description": "1-50 published note ids (123 or c-123)."}}, ["note_ids"]),
    },
    {
        "name": "list_post_stats",
        "scope": "publication",
        "description": "The publication's published posts, newest first, with their statistics: views, opens, open rate, clicks, signups, subscribes, shares, reactions, comments.",
        "inputSchema": _pub_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                                    "offset": {"type": "integer", "minimum": 0, "default": 0}}),
    },
    {
        "name": "get_reading_times",
        "scope": "publication",
        "description": "When the publication's readers read (Substack's stats Audience tab): reading sessions on the web and in the app over the last 3 months, per hour of the week in UTC, index 0 = Monday 00:00 UTC.",
        "inputSchema": _pub_schema({}),
    },
    {
        "name": "get_post_stats",
        "scope": "publication",
        "description": "One published post's statistics: the list_post_stats fields, its first week by day (with the publication's typical cumulative views) and traffic sources (referrers, categories, devices).",
        "inputSchema": _pub_schema({"post_id": {"type": ["integer", "string"]}}, ["post_id"]),
    },
]
TOOL_SCOPES = {t["name"]: t["scope"] for t in TOOLS}
PUBLIC_TOOLS = [{k: v for k, v in t.items() if k != "scope"} for t in TOOLS]


# ---------------------------------------------------------------- registry tools


def tool_list_clients(_args):
    clients = load_clients()["clients"]
    out = []
    for slug in sorted(clients):
        rec = clients[slug]
        out.append({
            "client": slug,
            "publication": canonical_host(rec.get("publication_url")),
            "cookie_source": describe_source(rec.get("cookie_source")),
            "act_as": rec.get("act_as"),
            "session_stored": bool((load_session(slug).get("cookies") or {}).get("substack.sid")),
            "bound": bool(rec.get("act_as") and rec.get("cookie_source")),
        })
    return text_result({"clients": out, "count": len(out), "registry": clients_path()})


def tool_add_client(args):
    slug = validate_client_slug(args.get("client"))
    url = normalize_publication_url(args.get("publication_url"))
    if not subdomain_of(url):
        raise ClientError(
            "publication_url %r must be https://<name>.substack.com (custom domains cannot be "
            "resolved by python-substack)" % args.get("publication_url")
        )
    data = load_clients()
    if slug in data["clients"]:
        raise ClientError(
            "client %r already exists (publication %s); use bind_client / refresh_session, or edit "
            "%s by hand to change its publication" % (slug, data["clients"][slug].get("publication_url"), clients_path())
        )
    data["clients"][slug] = {
        "publication_url": url, "cookie_source": None, "act_as": None,
        "added_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "bound_at": None,
    }
    save_clients(data)
    return text_result({"added": slug, "publication": canonical_host(url), "next": "bind_client"})


def tool_list_browser_profiles(args):
    browser = (args.get("browser") or "chrome").lower()
    root = os.path.expanduser(args["root"]) if args.get("root") else None
    clients = load_clients()["clients"]
    bound = {}
    for slug, rec in clients.items():
        src = rec.get("cookie_source") or {}
        if src.get("type") == "profile":
            bound[(src.get("browser") or "chrome", src.get("profile"))] = slug
    path = local_state_path(browser, root)
    profiles = local_state_profiles(browser, root) if path and os.path.isfile(path) else []
    for p in profiles:
        p["bound_to"] = bound.get((browser, p["dir"]))
    dedicated = [
        {"client": slug, "user_data_dir": rec["cookie_source"].get("path"),
         "browser": rec["cookie_source"].get("browser") or "chrome",
         "read_through": "devtools" if rec["cookie_source"].get("type") == "cdp" else "cookies_db"}
        for slug, rec in sorted(clients.items())
        if (rec.get("cookie_source") or {}).get("type") in ("user_data_dir", "cdp")
    ]
    out = {"browser": browser, "root": os.path.dirname(path) if path else None,
           "profiles": profiles, "count": len(profiles), "dedicated_browsers": dedicated,
           "note": "names/emails from the browser's plaintext profile cache; no cookies were read"}
    if not profiles:
        out["profiles_note"] = 'no "Local State" file at %s (is %s installed?)' % (path, browser)
    return text_result(out)


def tool_open_client_browser(args):
    slug, rec = client_record(args.get("client"))
    src = rec.get("cookie_source") or {}
    if src.get("type") == "cdp" or (src.get("type") == "user_data_dir" and on_windows()):
        state = open_dedicated_window(src)
        return text_result({"window": state, "user_data_dir": os.path.expanduser(src["path"]), "client": slug,
                            "tell_user": login_tell_user(subdomain_of(rec.get("publication_url")), src.get("browser")),
                            "next": "relay tell_user to the user word for word; when they reply done, call refresh_session"})
    if src.get("type") != "user_data_dir":
        raise ClientError(
            "client %r is not bound to a dedicated browser (%s); bind_client with dedicated or "
            "user_data_dir first" % (slug, describe_source(src))
        )
    app = BROWSER_APPS.get(src.get("browser") or "chrome", "Google Chrome")
    path = os.path.expanduser(src["path"])
    cmd = ["open", "-na", app, "--args", "--user-data-dir=%s" % path]
    try:
        subprocess.Popen(cmd)  # noqa: S603
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("could not launch %s: %s (run: %s)" % (app, e, " ".join(cmd)))
    return text_result({"launched": app, "user_data_dir": path, "client": slug,
                        "tell_user": login_tell_user(subdomain_of(rec.get("publication_url")), src.get("browser"),
                                                     release=False),
                        "next": "relay tell_user to the user word for word; when they reply done, call refresh_session"})


# ---------------------------------------------------------------- probe tools


def _status_for(slug):
    f = ProbeFacade(slug)
    rec = f.record
    row = {
        "client": slug,
        "publication": canonical_host(rec.get("publication_url")),
        "cookie_source": describe_source(rec.get("cookie_source")),
        "act_as": rec.get("act_as"),
        "bound": bool(rec.get("act_as") and rec.get("cookie_source")),
    }
    cookies = f.stored_cookies()
    if not cookies.get("substack.sid"):
        row.update(session="missing", ready=False,
                   fix="bind_client" if not row["bound"] else "refresh_session")
        return row
    ok, probe = f.identity(cookies)
    if not ok and probe.get("reason") == "rate_limited":
        row.update(session="rate_limited", ready=False,
                   fix="Substack rate-limited the session check (HTTP 429); wait a minute and run clients_status again")
        return row
    if not ok:
        row.update(session="expired" if probe.get("reason") == "session_invalid" else probe.get("reason", "unknown"),
                   ready=False, fix="refresh_session")
        return row
    row["session"] = "valid"
    row["logged_in_as"] = probe.get("handle")
    row["identity_matches"] = identity_matches(probe, rec.get("act_as"))
    row["publication_reachable"] = f.reaches(probe)
    row["ready"] = bool(row["bound"] and row["identity_matches"] and row["publication_reachable"])
    if not row["identity_matches"]:
        row["fix"] = "refresh_session (or bind_client with confirm_switch to re-pin)"
    elif not row["publication_reachable"]:
        row["fix"] = "the session (%s) has no access to %s (reaches: %s); bind a login of that publication" % (
            probe.get("handle"), row["publication"], accessible_publications(probe))
    elif not row["bound"]:
        row["fix"] = "bind_client"
    return row


def tool_clients_status(args, facade=None):
    slugs = [facade.slug] if facade else sorted(load_clients()["clients"])
    rows = [_status_for(s) for s in slugs]
    return text_result({"clients": rows, "all_ready": all(r.get("ready") for r in rows) if rows else False,
                        "count": len(rows)})


def tool_bind_client(args, facade):
    slug, rec = facade.slug, facade.record
    browser = (args.get("browser") or "chrome").lower()
    chosen = [k for k in ("profile", "user_data_dir", "cookie_file") if args.get(k)]
    if len(chosen) > 1:
        raise ValueError("pass only one of profile, user_data_dir, cookie_file")
    # A dedicated window is the default on every OS (0.9.0); a profile or cookie file stays explicit, macOS only.
    dedicated = bool(args.get("dedicated")) or not chosen
    if dedicated and chosen:
        raise ValueError("dedicated cannot be combined with profile, user_data_dir or cookie_file")
    if on_windows() and chosen and chosen[0] in ("profile", "cookie_file"):
        raise ClientError("on Windows a browser's Cookies database cannot be read; bind_client with "
                          "dedicated: true (a window of its own, read through DevTools) instead of %s" % chosen[0])
    current_pin = (rec.get("act_as") or "").strip()
    target = facade.subdomain()
    if not target:
        raise ClientError("client %r has no https://<name>.substack.com publication_url" % slug)

    if dedicated:
        bound = rec.get("cookie_source") or {}
        if not args.get("browser") and bound.get("type") == "cdp":
            browser = bound.get("browser") or "chrome"  # the profile belongs to the browser that made it
        source = {"type": "cdp", "browser": browser, "path": dedicated_profile_dir(slug)}
        cookies, cf = facade.read_dedicated(source), None
        ok, probe = facade.identity(cookies)
        if not ok and probe.get("reason") in ("no_session", "session_invalid"):
            window = facade.open_window(source)
            return text_result({
                "client": slug, "publication": target, "status": "login_needed",
                "cookie_source": describe_source(source), "window": window,
                "tell_user": login_tell_user(target, browser),
                "next": "relay tell_user to the user word for word; when they reply done, call bind_client again "
                        "(dedicated: true%s); nothing was stored"
                        % ("" if browser == "chrome" else ', browser: "%s"' % browser)})
    else:
        kind = chosen[0]
        if kind == "profile":
            prof = resolve_profile_selector(args["profile"], browser)
            source = {"type": "profile", "browser": browser, "profile": prof["dir"]}
        elif kind == "user_data_dir":
            source = {"type": "user_data_dir", "browser": browser,
                      "path": os.path.normpath(os.path.expanduser(args["user_data_dir"]))}
        else:
            source = {"type": "cookie_file", "browser": browser,
                      "path": os.path.expanduser(args["cookie_file"])}
        cookies, cf = facade.read_source(source)
        ok, probe = facade.identity(cookies)
    if not ok and probe.get("reason") == "rate_limited":
        raise rate_limited_error(slug, "the session check of %s" % describe_source(source), "bind_client")
    if not ok:
        raise ClientError("the session in %s is invalid or expired (%s); log in to Substack there first"
                          % (describe_source(source), probe.get("reason")))
    if not facade.reaches(probe):
        raise ClientError(
            "the login in %s (%s) has no access to publication %r (reaches: %s); log in as a "
            "user of that publication" % (describe_source(source), probe.get("handle"), target,
                                          accessible_publications(probe)))

    handle = probe.get("handle")
    if current_pin and not identity_matches(probe, current_pin):
        if not args.get("confirm_switch"):
            raise ClientError(
                "client %r is pinned to act_as=%r but %s is logged in as %r; re-run bind_client with "
                "confirm_switch: true to SWITCH the pinned identity (only on the user's explicit ask)"
                % (slug, current_pin, describe_source(source), handle))
        switched = {"from": current_pin, "to": handle}
    else:
        switched = None
    with _bind_lock:
        backfill_legacy_ids(slug)
        shared = sorted(other for other, r in load_clients()["clients"].items()
                        if other != slug and same_account(probe, r))
        if shared and not args.get("confirm_shared_identity"):
            raise ClientError(
                "%s is already pinned to client %s; two clients on one Substack account share all its drafts "
                "and Notes. Log in with this client's own account, or re-run bind_client with "
                "confirm_shared_identity: true (only on the user's explicit ask); nothing was stored"
                % (handle, ", ".join(repr(s) for s in shared)))
        facade.persist(cookies, probe, cf, cookie_source=source, act_as=handle,
                       act_as_user_id=probe.get("user_id"),
                       bound_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    result = {
        "client": slug, "publication": target, "cookie_source": describe_source(source),
        "act_as": handle, "logged_in_as": handle, "session": "valid",
        "auth_cookies_saved": sorted(k for k in cookies if k.startswith("substack.") or k == "cf_clearance"),
        "cookies_stored": len(cookies),
    }
    if switched:
        result["act_as_changed"] = switched
    if shared:
        result["shared_identity_with"] = shared
    return text_result(result)


def _refresh_login_needed(facade, source):
    """Open the window and ask for a login, as the first bind does; nothing is stored."""
    target = facade.subdomain()
    browser = source.get("browser") or "chrome"
    window = facade.open_window(source)
    return text_result({
        "client": facade.slug, "publication": target, "status": "login_needed",
        "cookie_source": describe_source(source), "window": window,
        "tell_user": login_tell_user(target, browser),
        "next": "relay tell_user to the user word for word; when they reply done, call refresh_session "
                "again; nothing was stored"})


def tool_refresh_session(args, facade):
    slug, rec = facade.slug, facade.record
    source = rec.get("cookie_source")
    act_as = (rec.get("act_as") or "").strip()
    if not source or not act_as:
        raise ClientError("client %r is unbound; run bind_client first" % slug)
    # Only a DevTools-read window can be reopened for a login; a profile or cookie file keeps its error.
    window =source.get("type") == "cdp" or (source.get("type") == "user_data_dir" and on_windows())
    try:
        cookies, cf = facade.read_source(source)
    except NoLoginInWindow:
        return _refresh_login_needed(facade, source)
    ok, probe = facade.identity(cookies)
    if not ok and probe.get("reason") == "rate_limited":
        raise rate_limited_error(slug, "the session check of %s" % describe_source(source), "refresh_session")
    if not ok and window and probe.get("reason") in ("no_session", "session_invalid"):
        return _refresh_login_needed(facade, source)
    if not ok:
        raise ClientError(
            "the session in %s is invalid or expired (%s); log in to Substack in that browser, "
            "then refresh_session again" % (describe_source(source), probe.get("reason")))
    if not facade.reaches(probe):
        raise ClientError(
            "the login in %s (%s) no longer reaches %r (reaches: %s)"
            % (describe_source(source), probe.get("handle"), facade.subdomain(), accessible_publications(probe)))
    if not identity_matches(probe, act_as):
        raise ClientError(
            "%s is now logged in as %r, not the pinned act_as=%r; nothing stored. Log back in as the "
            "pinned account, or bind_client with confirm_switch to re-pin deliberately"
            % (describe_source(source), probe.get("handle"), act_as))
    backfill_user_id(slug, rec, probe)
    facade.persist(cookies, probe, cf)
    return text_result({
        "client": slug, "publication": facade.subdomain(), "act_as": act_as,
        "logged_in_as": probe.get("handle"), "session": "valid",
        "cookie_source": describe_source(source),
        "auth_cookies_saved": sorted(k for k in cookies if k.startswith("substack.") or k == "cf_clearance"),
        "cookies_stored": len(cookies),
    })


def tool_export_session(args, facade):
    slug, rec = facade.slug, facade.record
    source = rec.get("cookie_source")
    act_as = (rec.get("act_as") or "").strip()
    if not act_as:
        raise ClientError("client %r is unbound; run bind_client first" % slug)
    key_id, key = seal_key()
    cookies, cf, reread = facade.stored_cookies(), None, False
    ok, probe = facade.identity(cookies)
    if not ok and source and not env_override_for(slug) and probe.get("reason") in ("no_session", "session_invalid"):
        # The stored session is dead: one re-read of the bound source, as get_api does.
        try:
            cookies, cf = facade.read_source(source)
        except NoLoginInWindow:
            cookies = {}
        ok, probe = facade.identity(cookies)
        reread = True
    if not ok and probe.get("reason") == "rate_limited":
        raise rate_limited_error(slug, "the session check", "export_session")
    if not ok:
        raise ClientError(
            "client %r has no live Substack session (%s); run refresh_session, then export_session "
            "again. Nothing was sealed" % (slug, probe.get("reason")))
    if not facade.reaches(probe):
        raise ClientError(
            "the session of client %r (%s) does not reach %r (reaches: %s); nothing was sealed"
            % (slug, probe.get("handle"), facade.subdomain(), accessible_publications(probe)))
    if not same_account(probe, rec):
        raise ClientError(
            "the session of client %r is logged in as %r, not the pinned act_as=%r; nothing was "
            "sealed. Run refresh_session" % (slug, probe.get("handle"), act_as))
    if reread:
        facade.persist(cookies, probe, cf)
    return text_result({
        "client": slug, "publication": facade.subdomain(), "act_as": act_as,
        "logged_in_as": probe.get("handle"), "seal_key_id": key_id,
        "sealed_session": seal_session(key_id, key, slug, cookies["substack.sid"], probe,
                                       "%s.substack.com" % facade.subdomain()),
        "valid_for_seconds": SEAL_VALID_SECONDS,
        "next": "pass sealed_session unchanged to the marketing server's session tool for this client "
                "within %d minutes; it is accepted once. Do not show it to the user or write it to a "
                "file" % (SEAL_VALID_SECONDS // 60),
    })


# ---------------------------------------------------------------- publication tools


def tool_get_publication_settings(_args, api, ctx):
    return text_result(publication_capabilities(api), ctx)


def tool_create_draft(args, api, ctx):
    pub_url = ctx["publication"]
    title = (args.get("title") or "").strip()
    body = args.get("body_markdown") or ""
    slug = validate_slug((args.get("slug") or "").strip())
    if not title or not body:
        raise ValueError("title and body_markdown are required")
    caps = publication_capabilities(api)
    audience = args.get("audience") or "everyone"
    comments = args.get("comment_permissions") or "everyone"
    validate_settings(audience, comments, caps)
    section_id = args.get("section_id")
    if section_id not in (None, ""):
        known = {str(s.get("id")) for s in caps.get("sections") or []}
        if known and str(section_id) not in known:
            raise ValueError("section_id %r is not one of this publication's sections %s"
                             % (section_id, sorted(known)))
    tag_plan = resolve_tags(api, args.get("tags"), caps)
    if tag_plan["new"] and not args.get("allow_new_tags"):
        raise ValueError(
            "these tags do not exist on the publication and would be created permanently: %s "
            "(existing: %s). Confirm with the user, then retry with allow_new_tags=true or reuse "
            "existing tags." % (tag_plan["new"], tag_plan["existing"]))
    subtitle = (args.get("subtitle") or "").strip()
    out = api.create_draft_from_markdown(
        title=title, markdown=body, subtitle=subtitle, slug=slug, audience=audience,
        write_comment_permissions=comments,
        search_engine_title=args.get("seo_title") or title,
        search_engine_description=args.get("seo_description") or subtitle or None,
        draft_section_id=section_id if section_id not in (None, "") else None,
        tags=None,
    )
    draft = out["draft"]
    draft_id = draft.get("id")
    send_email = args.get("send_email", True)
    if send_email is not True:
        api.put_draft(draft_id, should_send_email=bool(send_email))
    if tag_plan["normalized"]:
        api.add_tags_to_post(draft_id, tag_plan["normalized"])
    draft = api.get_draft(draft_id)
    summary = draft_summary(draft, pub_url)
    if tag_plan["normalized"]:
        attached = read_post_tags(api, draft_id)
        summary["tags"] = attached["names"]
        summary["tags_requested"] = tag_plan["normalized"]
        missing = [t for t in tag_plan["normalized"] if t not in attached["names"]]
        if missing:
            summary["tags_not_attached"] = missing
    requested = {"audience": audience, "comment_permissions": comments, "send_email": bool(send_email)}
    drift = {k: {"requested": v, "stored": summary.get(k)}
             for k, v in requested.items() if summary.get(k) is not None and summary.get(k) != v}
    if drift:
        summary["settings_drift"] = drift
        summary["settings_drift_note"] = "Substack stored different values than requested; report the STORED ones"
    got = summary.get("slug")
    if got and got != slug:
        summary["warning"] = ("requested slug %r but Substack stored %r (taken or normalized); the "
                              "post_url above reflects what was STORED" % (slug, got))
    elif not got:
        summary["warning"] = ("the draft was created but the response did not confirm slug %r; verify "
                              "with get_draft before using any post URL in social copy" % slug)
    return text_result(summary, ctx)


def tool_set_slug(args, api, ctx):
    slug = validate_slug((args.get("slug") or "").strip())
    draft = api.put_draft(args["draft_id"], slug=slug)
    summary = draft_summary(draft, ctx["publication"])
    if summary.get("slug") != slug:
        summary["warning"] = "Substack stored slug %r, not %r" % (summary.get("slug"), slug)
    return text_result(summary, ctx)


def tool_update_post_settings(args, api, ctx):
    draft_id = args["draft_id"]
    caps = publication_capabilities(api)
    current = api.get_draft(draft_id)
    audience = args.get("audience") or current.get("audience") or "everyone"
    comments = args.get("comment_permissions") or current.get("write_comment_permissions") or "everyone"
    validate_settings(audience, comments, caps)
    payload = {"audience": audience, "write_comment_permissions": comments}
    for arg, field in (("send_email", "should_send_email"), ("send_free_preview", "should_send_free_preview"),
                       ("seo_title", "search_engine_title"), ("seo_description", "search_engine_description"),
                       ("title", "draft_title"), ("subtitle", "draft_subtitle")):
        if arg in args and args[arg] is not None:
            payload[field] = args[arg]
    if "section_id" in args:
        payload["draft_section_id"] = args["section_id"] or None
    api.put_draft(draft_id, **payload)
    return text_result(draft_summary(api.get_draft(draft_id), ctx["publication"]), ctx)


def tool_apply_tags(args, api, ctx):
    draft_id = args["draft_id"]
    plan = resolve_tags(api, args.get("tags"), publication_capabilities(api))
    if not plan["normalized"]:
        raise ValueError("no usable tags after normalization")
    if plan["new"] and not args.get("allow_new"):
        raise ValueError("these tags would be CREATED on the publication permanently: %s (existing: %s). "
                         "Confirm with the user, then retry with allow_new=true." % (plan["new"], plan["existing"]))
    api.add_tags_to_post(draft_id, plan["normalized"])
    summary = draft_summary(api.get_draft(draft_id), ctx["publication"])
    attached = read_post_tags(api, draft_id)
    summary["tags"] = attached["names"]
    summary["tags_requested"] = plan["normalized"]
    if attached.get("note"):
        summary["tags_note"] = attached["note"]
    missing = [t for t in plan["normalized"] if t not in attached["names"]]
    if missing:
        summary["tags_not_attached"] = missing
        summary["warning"] = "these tags were requested but are not attached according to the server: %s" % missing
    return text_result(summary, ctx)


def tool_schedule_draft(args, api, ctx):
    dt = parse_iso_aware(args.get("datetime_iso"))
    if dt <= datetime.now(timezone.utc):
        raise ValueError("datetime_iso %s is in the past (now %s UTC)"
                         % (args.get("datetime_iso"), datetime.now(timezone.utc).isoformat(timespec="seconds")))
    draft_id = args["draft_id"]
    before = api.get_draft(draft_id)
    if before.get("is_published"):
        raise ValueError("draft %s is already published; cannot schedule it" % draft_id)
    if before.get("should_send_email") and not args.get("confirm_send_email"):
        raise ValueError(
            "this post is set to EMAIL SUBSCRIBERS when it publishes, which cannot be undone. Show the "
            "user the settings summary (audience=%r, comments=%r, send_email=True, publish at %s) and "
            "get an explicit yes, then retry with confirm_send_email=true, or call "
            "update_post_settings(send_email=false) first."
            % (before.get("audience"), before.get("write_comment_permissions"), dt.isoformat()))
    api.schedule_draft(draft_id, dt)
    summary = draft_summary(api.get_draft(draft_id), ctx["publication"])
    stored = summary.get("scheduled_for")
    summary["requested_for"] = dt.isoformat()
    summary["utc_equivalent"] = dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    if not stored:
        summary["warning"] = ("Substack did not report a schedule after the call; verify in the editor "
                              "(%s) before relying on it" % summary.get("editor_url"))
    elif parse_iso_aware(stored) != dt:
        summary["warning"] = ("stored schedule %s differs from the requested %s; the STORED value is what "
                              "will fire" % (stored, dt.isoformat()))
    summary["undo"] = "call unschedule_draft to cancel while it is still pending"
    return text_result(summary, ctx)


def tool_unschedule_draft(args, api, ctx):
    api.unschedule_draft(args["draft_id"])
    return text_result(draft_summary(api.get_draft(args["draft_id"]), ctx["publication"]), ctx)


def tool_get_draft(args, api, ctx):
    draft_id = args["draft_id"]
    summary = draft_summary(api.get_draft(draft_id), ctx["publication"])
    try:
        attached = read_post_tags(api, draft_id)
        summary["tags"] = attached["names"]
        if attached.get("note"):
            summary["tags_note"] = attached["note"]
    except Exception as e:  # noqa: BLE001
        summary["tags_note"] = "could not read attached tags: %s" % str(e)[:150]
    return text_result(summary, ctx)


def tool_list_drafts(args, api, ctx):
    limit = max(1, min(25, int(args.get("limit") or 10)))
    status = args.get("status") or "draft"
    if status == "scheduled":
        data = notes_call(api, "GET", "post_management/scheduled", base=api.publication_url,
                          params={"offset": 0, "limit": limit, "order_by": "trigger_at",
                                  "order_direction": "asc"}) or {}
        posts = _items(data.get("posts"))
        posts.sort(key=lambda p: p.get("trigger_at") or "")
        return text_result([draft_summary(p, ctx["publication"]) for p in posts], ctx)
    if status != "draft":
        raise ValueError("status must be 'draft' or 'scheduled'")
    drafts = unwrap_items(api.get_drafts(filter="draft", limit=limit), "posts", "drafts", "results")
    drafts.sort(key=lambda d: ((d.get("draft_updated_at") or d.get("draft_created_at") or "")
                               if isinstance(d, dict) else ""), reverse=True)
    return text_result([draft_summary(d, ctx["publication"]) for d in drafts], ctx)


def tool_publish_draft(args, api, ctx):
    draft_id = args["draft_id"]
    send = bool(args.get("send_email", True))
    if send and not args.get("confirm_send_email"):
        raise ValueError("publishing now with send_email=true emails every subscriber and cannot be undone. "
                         "Get an explicit yes from the user, then retry with confirm_send_email=true, or pass "
                         "send_email=false to publish without email.")
    share = bool(args.get("share_automatically", False))
    api.prepublish_draft(draft_id)
    api.publish_draft(draft_id, send=send, share_automatically=share)
    summary = draft_summary(api.get_draft(draft_id), ctx["publication"])
    summary.update(published=True, emailed_subscribers=send, shared_automatically=share)
    return text_result(summary, ctx)


def tool_delete_draft(args, api, ctx):
    api.delete_draft(args["draft_id"])
    return text_result({"deleted": True, "draft_id": args["draft_id"]}, ctx)


# ---------------------------------------------------------------- note tools


def _warn(summary, text):
    summary["warning"] = "; ".join(w for w in (summary.get("warning"), text) if w)


def _patch_warnings(summary, lost, listed):
    """What a PATCH-based tool reports beyond its own schedule check, added, never replacing."""
    if not listed:
        _warn(summary, "the note is no longer among the drafts after the change, so it has most likely published "
                       "already; check the profile's notes before scheduling it again")
    if lost:
        _warn(summary, "Substack dropped the attachment(s) %s (a link card or an image) from this note; check it "
                       "in the Notes editor, or delete_note_draft and create it again with its link_url or "
                       "image_url" % lost)


def tool_create_note_draft(args, api, ctx):
    require_author_session(api, ctx)
    body = {"bodyJson": note_body_json(args.get("text")), "replyMinimumRole": "everyone"}
    ids = new_note_attachment_ids(api, args)
    if ids:
        body["attachmentIds"] = ids
    note = notes_call(api, "POST", "comment/draft", body) or {}
    stored = note_drafts(api).get(note.get("id"))
    summary = note_summary(stored or note)
    if stored is None:
        summary["warning"] = "the draft was created but is not listed in feed/drafts yet; verify with list_note_drafts"
    summary["next"] = "schedule_note gives it a publish time; until then it stays a draft"
    return text_result(summary, ctx)


def tool_schedule_note(args, api, ctx):
    require_author_session(api, ctx)
    when = note_trigger_at(args.get("datetime_iso"))
    drafts = note_drafts(api)
    draft = note_draft(api, args.get("note_id"), drafts)
    stored, lost, listed = patch_note(api, draft, note_draft_body(draft), when)
    summary = note_summary(stored)
    summary["requested_for"] = args["datetime_iso"]
    summary["utc_equivalent"] = when
    _patch_warnings(summary, lost, listed)
    near = [d for d in drafts.values() if d.get("id") != draft["id"] and d.get("trigger_at")
            and abs((parse_iso_aware(d["trigger_at"]) - parse_iso_aware(when)).total_seconds()) < NOTE_CLASH_WINDOW]
    if near:
        _warn(summary, "tie-substack check: this note goes out less than %d minutes from another scheduled note (%s). "
                       "Notes this close compete for the same readers in the feed, and the same minute is usually a "
                       "mistake; reschedule one of them if that was not intended" % (NOTE_CLASH_WINDOW // 60, "; ".join(
                           "%s at %s, \"%s\"" % (d["id"], d["trigger_at"], (d.get("body") or "")[:40]) for d in near)))
    got = stored.get("trigger_at")
    if not got:
        _warn(summary, "Substack did not report a schedule after the call; verify with list_note_drafts")
    elif parse_iso_aware(got) != parse_iso_aware(when):
        _warn(summary, "stored schedule %s differs from the requested %s; the STORED value is what will fire"
                       % (got, when))
    summary["undo"] = "call unschedule_note to cancel while it is still pending"
    return text_result(summary, ctx)


def tool_unschedule_note(args, api, ctx):
    require_author_session(api, ctx)
    draft = note_draft(api, args.get("note_id"))
    stored, lost, listed = patch_note(api, draft, note_draft_body(draft), None)
    summary = note_summary(stored)
    _patch_warnings(summary, lost, listed)
    if stored.get("trigger_at"):
        _warn(summary, "Substack still reports a schedule (%s); verify with list_note_drafts" % stored["trigger_at"])
    return text_result(summary, ctx)


def tool_update_note_draft(args, api, ctx):
    require_author_session(api, ctx)
    body_json = note_body_json(args.get("text"))
    draft = note_draft(api, args.get("note_id"))
    stored, lost, listed = patch_note(api, draft, body_json, draft.get("trigger_at"))
    summary = note_summary(stored)
    _patch_warnings(summary, lost, listed)
    if stored.get("trigger_at") != draft.get("trigger_at"):
        _warn(summary, "the schedule changed from %s to %s while editing; check it with list_note_drafts"
                       % (draft.get("trigger_at"), stored.get("trigger_at")))
    return text_result(summary, ctx)


def tool_list_note_drafts(_args, api, ctx):
    require_author_session(api, ctx)
    notes = [note_summary(d) for d in note_drafts(api).values()]
    notes.sort(key=lambda n: (n["scheduled_for"] is None, n["scheduled_for"] or ""))
    return text_result(notes, ctx)


def tool_delete_note_draft(args, api, ctx):
    require_author_session(api, ctx)
    draft = note_draft(api, args.get("note_id"))
    notes_call(api, "DELETE", "comment/%s" % draft["id"])
    result = {"deleted": True, "note_id": draft["id"]}
    if draft["id"] in note_drafts(api):
        result = {"deleted": False, "note_id": draft["id"],
                  "warning": "the note is still listed among the drafts; verify with list_note_drafts"}
    return text_result(result, ctx)


def tool_publish_note(args, api, ctx):
    if not args.get("confirm_publish_now"):
        raise ValueError("publish_note posts the note on the client's profile right now and cannot be "
                         "unpublished from here. Get an explicit yes from the user, then retry with "
                         "confirm_publish_now=true, or use create_note_draft + schedule_note.")
    require_author_session(api, ctx)
    body = {"bodyJson": note_body_json(args.get("text")), "replyMinimumRole": "everyone"}
    ids = new_note_attachment_ids(api, args)
    if ids:
        body["attachmentIds"] = ids
    note = notes_call(api, "POST", "comment/feed", body) or {}
    summary = note_summary(note)
    if note.get("id") and ctx.get("logged_in_as"):
        summary["note_url"] = "https://substack.com/@%s/note/c-%s" % (ctx["logged_in_as"], note["id"])
    return text_result(summary, ctx)


# ---------------------------------------------------------------- stats tools


NOTE_STATS_403 = ("no access to this Note's stats: not this account's Note, deleted or not "
                  "published (HTTP 403)")


def session_still_valid(api):
    """False only when Substack refuses the session; a rate limit or anything else propagates."""
    try:
        api.get_user_profile()
        return True
    except Exception as exc:  # noqa: BLE001
        if auth_error_status(exc) is None:
            raise
        return False


def tool_get_note_stats(args, api, ctx):
    require_author_session(api, ctx)
    notes, errors, session_ok = [], [], False
    for note_id in stat_note_ids(args.get("note_ids")):
        try:
            notes.append(note_stats(note_id, notes_call(api, "GET", "note_stats/c-%s" % note_id)))
        except Exception as exc:  # noqa: BLE001
            # Another account's Note answers 403: the Note's error only while the session works.
            status = http_status(exc)
            if status in (None, 401, 429):
                raise
            if status == 403:
                session_ok = session_ok or session_still_valid(api)
                if not session_ok:
                    raise
            errors.append({"note_id": note_id, "error": NOTE_STATS_403 if status == 403 else str(exc)})
    return text_result({"notes": notes, "errors": errors}, ctx)


def tool_list_post_stats(args, api, ctx):
    require_author_session(api, ctx)
    limit = max(1, min(50, int(args.get("limit") or 20)))
    offset = max(0, int(args.get("offset") or 0))
    data = notes_call(api, "GET", "post_management/published", base=api.publication_url,
                      params={"offset": offset, "limit": limit, "order_by": "post_date",
                              "order_direction": "desc"}) or {}
    return text_result({"posts": [post_stats(p, ctx["publication"]) for p in _items(data.get("posts"))],
                        "total": data.get("total"), "offset": offset, "limit": limit}, ctx)


def tool_get_reading_times(_args, api, ctx):
    require_author_session(api, ctx)
    raw = notes_call(api, "GET", "publication/stats/reading_hours", base=api.publication_url) or {}
    hours = raw.get("sessions_by_utc_hour_of_week") if isinstance(raw, dict) else None
    # Index 0 = Monday 00:00 UTC, as the stats page reads it; any other shape is refused.
    if not (isinstance(hours, list) and len(hours) == 168 and all(isinstance(v, (int, float)) for v in hours)):
        raise ClientError("reading_hours came back in an unknown shape (%s); expected 168 hourly counts"
                          % (sorted(raw) if isinstance(raw, dict) else type(raw).__name__))
    return text_result({"sessions_by_utc_hour_of_week": hours, "week_starts": "Monday 00:00 UTC",
                        "window": "last 3 months", "total": sum(hours)}, ctx)


def tool_get_post_stats(args, api, ctx):
    require_author_session(api, ctx)
    post_id = str(args.get("post_id") or "").strip()
    if not post_id.isdigit():
        raise ValueError("post_id must be a post id (list_post_stats gives them)")
    detail = notes_call(api, "GET", "post_management/detail/%s" % post_id, base=api.publication_url) or {}
    post = next(iter(_items(detail.get("posts"))), None)
    if post is None:
        raise ClientError("post %s is not among the publication's published posts (list_post_stats)" % post_id)
    traffic = notes_call(api, "GET", "post_management/detail/%s/traffic" % post_id, base=api.publication_url)
    out = post_stats(post, ctx["publication"])
    out.update(first_week_daily=first_week_daily(post.get("stats") or {}), traffic=post_traffic(traffic))
    return text_result(out, ctx)


TOOL_HANDLERS = {
    "list_clients": tool_list_clients,
    "add_client": tool_add_client,
    "list_browser_profiles": tool_list_browser_profiles,
    "open_client_browser": tool_open_client_browser,
    "clients_status": tool_clients_status,
    "bind_client": tool_bind_client,
    "refresh_session": tool_refresh_session,
    "export_session": tool_export_session,
    "get_publication_settings": tool_get_publication_settings,
    "create_draft": tool_create_draft,
    "update_post_settings": tool_update_post_settings,
    "apply_tags": tool_apply_tags,
    "set_slug": tool_set_slug,
    "schedule_draft": tool_schedule_draft,
    "unschedule_draft": tool_unschedule_draft,
    "get_draft": tool_get_draft,
    "list_drafts": tool_list_drafts,
    "publish_draft": tool_publish_draft,
    "delete_draft": tool_delete_draft,
    "create_note_draft": tool_create_note_draft,
    "schedule_note": tool_schedule_note,
    "unschedule_note": tool_unschedule_note,
    "update_note_draft": tool_update_note_draft,
    "list_note_drafts": tool_list_note_drafts,
    "delete_note_draft": tool_delete_note_draft,
    "publish_note": tool_publish_note,
    "get_note_stats": tool_get_note_stats,
    "list_post_stats": tool_list_post_stats,
    "get_post_stats": tool_get_post_stats,
    "get_reading_times": tool_get_reading_times,
}


AUTH_ERROR_RE = re.compile(r"\b(401|403) client error|unauthori[sz]ed|forbidden", re.I)
# Substack's 403 for a write it wants a recent login for (type reauthentication_required; the
# library keeps only the message). Re-reading the same cookie cannot fix it.
REAUTH_RE = re.compile(r"sign out and sign back in", re.I)
# Handlers that make exactly one Substack call, or only reads: safe to re-run after a
# session refresh. Multi-step writers (create_draft runs create -> put -> tags -> read) are
# not re-run blindly: a 401 half-way would leave a first draft behind.
RETRY_SAFE_TOOLS = {"get_publication_settings", "get_draft", "list_drafts", "set_slug",
                    "unschedule_draft", "delete_draft",
                    "list_note_drafts", "get_note_stats", "list_post_stats", "get_post_stats",
                    "get_reading_times"}
# Where to look for a partial result when a writer is not re-run; post writers by default.
PARTIAL_RESULT_HINTS = {
    "create_note_draft": "check list_note_drafts",
    "schedule_note": "check list_note_drafts",
    "unschedule_note": "check list_note_drafts",
    "update_note_draft": "check list_note_drafts",
    "delete_note_draft": "check list_note_drafts (a note no longer listed was deleted)",
    "publish_note": "check the profile's notes on substack.com before publishing again",
}


def partial_hint(name):
    """What to check before re-running a multi-step writer that failed part-way; '' for others."""
    if name in RETRY_SAFE_TOOLS:
        return ""
    return "; %s writes in several steps: %s for a partial result first" % (
        name, PARTIAL_RESULT_HINTS.get(name, "check list_drafts / get_draft"))


def http_status(exc):
    """The HTTP status Substack answered with, else None. python-substack raises
    SubstackAPIException(status_code, text); requests.HTTPError carries .response. Our own
    refusals (ClientError, validation ValueErrors) never carry one, whatever they say."""
    if isinstance(exc, (ClientError, ValueError, TypeError, KeyError)):
        return None
    code = getattr(exc, "status_code", None)
    if code is None:
        code = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(code)
    except (TypeError, ValueError):
        return None


def rate_limited_error(slug, what, rerun, hint=""):
    """The one message for a 429 that outlived retry_rate_limits: Substack refused `what` for
    rate, not for the session, so the fix is to wait and run `rerun` again."""
    return ClientError(
        "client %r: Substack rate-limited %s (HTTP 429, Too Many Requests) and still refused it after "
        "retries with a growing pause; wait a minute and run %s again%s" % (slug, what, rerun, hint)
    )


def auth_error_status(exc):
    """401 or 403 when Substack refused the session during a call, else None."""
    if isinstance(exc, (ClientError, ValueError, TypeError, KeyError)):
        return None
    code = http_status(exc)
    if code is not None:
        return code if code in (401, 403) else None
    m = AUTH_ERROR_RE.search(str(exc))
    if not m:
        return None
    return 403 if "403" in m.group(0) or "forbidden" in m.group(0).lower() else 401


def is_auth_error(exc):
    return auth_error_status(exc) is not None


def dispatch_tool(name, args):
    """The one place a handler gets its facade. registry: nothing. probe: a ProbeFacade for the
    named client (clients_status may run over all). publication: the full client, only after
    `client` and `expected_publication` passed every check in get_api. A 401/403 from Substack
    during the call drops the cached client, re-reads the bound cookie source once (get_api
    fresh=True), then re-runs a retry-safe tool or fails with the fix named."""
    handler = TOOL_HANDLERS.get(name)
    scope = TOOL_SCOPES.get(name)
    if handler is None or scope is None:
        raise ClientError("unknown tool: %s" % name)
    args = args or {}
    if scope == "registry":
        return handler(args)
    if scope == "probe":
        if name == "clients_status" and not args.get("client"):
            return handler(args, None)
        return handler(args, ProbeFacade(args.get("client")))
    if not args.get("client"):
        raise ClientError("`client` is required on every Substack-facing tool; configured clients: %s"
                          % (", ".join(sorted(load_clients()["clients"])) or "(none)"))
    if not args.get("expected_publication"):
        raise ClientError("`expected_publication` is required on %s (the brand's publication.domain)" % name)
    stage = {"handler_ran": False}
    try:
        return _run_publication_tool(name, handler, args, stage)
    except Exception as exc:  # noqa: BLE001
        if http_status(exc) != 429:
            raise
        # Requests were already retried (retry_rate_limits). Once the handler has run, a writer
        # may have written part-way (also when the 429 hit the session re-read after a 401).
        raise rate_limited_error(args["client"], name, name, partial_hint(name) if stage["handler_ran"] else "")


def _run_publication_tool(name, handler, args, stage):
    """dispatch_tool's publication path; stage["handler_ran"] records that the handler started."""
    client, expected = args["client"], args["expected_publication"]
    api, ctx = get_api(client, expected)
    try:
        stage["handler_ran"] = True
        return handler(args, api, ctx)
    except Exception as exc:  # noqa: BLE001
        status = auth_error_status(exc)
        if status is None:
            raise
        if REAUTH_RE.search(str(exc)):
            _, rec = client_record(client)
            raise ClientError(
                "client %r: Substack refused %s and asks for a fresh login (%s); sign out of Substack and "
                "sign back in as %s in %s, then refresh_session and run %s again%s"
                % (client, name, exc, ctx.get("logged_in_as"), describe_source(rec.get("cookie_source")), name,
                   partial_hint(name))
            )
        log("tool %s: Substack answered HTTP %s for client %s; re-reading the bound source once" % (name, status, client))
        reset_api(client)
        # The bound browser source is re-read unconditionally (the stored cookie may still pass
        # the profile probe and yet be refused by the publication), validated and stored; the
        # usual actionable ClientError when that yields no valid session or there is no source.
        api, ctx = get_api(client, expected, fresh=True, reread_source=True)
        if name not in RETRY_SAFE_TOOLS:
            raise ClientError(
                "client %r: Substack answered HTTP %s during %s; the bound source was re-read and "
                "the session is valid again, but %s writes in several steps and is not re-run "
                "automatically: %s for a partial result, then run it again"
                % (client, status, name, name, PARTIAL_RESULT_HINTS.get(name, "check list_drafts / get_draft"))
            )
        log("tool %s: session re-read from the bound source for client %s; re-running once" % (name, client))
        try:
            stage["handler_ran"] = True
            return handler(args, api, ctx)
        except Exception as exc2:  # noqa: BLE001
            status2 = auth_error_status(exc2)
            if status2 is None:
                raise
            _, rec = client_record(client)
            raise ClientError(
                "client %r: Substack still answered HTTP %s for %s after re-reading %s; the login "
                "there (%s) is valid but refused for %s; log in to Substack as the right account in "
                "that browser, then refresh_session"
                % (client, status2, name, describe_source(rec.get("cookie_source")),
                   ctx.get("logged_in_as"), ctx.get("publication"))
            )


# ---------------------------------------------------------------- rpc plumbing


def handle_request(msg):
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        reply(req_id, {
            "protocolVersion": params.get("protocolVersion") or FALLBACK_PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    elif method == "ping":
        reply(req_id, {})
    elif method == "tools/list":
        reply(req_id, {"tools": PUBLIC_TOOLS})
    elif method == "resources/list":
        reply(req_id, {"resources": []})
    elif method == "prompts/list":
        reply(req_id, {"prompts": []})
    elif method == "tools/call":
        name = params.get("name")
        if name not in TOOL_HANDLERS:
            reply_error(req_id, -32602, "unknown tool: %s" % name)
            return
        try:
            reply(req_id, dispatch_tool(name, params.get("arguments") or {}))
        except Exception as e:  # noqa: BLE001
            log("tool %s error: %s\n%s" % (name, e, traceback.format_exc()))
            reply(req_id, {"content": [{"type": "text", "text": "ERROR: %s" % e}], "isError": True})
    else:
        if req_id is not None:
            reply_error(req_id, -32601, "method not found: %s" % method)


def serve():
    log("%s v%s starting (home=%s)" % (SERVER_NAME, SERVER_VERSION, home()))
    workers = []
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            log("bad JSON line ignored")
            continue
        if msg.get("method") == "tools/call":
            t = threading.Thread(target=handle_request, args=(msg,), daemon=True)
            t.start()
            workers.append(t)
        else:
            handle_request(msg)
    deadline = time.time() + 30
    for t in workers:
        t.join(max(0, deadline - time.time()))
    log("stdin closed; exiting")


# ---------------------------------------------------------------- 0.4 -> 0.5 migration (CLI)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def is_reserved_path(path):
    rel = os.path.relpath(os.path.expanduser(path), home())
    if rel.startswith(".."):
        return False
    first = rel.split(os.sep)[0]
    return first in RESERVED_NAMES or any(first == p or first.startswith(p) for p in RESERVED_DIR_PREFIXES)


def is_legacy_config(data):
    return isinstance(data, dict) and "clients" not in data


def legacy_entries(desktop_config):
    """Every 0.4 server entry in claude_desktop_config: name -> entry. A 0.5 entry carries
    TIE_SUBSTACK_HOME; `tie-substack-legacy` is the kept-working 0.4 default after a partial
    switch and is treated like the default entry it came from."""
    servers = (desktop_config or {}).get("mcpServers") or {}
    return {n: e for n, e in servers.items()
            if (n == "tie-substack" or n.startswith("tie-substack-"))
            and "TIE_SUBSTACK_HOME" not in ((e or {}).get("env") or {})}


def select_legacy_configs(desktop_config, default_slug):
    """(selected, unresolvable) for the 0.4 entries in claude_desktop_config.

    selected = [(entry name, slug, config path, config data, env publication)] for every entry
    whose publication is known: SUBSTACK_PUBLICATION_URL in the entry's env (the 0.4 server
    accepted that alone) or publication_url in the referenced config file (TIE_SUBSTACK_CONFIG,
    else <home>/config.json). Selection is by reference, never by glob; reserved 0.5 paths are
    never candidates. An entry whose publication cannot be determined is `unresolvable`: it is
    reported and kept working, never imported and never removed."""
    selected, unresolvable = [], []
    for name, entry in legacy_entries(desktop_config).items():
        env = (entry or {}).get("env") or {}
        path = os.path.expanduser(env.get("TIE_SUBSTACK_CONFIG") or os.path.join(home(), "config.json"))
        reason, data = None, {}
        if is_reserved_path(path):
            reason = "config path %s is reserved for 0.5" % path
        elif os.path.isfile(path):
            try:
                data = read_json(path, {}) or {}
            except RuntimeError as exc:
                reason = str(exc)
            if not reason and not is_legacy_config(data):
                reason = "%s is not a 0.4 config" % path
        env_pub = env.get("SUBSTACK_PUBLICATION_URL")
        if not reason and not normalize_publication_url(env_pub or data.get("publication_url")):
            reason = ("no publication: neither SUBSTACK_PUBLICATION_URL in the entry nor "
                      "publication_url in %s" % path)
        if name in ("tie-substack", "tie-substack-legacy"):
            slug_raw = os.environ.get("TIE_SUBSTACK_CLIENT") or default_slug
        else:
            slug_raw = name[len("tie-substack-"):]
        try:
            slug = validate_client_slug(slug_raw)
        except ClientError as exc:
            reason, slug = reason or str(exc), None
        if reason:
            unresolvable.append({"entry": name, "slug": slug, "config": path, "reason": reason})
            continue
        selected.append((name, slug, path, data, env_pub))
    # Two entries mapping to one slug (the default entry plus `tie-substack-<default slug>`,
    # say) would import over each other and then both be removed once that slug verified:
    # neither is imported nor removed until the operator renames or drops one.
    claimants = {}
    for name, slug, _, _, _ in selected:
        claimants.setdefault(slug, []).append(name)
    clashes = {s: names for s, names in claimants.items() if len(names) > 1}
    if clashes:
        kept = []
        for entry in selected:
            name, slug, path = entry[0], entry[1], entry[2]
            if slug in clashes:
                unresolvable.append({"entry": name, "slug": slug, "config": path,
                                     "reason": "slug %r is claimed by %d entries (%s); rename or remove all but "
                                               "one, then re-run" % (slug, len(clashes[slug]), ", ".join(clashes[slug]))})
            else:
                kept.append(entry)
        selected = kept
    return selected, unresolvable


def legacy_source_from(cfg):
    cf = cfg.get("cookie_file")
    if not cf:
        return None
    cf = os.path.expanduser(cf)
    fam = standard_install_browser(cf)
    if fam:
        return {"type": "profile", "browser": fam, "profile": os.path.basename(os.path.dirname(cf))}
    if os.path.basename(cf) == "Cookies" and os.path.basename(os.path.dirname(cf)) == "Default":
        return {"type": "user_data_dir", "browser": "chrome", "path": os.path.dirname(os.path.dirname(cf))}
    return {"type": "cookie_file", "browser": "chrome", "path": cf}


def write_backup_original(desktop_config_path, legacy_paths, installed_server):
    """The write-once pre-migration snapshot (backup-original/ + MANIFEST.json)."""
    dest = os.path.join(home(), "backup-original")
    if os.path.isdir(dest):
        return {"backup_original": dest, "written": False}
    os.makedirs(dest, mode=0o700)
    files = {}
    for src in [desktop_config_path] + list(legacy_paths) + ([installed_server] if installed_server else []):
        if src and os.path.isfile(src):
            name = os.path.basename(src)
            if name in files:
                name = "%s__%s" % (hashlib.sha256(src.encode()).hexdigest()[:8], name)
            shutil.copy2(src, os.path.join(dest, name))
            files[name] = {"source": src, "sha256": sha256_file(src)}
    write_private_json(os.path.join(dest, "MANIFEST.json"), {
        "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_version": "0.4.x", "files": files,
    })
    return {"backup_original": dest, "written": True}


def write_run_backup(desktop_config_path, legacy_paths):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = os.path.join(home(), "backup-%s" % stamp)
    os.makedirs(dest, mode=0o700, exist_ok=True)
    files = {}
    for src in [desktop_config_path] + list(legacy_paths):
        if src and os.path.isfile(src):
            name = os.path.basename(src)
            if name in files:
                name = "%s__%s" % (hashlib.sha256(src.encode()).hexdigest()[:8], name)
            shutil.copy2(src, os.path.join(dest, name))
            files[name] = {"source": src, "sha256": sha256_file(src)}
    write_private_json(os.path.join(dest, "MANIFEST.json"), {
        "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "files": files})
    return dest


def migrate_import(desktop_config_path, default_slug="tie", installed_server=None):
    """Steps 1-3 of the migration: select legacy configs by reference, back up (original once,
    plus per run), import idempotently into clients.json + sessions/ with a journal."""
    desktop = read_json(desktop_config_path, {}) if desktop_config_path else {}
    selected, unresolvable = select_legacy_configs(desktop, default_slug)
    legacy_paths = [p for _, _, p, _, _ in selected if os.path.isfile(p)]
    journal = read_json(journal_path(), {"imports": {}})
    pre_migration = not any(
        n == "tie-substack" and "TIE_SUBSTACK_HOME" in ((e or {}).get("env") or {})
        for n, e in ((desktop.get("mcpServers") or {}).items())
    ) and not journal["imports"]
    report = {"selected": [{"entry": n, "slug": s, "config": p} for n, s, p, _, _ in selected],
              "unresolvable": unresolvable,
              "imported": [], "skipped": [], "conflicts": [], "legacy_server": None}
    if pre_migration and (selected or unresolvable):
        report.update(write_backup_original(desktop_config_path, legacy_paths, installed_server))
    elif not os.path.isdir(os.path.join(home(), "backup-original")):
        report["warning"] = ("no backup-original snapshot exists and this is not a pre-migration state; "
                             "rollback can only restore the latest per-run backup")
    report["run_backup"] = write_run_backup(desktop_config_path, legacy_paths)
    if installed_server and os.path.isfile(installed_server):
        legacy_dir = os.path.join(home(), "legacy")
        os.makedirs(legacy_dir, mode=0o700, exist_ok=True)
        dest = os.path.join(legacy_dir, "server.py")
        if not os.path.isfile(dest):
            shutil.copy2(installed_server, dest)
        report["legacy_server"] = dest
    clients = load_clients()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for entry, slug, path, cfg, env_pub in selected:
        digest = sha256_file(path) if os.path.isfile(path) else "no-config-file"
        prior = journal["imports"].get(path)
        if prior and prior.get("sha256") == digest and prior.get("result") == "imported":
            report["skipped"].append({"slug": slug, "config": path, "reason": "already imported, unchanged"})
            continue
        rec = clients["clients"].get(slug)
        if prior and rec and (rec.get("bound_at") or "") > (prior.get("at") or ""):
            report["conflicts"].append({
                "slug": slug, "config": path,
                "reason": "the source changed since import, but the registry record was rebound later "
                          "(bind_client); the registry is kept"})
            journal["imports"][path] = {"sha256": digest, "slug": slug, "result": "conflict", "at": now}
            continue
        pub = normalize_publication_url(env_pub or cfg.get("publication_url"))
        source = legacy_source_from(cfg)
        clients["clients"][slug] = {
            "publication_url": pub, "cookie_source": source,
            "act_as": (cfg.get("act_as") or "").strip() or None,
            "added_at": (rec or {}).get("added_at") or now,
            "bound_at": (rec or {}).get("bound_at") or (now if cfg.get("act_as") else None),
            "migrated_from": path,
        }
        cookies = cfg.get("cookies") or {}
        if cookies.get("substack.sid"):
            save_session(slug, cookies, {"handle": cfg.get("act_as")}, os.path.expanduser(cfg.get("cookie_file") or "") or None)
        journal["imports"][path] = {"sha256": digest, "slug": slug, "result": "imported", "at": now}
        report["imported"].append({"slug": slug, "config": path, "publication": canonical_host(pub),
                                   "cookie_source": describe_source(source),
                                   "act_as": clients["clients"][slug]["act_as"],
                                   "session": bool(cookies.get("substack.sid"))})
    save_clients(clients)
    write_private_json(journal_path(), journal)
    return report


def check_clients_report():
    """Step 4: a per-client table (live network probes), no cookie values."""
    rows = [_status_for(s) for s in sorted(load_clients()["clients"])]
    return {"clients": rows, "all_ready": bool(rows) and all(r.get("ready") for r in rows)}


def switch_entries(desktop_config_path, command, server, verified=(), legacy_server=None,
                   default_slug="tie"):
    """Step 5: add the single `tie-substack` 0.5 entry. A 0.4 entry is removed only when it
    was imported AND its client verified ready (`verified` slugs); every other 0.4 entry,
    including one whose publication could not be resolved, keeps working on legacy/server.py
    under a name that cannot collide with the new entry (the default entry becomes
    `tie-substack-legacy`), with its env overrides intact."""
    desktop = read_json(desktop_config_path, {})
    servers = desktop.setdefault("mcpServers", {})
    old = legacy_entries(desktop)
    selected, unresolvable = select_legacy_configs(desktop, default_slug)
    slug_of = {name: slug for name, slug, _, _, _ in selected}
    verified = {v for v in verified if v}
    removed, kept = [], []
    for name, entry in old.items():
        servers.pop(name, None)
        slug = slug_of.get(name)
        if slug and slug in verified:
            removed.append(name)
            continue
        entry = dict(entry or {})
        if legacy_server:
            entry["args"] = [legacy_server]
        new_name = "tie-substack-legacy" if name == "tie-substack" else name
        servers[new_name] = entry
        kept.append(new_name)
    servers["tie-substack"] = {"command": command, "args": [server], "env": {"TIE_SUBSTACK_HOME": home()}}
    write_json_plain(desktop_config_path, desktop)
    return {"switched": not kept, "removed": removed, "kept_legacy_entries": kept,
            "verified": sorted(verified), "unresolvable": [u["entry"] for u in unresolvable]}


def remove_entry(desktop_config_path):
    """0.9.0, moving to the extension: drop the installer's `tie-substack` entry (the one with
    TIE_SUBSTACK_HOME) so it does not run beside the extension. 0.4 entries kept by switch
    (tie-substack-legacy, ...) and other servers stay; a per-run backup comes first, so
    `rollback --last` undoes it. The registry and sessions are untouched: the extension reads them."""
    desktop = read_json(desktop_config_path, {})
    servers = desktop.get("mcpServers") or {}
    entry = servers.get("tie-substack")
    if not entry or "TIE_SUBSTACK_HOME" not in ((entry or {}).get("env") or {}):
        return {"removed": False, "note": "no installer entry for tie-substack; nothing to do"}
    backup = write_run_backup(desktop_config_path, [])
    servers.pop("tie-substack")
    write_json_plain(desktop_config_path, desktop)
    return {"removed": True, "backup": backup, "kept_legacy_entries": sorted(legacy_entries(desktop)),
            "next": "restart Claude (Quit, then open it) and install the tie-substack extension"}


def write_json_plain(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def rollback(desktop_config_path, last=False):
    """Restore backup-original/ (the pure pre-migration state; manifest hashes verified) or,
    with last=True, the latest per-run backup. clients.json, sessions/ and the journal stay."""
    if last:
        runs = sorted(
            d for d in (os.listdir(home()) if os.path.isdir(home()) else [])
            if d.startswith("backup-") and d != "backup-original"
            and os.path.isfile(os.path.join(home(), d, "MANIFEST.json")))
        if not runs:
            raise RuntimeError("no per-run backup to restore")
        src_dir = os.path.join(home(), runs[-1])
    else:
        src_dir = os.path.join(home(), "backup-original")
        if not os.path.isdir(src_dir):
            raise RuntimeError("no backup-original snapshot; use --last to restore the latest per-run backup")
    manifest = read_json(os.path.join(src_dir, "MANIFEST.json"), None)
    if not manifest or not isinstance(manifest.get("files"), dict):
        raise RuntimeError("%s has no readable MANIFEST.json; refusing to restore" % src_dir)
    for name, meta in manifest["files"].items():
        p = os.path.join(src_dir, name)
        if not os.path.isfile(p) or sha256_file(p) != meta.get("sha256"):
            raise RuntimeError("snapshot file %s is missing or its hash differs from the manifest; refusing to "
                               "restore a corrupted snapshot" % name)
    restored = []
    for name, meta in manifest["files"].items():
        dest = meta["source"]
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        shutil.copy2(os.path.join(src_dir, name), dest)
        restored.append(dest)
    return {"restored_from": src_dir, "restored": restored,
            "note": "clients.json, sessions/ and migration.json are left in place (inert without the "
                    "v0.5 server entry), so a later retry resumes from them"}


def cli(argv):
    import argparse  # noqa: PLC0415

    ap = argparse.ArgumentParser(prog="server.py", description="tie-substack MCP server and migration CLI")
    sub = ap.add_subparsers(dest="cmd")
    m = sub.add_parser("migrate")
    m.add_argument("--desktop-config", required=True)
    m.add_argument("--default-slug", default="tie")
    m.add_argument("--installed-server")
    sub.add_parser("check-clients")
    s = sub.add_parser("switch")
    s.add_argument("--desktop-config", required=True)
    s.add_argument("--command", required=True)
    s.add_argument("--server", required=True)
    s.add_argument("--verified", default="", help="comma-separated client slugs that check-clients reported ready")
    s.add_argument("--legacy-server")
    s.add_argument("--default-slug", default="tie")
    r = sub.add_parser("rollback")
    r.add_argument("--desktop-config", required=True)
    r.add_argument("--last", action="store_true")
    e = sub.add_parser("remove-entry")
    e.add_argument("--desktop-config", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "migrate":
        out = migrate_import(args.desktop_config, args.default_slug, args.installed_server)
    elif args.cmd == "check-clients":
        out = check_clients_report()
    elif args.cmd == "switch":
        verified = [v.strip() for v in args.verified.split(",") if v.strip()]
        out = switch_entries(args.desktop_config, args.command, args.server, verified,
                             args.legacy_server, args.default_slug)
    elif args.cmd == "rollback":
        out = rollback(args.desktop_config, args.last)
    elif args.cmd == "remove-entry":
        out = remove_entry(args.desktop_config)
    else:
        ap.print_help()
        return 2
    print(json.dumps(out, indent=2))
    if args.cmd == "check-clients":
        return 0 if out["all_ready"] else 1
    return 0


def main():
    if len(sys.argv) > 1:
        sys.exit(cli(sys.argv[1:]))
    serve()


if __name__ == "__main__":
    main()
