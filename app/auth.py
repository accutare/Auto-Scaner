"""Sign-in for the scanner app, with a password or with Google. Only people an admin approved get in.

Everything is kept on the server in the data folder (never in the code or in Dropbox):
  usuarios.json      people who may sign in (password stored only as a salted PBKDF2 hash)
  sessoes.json       who is signed in (only the SHA-256 of each session token)
  google.json        Google sign-in client ID and secret (typed by the admin on the Users screen)
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request

SESSAO_HORAS = 12
ITERACOES = 310_000


def _ler(arq, padrao):
    try:
        with open(arq, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return padrao


def _gravar(arq, dados):
    tmp = arq + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, arq)


def hash_senha(senha: str) -> str:
    sal = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", senha.encode(), sal, ITERACOES)
    return f"pbkdf2_sha256${ITERACOES}${base64.b64encode(sal).decode()}${base64.b64encode(h).decode()}"


def confere_senha(senha: str, guardado: str | None) -> bool:
    try:
        _, it, sal, h = (guardado or "").split("$")
        calc = hashlib.pbkdf2_hmac("sha256", senha.encode(), base64.b64decode(sal), int(it))
        return hmac.compare_digest(calc, base64.b64decode(h))
    except Exception:  # noqa: BLE001
        return False


def _chave(login: str) -> str:
    return (login or "").strip().lower()


def problema_na_senha(senha: str) -> str:
    if len(senha) < 8:
        return "The password needs at least 8 characters."
    if len(senha) > 200:
        return "The password is too long."
    if not re.search(r"[A-Za-z]", senha) or not re.search(r"\d", senha):
        return "Use at least one letter and one number in the password."
    return ""


class Contas:
    """People and their access. status: pendente (asked for access) | ativo | bloqueado. Only "ativo" gets in.
    Anyone may ask for access, with a password or with Google; an admin approves. Accounts saved before
    this existed have no status and count as ativo."""
    MAX_PENDENTES = 200
    DONO = "The owner's access can't be changed by someone else."

    def __init__(self, pasta: str, donos: str = ""):
        """donos: SHA-256 of the owners' e-mails, comma separated. They become admins when Google confirms them."""
        self.arq = os.path.join(pasta, "usuarios.json")
        self.donos = {d.strip().lower() for d in donos.split(",") if d.strip()}
        self.trava = threading.Lock()

    def todos(self) -> dict:
        return _ler(self.arq, {})

    def vazio(self) -> bool:
        return not self.todos()

    @staticmethod
    def status(u: dict | None) -> str:
        return (u or {}).get("status", "ativo") if u else ""

    def get(self, login: str) -> dict | None:
        return self.todos().get(_chave(login))

    def ativo(self, login: str | None) -> dict | None:
        u = self.get(login) if login else None
        return u if self.status(u) == "ativo" else None

    def _guardar(self, todos: dict) -> None:
        if not any(u.get("admin") and self.status(u) == "ativo" for u in todos.values()):
            raise ValueError("At least one active person must stay an admin.")
        _gravar(self.arq, todos)

    def salvar(self, login: str, nome: str = "", senha: str | None = None, admin: bool = False,
               conferir_senha: bool = True, quem: str = "") -> dict:
        """Admin adds or edits a person. A new person is active straight away."""
        k = _chave(login)
        if not k or len(k) > 120:
            raise ValueError("Type a username or e-mail.")
        if senha and conferir_senha and problema_na_senha(senha):
            raise ValueError(problema_na_senha(senha))
        with self.trava:
            todos = self.todos()
            u = todos.get(k) or {"status": "ativo"}
            if u.get("dono") and _chave(quem) != k:
                raise ValueError(self.DONO)
            u.update(nome=(nome or u.get("nome") or k).strip()[:80], admin=bool(admin or u.get("dono")))
            if senha:
                u["senha"] = hash_senha(senha)
            if not u.get("senha") and "@" not in k:
                raise ValueError("Give a password, or use the person's Google e-mail as the login.")
            todos[k] = u
            self._guardar(todos)
            return u

    def mudar_status(self, login: str, status: str, admin: bool | None = None) -> None:
        if status not in ("ativo", "bloqueado"):
            raise ValueError("Unknown status.")
        with self.trava:
            todos = self.todos()
            u = todos.get(_chave(login))
            if not u:
                raise ValueError("This person no longer exists.")
            if u.get("dono"):
                raise ValueError(self.DONO)
            u["status"] = status
            if admin is not None:
                u["admin"] = bool(admin)
            self._guardar(todos)

    def remover(self, login: str) -> None:
        with self.trava:
            todos = self.todos()
            if (todos.pop(_chave(login), None) or {}).get("dono"):
                raise ValueError(self.DONO)
            self._guardar(todos)

    def trocar_senha(self, login: str, atual: str, nova: str) -> None:
        with self.trava:
            todos = self.todos()
            u = todos[_chave(login)]
            if u.get("senha") and not confere_senha(atual, u["senha"]):
                raise ValueError("The current password is wrong.")
            if problema_na_senha(nova):
                raise ValueError(problema_na_senha(nova))
            u["senha"] = hash_senha(nova)
            _gravar(self.arq, todos)

    def _pedir(self, todos: dict, k: str, u: dict) -> None:
        if sum(self.status(x) == "pendente" for x in todos.values()) >= self.MAX_PENDENTES:
            raise ValueError("Too many requests are waiting. Please talk to the office admin.")
        todos[k] = {**u, "admin": False, "status": "pendente"}
        _gravar(self.arq, todos)

    def cadastrar(self, email: str, nome: str, senha: str) -> None:
        """Someone asks for access with a password. An existing account is never touched."""
        k, nome = _chave(email), " ".join((nome or "").split())[:80]
        if len(nome) < 2:
            raise ValueError("Type your name.")
        if len(k) > 120 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[a-z]{2,}", k):
            raise ValueError("Type a valid e-mail.")
        if problema_na_senha(senha):
            raise ValueError(problema_na_senha(senha))
        h = hash_senha(senha)
        with self.trava:
            todos = self.todos()
            if k not in todos:
                self._pedir(todos, k, {"nome": nome, "senha": h})

    def entrar(self, login: str, senha: str) -> str | None:
        k = _chave(login)
        u = self.todos().get(k)
        if u and u.get("senha"):
            return k if confere_senha(senha, u["senha"]) else None
        hash_senha("x")   # same time whether or not the person exists
        return None

    def google(self, email: str, nome: str = "") -> str:
        """Google confirmed this e-mail. Returns the account's status; an unknown e-mail becomes a request."""
        k = _chave(email)
        with self.trava:
            todos = self.todos()
            u = todos.get(k)
            if hashlib.sha256(k.encode()).hexdigest() in self.donos:
                if not (u and u.get("dono")):
                    # a password typed before Google confirmed the owner is dropped
                    todos[k] = {"nome": (nome or k).strip()[:80], "google": True, "admin": True, "dono": True,
                                "status": "ativo"}
                    _gravar(self.arq, todos)
                return "ativo"
            if not u:
                self._pedir(todos, k, {"nome": (nome or k).strip()[:80], "google": True})
                return "pendente"
            if not u.get("google"):
                u["google"] = True
                if self.status(u) == "pendente":
                    u.pop("senha", None)   # whoever typed this e-mail before may not be its owner
                _gravar(self.arq, todos)
            return self.status(u)


class Sessoes:
    """Sessions live on the server, so they can be ended at any time. The cookie carries a random token;
    only its SHA-256 is stored."""

    def __init__(self, pasta: str):
        self.arq = os.path.join(pasta, "sessoes.json")
        self.trava = threading.Lock()

    @staticmethod
    def _h(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def criar(self, login: str, horas: float = SESSAO_HORAS) -> str:
        token, agora = secrets.token_urlsafe(32), time.time()
        with self.trava:
            vivas = {h: s for h, s in _ler(self.arq, {}).items() if s["e"] > agora}
            vivas[self._h(token)] = {"u": login, "e": agora + horas * 3600}
            _gravar(self.arq, vivas)
        return token

    def ler(self, token: str | None) -> str | None:
        s = _ler(self.arq, {}).get(self._h(token)) if token and len(token) < 200 else None
        return s["u"] if s and s["e"] > time.time() else None

    def _filtrar(self, fica) -> None:
        with self.trava:
            _gravar(self.arq, {h: s for h, s in _ler(self.arq, {}).items() if fica(h, s)})

    def sair(self, token: str | None) -> None:
        if token:
            self._filtrar(lambda h, s: h != self._h(token))

    def derrubar(self, login: str) -> None:
        """Signs this person out everywhere."""
        self._filtrar(lambda h, s: s["u"] != _chave(login))


class Tentativas:
    """Too many tries from one key (an address or an account) must wait 15 minutes."""

    def __init__(self, limite: int = 10, janela: int = 900):
        self.limite, self.janela, self.erros = limite, janela, {}

    def bloqueado(self, ip: str) -> bool:
        agora = time.time()
        self.erros[ip] = [t for t in self.erros.get(ip, []) if agora - t < self.janela]
        return len(self.erros[ip]) >= self.limite

    def errou(self, ip: str) -> None:
        self.erros.setdefault(ip, []).append(time.time())

    def acertou(self, ip: str) -> None:
        self.erros.pop(ip, None)


# ---------------------------------------------------------------- Google
class Google:
    AUTORIZAR = "https://accounts.google.com/o/oauth2/v2/auth"
    TOKEN = "https://oauth2.googleapis.com/token"
    USUARIO = "https://openidconnect.googleapis.com/v1/userinfo"

    def __init__(self, pasta: str):
        self.arq = os.path.join(pasta, "google.json")

    def config(self) -> dict:
        return _ler(self.arq, {})

    def ligado(self) -> bool:
        c = self.config()
        return bool(c.get("client_id") and c.get("client_secret"))

    def salvar(self, client_id: str, client_secret: str | None) -> None:
        c = self.config()
        client_id = (client_id or "").strip()
        if client_id and not client_id.endswith(".apps.googleusercontent.com"):
            raise ValueError("The Client ID ends with .apps.googleusercontent.com — check you copied the right one.")
        c["client_id"] = client_id
        if client_secret:
            c["client_secret"] = client_secret.strip()
        if not client_id:
            c = {}
        _gravar(self.arq, c)

    def url_login(self, retorno: str, estado: str) -> str:
        return self.AUTORIZAR + "?" + urllib.parse.urlencode({
            "client_id": self.config()["client_id"], "redirect_uri": retorno, "response_type": "code",
            "scope": "openid email profile", "state": estado, "prompt": "select_account"})

    def pessoa(self, codigo: str, retorno: str) -> tuple[str, str] | None:
        """Exchanges Google's one-time code for the person's verified e-mail and name."""
        c = self.config()
        corpo = urllib.parse.urlencode({"code": codigo, "client_id": c["client_id"], "client_secret": c["client_secret"],
                                        "redirect_uri": retorno, "grant_type": "authorization_code"}).encode()
        with urllib.request.urlopen(urllib.request.Request(self.TOKEN, data=corpo), timeout=15) as r:
            token = json.load(r)["access_token"]
        req = urllib.request.Request(self.USUARIO, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=15) as r:
            info = json.load(r)
        return (info["email"], info.get("name", "")) if info.get("email") and info.get("email_verified") is True else None
