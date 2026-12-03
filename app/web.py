"""Scanner app (English): the operator sees each waiting scan with a picture of its first page, ticks one
or many, and sends them to a folder by choosing it on the folder map or by typing a path command
("move 5715 5716 to AN1000 / AN1000BL / 11").

Runs on the server (behind Caddy, with HTTPS) and talks straight to Dropbox. Sign-in page with username/e-mail and
password, or with Google; anyone may ask for access and an admin approves it (Users screen). The first account is "scanner" with
the password generated on first use (kept in /data/app_senha.txt and sent to Dropbox "Docflow/Senha do app.txt").
Rules: it only moves after the operator confirms, never creates folders, never deletes anything, and only
moves into folders under the allowed roots.
"""
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from . import config as cfgmod
from .auth import SESSAO_HORAS, Contas, Google, Sessoes, Tentativas
from .comandos import escolher_scans, interpretar, normalizar, resolver
from .dropbox_client import DropboxClient
from .registro import Registro

log = logging.getLogger("docflow.web")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

cfg = cfgmod.carregar()
os.makedirs(cfg.dados_dir, exist_ok=True)
dbx = DropboxClient(cfg.dropbox_app_key, cfg.dropbox_app_secret, cfg.dropbox_refresh_token, cfg.dropbox_team_space)
registro = Registro(os.path.join(cfg.dados_dir, "controle.db"))
USUARIO = "scanner"
EXTENSOES = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff")
TIPOS = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
         ".webp": "image/webp", ".tif": "image/tiff", ".tiff": "image/tiff"}

# Folders the app may move into (searched in this order when a command matches in both)
RAIZ_CODIGOS = os.environ.get("PASTA_RAIZ_CODIGOS", cfg.pasta_clientes).rstrip("/")
RAIZ_MAPA = os.environ.get("MAPA_RAIZ", "/!Accurate Complete Accounting Ltd - data files").rstrip("/")
IGNORAR_MAPA = {i.strip().lower() for i in os.environ.get("MAPA_IGNORAR", "").split(";") if i.strip()}
RAIZES = [r for r in dict.fromkeys([RAIZ_CODIGOS, RAIZ_MAPA]) if r]


def _senha() -> str:
    """App password: APP_SENHA in .env, or generated once and kept on the server and in Dropbox."""
    if os.environ.get("APP_SENHA"):
        return os.environ["APP_SENHA"]
    arq = os.path.join(cfg.dados_dir, "app_senha.txt")
    if os.path.exists(arq):
        return open(arq, encoding="utf-8").read().strip()
    senha = secrets.token_urlsafe(12)
    with open(arq, "w", encoding="utf-8") as f:
        f.write(senha)
    os.chmod(arq, 0o600)
    try:
        texto = (f"Docflow - acesso ao app do scanner\n\nUsuario: {USUARIO}\nSenha: {senha}\n\n"
                 "Guarde num lugar seguro. Pode mover ou apagar este arquivo depois.\n")
        dbx.enviar("/Docflow/Senha do app.txt", texto.encode("utf-8"))
    except Exception:  # noqa: BLE001
        log.exception("Could not send the password to Dropbox (it is in %s)", arq)
    return senha


# ---------------------------------------------------------------- sign-in
# Owners (SHA-256 of the Google e-mail): they get in as admins as soon as Google confirms who they are
PROPRIETARIOS = "f3adbef837cc6405b224e1d78150b83294cfd4ca629475b4286f26407fbd6007"
contas = Contas(cfg.dados_dir, PROPRIETARIOS)
sessoes = Sessoes(cfg.dados_dir)
tentativas = Tentativas()
pedidos = Tentativas(limite=5, janela=3600)      # access requests per address
google = Google(cfg.dados_dir)
COOKIE = "docflow_sessao"
COOKIE_SEGURO = os.environ.get("COOKIE_SEGURO", "sim").lower() != "nao"
if contas.vazio():
    # first start with the sign-in page: the old shared account becomes the first admin
    contas.salvar(USUARIO, "Scanner", _senha(), admin=True, conferir_senha=False)


def _endereco(request: Request) -> str:
    """The app's public address (the first one in DOMINIO), so Google always returns to the same place."""
    dominio = os.environ.get("DOMINIO", "").split(",")[0].strip()
    return f"https://{dominio}" if dominio else str(request.base_url).rstrip("/")


def _endereco_novo(request: Request) -> RedirectResponse | None:
    """The old sslip.io link keeps working: it leads to the app's own address."""
    novo = _endereco(request)
    if request.headers.get("host", "").endswith(".sslip.io") and not novo.endswith(".sslip.io"):
        return RedirectResponse(novo + request.url.path, 302)
    return None


def usuario(request: Request) -> dict:
    login = sessoes.ler(request.cookies.get(COOKIE))
    u = contas.ativo(login)
    if not u:
        raise HTTPException(401, "Please sign in again.")
    return {"login": login, "nome": u.get("nome") or login, "admin": bool(u.get("admin")),
            "tem_senha": bool(u.get("senha"))}


def admin(u: dict = Depends(usuario)) -> dict:
    if not u["admin"]:
        raise HTTPException(403, "Only an admin can do this.")
    return u


def _entrou(resp: Response, login: str) -> Response:
    resp.set_cookie(COOKIE, sessoes.criar(login), max_age=SESSAO_HORAS * 3600, httponly=True, secure=COOKIE_SEGURO,
                    samesite="lax", path="/")
    return resp


def _ip(request: Request) -> str:
    # Caddy sets this header itself and drops whatever the visitor sent
    return request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def protecao(request: Request, seguir):
    origem = request.headers.get("origin")
    if request.method not in ("GET", "HEAD") and origem and urlsplit(origem).netloc != request.headers.get("host"):
        return JSONResponse({"ok": False, "mensagem": "Request from another site refused."}, 403)
    resp = await seguir(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    resp.headers.setdefault("Cache-Control", "private, no-store")
    return resp


def _html(nome: str) -> HTMLResponse:
    with open(os.path.join(os.path.dirname(__file__), nome), encoding="utf-8") as f:
        # never cached: after an update, a reload shows the new version
        return HTMLResponse(f.read(), headers={"Cache-Control": "no-store"})


@app.get("/login", response_class=HTMLResponse)
def pagina_login(request: Request):
    if novo := _endereco_novo(request):
        return novo
    if contas.ativo(sessoes.ler(request.cookies.get(COOKIE))):
        return RedirectResponse("/", 303)
    return _html("login.html")


@app.get("/api/login_info")
def login_info():
    return {"google": google.ligado()}


class Login(BaseModel):
    login: str
    senha: str


ESPERA = {"pendente": "Your request is still waiting for an admin to approve it.",
          "bloqueado": "Your access is blocked. Please talk to the office admin."}


@app.post("/api/login")
def entrar(d: Login, request: Request):
    chaves = ("ip:" + _ip(request), "conta:" + d.login.strip().lower()[:120])
    if any(tentativas.bloqueado(c) for c in chaves):
        return JSONResponse({"ok": False, "mensagem": "Too many wrong tries. Wait 15 minutes and try again."}, 429)
    login = contas.entrar(d.login, d.senha[:200])
    if not login:
        for c in chaves:
            tentativas.errou(c)
        return JSONResponse({"ok": False, "mensagem": "Wrong username or password."}, 401)
    for c in chaves:
        tentativas.acertou(c)
    status = contas.status(contas.get(login))
    if status != "ativo":
        return JSONResponse({"ok": False, "mensagem": ESPERA.get(status, ESPERA["bloqueado"])}, 403)
    log.info("Signed in with password: %s", login)
    return _entrou(JSONResponse({"ok": True}), login)


class Cadastro(BaseModel):
    nome: str
    email: str
    senha: str


@app.post("/api/cadastro")
def cadastro(d: Cadastro, request: Request):
    """Asks for access. The answer is the same whether or not the e-mail already has an account."""
    if pedidos.bloqueado(_ip(request)):
        return JSONResponse({"ok": False, "mensagem": "Too many requests. Try again in an hour."}, 429)
    try:
        contas.cadastrar(d.email, d.nome, d.senha)
    except ValueError as e:
        return {"ok": False, "mensagem": str(e)}
    pedidos.errou(_ip(request))
    return {"ok": True}


@app.post("/api/sair")
def sair(request: Request):
    sessoes.sair(request.cookies.get(COOKIE))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


class NovaSenha(BaseModel):
    atual: str = ""
    nova: str


@app.post("/api/minha_senha")
def minha_senha(d: NovaSenha, u: dict = Depends(usuario)):
    chave = "senha:" + u["login"]
    if tentativas.bloqueado(chave):
        return {"ok": False, "mensagem": "Too many wrong tries. Wait 15 minutes and try again."}
    try:
        contas.trocar_senha(u["login"], d.atual, d.nova)
    except ValueError as e:
        tentativas.errou(chave)
        return {"ok": False, "mensagem": str(e)}
    sessoes.derrubar(u["login"])          # every other device has to sign in again
    return _entrou(JSONResponse({"ok": True}), u["login"])


@app.get("/auth/google")
def google_inicio(request: Request):
    if not google.ligado():
        return RedirectResponse("/login?erro=google_off", 303)
    estado = secrets.token_urlsafe(24)
    resp = RedirectResponse(google.url_login(_endereco(request) + "/auth/google/callback", estado), 303)
    resp.set_cookie("docflow_g", estado, max_age=600, httponly=True, secure=COOKIE_SEGURO, samesite="lax", path="/")
    return resp


@app.get("/auth/google/callback")
def google_volta(request: Request, code: str = "", state: str = "", error: str = ""):
    if error or not code:
        return RedirectResponse("/login?erro=google_cancelado", 303)
    if not state or not secrets.compare_digest(state, request.cookies.get("docflow_g", "")):
        return RedirectResponse("/login?erro=google_expirou", 303)
    try:
        pessoa = google.pessoa(code, _endereco(request) + "/auth/google/callback")
    except Exception:  # noqa: BLE001
        log.exception("Google sign-in failed")
        return RedirectResponse("/login?erro=google_falhou", 303)
    if not pessoa:
        return RedirectResponse("/login?erro=google_falhou", 303)
    login = pessoa[0].strip().lower()
    try:
        status = contas.google(login, pessoa[1])
    except ValueError:
        return RedirectResponse("/login?erro=google_falhou", 303)
    if status != "ativo":
        return RedirectResponse(f"/login?erro={status}", 303)
    log.info("Signed in with Google: %s", login)
    resp = _entrou(RedirectResponse("/", 303), login)
    resp.delete_cookie("docflow_g", path="/")
    return resp


@app.get("/api/eu")
def eu(u: dict = Depends(usuario)):
    if u["admin"]:
        u["pendentes"] = sum(contas.status(p) == "pendente" for p in contas.todos().values())
    return u


# ---------------------------------------------------------------- people (admin)
@app.get("/api/usuarios", dependencies=[Depends(admin)])
def usuarios():
    c = google.config()
    return {"usuarios": [{"login": k, "nome": v.get("nome") or k, "senha": bool(v.get("senha")),
                          "google": bool(v.get("google")), "admin": bool(v.get("admin")), "status": contas.status(v),
                          "dono": bool(v.get("dono"))}
                         for k, v in sorted(contas.todos().items(),
                                            key=lambda i: (contas.status(i[1]) != "pendente", i[0]))],
            "google": {"client_id": c.get("client_id", ""), "secret": bool(c.get("client_secret")),
                       "ligado": google.ligado()}}


class Pessoa(BaseModel):
    login: str
    nome: str = ""
    senha: str = ""
    admin: bool = False


@app.post("/api/usuarios")
def salvar_usuario(p: Pessoa, u: dict = Depends(admin)):
    try:
        contas.salvar(p.login, p.nome, p.senha or None, p.admin, quem=u["login"])
    except ValueError as e:
        return {"ok": False, "mensagem": str(e)}
    if p.senha and p.login.strip().lower() != u["login"]:
        sessoes.derrubar(p.login)
    log.info("%s saved the account %s", u["login"], p.login)
    return {"ok": True}


class Status(BaseModel):
    login: str
    status: str
    admin: bool | None = None


@app.post("/api/usuarios/status")
def status_usuario(p: Status, u: dict = Depends(admin)):
    try:
        contas.mudar_status(p.login, p.status, p.admin)
    except ValueError as e:
        return {"ok": False, "mensagem": str(e)}
    if p.status != "ativo":
        sessoes.derrubar(p.login)
    log.info("%s set %s to %s", u["login"], p.login, p.status)
    return {"ok": True}


class Remover(BaseModel):
    login: str


@app.post("/api/usuarios/remover")
def remover_usuario(r: Remover, u: dict = Depends(admin)):
    try:
        contas.remover(r.login)
    except ValueError as e:
        return {"ok": False, "mensagem": str(e)}
    sessoes.derrubar(r.login)
    log.info("%s removed the account %s", u["login"], r.login)
    return {"ok": True}


class GoogleCfg(BaseModel):
    client_id: str = ""
    client_secret: str = ""


@app.get("/api/google", dependencies=[Depends(admin)])
def google_info(request: Request):
    return {"retorno": _endereco(request) + "/auth/google/callback", "origem": _endereco(request)}


@app.post("/api/google", dependencies=[Depends(admin)])
def google_salvar(g: GoogleCfg):
    try:
        google.salvar(g.client_id, g.client_secret or None)
    except ValueError as e:
        return {"ok": False, "mensagem": str(e)}
    return {"ok": True, "ligado": google.ligado()}


def _scans():
    itens = [a for a in dbx.listar(cfg.pasta_entrada) if a.nome.lower().endswith(EXTENSOES)]
    return sorted(itens, key=lambda a: a.modificado, reverse=True)


# ---------------------------------------------------------------- allowed folders
def _raiz_de(caminho: str) -> str | None:
    c = (caminho or "").rstrip("/")
    partes = [p for p in c.split("/") if p]
    if any(p in (".", "..") for p in partes):
        return None
    for r in RAIZES:
        if c.lower() == r.lower() or c.lower().startswith(r.lower() + "/"):
            resto = c[len(r):].strip("/").split("/")
            if r == RAIZ_MAPA and resto and resto[0] and resto[0].lower() in IGNORAR_MAPA:
                return None
            return r
    return None


def _rotulo(caminho: str) -> list[str]:
    """Path as the operator reads it: the root's own name, then the folders below it."""
    r = _raiz_de(caminho) or ""
    resto = [p for p in caminho[len(r):].split("/") if p]
    return [r.split("/")[-1]] + resto


_indice = {"t": 0.0, "mapa_mtime": None, "itens": []}
_trava = threading.Lock()


def indice() -> list[tuple[str, int, list[str]]]:
    """Every folder the app may move into: the daily folder map + a live listing of the codes root."""
    arq = os.path.join(cfg.dados_dir, "mapa.json")
    mtime = os.path.getmtime(arq) if os.path.exists(arq) else None
    with _trava:
        if _indice["itens"] and time.time() - _indice["t"] < 600 and _indice["mapa_mtime"] == mtime:
            return _indice["itens"]
        caminhos: list[str] = []
        for r in RAIZES:
            if r == RAIZ_MAPA and mtime is not None:
                with open(arq, encoding="utf-8") as f:
                    mapa = json.load(f)
                base = (mapa.get("raiz") or RAIZ_MAPA).rstrip("/")
                caminhos += [f"{base}/{l['caminho']}" for l in mapa.get("pastas", [])]
            elif r != RAIZ_MAPA:
                try:
                    caminhos += dbx.listar_pastas_recursivo(r)
                except Exception:  # noqa: BLE001
                    log.exception("Could not list %s", r)
        itens, vistos = [], set()
        for c in caminhos:
            raiz = _raiz_de(c)
            if not raiz or c.lower() in vistos:
                continue
            vistos.add(c.lower())
            itens.append((c, RAIZES.index(raiz), [p for p in c[len(raiz):].split("/") if p]))
        _indice.update(t=time.time(), mapa_mtime=mtime, itens=itens)
        return itens


def _cuidar_do_mapa() -> None:
    """Rebuilds the folder map whenever it is missing or more than 26 hours old (the nightly run failed)."""
    arq = os.path.join(cfg.dados_dir, "mapa.json")
    while True:
        try:
            if not os.path.exists(arq) or time.time() - os.path.getmtime(arq) > 26 * 3600:
                log.info("The folder map is old; rebuilding it")
                with open(os.path.join(cfg.dados_dir, "mapa.log"), "a", encoding="utf-8") as saida:
                    subprocess.run([sys.executable, "-m", "app.mapa"], stdout=saida, stderr=saida, check=False)
        except Exception:  # noqa: BLE001
            log.exception("Could not rebuild the folder map")
        time.sleep(3600)


if os.environ.get("MAPA_AUTOMATICO", "sim") != "nao":
    threading.Thread(target=_cuidar_do_mapa, daemon=True).start()


# ---------------------------------------------------------------- pages and data
@app.get("/", response_class=HTMLResponse)
def pagina(request: Request):
    if novo := _endereco_novo(request):
        return novo
    if not contas.ativo(sessoes.ler(request.cookies.get(COOKIE))):
        return RedirectResponse("/login", 303)
    return _html("web.html")


def _scan_json(a):
    return {"nome": a.nome, "caminho": a.caminho, "tamanho": a.tamanho,
            "hora": datetime.fromtimestamp(a.modificado, timezone.utc).astimezone().strftime("%d/%m %H:%M")}


@app.get("/api/scans", dependencies=[Depends(usuario)])
def scans():
    return [_scan_json(a) for a in _scans()]


@app.get("/api/arquivo", dependencies=[Depends(usuario)])
def arquivo(caminho: str):
    """The scan itself, to show its first page and open it in full. Only files waiting in Scans."""
    arq = {a.caminho: a for a in _scans()}.get(caminho)
    if not arq:
        raise HTTPException(404, "This scan is no longer in the Scans folder")
    ext = os.path.splitext(arq.nome)[1].lower()
    return Response(dbx.baixar(arq.caminho), media_type=TIPOS.get(ext, "application/octet-stream"),
                    headers={"Cache-Control": "private, max-age=600",
                             "Content-Disposition": f'inline; filename="{arq.nome.encode("ascii", "ignore").decode()}"'})


@app.get("/api/pastas", dependencies=[Depends(usuario)])
def pastas(caminho: str = ""):
    if not caminho.strip("/"):
        return {"caminho": "", "trilha": [], "pastas": [{"nome": r.split("/")[-1], "caminho": r} for r in RAIZES]}
    raiz = _raiz_de(caminho)
    if not raiz:
        raise HTTPException(400, "This folder is outside the allowed folders")
    c = caminho.rstrip("/")
    nomes = dbx.listar_pastas(c)
    if c.lower() == RAIZ_MAPA.lower():
        nomes = [n for n in nomes if n.lower() not in IGNORAR_MAPA]
    return {"caminho": c, "trilha": _rotulo(c), "pastas": [{"nome": n, "caminho": f"{c}/{n}"} for n in nomes]}


@app.get("/api/recentes", dependencies=[Depends(usuario)])
def recentes():
    """Folders used lately, so a new browser or a new address starts with them."""
    return [{"caminho": c, "trilha": _rotulo(c)} for c in registro.pastas_recentes() if _raiz_de(c)]


@app.get("/api/buscar", dependencies=[Depends(usuario)])
def buscar(q: str = ""):
    palavras = normalizar(q).split()
    if not palavras:
        return {"resultados": []}
    res = []
    for caminho, prio, partes in indice():
        alvo = normalizar(" ".join(partes)).split()
        if all(any(p.startswith(w) for p in alvo) for w in palavras):
            nome = normalizar(partes[-1]).split()
            proprio = any(any(p.startswith(w) for p in nome) for w in palavras)
            res.append((0 if proprio else 1, len(partes), prio, caminho))
    res.sort()
    aviso = "" if os.path.exists(os.path.join(cfg.dados_dir, "mapa.json")) else \
        "The folder map is still being built, so some folders may be missing. You can browse instead."
    return {"resultados": [{"caminho": r[3], "trilha": _rotulo(r[3])} for r in res[:40]], "aviso": aviso}


class Comando(BaseModel):
    texto: str
    selecionados: list[str] = []


@app.post("/api/comando", dependencies=[Depends(usuario)])
def comando(c: Comando):
    """Works out which scans and which folder a typed command means. Moves nothing."""
    cmd = interpretar(c.texto)
    if not cmd:
        return {"ok": False, "mensagem": "Tell me the scans and the folder, for example: "
                                         "move 5715 to AN1000 / AN1000BL / 11"}
    esc = escolher_scans(cmd, _scans(), c.selecionados)
    if not esc.ok:
        return {"ok": False, "mensagem": esc.mensagem, "numero": esc.numero,
                "opcoes_arquivo": [_scan_json(a) for a in esc.opcoes]}
    d = resolver(cmd, indice(), RAIZES, dbx.listar_pastas)
    base = {"arquivos": [_scan_json(a) for a in esc.arquivos]}
    if not d.ok:
        return {**base, "ok": False, "mensagem": d.mensagem,
                "opcoes_pasta": [{"caminho": o, "trilha": _rotulo(o)} for o in d.opcoes]}
    return {**base, "ok": True, "destino": d.caminho, "trilha": _rotulo(d.caminho)}


class Envio(BaseModel):
    arquivos: list[str]
    destino: str
    origem: str = ""          # how the folder was chosen (command text or "folder map"), for the log
    controle: bool = True     # update Controle.xlsx now (the app sends big moves in batches; only the last one updates it)


@app.post("/api/mover")
def mover(e: Envio, u: dict = Depends(usuario)):
    """Moves one or many scans into one existing folder. No limit on how many."""
    if not e.arquivos:
        return {"ok": False, "mensagem": "Tick at least one scan."}
    destino = e.destino.rstrip("/")
    raiz = _raiz_de(destino)
    if not raiz or destino.lower() == raiz.lower():
        raise HTTPException(400, "Choose a folder inside the client folders")
    if not dbx.existe(destino):
        return {"ok": False, "mensagem": "That folder no longer exists. Choose it again."}
    atuais = {a.caminho: a for a in _scans()}
    trilha = _rotulo(destino)
    movidos, falhas = [], []
    for caminho in dict.fromkeys(e.arquivos):
        arq = atuais.get(caminho)
        nome = caminho.rsplit("/", 1)[-1]
        if not arq:
            falhas.append({"nome": nome, "motivo": "no longer in the Scans folder"})
            continue
        try:
            final = dbx.mover(arq.caminho, f"{destino}/{arq.nome}")
        except Exception:  # noqa: BLE001
            log.exception("Move failed: %s", arq.caminho)
            falhas.append({"nome": nome, "motivo": "Dropbox did not accept the move; it is still in Scans"})
            continue
        registro.inserir(
            status="OK", cliente=trilha[1] if len(trilha) > 1 else trilha[0],
            servico=" / ".join(trilha[2:]) or None, motivo=f"app ({u['nome']}): {(e.origem or 'folder map')[:200]}",
            arquivo_original=arq.nome, caminho_original=arq.caminho, caminho_final=final,
            hash_arquivo=arq.content_hash or None,
        )
        movidos.append({"nome": arq.nome, "final": final})
        log.info("Moved by the app: %s -> %s", arq.caminho, final)
    if e.controle:
        try:
            dbx.enviar(f"{cfg.pasta_controle}/Controle.xlsx", registro.exportar_excel())
        except Exception:  # noqa: BLE001
            log.exception("Could not update Controle.xlsx")
    return {"ok": bool(movidos), "movidos": movidos, "falhas": falhas, "trilha": trilha}


@app.get("/saude")
def saude():
    return {"ok": True}
