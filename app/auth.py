"""Sign-in for the scanner app: people with a username/e-mail and password, or a Google account the admin allowed.

Everything is kept on the server in the data folder (never in the code or in Dropbox):
  usuarios.json      people who may sign in (password stored only as a salted PBKDF2 hash)
  sessao_segredo.txt secret that signs the session cookie
  google.json        Google sign-in client ID and secret (typed by the admin on the Users screen)
"""
import base64
import hashlib
import hmac
import json
import os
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


class Contas:
    """People who may sign in. A person has a login (username or e-mail), a name, an optional password,
    whether they may use "Sign in with Google" (the login must then be their Google e-mail), and admin."""

    def __init__(self, pasta: str):
        self.arq = os.path.join(pasta, "usuarios.json")
        self.trava = threading.Lock()

    def todos(self) -> dict:
        return _ler(self.arq, {})

    def vazio(self) -> bool:
        return not self.todos()

    def salvar(self, login: str, nome: str = "", senha: str | None = None, google: bool = False,
               admin: bool = False, checar_tamanho: bool = True) -> dict:
        k = _chave(login)
        if not k or len(k) > 120:
            raise ValueError("Type a username or e-mail.")
        if checar_tamanho and senha and len(senha) < 8:
            raise ValueError("The password needs at least 8 characters.")
        with self.trava:
            todos = self.todos()
            u = todos.get(k, {})
            u.update(nome=(nome or u.get("nome") or k).strip()[:80], google=bool(google), admin=bool(admin))
            if senha:
                u["senha"] = hash_senha(senha)
            if not u.get("senha") and not u["google"]:
                raise ValueError("Give a password or allow Google sign-in, or this person can't sign in.")
            if google and "@" not in k:
                raise ValueError("For Google sign-in the login must be the person's Google e-mail.")
            todos[k] = u
            if not any(x.get("admin") for x in todos.values()):
                raise ValueError("At least one person must stay an admin.")
            _gravar(self.arq, todos)
            return u

    def remover(self, login: str) -> None:
        k = _chave(login)
        with self.trava:
            todos = self.todos()
            todos.pop(k, None)
            if todos and not any(x.get("admin") for x in todos.values()):
                raise ValueError("At least one person must stay an admin.")
            _gravar(self.arq, todos)

    def entrar(self, login: str, senha: str) -> str | None:
        k = _chave(login)
        u = self.todos().get(k)
        if u and confere_senha(senha, u.get("senha")):
            return k
        confere_senha(senha, hash_senha("x"))   # same time whether or not the person exists
        return None

    def google(self, email: str) -> str | None:
        k = _chave(email)
        u = self.todos().get(k)
        return k if u and u.get("google") else None

    def get(self, login: str) -> dict | None:
        return self.todos().get(_chave(login))


class Sessoes:
    """Signed session cookie: login + expiry, signed with a secret kept on the server."""

    def __init__(self, pasta: str):
        arq = os.path.join(pasta, "sessao_segredo.txt")
        if not os.path.exists(arq):
            with open(arq, "w", encoding="utf-8") as f:
                f.write(secrets.token_urlsafe(48))
            os.chmod(arq, 0o600)
        self.segredo = open(arq, encoding="utf-8").read().strip().encode()

    def _assina(self, dados: str) -> str:
        return base64.urlsafe_b64encode(hmac.new(self.segredo, dados.encode(), hashlib.sha256).digest()).decode().rstrip("=")

    def criar(self, login: str, horas: int = SESSAO_HORAS) -> str:
        dados = base64.urlsafe_b64encode(json.dumps({"u": login, "e": int(time.time()) + horas * 3600}).encode()).decode()
        return f"{dados}.{self._assina(dados)}"

    def ler(self, valor: str | None) -> str | None:
        try:
            dados, assinatura = (valor or "").split(".")
            if not hmac.compare_digest(assinatura, self._assina(dados)):
                return None
            d = json.loads(base64.urlsafe_b64decode(dados + "=" * (-len(dados) % 4)))
            return d["u"] if d["e"] > time.time() else None
        except Exception:  # noqa: BLE001
            return None


class Tentativas:
    """Slows down password guessing: after 10 wrong tries from one address, wait 15 minutes."""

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

    def email_de(self, codigo: str, retorno: str) -> str | None:
        """Exchanges Google's one-time code for the person's verified e-mail."""
        c = self.config()
        corpo = urllib.parse.urlencode({"code": codigo, "client_id": c["client_id"], "client_secret": c["client_secret"],
                                        "redirect_uri": retorno, "grant_type": "authorization_code"}).encode()
        with urllib.request.urlopen(urllib.request.Request(self.TOKEN, data=corpo), timeout=15) as r:
            token = json.load(r)["access_token"]
        req = urllib.request.Request(self.USUARIO, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=15) as r:
            info = json.load(r)
        return info.get("email") if info.get("email_verified") else None
