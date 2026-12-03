"""Testes da lógica, sem Dropbox nem IA reais (usa dublês)."""
import sys
import types

# O ambiente de teste pode não ter os pacotes reais: cria dublês só para permitir os imports.
for _nome in ("dropbox", "dropbox.exceptions", "dropbox.files", "anthropic"):
    if _nome not in sys.modules:
        try:
            __import__(_nome)
        except ImportError:
            sys.modules[_nome] = types.ModuleType(_nome)
if not hasattr(sys.modules["dropbox.exceptions"], "ApiError"):
    sys.modules["dropbox.exceptions"].ApiError = Exception
    sys.modules["dropbox.exceptions"].InternalServerError = type("InternalServerError", (Exception,), {})
if not hasattr(sys.modules["dropbox.files"], "FileMetadata"):
    sys.modules["dropbox.files"].FileMetadata = object
    sys.modules["dropbox.files"].FolderMetadata = object
    sys.modules["dropbox.files"].WriteMode = types.SimpleNamespace(overwrite=None)

import json
import os
import sqlite3
import tempfile
import time
import unittest

from app import servicos as servmod
from app.catalogo import interpretar_nome_pasta, montar_catalogo, normalizar
from app.dropbox_client import ArquivoRemoto
from app.extractor import interpretar_resposta, montar_esquema
from app.main import Contexto, processar_arquivo
from app.registro import Registro

RAIZ = "/Accurate/Client Data"
NOVA = "/Clientes - Teste"

# Estrutura parecida com a do vídeo (Client Data de hoje) + a estrutura nova sendo criada
ARVORE = {
    RAIZ: ["UK - VAT MTD Ready", "UK - Ltd Companies (Individual clients)", "UK - Payroll",
           "UK - Self-Assessment", "Ireland - Clients"],
    f"{RAIZ}/UK - VAT MTD Ready": [
        "!!Bridging Infomation and Templates", "!VAT - bkkg",
        "Alves Marketing Business and Network Ltd TA FGV", "Bliss Clean Group Ltd",
    ],
    f"{RAIZ}/UK - Ltd Companies (Individual clients)": [
        "!!!Year end accounts",
        "Alves Marketing Business and Network Ltd - Rafael Alves Pinto",
        "Bliss Clean Group Ltd - Fleur Thompson",
        "Escobar Cafe ( Juan Da Silva Escobar )",
    ],
    f"{RAIZ}/UK - Payroll": ["Alves Marketing Business and Network Limited"],
    f"{RAIZ}/UK - Self-Assessment": ["Rafael Alves Pinto"],
    f"{RAIZ}/Ireland - Clients": [],
    # na estrutura nova já existe uma pasta criada antes, escrita um pouco diferente
    f"{NOVA}/Accurate UK": ["Bliss Clean Group LIMITED"],
}


def listar_pastas(caminho):
    return sorted(ARVORE.get(caminho, []))


class FakeCfg:
    confianca_minima = 0.85
    pasta_clientes = NOVA
    pasta_revisar = "/Docflow/Revisar"
    pasta_erros = "/Docflow/Erros"
    simulacao = False


class FakeDbx:
    def __init__(self, arquivos):
        self.arquivos = dict(arquivos)
        self.movimentos = []

    def baixar(self, caminho):
        return self.arquivos[caminho]

    def mover(self, origem, destino):
        self.arquivos[destino] = self.arquivos.pop(origem)
        self.movimentos.append((origem, destino))
        return destino

    def garantir_pasta(self, caminho):
        self.pastas = getattr(self, "pastas", []) + [caminho]

    listar_pastas = staticmethod(listar_pastas)


class FakeExtrator:
    def __init__(self, resposta):
        self.resposta = resposta
        self.chamadas = []

    def extrair(self, nome, conteudo, sistema, esquema):
        self.chamadas.append((sistema, esquema))
        return interpretar_resposta(self.resposta)


def resp(**kw):
    base = {
        "legivel": True, "resumo": "Fatura de consultoria", "pais": "UK", "tipo_cliente": "empresa",
        "cliente_id": None, "nome_cliente": "Alves Marketing Business & Network Limited",
        "dono_ou_diretor": "Rafael Alves Pinto",
        "company_number": None, "vat_number": None, "utr": None, "paye_ref": None,
        "servico": "VAT", "tipo_documento": "Purchase invoice",
        "motivo_classificacao": "fatura de fornecedor de cliente com VAT",
        "fornecedor_ou_emissor": "Smart Growth Consultancy Ltd", "data_documento": "2026-05-14",
        "periodo_inicio": None, "periodo_fim": None, "valor_total": "1,234.56", "moeda": "GBP",
        "numero_documento": "1206", "observacoes": None, "confianca": 0.95,
    }
    base.update(kw)
    return "```json\n" + json.dumps(base) + "\n```"


class TestCatalogo(unittest.TestCase):
    def setUp(self):
        self.cat = montar_catalogo(RAIZ, listar_pastas, [
            {"pasta": "Bliss Clean Group Ltd", "company_number": "12345678", "vat_number": "GB 123 4567 89"},
        ])

    def test_nome_de_pasta(self):
        n = interpretar_nome_pasta("Alves Marketing Business and Network Ltd TA FGV")
        self.assertEqual((n.empresa, n.nome_comercial), ("Alves Marketing Business and Network Ltd", "FGV"))
        n = interpretar_nome_pasta("Escobar Cafe ( Juan Da Silva Escobar )")
        self.assertEqual((n.empresa, n.contato), ("Escobar Cafe", "Juan Da Silva Escobar"))
        self.assertEqual(normalizar("Bournemouth Carpentry & Construction LTD"),
                         normalizar("Bournemouth Carpentry and Construction Limited"))

    def test_junta_o_mesmo_cliente_de_varios_servicos(self):
        alves = [c for c in self.cat.clientes.values() if c.nome.startswith("Alves")]
        self.assertEqual(len(alves), 1)
        self.assertEqual(set(alves[0].pastas), {
            "UK - VAT MTD Ready", "UK - Ltd Companies (Individual clients)", "UK - Payroll"})
        self.assertIn("Rafael Alves Pinto", alves[0].contatos)
        self.assertIn("FGV", alves[0].nomes_comerciais)

    def test_ignora_pastas_internas_e_lista_estavel(self):
        nomes = [c.nome for c in self.cat.clientes.values()]
        self.assertFalse(any(n.startswith("!") for n in nomes))
        self.assertEqual(self.cat.texto_para_ia(), montar_catalogo(RAIZ, listar_pastas, [
            {"pasta": "Bliss Clean Group Ltd", "company_number": "12345678",
             "vat_number": "GB 123 4567 89"}]).texto_para_ia())

    def test_identificador_extra(self):
        c = self.cat.por_identificador("vat_number", "GB123456789")
        self.assertEqual(c.nome, "Bliss Clean Group Ltd")


class TestFluxo(unittest.TestCase):
    SERVICOS_UK = ["UK - Limited Company", "UK - VAT", "UK - PAYE", "UK - Self Assessment",
                   "UK - Permanent Data", "UK - Compliance - Companies House", "UK - Other"]

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.reg = Registro(os.path.join(self.tmp, "t.db"))
        cat = montar_catalogo(RAIZ, listar_pastas, [])
        self.ctx = Contexto(cat, servmod.carregar(None))
        self.alves = next(c.id for c in cat.clientes.values() if c.nome.startswith("Alves"))

    def rodar(self, resposta, conteudo=b"%PDF-1.4 teste", nome="scan001.pdf", cfg=FakeCfg):
        dbx = FakeDbx({f"/Scans/{nome}": conteudo})
        arq = ArquivoRemoto(f"/Scans/{nome}", nome, len(conteudo), time.time() - 999, "h")
        self.extrator = FakeExtrator(resposta)
        processar_arquivo(arq, cfg, dbx, self.extrator, self.reg, self.ctx)
        return dbx

    def destino(self, dbx):
        return dbx.movimentos[0][1]

    def linha(self):
        c = sqlite3.connect(self.reg.caminho_db)
        c.row_factory = sqlite3.Row
        return c.execute("SELECT * FROM documentos ORDER BY id DESC").fetchone()

    def test_prompt_e_esquema(self):
        self.rodar(resp(cliente_id=self.alves))
        sistema, esquema = self.extrator.chamadas[0]
        self.assertIn(self.alves, sistema)
        self.assertIn('"Limited Company"', sistema)
        self.assertEqual(esquema["properties"]["servico"]["enum"][:2], ["Limited Company", "VAT"])
        self.assertNotIn("anyOf", json.dumps(esquema))

    def test_exemplo_ars_car_direct(self):
        """O caso pedido: documento da DVLA de 09/11/2026 vai para Limited Company / YE 31 03 2027,
        com o nome original, e a empresa recebe todas as pastas de serviço."""
        nome = "ARS Car Direct - DVLA VTL306 09.11.2026 (1).pdf"
        dbx = self.rodar(resp(nome_cliente="ARS Car Direct Ltd", servico="Limited Company",
                              tipo_documento="Vehicle document", data_documento="2026-11-09",
                              fornecedor_ou_emissor="DVLA"), nome=nome)
        self.assertEqual(self.destino(dbx),
                         f"{NOVA}/Accurate UK/ARS Car Direct Ltd/UK - Limited Company/YE 31 03 2027/{nome}")
        self.assertEqual(sorted(dbx.pastas),
                         sorted(f"{NOVA}/Accurate UK/ARS Car Direct Ltd/{p}" for p in self.SERVICOS_UK))
        l = self.linha()
        self.assertEqual((l["status"], l["servico"], l["tipo"]), ("OK", "Limited Company", "Vehicle document"))

    def test_year_end(self):
        from datetime import date
        from app.organizador import year_end
        self.assertEqual(year_end(date(2026, 11, 9), "31/03"), date(2027, 3, 31))
        self.assertEqual(year_end(date(2027, 3, 31), "31/03"), date(2027, 3, 31))
        self.assertEqual(year_end(date(2026, 1, 15), "31/12"), date(2026, 12, 31))
        self.assertEqual(year_end(date(2027, 1, 10), "29/02"), date(2027, 2, 28))

    def test_cliente_conhecido_usa_o_nome_de_hoje(self):
        d = self.destino(self.rodar(resp(cliente_id=self.alves)))
        self.assertEqual(d, f"{NOVA}/Accurate UK/Alves Marketing Business and Network Ltd/UK - VAT/scan001.pdf")
        l = self.linha()
        self.assertEqual((l["status"], l["pais"], l["dono"], l["servico"], l["tipo"]),
                         ("OK", "UK", "Rafael Alves Pinto", "VAT", "Purchase invoice"))
        self.assertEqual(l["caminho_original"], "/Scans/scan001.pdf")

    def test_reaproveita_pasta_ja_criada_na_estrutura_nova(self):
        d = self.destino(self.rodar(resp(nome_cliente="Bliss Clean Group Ltd", servico="PAYE",
                                         tipo_documento="Payslip")))
        self.assertEqual(d, f"{NOVA}/Accurate UK/Bliss Clean Group LIMITED/UK - PAYE/scan001.pdf")

    def test_cliente_novo_cria_pasta_e_avisa(self):
        d = self.destino(self.rodar(resp(nome_cliente="Nova Empresa Ltd")))
        self.assertEqual(d, f"{NOVA}/Accurate UK/Nova Empresa Ltd/UK - VAT/scan001.pdf")
        self.assertIn("cliente novo", self.linha()["motivo"])

    def test_pessoa_recebe_so_as_pastas_de_pessoa(self):
        dbx = self.rodar(resp(tipo_cliente="pessoa", nome_cliente="Rafael Alves Pinto",
                              servico="Self Assessment", tipo_documento="HMRC letter"))
        self.assertEqual(self.destino(dbx), f"{NOVA}/Accurate UK/Rafael Alves Pinto/UK - Self Assessment/scan001.pdf")
        self.assertEqual(sorted(p.rsplit("/", 1)[1] for p in dbx.pastas),
                         ["UK - Other", "UK - Permanent Data", "UK - Self Assessment"])

    def test_outro_pais(self):
        d = self.destino(self.rodar(resp(pais="Brazil", nome_cliente="Padaria Pão Quente Ltda",
                                         servico="Other", tipo_documento="Receipt", moeda="BRL")))
        self.assertEqual(d, f"{NOVA}/Accurate Brazil/Padaria Pão Quente Ltda/BR - Other/scan001.pdf")

    def test_duvidas_vao_para_revisar(self):
        for kw in ({"confianca": 0.4}, {"legivel": False}, {"pais": ""},
                   {"nome_cliente": ""}, {"servico": ""}, {"servico": "Inventado"}):
            with self.subTest(kw=kw):
                dbx = self.rodar(resp(**kw), conteudo=repr(kw).encode())
                self.assertTrue(self.destino(dbx).startswith("/Docflow/Revisar/"))
                self.assertFalse(getattr(dbx, "pastas", []))
                self.assertEqual(self.linha()["status"], "PENDENTE")

    def test_nome_de_pasta_sem_caracteres_proibidos(self):
        d = self.destino(self.rodar(resp(nome_cliente='A/B: "Teste" Ltd')))
        self.assertIn("/Accurate UK/A B Teste Ltd/UK - VAT/", d)

    def test_duplicado_por_conteudo(self):
        self.rodar(resp(cliente_id=self.alves))
        self.assertIn("DUPLICADO", self.destino(self.rodar(resp(cliente_id=self.alves))))

    def test_simulacao_nao_move_nem_cria_nada(self):
        class CfgSim(FakeCfg):
            simulacao = True
        dbx = self.rodar(resp(cliente_id=self.alves), cfg=CfgSim)
        self.assertEqual(dbx.movimentos, [])
        self.assertFalse(getattr(dbx, "pastas", []))
        l = self.linha()
        self.assertEqual(l["status"], "SIMULADO")
        self.assertIn("/UK - VAT/", l["caminho_final"])
        self.assertIn("seria OK", l["motivo"])
        self.assertTrue(self.destino(self.rodar(resp(cliente_id=self.alves))).startswith(NOVA))

    def test_backup_e_excel(self):
        self.rodar(resp(cliente_id=self.alves))
        self.assertTrue(self.reg.copia_backup().startswith(b"SQLite format 3"))
        self.assertTrue(self.reg.exportar_excel(self.ctx.catalogo).startswith(b"PK"))

    def test_monitor_nunca_derruba_o_programa(self):
        from app.monitor import ping_falha, ping_ok
        ping_ok("")
        ping_ok("http://127.0.0.1:9/inexistente")
        ping_falha("http://127.0.0.1:9/inexistente", "teste")


class TestInterpretacao(unittest.TestCase):
    def test_valores(self):
        self.assertEqual(interpretar_resposta(resp(valor_total="£1,234.56")).valor_total, 1234.56)
        self.assertEqual(interpretar_resposta(resp(valor_total="1.234,56")).valor_total, 1234.56)
        self.assertEqual(interpretar_resposta(resp(valor_total=99.9)).valor_total, 99.9)

    def test_data_invalida_vira_nula(self):
        self.assertIsNone(interpretar_resposta(resp(data_documento="14/05/2026")).data_documento)

    def test_esquema(self):
        e = montar_esquema(["UK"], ["VAT"], ["Receipts"])
        self.assertEqual(set(e["required"]), set(e["properties"]))
        self.assertFalse(e["additionalProperties"])


class TestMigracao(unittest.TestCase):
    ARV = {
        "/CD": ["!Old", "Brazil - Clients", "UK - !!!Compliance", "UK - Ltd Companies (Individual clients)",
                "UK - Ltd Companies (Group clients)", "UK - VAT MTD Ready", "UK - VIP ONLY Clients"],
        "/CD/UK - !!!Compliance": ["2 GET Ltd", "31 Burnaby Rd Management Ltd"],
        "/CD/UK - Ltd Companies (Individual clients)": [
            "2Get Ltd - Soraya", "31 Burnaby Road Management Ltd - John", "Alves Marketing Ltd - Rafael"],
        "/CD/UK - Ltd Companies (Group clients)": ["Alves Marketing Limited"],
        "/CD/UK - VAT MTD Ready": ["Alves Marketing Ltd TA FGV", "Bliss Clean Group Ltd"],
        "/CD/UK - VIP ONLY Clients": [],
        "/CD/Brazil - Clients": ["Padaria Pao Quente Ltda"],
        "/CD/Brazil - Clients/x": [],
        "/CD/UK - VAT MTD Ready/y": [],
    }

    def setUp(self):
        from app.catalogo import montar_catalogo
        self.cat = montar_catalogo("/CD", lambda p: sorted(self.ARV.get(p, [])), [])

    def test_junta_espacos_e_abreviacoes(self):
        from app.catalogo import chave_cliente
        self.assertEqual(chave_cliente("2 GET Ltd"), chave_cliente("2Get Limited"))
        self.assertEqual(chave_cliente("31 Burnaby Rd Management Ltd"),
                         chave_cliente("31 Burnaby Road Management Ltd"))
        nomes = sorted(c.nome for c in self.cat.clientes.values())
        self.assertEqual(len(nomes), 5, nomes)

    def test_plano(self):
        from app.migracao import montar_plano
        linhas = montar_plano(self.cat)
        por_atual = {l.pasta_atual: l for l in linhas}
        l = por_atual["/CD/UK - VAT MTD Ready/Alves Marketing Ltd TA FGV"]
        self.assertEqual(l.pasta_nova, "/CD/Accurate UK/Alves Marketing Ltd/VAT")
        l = por_atual["/CD/Brazil - Clients/Padaria Pao Quente Ltda"]
        self.assertEqual(l.pasta_nova, "/CD/Accurate Brasil/Padaria Pao Quente Ltda/General")
        # Individual + Group do mesmo cliente caem no mesmo destino: o segundo ganha (2) e um aviso
        ltd = [x for x in linhas if x.cliente == "Alves Marketing Ltd" and "Ltd Company" in x.pasta_nova]
        self.assertEqual(sorted(x.pasta_nova.endswith("(2)") for x in ltd), [False, True])
        self.assertTrue(all(x.pasta_atual.startswith("/CD/") for x in linhas))
        self.assertFalse(any("!Old" in x.pasta_atual for x in linhas))

    def test_planilha_e_duplicados(self):
        from app.migracao import gerar_planilha, montar_plano, possiveis_duplicados
        pares = possiveis_duplicados(self.cat)
        dados = gerar_planilha(self.cat, montar_plano(self.cat), pares)
        self.assertTrue(dados.startswith(b"PK"))



class FakeDropboxArvore:
    """Dropbox de mentira com arquivos (caminho -> bytes), para testar cópia e limpeza."""

    def __init__(self, arquivos):
        self.arquivos = dict(arquivos)
        self.apagados = []

    def _arq(self, c):
        return ArquivoRemoto(c, c.rsplit("/", 1)[1], 1, 0, "hash:" + self.arquivos[c].decode())

    def hash_de(self, c):
        return ("hash:" + self.arquivos[c].decode()) if c in self.arquivos else None

    def listar_recursivo(self, pasta):
        return [self._arq(c) for c in sorted(self.arquivos) if c.lower().startswith(pasta.lower() + "/")]

    def mover(self, o, d):
        self.arquivos[d] = self.arquivos.pop(o)
        return d

    def copiar(self, o, d):
        self.arquivos[d] = self.arquivos[o]
        return d

    def baixar(self, c):
        return self.arquivos[c]

    def existe(self, c):
        return c in self.arquivos or any(k.startswith(c + "/") for k in self.arquivos)

    def garantir_pasta(self, caminho):
        self.pastas = getattr(self, "pastas", []) + [caminho]

    def apagar(self, c):
        self.apagados.append(c)
        for k in [k for k in self.arquivos if k == c or k.startswith(c + "/")]:
            del self.arquivos[k]

    listar_pastas = staticmethod(listar_pastas)


class TestLimpeza(unittest.TestCase):
    PASTAS = ["/TESTE - Clientes", "/TESTE - Docflow/Revisar", "/TESTE - Docflow/Erros",
              "/TESTE - Docflow/Controle"]

    def test_devolve_o_arquivo_original_e_so_depois_apaga(self):
        from app.limpar import limpar
        dbx = FakeDropboxArvore({
            "/TESTE - Docflow/Erros/[002964cf] DOC041126-04112026133604.pdf": b"original",
            "/TESTE - Docflow/Controle/Controle.xlsx": b"x",
            "/TESTE - Docflow/Controle/backup/controle-seg.db": b"x",
            "/scans/outro.pdf": b"outro",
            "/!Accurate Complete Accounting Ltd - data files/Client Data/a.pdf": b"cliente",
        })
        origens = {"002964cf": "/scans/DOC041126-04112026133604.pdf"}
        rel = limpar(dbx, self.PASTAS, "/Scans", origens)
        self.assertEqual(dbx.arquivos["/scans/DOC041126-04112026133604.pdf"], b"original")
        self.assertEqual(dbx.arquivos["/scans/outro.pdf"], b"outro")
        self.assertIn("/!Accurate Complete Accounting Ltd - data files/Client Data/a.pdf", dbx.arquivos)
        self.assertEqual(sorted(dbx.apagados), ["/TESTE - Docflow"])
        self.assertFalse(any(k.startswith("/TESTE") for k in dbx.arquivos))
        self.assertTrue(any(l.startswith("devolvido") for l in rel))

    def test_sem_registro_devolve_para_a_entrada_sem_o_prefixo(self):
        from app.limpar import limpar
        dbx = FakeDropboxArvore({"/TESTE - Clientes/Accurate UK/X Ltd/VAT/Receipts/[aaaa1111] scan 9.pdf": b"y"})
        limpar(dbx, self.PASTAS, "/Scans", {})
        self.assertEqual(dbx.arquivos, {"/Scans/scan 9.pdf": b"y"})

    def test_copia_de_teste_nao_volta_duplicada(self):
        from app.limpar import limpar
        nome = "ARS Car Direct - DVLA VTL306 09.11.2026 (1).pdf"
        dbx = FakeDropboxArvore({
            f"/scans/{nome}": b"dvla",
            f"/TESTE - Clientes/Accurate UK/ARS Car Direct Ltd/UK - Limited Company/YE 31 03 2027/{nome}": b"dvla",
        })
        limpar(dbx, self.PASTAS, "/scans", {})
        self.assertEqual(dbx.arquivos, {f"/scans/{nome}": b"dvla"})
        self.assertEqual(dbx.apagados, ["/TESTE - Clientes"])

    def test_limpa_so_a_pasta_indicada(self):
        from app.limpar import limpar
        dbx = FakeDropboxArvore({
            "/scans/DOC041126.pdf": b"doc",
            "/TESTE - Docflow/Revisar/[11112222] DOC041126.pdf": b"doc",
            "/TESTE - Docflow/Controle/Controle.xlsx": b"x",
            "/TESTE - Clientes/Accurate UK/ARS Car Direct Ltd/UK - Limited Company/YE 31 03 2027/a.pdf": b"ars",
        })
        limpar(dbx, ["/TESTE - Docflow"], "/Scans", {"11112222": "/scans/DOC041126.pdf"})
        self.assertEqual(dbx.apagados, ["/TESTE - Docflow"])
        self.assertEqual(dbx.arquivos["/scans/DOC041126.pdf"], b"doc")
        self.assertNotIn("/scans/DOC041126_2.pdf", dbx.arquivos)
        self.assertIn("/TESTE - Clientes/Accurate UK/ARS Car Direct Ltd/UK - Limited Company/YE 31 03 2027/a.pdf",
                      dbx.arquivos)

    def test_recusa_pastas_que_nao_sao_de_teste(self):
        from app.limpar import limpar
        dbx = FakeDropboxArvore({"/Clientes/a.pdf": b"z"})
        with self.assertRaises(SystemExit):
            limpar(dbx, ["/Clientes", "/TESTE - Docflow/Erros"], "/Scans", {})
        self.assertEqual(dbx.arquivos, {"/Clientes/a.pdf": b"z"})

    def test_nao_apaga_se_um_arquivo_nao_chegou(self):
        from app.limpar import limpar
        dbx = FakeDropboxArvore({"/TESTE - Docflow/Erros/[bbbb2222] a.pdf": b"a"})
        dbx.existe = lambda c: False
        rel = limpar(dbx, self.PASTAS, "/Scans", {})
        self.assertEqual(dbx.apagados, [])
        self.assertTrue(any(l.startswith("ATENÇÃO") for l in rel))


class DropboxComPastas(FakeDropboxArvore):
    """Lista pastas a partir de pastas vazias conhecidas + caminhos dos arquivos."""

    def __init__(self, arquivos, pastas=()):
        super().__init__(arquivos)
        self.vazias = set(pastas)

    def _todas(self):
        todas = set(self.vazias)
        for c in list(self.arquivos) + list(self.vazias):
            partes = c.strip("/").split("/")
            for i in range(1, len(partes)):
                todas.add("/" + "/".join(partes[:i]))
        return todas

    def listar_pastas(self, pasta):
        p = pasta.rstrip("/")
        return sorted({c[len(p) + 1:].split("/")[0] for c in self._todas() if c.startswith(p + "/")})

    def existe(self, c):
        return c in self.arquivos or c in self._todas()

    def apagar(self, c):
        super().apagar(c)
        self.vazias = {v for v in self.vazias if not (v == c or v.startswith(c + "/"))}


CLI = f"{NOVA}/AN1000 - Adalberto Neto/AN1000BL-Bizisc Ltd"
PASTAS_CLIENTE = [f"{CLI}/1-!Permanent Data", f"{CLI}/10-Year End", f"{CLI}/11-Other", f"{NOVA}/Accurate UK"]


class TestDestinoFixo(unittest.TestCase):
    def setUp(self):
        self.reg = Registro(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.ctx = Contexto(montar_catalogo(RAIZ, listar_pastas, []), servmod.carregar(None))

    def cfg(self, destino="AN1000/AN1000BL/11"):
        class C(FakeCfg):
            copiar = True
            destino_fixo = destino
        return C

    def test_encontra_as_pastas_pelo_codigo(self):
        from app.destino_codigo import resolver
        dbx = DropboxComPastas({}, PASTAS_CLIENTE + [f"{NOVA}/AN1000/AN1000BL/11"])
        self.assertEqual(resolver(dbx.listar_pastas, NOVA, "AN1000/AN1000BL/11"), (f"{CLI}/11-Other", None))
        self.assertEqual(resolver(dbx.listar_pastas, NOVA, "AN1000/AN1000BL/1"), (f"{CLI}/1-!Permanent Data", None))
        caminho, motivo = resolver(dbx.listar_pastas, NOVA, "AN2000/X/1")
        self.assertIsNone(caminho)
        self.assertIn("AN2000", motivo)

    def test_copia_para_a_pasta_real_com_nome_original(self):
        dbx = DropboxComPastas({"/Scans/Scan 001.pdf": b"%PDF x"}, PASTAS_CLIENTE)
        arq = ArquivoRemoto("/Scans/Scan 001.pdf", "Scan 001.pdf", 6, 0, "h")
        r = processar_arquivo(arq, self.cfg(), dbx, FakeExtrator(resp()), self.reg, self.ctx)
        self.assertEqual(r["destino"], f"{CLI}/11-Other/Scan 001.pdf")
        self.assertIn("/Scans/Scan 001.pdf", dbx.arquivos)            # original continua (cópia)
        self.assertFalse(any(k.startswith(f"{NOVA}/AN1000/") for k in dbx.arquivos))  # não cria pasta literal

    def test_codigo_inexistente_vai_para_revisar(self):
        dbx = DropboxComPastas({"/Scans/b.pdf": b"%PDF y"}, PASTAS_CLIENTE)
        arq = ArquivoRemoto("/Scans/b.pdf", "b.pdf", 6, 0, "h")
        r = processar_arquivo(arq, self.cfg("AN9999/X/11"), dbx, FakeExtrator(resp()), self.reg, self.ctx)
        self.assertTrue(r["destino"].startswith("/Docflow/Revisar/"))
        self.assertEqual(r["status"], "PENDENTE")
        self.assertIn("AN9999", r["motivo"])

    def test_se_a_ia_falhar_o_arquivo_vai_mesmo_assim(self):
        class Quebra:
            def extrair(self, *a):
                raise RuntimeError("400")
        dbx = DropboxComPastas({"/Scans/b.pdf": b"%PDF y"}, PASTAS_CLIENTE)
        arq = ArquivoRemoto("/Scans/b.pdf", "b.pdf", 6, 0, "h")
        r = processar_arquivo(arq, self.cfg(), dbx, Quebra(), self.reg, self.ctx)
        self.assertEqual(r["destino"], f"{CLI}/11-Other/b.pdf")
        self.assertIn("não conseguiu ler", r["motivo"])

    def test_corrige_as_pastas_criadas_por_engano(self):
        from app.destino_codigo import corrigir_pastas_literais
        base = "/TESTE - Clientes"
        cli = f"{base}/AN1000 - Adalberto Neto/AN1000BL-Bizisc Ltd"
        a1 = "DOC131126-13112026165715.pdf"
        a2 = "DOC131126-13112026165915.pdf"
        dbx = DropboxComPastas({f"{base}/AN1000/AN1000BL/11/{a1}": b"1",
                                f"{base}/AN1000/AN1000BL/11/{a2}": b"2",
                                f"/scans/{a1}": b"1", f"/scans/{a2}": b"2"},
                               [f"{cli}/1-!Permanent Data", f"{cli}/11-Other", f"{base}/Accurate UK"])
        corrigir_pastas_literais(dbx, base, "AN1000/AN1000BL/11")
        self.assertEqual(dbx.arquivos[f"{cli}/11-Other/{a1}"], b"1")
        self.assertEqual(dbx.arquivos[f"{cli}/11-Other/{a2}"], b"2")
        self.assertEqual(dbx.apagados, [f"{base}/AN1000"])
        self.assertIn(f"/scans/{a1}", dbx.arquivos)
        self.assertNotIn("AN1000", dbx.listar_pastas(base))
        # roda de novo sem fazer nada
        corrigir_pastas_literais(dbx, base, "AN1000/AN1000BL/11")
        self.assertEqual(dbx.apagados, [f"{base}/AN1000"])

    def test_correcao_so_age_em_pasta_de_teste(self):
        from app.destino_codigo import corrigir_pastas_literais
        dbx = DropboxComPastas({"/Clientes/AN1000/AN1000BL/11/a.pdf": b"a"},
                               ["/Clientes/AN1000 - X/AN1000BL-Y/11-Other"])
        self.assertEqual(corrigir_pastas_literais(dbx, "/Clientes", "AN1000/AN1000BL/11"), [])
        self.assertEqual(dbx.apagados, [])


class TestModoCopia(unittest.TestCase):
    def test_copia_e_deixa_o_original(self):
        class CfgCopia(FakeCfg):
            copiar = True
        reg = Registro(os.path.join(tempfile.mkdtemp(), "t.db"))
        ctx = Contexto(montar_catalogo(RAIZ, listar_pastas, []), servmod.carregar(None))
        dbx = FakeDropboxArvore({"/Scans/scan1.pdf": b"%PDF um"})
        arq = ArquivoRemoto("/Scans/scan1.pdf", "scan1.pdf", 7, 0, "h")
        r = processar_arquivo(arq, CfgCopia, dbx, FakeExtrator(resp()), reg, ctx)
        self.assertEqual(r["status"], "OK")
        self.assertIn("/Scans/scan1.pdf", dbx.arquivos)
        copia = [k for k in dbx.arquivos if k.startswith(NOVA + "/Accurate UK/")]
        self.assertEqual(len(copia), 1, dbx.arquivos)
        self.assertIn("/UK - VAT/scan1.pdf", copia[0])
        # na próxima rodada o mesmo arquivo é só pulado (não vira DUPLICADO)
        self.assertIsNone(processar_arquivo(arq, CfgCopia, dbx, FakeExtrator(resp()), reg, ctx))



class TestComandos(unittest.TestCase):
    def test_interpretar(self):
        from app.comandos import interpretar
        casos = {
            "5715 > AN1000 > AN1000BL > 11": (["5715"], ["AN1000", "AN1000BL", "11"]),
            "5715 AN1000 AN1000BL 11": (["5715"], ["AN1000", "AN1000BL", "11"]),
            "move 5715 to AN1000 / AN1000BL / 11": (["5715"], ["AN1000", "AN1000BL", "11"]),
            "move 5715 5716, 5720 to AN1000 AN1000BL 11": (["5715", "5716", "5720"], ["AN1000", "AN1000BL", "11"]),
            "5715 to Bizisc Ltd letters": (["5715"], ["Bizisc Ltd letters"]),
            "send scan 5715 into the folder Bizisc / Letters": (["5715"], ["Bizisc", "Letters"]),
            "to AN1000 / AN1000BL / 11": ([], ["AN1000", "AN1000BL", "11"]),
            "AN1000 > AN1000BL > 11": ([], ["AN1000", "AN1000BL", "11"]),
        }
        for texto, (nums, segs) in casos.items():
            c = interpretar(texto)
            self.assertEqual((c.numeros, c.segmentos), (nums, segs), texto)
        self.assertTrue(interpretar("move all to Bizisc / Other").todos)
        self.assertIsNone(interpretar("5715"))
        self.assertIsNone(interpretar(""))

    def _scans(self, *nomes):
        return [ArquivoRemoto(f"/Scans/{n}", n, 1, 0, "h") for n in nomes]

    def test_escolher_scans(self):
        from app.comandos import escolher_scans, interpretar
        scans = self._scans("DOC-165715.pdf", "DOC-170615.pdf", "DOC-171205.pdf")
        e = escolher_scans(interpretar("5715 1205 to X"), scans, [])
        self.assertEqual([a.nome for a in e.arquivos], ["DOC-165715.pdf", "DOC-171205.pdf"])
        e = escolher_scans(interpretar("15 to X"), scans, [])
        self.assertFalse(e.ok)
        self.assertEqual((e.numero, len(e.opcoes)), ("15", 2))
        self.assertFalse(escolher_scans(interpretar("9999 to X"), scans, []).ok)
        self.assertEqual(len(escolher_scans(interpretar("all to X"), scans, []).arquivos), 3)
        e = escolher_scans(interpretar("to X"), scans, ["/Scans/DOC-170615.pdf", "/Scans/sumiu.pdf"])
        self.assertEqual([a.nome for a in e.arquivos], ["DOC-170615.pdf"])
        self.assertFalse(escolher_scans(interpretar("to X"), scans, []).ok)

    def _indice(self):
        T, M = "/TESTE - Clientes", "/!Accurate"
        caminhos = [
            (T, ["AN1000 - Adalberto Neto"]), (T, ["AN1000 - Adalberto Neto", "AN1000BL-Bizisc Ltd"]),
            (T, ["AN1000 - Adalberto Neto", "AN1000BL-Bizisc Ltd", "6-Letters"]),
            (T, ["AN1000 - Adalberto Neto", "AN1000BL-Bizisc Ltd", "11-Other"]),
            (T, ["AN1000 - Adalberto Neto", "AN1000BL-Bizisc Ltd", "11-Other", "11-2024"]),
            (T, ["AN1000"]), (T, ["AN1000", "AN1000BL"]), (T, ["AN1000", "AN1000BL", "11"]),
            (T, ["AN1020 - Kingsway Cafe Ltd"]), (T, ["AN1020 - Kingsway Cafe Ltd", "11-Other"]),
            (M, ["Client Data", "VAT", "Bizisc Ltd"]),
        ]
        return [(r + "/" + "/".join(p), 0 if r == T else 1, p) for r, p in caminhos]

    def test_resolver_destino(self):
        from app.comandos import resolver_destino
        idx = self._indice()
        CLI = "/TESTE - Clientes/AN1000 - Adalberto Neto/AN1000BL-Bizisc Ltd"
        self.assertEqual(resolver_destino(["AN1000", "AN1000BL", "11"], idx).caminho, f"{CLI}/11-Other")
        self.assertEqual(resolver_destino(["Bizisc", "Letters"], idx).caminho, f"{CLI}/6-Letters")
        self.assertEqual(resolver_destino(["Bizisc Ltd letters"], idx).caminho, f"{CLI}/6-Letters")
        self.assertEqual(resolver_destino(["Kingsway", "11"], idx).caminho,
                         "/TESTE - Clientes/AN1020 - Kingsway Cafe Ltd/11-Other")
        d = resolver_destino(["11"], idx)            # many "11" folders: ask, never guess
        self.assertFalse(d.ok)
        self.assertGreater(len(d.opcoes), 1)
        # same company in the codes folder and in the office folder: the codes folder comes first
        self.assertEqual(resolver_destino(["Bizisc Ltd"], idx).caminho, CLI)
        d = resolver_destino(["Kingsway"], idx[:-1] + [("/!Accurate/Kingsway Cafe Ltd", 0, ["Kingsway Cafe Ltd"])])
        self.assertFalse(d.ok)                       # two equally good folders in the same place: ask
        self.assertEqual(len(d.opcoes), 2)
        self.assertFalse(resolver_destino(["Nobody Ltd"], idx).ok)



class TestCaminhoColado(unittest.TestCase):
    """Paths pasted from Windows File Explorer or typed as full Dropbox paths."""
    M = "/!Accurate Complete Accounting Ltd - data files"
    ARVORE = {M: ["Client Data", "Office Data"], M + "/Client Data": ["AV1000- Aveiro, Vanusa de", "AN1000 - Adalberto Neto"],
              M + "/Client Data/AV1000- Aveiro, Vanusa de": ["Test", "11-Other"], M + "/Client Data/AV1000- Aveiro, Vanusa de/Test": []}

    def listar(self, p):
        return self.ARVORE.get(p, [])

    def test_caminho_do_windows(self):
        from app.comandos import interpretar, resolver
        raizes = ["/TESTE - Clientes", self.M]
        win = r"C:\Users\vavei\Dropbox\!Accurate Complete Accounting Ltd - data files\Client Data\AV1000- Aveiro, Vanusa de\Test"
        for texto in (win, "2258 " + win, "move 2258 to " + win, win + "\\",
                      "move 2258 to /!Accurate Complete Accounting Ltd - data files/Client Data/AV1000- Aveiro, Vanusa de/test"):
            c = interpretar(texto)
            self.assertTrue(c.caminho_completo, texto)
            d = resolver(c, [], raizes, self.listar)
            self.assertEqual(d.caminho, self.M + "/Client Data/AV1000- Aveiro, Vanusa de/Test", texto)
        self.assertEqual(interpretar("2258 " + win).numeros, ["2258"])
        d = resolver(interpretar(win.replace("Test", "Tset")), [], raizes, self.listar)
        self.assertFalse(d.ok)
        self.assertIn("Tset", d.mensagem)
        self.assertIn(self.M + "/Client Data/AV1000- Aveiro, Vanusa de/Test", d.opcoes)
        d = resolver(interpretar(r"C:\Users\vavei\Dropbox\Personal\Fotos"), [], raizes, self.listar)
        self.assertFalse(d.ok)
        self.assertIn("outside", d.mensagem)

    def test_pasta_nova_fora_do_mapa(self):
        from app.comandos import interpretar, resolver
        d = resolver(interpretar("move 2258 to Client Data / AV1000 / Test"), [], ["/TESTE - Clientes", self.M], self.listar)
        self.assertEqual(d.caminho, self.M + "/Client Data/AV1000- Aveiro, Vanusa de/Test")


class TestMapaLento(unittest.TestCase):
    def test_le_por_partes_quando_o_dropbox_demora(self):
        import requests
        from app.dropbox_client import DropboxClient
        arvore = {"/R": ["A", "B"], "/R/A": ["x"], "/R/B": [], "/R/A/x": []}
        c = DropboxClient.__new__(DropboxClient)
        def de_uma_vez(p):
            if p == "/R":
                raise requests.exceptions.ReadTimeout()
            return [f"{p}/{n}" for n in arvore[p]]
        c._pastas_de_uma_vez, c.listar_pastas = de_uma_vez, lambda p: arvore[p]
        self.assertEqual(c.listar_pastas_recursivo("/R"), ["/R/A", "/R/A/x", "/R/B"])
        vezes = []
        def cai_duas():
            vezes.append(1)
            if len(vezes) < 3:
                raise requests.exceptions.ConnectionError()
            return "ok"
        self.assertEqual(c._insistir(cai_duas, espera=0), "ok")

    def test_pastas_recentes(self):
        r = Registro(os.path.join(tempfile.mkdtemp(), "t.db"))
        for i, (m, f) in enumerate([("app: x", "/R/A/1.pdf"), ("app (Ana): x", "/R/B/2.pdf"), ("app: x", "/R/A/3.pdf"), ("IA", "/R/C/4.pdf")]):
            r.inserir(status="OK", motivo=m, caminho_final=f, hash_arquivo=str(i))
        self.assertEqual(r.pastas_recentes(), ["/R/A", "/R/B"])


class TestLogin(unittest.TestCase):
    def test_contas_sessoes_google(self):
        from app.auth import Contas, Google, Sessoes, Tentativas
        d = tempfile.mkdtemp()
        c = Contas(d)
        self.assertTrue(c.vazio())
        c.salvar("Scanner", "Scanner", "senha-antiga", admin=True, conferir_senha=False)
        self.assertEqual(c.entrar("scanner", "senha-antiga"), "scanner")
        self.assertIsNone(c.entrar("scanner", "errada"))
        self.assertNotIn("senha-antiga", open(os.path.join(d, "usuarios.json")).read())
        for ruim in ("curta1", "somenteletras", "1234567890"):
            with self.assertRaises(ValueError):
                c.cadastrar("maria@x.com", "Maria", ruim)
        # a request never gets in, nor changes an existing account, until an admin approves it
        c.cadastrar("Maria@X.com", "Maria", "senha1234")
        self.assertEqual(c.status(c.get("maria@x.com")), "pendente")
        self.assertIsNone(c.ativo("maria@x.com"))
        c.cadastrar("maria@x.com", "Outra", "outra1234")
        self.assertIsNone(c.entrar("maria@x.com", "outra1234"))
        # Google confirms the real owner: a password typed by someone else is dropped
        self.assertEqual(c.google("maria@x.com"), "pendente")
        self.assertIsNone(c.entrar("maria@x.com", "senha1234"))
        c.mudar_status("maria@x.com", "ativo")
        self.assertEqual(c.google("maria@x.com"), "ativo")
        self.assertFalse(c.ativo("maria@x.com")["admin"])
        self.assertEqual(c.google("estranho@gmail.com", "E"), "pendente")
        for acao in (lambda: c.remover("scanner"), lambda: c.mudar_status("scanner", "bloqueado"),
                     lambda: c.salvar("scanner", admin=False), lambda: c.salvar("semarroba", "X")):
            with self.assertRaises(ValueError):
                acao()
        self.assertTrue(c.ativo("scanner")["admin"])
        c.mudar_status("maria@x.com", "bloqueado")
        self.assertEqual(c.google("maria@x.com"), "bloqueado")
        # the owner becomes admin only when Google confirms the e-mail, and nobody else can change that
        import hashlib
        c = Contas(d, hashlib.sha256(b"dona@x.com").hexdigest())
        c.cadastrar("dona@x.com", "Impostor", "senha1234")
        self.assertIsNone(c.ativo("dona@x.com"))
        self.assertEqual(c.google("Dona@X.com", "Dona"), "ativo")
        self.assertTrue(c.ativo("dona@x.com")["admin"])
        self.assertIsNone(c.entrar("dona@x.com", "senha1234"))
        for acao in (lambda: c.remover("dona@x.com"), lambda: c.mudar_status("dona@x.com", "bloqueado"),
                     lambda: c.salvar("dona@x.com", senha="invadi123", quem="scanner")):
            with self.assertRaises(ValueError):
                acao()
        self.assertTrue(c.ativo("dona@x.com")["dono"])
        s = Sessoes(d)
        tok, tok2 = s.criar("scanner"), s.criar("scanner")
        self.assertEqual(s.ler(tok), "scanner")
        self.assertNotIn(tok, open(os.path.join(d, "sessoes.json")).read())
        s.sair(tok)
        self.assertIsNone(s.ler(tok)); self.assertEqual(s.ler(tok2), "scanner")
        s.derrubar("scanner")
        self.assertIsNone(s.ler(tok2)); self.assertIsNone(s.ler("lixo")); self.assertIsNone(s.ler(s.criar("x", horas=-1)))
        t = Tentativas(limite=2)
        t.errou("1"); self.assertFalse(t.bloqueado("1")); t.errou("1"); self.assertTrue(t.bloqueado("1"))
        g = Google(d)
        self.assertFalse(g.ligado())
        with self.assertRaises(ValueError):
            g.salvar("abc", "s")
        g.salvar("123-abc.apps.googleusercontent.com", "segredo")
        self.assertTrue(g.ligado())
        g.salvar("123-abc.apps.googleusercontent.com", None)     # empty secret keeps the saved one
        self.assertTrue(g.ligado())
        self.assertIn("redirect_uri=https%3A%2F%2Fdocflow.example%2Fauth%2Fgoogle%2Fcallback",
                      g.url_login("https://docflow.example/auth/google/callback", "st"))


class TestMapa(unittest.TestCase):
    def test_mapa(self):
        from app.mapa import codigo_de, montar, planilha
        R = "/!Accurate"
        class D:
            def listar_pastas(self, p):
                return {"/!Accurate": ["Client Data", "Office Data", "ZZBackups"]}.get(p, [])
            def listar_pastas_recursivo(self, p):
                return {"/!Accurate/Client Data": [
                    "/!Accurate/Client Data/AN1000 - Adalberto Neto",
                    "/!Accurate/Client Data/AN1000 - Adalberto Neto/AN1000BL-Bizisc Ltd",
                    "/!Accurate/Client Data/AN1000 - Adalberto Neto/AN1000BL-Bizisc Ltd/11-Other",
                    "/!Accurate/Client Data/AN1000 - Adalberto Neto/AN1000BL-Bizisc Ltd/11-Other/a/b/c"],
                    "/!Accurate/ZZBackups": ["/!Accurate/ZZBackups/x"]}.get(p, [])
        linhas = montar(D(), R, 4, ["ZZBackups"])
        caminhos = [l["caminho"] for l in linhas]
        self.assertIn("Client Data/AN1000 - Adalberto Neto/AN1000BL-Bizisc Ltd/11-Other", caminhos)
        self.assertIn("Office Data", caminhos)
        self.assertFalse(any("ZZBackups" in c for c in caminhos))
        self.assertFalse(any(c.endswith("/a/b/c") for c in caminhos))   # passou da profundidade
        self.assertEqual([codigo_de(n) for n in ("AN1000 - Adalberto Neto", "AN1000BL-Bizisc Ltd", "11-Other",
                                                  "Client Data", "UK - VAT")], ["AN1000", "AN1000BL", "11", "", ""])
        self.assertTrue(planilha(linhas, R).startswith(b"PK"))


if __name__ == "__main__":
    unittest.main()
