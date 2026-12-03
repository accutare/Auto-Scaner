"""Registro dos documentos (SQLite) e exportação para Excel."""
import io
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

COLUNAS = [
    ("id", "ID"),
    ("recebido_em", "Recebido em"),
    ("status", "Status"),
    ("pais", "País"),
    ("cliente", "Cliente"),
    ("dono", "Dono/Diretor"),
    ("servico", "Serviço"),
    ("tipo", "Tipo de documento"),
    ("data_documento", "Data documento"),
    ("fornecedor", "Fornecedor/Emissor"),
    ("valor_total", "Valor"),
    ("moeda", "Moeda"),
    ("numero_documento", "Nº documento"),
    ("confianca", "Confiança"),
    ("motivo", "Motivo (se pendente/erro)"),
    ("resumo", "Resumo (IA)"),
    ("arquivo_original", "Arquivo original"),
    ("caminho_original", "Onde estava"),
    ("caminho_final", "Caminho final no Dropbox"),
    ("enviado_app_em", "Enviado ao aplicativo em"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS documentos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recebido_em TEXT NOT NULL,
    status TEXT NOT NULL,              -- OK | PENDENTE | ERRO | ENVIADO | SIMULADO
    pais TEXT,
    cliente TEXT,
    dono TEXT,
    servico TEXT,
    tipo TEXT,
    data_documento TEXT,
    fornecedor TEXT,
    valor_total REAL,
    moeda TEXT,
    numero_documento TEXT,
    confianca REAL,
    motivo TEXT,
    resumo TEXT,
    arquivo_original TEXT,
    caminho_original TEXT,
    caminho_final TEXT,
    hash_arquivo TEXT NOT NULL,
    enviado_app_em TEXT
);
CREATE INDEX IF NOT EXISTS ix_hash ON documentos(hash_arquivo);
CREATE INDEX IF NOT EXISTS ix_status ON documentos(status);
"""


def agora() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Registro:
    def __init__(self, caminho_db: str):
        self.caminho_db = caminho_db
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.caminho_db)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def duplicado(self, hash_arquivo: str) -> bool:
        """Arquivo idêntico já processado (erros e simulações não contam)."""
        with self._conn() as c:
            r = c.execute(
                "SELECT 1 FROM documentos WHERE hash_arquivo=? "
                "AND status NOT IN ('ERRO', 'SIMULADO') LIMIT 1",
                (hash_arquivo,),
            ).fetchone()
        return bool(r)

    def inserir(self, **campos) -> int:
        campos.setdefault("recebido_em", agora())
        cols = ", ".join(campos)
        marcas = ", ".join("?" for _ in campos)
        with self._conn() as c:
            cur = c.execute(
                f"INSERT INTO documentos ({cols}) VALUES ({marcas})", tuple(campos.values())
            )
            return cur.lastrowid

    def pastas_recentes(self, quantas: int = 6) -> list[str]:
        """Últimas pastas para onde o app moveu scans, da mais nova para a mais antiga."""
        with self._conn() as c:
            linhas = c.execute("SELECT caminho_final FROM documentos WHERE motivo LIKE 'app%' AND caminho_final "
                               "IS NOT NULL ORDER BY id DESC LIMIT 2000").fetchall()
        return list(dict.fromkeys(l[0].rsplit("/", 1)[0] for l in linhas))[:quantas]

    def pendentes_de_envio(self) -> list[sqlite3.Row]:
        """Documentos OK que ainda não foram enviados ao aplicativo (etapa futura)."""
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM documentos WHERE status='OK' ORDER BY id"
            ).fetchall()

    def marcar_enviado(self, doc_id: int) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE documentos SET status='ENVIADO', enviado_app_em=? WHERE id=?",
                (agora(), doc_id),
            )

    def copia_backup(self) -> bytes:
        """Cópia consistente do banco (usa a API de backup do SQLite, segura com o banco em uso)."""
        with tempfile.TemporaryDirectory() as tmp:
            destino = os.path.join(tmp, "backup.db")
            origem = sqlite3.connect(self.caminho_db)
            copia = sqlite3.connect(destino)
            try:
                origem.backup(copia)
            finally:
                copia.close()
                origem.close()
            with open(destino, "rb") as f:
                return f.read()

    def exportar_excel(self, catalogo=None) -> bytes:
        with self._conn() as c:
            linhas = c.execute("SELECT * FROM documentos ORDER BY id DESC").fetchall()
        wb = Workbook()
        ws = wb.active
        ws.title = "Controle"
        ws.append([titulo for _, titulo in COLUNAS])
        for cel in ws[1]:
            cel.font = Font(bold=True, color="FFFFFF")
            cel.fill = PatternFill("solid", fgColor="305496")
        cores = {"PENDENTE": "FFF2CC", "ERRO": "F8CBAD", "ENVIADO": "E2EFDA", "SIMULADO": "DDEBF7"}
        for r in linhas:
            ws.append([r[chave] for chave, _ in COLUNAS])
            cor = cores.get(r["status"])
            if cor:
                for cel in ws[ws.max_row]:
                    cel.fill = PatternFill("solid", fgColor=cor)
        for i, (chave, titulo) in enumerate(COLUNAS, 1):
            largura = max(len(titulo), 12)
            ws.column_dimensions[get_column_letter(i)].width = min(largura + 6, 45)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        if catalogo is not None:
            _aba_clientes(wb, catalogo)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()


def _aba_clientes(wb, catalogo) -> None:
    """Aba para a equipe conferir como o programa juntou as pastas de cada cliente."""
    ws = wb.create_sheet("Clientes")
    ws.append(["Código", "Cliente", "Contato(s)", "Serviço", "Pasta no Dropbox"])
    for cel in ws[1]:
        cel.font = Font(bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor="305496")
    for c in catalogo.clientes.values():
        for servico in sorted(c.pastas):
            ws.append([c.id, c.nome, ", ".join(sorted(c.contatos)), servico, c.pastas[servico]])
    for col, larg in zip("ABCDE", (9, 45, 35, 38, 90)):
        ws.column_dimensions[col].width = larg
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
