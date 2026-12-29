"""Use the intelligent-api on another of your computers (`iapi-agent share` there, the code pasted here).

The computer that has the server runs `share`. It prints a code that works once, for ten minutes.
On the computer you work on, the code goes into the chat (link_tool.py) or after `iapi-agent link`.
Either trades it for a lasting link, and from then on the plugin's four tools run on the other
computer.

The way between them is iroh (https://iroh.computer): each computer has its own key pair, dials
the other by its public key, and the two talk over QUIC with TLS 1.3, encrypted end to end. No
port is opened on a router and no account is needed: a relay on the internet helps them find each
other and carries the encrypted traffic when no direct path exists. The relay cannot read it, but
it does see both IP addresses, when they talk and how much.

What the other computer may do here is fixed: ask for one of the four tools, as an editor. There
is no request that approves a change, reads rows, or reaches any other program or port.

  share.json  on the server's computer: its key, the linked computers, the waiting code (hashed)
  link.json   on the other one: its own key, and which computer it is linked to
Both are in ~/.intelligent-api, readable only by you.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import signal
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from . import connection
from .asking import korean
from .audit import Audit
from .auth import Role, User, write_private
from .config import LOOPBACK_HOSTS
from .connection import Backend, LocalServer, SetupProblem, command, link_file, saved_env
from .metrics import Metrics
from .tools import TELL_PERSON, ToolOutcome, _err

ALPN = b"intelligent-api/link/1"
FORMAT = 1
CODE_PREFIX = "iapi1"
CODE_SECONDS = 600
CODE_GUESSES = 5
MAX_REQUEST = 64 * 1024
MAX_REPLY = 4 * 1024 * 1024
MAX_CONNECTIONS = 32
MAX_STRANGERS = 4  # connections from computers that are not linked; each may only try a code
STRANGER_SECONDS = 20
CONNECT_SECONDS = 20
RELAY_SECONDS = 20
OTHER_RELAYS_AFTER = 6
PING_SECONDS = 5
PING_AFTER_IDLE = 10  # a computer that slept may hold a connection that is long dead
CALL_SECONDS = 170  # a proposal may take the Go server 150 s
KEEP_ANSWERS = 64

Say = Callable[[str], None]


class LinkError(Exception):
    """A person can read it as it is. `kind` is for the model."""

    def __init__(self, text: str, kind: str = "link_not_usable"):
        super().__init__(text)
        self.kind = kind


class Broken(Exception):
    """The connection ended before the answer came."""


def _iroh():
    try:
        import iroh
    except ImportError:
        raise LinkError("the part that links computers (the Python package iroh) is not installed, or there is no "
                        "build of it for this kind of computer") from None
    return iroh


def clean_name(name: str) -> str:
    """Names are shown to a person and to the model on the other side, so only plain characters."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name.removesuffix(".local")).strip("-.")
    return name[:40] or "computer"


def share_file() -> Path:
    return Path.home() / ".intelligent-api" / "share.json"


def _load(path: Path) -> dict | None:
    try:
        d = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        d = None
    if not isinstance(d, dict) or d.get("format") != FORMAT:
        raise LinkError(f"{path} cannot be read; move it away and link the computers again")
    return d


def _save(path: Path, d: dict) -> None:
    write_private(path, json.dumps(d, indent=2) + "\n")


@contextlib.contextmanager
def _locked(name: str, wait: bool = True):
    """share.json is changed by the running `share` and by `unshare`. False: someone else has it."""
    import fcntl
    path = share_file().with_name(name)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


# --- the code a person carries from one computer to the other ----------------

@dataclass(frozen=True)
class Address:
    """How to reach a computer: its public key is who it is, the rest is only where to look."""
    id: str
    relay: str | None
    direct: tuple[str, ...] = ()  # only when there is no relay
    own_relay: bool = False

    def to_json(self) -> dict:
        return {"id": self.id, "relay": self.relay, "direct": list(self.direct), "own_relay": self.own_relay}

    @classmethod
    def from_json(cls, d: dict) -> "Address":
        ok = (isinstance(d.get("id"), str) and re.fullmatch(r"[0-9a-f]{64}", d["id"])
              and isinstance(d.get("relay"), str | None) and isinstance(d.get("direct"), list)
              and all(isinstance(a, str) for a in d["direct"]) and isinstance(d.get("own_relay"), bool))
        if not ok or (d["relay"] is None and not d["direct"]):
            raise ValueError("not an address")
        return cls(d["id"], d["relay"], tuple(d["direct"]), d["own_relay"])

    def iroh(self):
        i = _iroh()
        return i.EndpointAddr(i.EndpointId.from_string(self.id), self.relay, list(self.direct))


def make_code(a: Address, secret: bytes, name: str) -> str:
    where = json.dumps({"r": a.relay, "d": list(a.direct), "o": a.own_relay, "n": name}, separators=(",", ":")).encode()
    body = secret + bytes.fromhex(a.id) + where
    return CODE_PREFIX + base64.b32encode(hashlib.sha256(body).digest()[:4] + body).decode().rstrip("=").lower()


@dataclass(frozen=True)
class Code:
    server: Address
    secret: str
    name: str | None  # what the computer that made it calls itself; not proven


def read_code(code: str) -> Code:
    bad = LinkError("that is not a whole link code. Copy all of it, from iapi1 to the end, and try again", "bad_code")
    text = "".join(code.split()).lower()
    if not text.startswith(CODE_PREFIX) or len(text) > 2000:
        raise bad
    text = text[len(CODE_PREFIX):].upper()
    try:
        raw = base64.b32decode(text + "=" * (-len(text) % 8))
        check, body = raw[:4], raw[4:]
        if hashlib.sha256(body).digest()[:4] != check:
            raise ValueError("checksum")
        w = json.loads(body[48:])
        server = Address.from_json({"id": body[16:48].hex(), "relay": w["r"], "direct": w["d"], "own_relay": w["o"]})
        return Code(server, body[:16].hex(), clean_name(w["n"]) if isinstance(w.get("n"), str) else None)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise bad from None


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


# --- iroh --------------------------------------------------------------------

def own_relay(env: dict[str, str]) -> str | None:
    """IAPI_LINK_RELAY: use only this relay, and none of iroh's public ones."""
    url = env.get("IAPI_LINK_RELAY")
    if not url:
        return None
    u = urlsplit(url)
    if u.scheme != "https" and not (u.scheme == "http" and u.hostname in LOOPBACK_HOSTS):
        raise LinkError("IAPI_LINK_RELAY must be an https:// address")
    return url


def public_relays() -> list[str]:
    """Run by the people who make iroh: free, no account, "development and hobby use only", rate
    limited, and no promise that they are up."""
    return _iroh().RelayMode.default_mode().relay_map().urls()


async def _bind(secret_key: str, relay: str | None):
    i = _iroh()
    try:
        # preset_minimal and not preset_n0: that one also publishes where this computer is to a
        # public lookup service. The relays alone are enough, see LinkedServer._dial.
        return await i.Endpoint.bind(i.EndpointOptions(
            preset=i.preset_minimal(), secret_key=bytes.fromhex(secret_key), alpns=[ALPN],
            relay_mode=i.RelayMode.custom_from_urls([relay] if relay else public_relays())))
    except i.IrohError as e:
        why = " ".join(e.message().split())
        raise LinkError(f"the network part could not start: {why}. If a coding agent ran this command, its sandbox "
                        "forbids it: run it yourself in Terminal") from None


def _new_key() -> str:
    return secrets.token_bytes(32).hex()  # any 32 bytes are an Ed25519 secret key


async def _ask(conn, request: dict, seconds: float) -> dict:
    """One request and its answer, on a stream of their own."""
    i = _iroh()
    try:
        async with asyncio.timeout(seconds):
            s = await conn.open_bi()
            await s.send().write_all(json.dumps(request).encode())
            await s.send().finish()
            raw = await s.recv().read_to_end(MAX_REPLY)
    except (i.IrohError, TimeoutError) as e:
        raise Broken(e.message() if isinstance(e, i.IrohError) else "no answer in time") from None
    try:
        reply = json.loads(raw)
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        raise Broken("the answer was not readable")
    return reply


def _path(conn) -> str:
    p = next((p for p in conn.paths() if p.is_selected), None)
    return "unknown" if p is None else "through a relay" if p.is_relay else "directly"


# --- the computer that has the server ----------------------------------------

@dataclass(frozen=True)
class Peer:
    id: str
    name: str

    @property
    def user(self) -> User:
        # Never more than an editor, whatever share.json says: approving is done on this computer.
        return User(f"{self.name} (linked)", Role.editor)


def peers(d: dict | None) -> list[Peer]:
    return [Peer(p["id"], p["name"]) for p in (d or {}).get("peers", [])]


def new_code(address: Address, now: float | None = None) -> str:
    """Replaces any code still waiting."""
    secret = secrets.token_bytes(16)
    with _locked("share.lock"):
        d = _load(share_file())
        assert d is not None
        d["code"] = {"sha256": _digest(secret.hex()), "expires": (now or time.time()) + CODE_SECONDS, "misses": 0}
        _save(share_file(), d)
    return make_code(address, secret, clean_name(d.get("name") or platform.node()))


def redeem(secret: str, peer_id: str, name: str, now: float | None = None) -> Peer | None:
    """Trades the waiting code for a link. A code works once; five wrong tries end it."""
    with _locked("share.lock"):
        d = _load(share_file())
        if d is None:
            return None
        code = d.get("code")
        good = False
        if code:
            good = hmac.compare_digest(code["sha256"], _digest(secret))
            if (now or time.time()) >= code["expires"]:
                good, d["code"] = False, None
            elif good:
                d["code"] = None
            else:
                code["misses"] += 1
                if code["misses"] >= CODE_GUESSES:
                    d["code"] = None
        known = next((p for p in peers(d) if p.id == peer_id), None)
        if good and known is None:
            taken, base, n = {p.name for p in peers(d)}, clean_name(name), 2
            name = base
            while name in taken:  # approvals belong to a name, so two computers never share one
                name, n = f"{base}-{n}", n + 1
            known = Peer(peer_id, name)
            d.setdefault("peers", []).append({"id": peer_id, "name": name, "added": int(time.time())})
        if code:
            _save(share_file(), d)
        return known  # also when the answer to an earlier, good try was lost


def forget(which: Callable[[Peer], bool]) -> list[Peer]:
    with _locked("share.lock"):
        d = _load(share_file())
        gone = [p for p in peers(d) if which(p)]
        if d and gone:
            ids = {p.id for p in gone}
            d["peers"] = [p for p in d["peers"] if p["id"] not in ids]
            _save(share_file(), d)
        return gone


class Sharer:
    """Answers linked computers. share.json is read again for every request, so `unshare` counts at once."""

    def __init__(self, name: str, backend: Callable[[User], Backend | SetupProblem], calls, say: Say):
        self.name, self.backend, self.calls, self.say = name, backend, calls, say
        self._answers: OrderedDict[tuple[str, str], asyncio.Task] = OrderedDict()
        self._tasks: set[asyncio.Task] = set()
        self._open = self._strangers = 0

    def _spawn(self, work: Awaitable) -> asyncio.Task:
        t = asyncio.ensure_future(work)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    async def run(self, endpoint) -> None:
        while (incoming := await endpoint.accept_next()) is not None:
            if self._open >= MAX_CONNECTIONS:
                self._spawn(self._refuse(incoming))
                continue
            self._open += 1
            self._spawn(self._connection(incoming))

    async def _refuse(self, incoming) -> None:
        with contextlib.suppress(_iroh().IrohError):
            await incoming.refuse()

    @staticmethod
    def _peer(peer_id: str) -> Peer | None:
        try:
            return next((p for p in peers(_load(share_file())) if p.id == peer_id), None)
        except LinkError:
            return None  # a file that cannot be read lets nobody in

    async def _connection(self, incoming) -> None:
        i = _iroh()
        conn = None
        stranger = False
        try:
            async with asyncio.timeout(CONNECT_SECONDS):
                conn = await (await incoming.accept()).connect()
            peer_id = str(conn.remote_id())  # proven by the TLS handshake, not claimed in a message
            conn.set_max_concurrent_uni_streams(0)
            conn.set_max_concurrent_bi_streams(8)
            if self._peer(peer_id) is None:
                if self._strangers >= MAX_STRANGERS:
                    return
                stranger = True
                self._strangers += 1
                async with asyncio.timeout(STRANGER_SECONDS):
                    while self._peer(peer_id) is None:
                        await self._stream(await conn.accept_bi(), peer_id)
                self._strangers -= 1
                stranger = False
            while True:
                s = await conn.accept_bi()
                if self._peer(peer_id) is None:  # unlinked while connected
                    await self._stream(s, peer_id)
                    await asyncio.sleep(0.5)  # let the answer out
                    return
                self._spawn(self._stream(s, peer_id))
        except (i.IrohError, TimeoutError):
            pass  # it went away, never finished the handshake, or was a stranger that stayed too long
        finally:
            self._open -= 1
            self._strangers -= stranger
            if conn is not None:
                conn.close(0, b"")

    async def _stream(self, s, peer_id: str) -> None:
        i = _iroh()
        try:
            async with asyncio.timeout(STRANGER_SECONDS):
                raw = await s.recv().read_to_end(MAX_REQUEST)
            try:
                request = json.loads(raw)
            except (ValueError, RecursionError):
                request = None
            reply = await self.answer(peer_id, request)
            data = json.dumps(reply).encode()
            if len(data) > MAX_REPLY:
                data = json.dumps(_outcome(_err("too_large", "the answer is too large to send"))).encode()
            async with asyncio.timeout(CONNECT_SECONDS):
                await s.send().write_all(data)
                await s.send().finish()
        except (i.IrohError, TimeoutError):
            pass

    async def answer(self, peer_id: str, r: Any) -> dict:
        op = r.get("op") if isinstance(r, dict) else None
        if op == "pair" and isinstance(r.get("secret"), str) and isinstance(r.get("name"), str):
            peer = redeem(r["secret"], peer_id, r["name"])
            if peer is None:
                self.say("a computer tried a link code that is not valid (any more)")
                return {"ok": False, "refused": "code"}
            self.say(f"linked: {peer.name}. It can ask for changes; only you approve them, on this computer.")
            return {"ok": True, "name": self.name, "you": peer.name}
        peer = self._peer(peer_id)
        if peer is None:
            return {"ok": False, "refused": "not_linked"}
        if op == "ping":
            return {"ok": True, "name": self.name}
        if op == "leave":
            forget(lambda p: p.id == peer_id)
            self.say(f"unlinked by {peer.name}")
            return {"ok": True}
        if (op == "call" and isinstance(r.get("id"), str) and 8 <= len(r["id"]) <= 64
                and isinstance(r.get("tool"), str) and isinstance(r.get("args"), dict)):
            # The same id again means that the answer got lost on the way: the same answer, no second run.
            # Kept in memory only. After a restart in between, a proposal could be made twice; that
            # changes nothing until the owner approves one.
            key = (peer_id, r["id"])
            task = self._answers.get(key)
            if task is None:
                task = self._answers[key] = self._spawn(self._call(peer, r["tool"], r["args"]))
                while len(self._answers) > KEEP_ANSWERS:
                    self._answers.popitem(last=False)
            return await asyncio.shield(task)
        return {"ok": False, "refused": "bad_request"}

    async def _call(self, peer: Peer, tool: str, args: dict) -> dict:
        try:
            out = await self.calls(self.backend(peer.user), tool, args)
        except Exception as e:  # one bad call must not end the link; the text stays on this computer
            self.say(f"{peer.name}: {clean_name(tool)} failed here: {type(e).__name__}: {e}")
            out = _err("internal_error", "the call failed on the server's computer; nothing was applied")
        self.say(f"{peer.name}: {clean_name(tool)} {'ok' if out.ok else out.error_kind}")
        return _outcome(self._from_here(out))

    def _from_here(self, out: ToolOutcome) -> ToolOutcome:
        """The steps in an answer are for this computer; the person and the model are at another one."""
        d = json.loads(out.content)
        if not isinstance(d, dict):
            return out
        for k in ("message", "next_step", "how_the_person_approves"):
            if isinstance(d.get(k), str):
                d[k] = d[k].replace("on this computer", f"on {self.name}")
        if "next_step" in d or "how_the_person_approves" in d:
            d["where"] = (f"The server is on the computer {self.name}. Anything to do in Terminal is done "
                          "there, and its APIs answer only there.")
        return ToolOutcome(out.ok, json.dumps(d, ensure_ascii=False), out.error_kind)


def _outcome(out: ToolOutcome) -> dict:
    return {"ok": out.ok, "content": out.content, "error": out.error_kind}


def _print(text: str) -> None:
    print(text, flush=True)  # also when the output goes to a file or another program


async def share(env: dict[str, str], *, name: str | None = None, want_code: bool = False,
                minutes: float | None = None, same_network: bool = False, say: Say = _print) -> int:
    from .mcp_server import ToolCalls

    with _locked("share.running", wait=False) as mine:
        if not mine:
            if not want_code:
                say("already sharing, in another window. For another computer: iapi-agent share --new-code")
                return 0
            d = _load(share_file())
            if d is None or not d.get("address"):
                say("the other window has not reached a relay yet, so a code would not work; look at what it says")
                return 2
            await _tell_code(new_code(Address.from_json(d["address"])), say)
            return 0

        relay = own_relay(env)
        with _locked("share.lock"):
            d = _load(share_file()) or {"format": FORMAT, "key": _new_key(), "peers": [], "code": None}
            d |= {"address": None, "name": clean_name(name or d.get("name") or platform.node())}
            _save(share_file(), d)
        endpoint = await _bind(d["key"], relay)
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        try:
            linked = [p.name for p in peers(d)]
            address = await _where(endpoint, relay)
            if address.relay is None and not same_network:
                say(_no_relay(env))
                if want_code or not linked:
                    say("No code was made: it would work only for a computer on the same network. If that is what you "
                        "want, add --same-network.")
                    return 1
                say("This keeps trying. The linked computers can connect once a relay answers.")
            else:
                with _locked("share.lock"):
                    d = _load(share_file()) or d
                    _save(share_file(), {**d, "address": address.to_json()})
            settings = {**saved_env(), **env}
            server = LocalServer()
            log = settings.get("IAPI_AGENT_AUDIT_LOG")
            calls = ToolCalls(Metrics(), Audit(Path(log) if log else None), event="link_tool", program=command())
            sharer = Sharer(d["name"], lambda u: server.backend(settings, u, "Fix the setting, then start `iapi-agent share` again."),
                            calls, say)
            run = asyncio.ensure_future(sharer.run(endpoint))
            say(f"sharing this computer's intelligent-api as {d['name']}. Leave this running; Ctrl-C stops it.")
            say(f"linked computers: {', '.join(linked) if linked else 'none yet'}")
            if want_code or not linked:
                if address.relay is None:
                    say("This code works only on the same network, and only until this stops.")
                await _tell_code(new_code(address), say)
            waiting = asyncio.ensure_future(stop.wait())
            await asyncio.wait({run, waiting}, timeout=minutes * 60 if minutes else None,
                               return_when=asyncio.FIRST_COMPLETED)
            failed = run.done() and not run.cancelled() and run.exception()
            for t in (run, waiting):
                t.cancel()
            if failed:
                raise failed
            say("stopped sharing. The links are kept for next time.")
            return 0
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(endpoint.close(), 5)


def _no_relay(env: dict[str, str]) -> str:
    """iroh does not tell why. The one cause that can be seen from here is a proxy: iroh 2.0's Python
    package has no setting for one and does not use HTTPS_PROXY for relays."""
    text = ("no relay answered, so computers on other networks cannot reach this one. A relay needs outgoing "
            "connections to port 443, as a WebSocket.")
    if any(env.get(k) for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")):
        text += (" This computer is set up to use a proxy (HTTPS_PROXY), which the link cannot use yet. If the proxy "
                 "is the only way out, share does not work here.")
    return text


async def _where(endpoint, relay: str | None) -> Address:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(endpoint.online(), RELAY_SECONDS)
    a = endpoint.addr()
    url = a.relay_url()
    # The code holds IP addresses only when it has to: people send codes through chats.
    return Address(str(a.id()), url, () if url else tuple(a.direct_addresses()), relay is not None)


async def _tell_code(code: str, say: Say) -> None:
    minutes = CODE_SECONDS // 60
    if await korean():
        say(f"다른 컴퓨터에서 쓰려면, 그 컴퓨터의 Codex 채팅에 아래 한 줄을 붙여 넣으세요. {minutes}분 안에 한 번만 쓸 수 있어요.")
        say(f"\n  이 코드로 intelligent-api를 연결해 줘: {code}\n")
        say("그 컴퓨터에는 intelligent-api 플러그인이 있어야 해요. 터미널로 하려면: iapi-agent link 코드")
        return
    say(f"To use this from your other computer, paste this line into a Codex chat there. It works once, within {minutes} minutes:")
    say(f"\n  Connect intelligent-api with this code: {code}\n")
    say("That computer needs the intelligent-api plugin. Or, in Terminal there: iapi-agent link CODE")


# --- the computer the person works on ----------------------------------------

@dataclass(frozen=True)
class Link:
    key: str
    server: Address
    server_name: str


def saved_link() -> Link | None:
    d = _load(link_file())
    if d is None or not d.get("server"):
        return None
    try:
        return Link(d["key"], Address.from_json(d["server"]), clean_name(d["server_name"]))
    except (KeyError, ValueError, TypeError):
        raise LinkError(f"{link_file()} cannot be read; move it away and link the computers again") from None


class LinkedServer:
    """Runs tool calls on the linked computer. Reads link.json on every call, like SavedBackend."""

    def __init__(self) -> None:
        self._link: Link | None = None
        self._endpoint = self._conn = None
        self._used = 0.0
        self._lock = asyncio.Lock()

    def name(self) -> str | None:
        try:
            link = saved_link()
        except LinkError:
            return "the linked computer"
        return link.server_name if link else None

    async def _connection(self, link: Link):
        async with self._lock:
            if self._link != link:
                await self._close()
                self._endpoint = await _bind(link.key, link.server.relay if link.server.own_relay else None)
                self._link = link
            if self._conn is not None and time.monotonic() - self._used > PING_AFTER_IDLE:
                try:
                    await _ask(self._conn, {"op": "ping"}, PING_SECONDS)
                except Broken:
                    self._drop()
            if self._conn is None:
                self._conn = await self._dial(link)
            self._used = time.monotonic()
            return self._conn

    async def _dial(self, link: Link):
        """The saved relay first. The other computer waits at the relay nearest to it, which may be
        another one after it moved, so after a few seconds this asks at the others too."""
        i = _iroh()
        saved = link.server
        others = [] if saved.own_relay or not saved.relay else [u for u in public_relays() if u != saved.relay]
        dials: dict[asyncio.Task, Address] = {}

        def dial(a: Address) -> None:
            dials[asyncio.ensure_future(self._endpoint.connect(a.iroh(), ALPN))] = a
        dial(saved)
        why = "no answer in time"
        ends = time.monotonic() + CONNECT_SECONDS
        try:
            running = set(dials)
            while running and (left := ends - time.monotonic()) > 0:
                done, running = await asyncio.wait(running, timeout=min(left, OTHER_RELAYS_AFTER) if others else left,
                                                   return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    if t.exception() is None:
                        if dials[t] != saved:
                            self._link = Link(link.key, dials[t], link.server_name)
                            if (d := _load(link_file())) and (d.get("server") or {}).get("id") == saved.id:
                                _save(link_file(), {**d, "server": dials[t].to_json()})
                        return t.result()
                    if not isinstance(t.exception(), i.IrohError):
                        raise t.exception()  # type: ignore[misc]
                    why = t.exception().message()  # type: ignore[union-attr]
                if others:
                    before = set(dials)
                    for u in others:
                        dial(Address(saved.id, u))
                    running |= set(dials) - before
                    others = []
            raise Broken(why)
        finally:
            for t in dials:
                t.cancel()

    def _drop(self) -> None:
        if self._conn is not None:
            self._conn.close(0, b"")
            self._conn = None

    async def _close(self) -> None:
        self._drop()
        if self._endpoint is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._endpoint.close(), 5)
            self._endpoint = None
        self._link = None

    close = _close

    async def ask(self, link: Link, request: dict, seconds: float) -> tuple[dict | None, bool]:
        """The reply, or None and whether the request may have arrived. Tries twice: the first
        failure may only mean that this computer slept or changed networks."""
        sent = False
        for _ in range(2):
            try:
                conn = await self._connection(link)
            except Broken:
                return None, sent
            began = time.monotonic()
            sent = True
            try:
                reply = await _ask(conn, request, seconds)
                self._used = time.monotonic()
                return reply, True
            except Broken:
                self._drop()
                if time.monotonic() - began > seconds / 2:
                    break  # it is slow, not gone
        return None, sent

    async def call(self, tool: str, args: dict) -> ToolOutcome:
        try:
            link = saved_link()
            if link is None:
                return _err("not_connected", "the link to the other computer was just removed; nothing was done")
            reply, sent = await self.ask(link, {"op": "call", "id": uuid.uuid4().hex, "tool": tool, "args": args},
                                         CALL_SECONDS)
        except LinkError as e:
            return _err("link_not_usable", f"{e}; nothing was done", next_step=TELL_PERSON + "Fix that, then ask again.")
        there = link.server_name
        if reply is None and sent:
            return _err("answer_lost", f"the connection to {there} ended before its answer came. The call may have run "
                                       "there. Nothing was applied: only the owner can apply a change",
                        next_step="Call list_contracts. If it answers, make this call once more.")
        if reply is None:
            return _err("other_computer_unreachable", f"{there}, the linked computer that has intelligent-api, did not "
                                                      "answer; nothing was done",
                        next_step=TELL_PERSON + f"Check that {there} is on, is online, and runs `iapi-agent share`. "
                                                "Then ask again.")
        if reply.get("refused") == "not_linked":
            return _err("not_linked", f"{there} no longer accepts this computer; nothing was done",
                        next_step=TELL_PERSON + f"Run `iapi-agent share --new-code` on {there}, then paste "
                                                "the line that it prints into this chat.")
        content, error = reply.get("content"), reply.get("error")
        if not (isinstance(reply.get("ok"), bool) and isinstance(content, str) and isinstance(error, str | None)):
            return _err("bad_answer", f"{there} gave an answer this version does not understand; update both computers")
        return ToolOutcome(reply["ok"], content, error)


async def pair(code: Code, *, name: str | None = None) -> tuple[LinkedServer, str]:
    """Trades the code for a link and saves it. The open connection and the other computer's name.
    A LinkError leaves everything here as it was."""
    problem = connection.program_problem()
    if problem:
        raise LinkError(f"{problem}. Nothing was changed.")
    old = _load(link_file())
    # The same key as before, so that the other computer knows this one again.
    key = old["key"] if old and re.fullmatch(r"[0-9a-f]{64}", str(old.get("key"))) else _new_key()
    far = LinkedServer()
    try:
        reply, _ = await far.ask(Link(key, code.server, ""), {"op": "pair", "secret": code.secret,
                                                              "name": clean_name(name or platform.node())}, CONNECT_SECONDS)
        if reply is None:
            raise LinkError("the other computer did not answer. Check that it is online and that `iapi-agent share` is "
                            "still running there. Nothing was changed here.", "other_computer_unreachable")
        if reply.get("ok") is not True or not isinstance(reply.get("name"), str):
            raise LinkError("the other computer did not accept this code. A code works once, for ten minutes. Make a new "
                            "one there: iapi-agent share --new-code . Nothing was changed here.", "code_not_accepted")
        there = clean_name(reply["name"])
        connection.make_program_link()
        found = far._link.server if far._link else code.server  # at which relay it answered
        _save(link_file(), {"format": FORMAT, "key": key, "server": found.to_json(), "server_name": there})
        return far, there
    except BaseException:
        await far.close()
        raise


async def link(code: str, *, name: str | None = None, say: Say = _print) -> int:
    far, there = await pair(read_code(code), name=name)
    try:
        say(f"linked: the plugin on this computer now uses the intelligent-api on {there}. To undo: iapi-agent unlink")
        return await _check(far, say)
    finally:
        await far.close()


async def check(say: Say = _print) -> int:
    if saved_link() is None:
        say("this computer is not linked to another one")
        return 1
    far = LinkedServer()
    try:
        return await _check(far, say)
    finally:
        await far.close()


async def _check(far: LinkedServer, say: Say) -> int:
    """The same call the plugin makes, so that a green line here means that the plugin works."""
    began = time.monotonic()
    out = await far.call("list_contracts", {})
    ms = round((time.monotonic() - began) * 1000)
    if not out.ok:
        d = json.loads(out.content)
        say(f"but it does not work yet: {d.get('message')}. {str(d.get('next_step', '')).removeprefix(TELL_PERSON)}")
        return 1
    found = json.loads(out.content)
    say(f"it works: {far.name()} answered in {ms} ms, {_path(far._conn)}. APIs there: "
        f"{', '.join(c['resource'] for c in found) if found else 'none yet'}")
    return 0


async def unlink(say: Say = _print) -> int:
    link = saved_link()
    if link is None:
        say("this computer was not linked to another one")
        return 0
    far = LinkedServer()
    try:
        reply, _ = await far.ask(link, {"op": "leave"}, PING_SECONDS)
    finally:
        await far.close()
    link_file().unlink(missing_ok=True)
    say(f"unlinked: the plugin here no longer uses {link.server_name}.")
    if not reply or not (reply.get("ok") or reply.get("refused") == "not_linked"):
        say(f"{link.server_name} did not answer, so it still lists this computer. To remove it there: iapi-agent unshare")
    return 0


def unshare(name: str | None, say: Say = _print) -> int:
    d = _load(share_file())
    names = [p.name for p in peers(d)]
    if name is None:
        say(f"linked computers: {', '.join(names) if names else 'none'}")
        if names:
            say("to remove one: iapi-agent unshare NAME")
        return 0
    if not forget(lambda p: p.name == name):
        say(f"there is no linked computer {clean_name(name)!r}. Linked: {', '.join(names) if names else 'none'}")
        return 2
    say(f"removed {name}: it can no longer use this computer's intelligent-api")
    return 0
