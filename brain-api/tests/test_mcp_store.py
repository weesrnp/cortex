import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import frontmatter
import pytest
import yaml
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import Implementation

from src import mcp_server
from src.parser import VaultParser

_REAL_AUTO_LINKS = mcp_server._with_auto_links  # antes do fixture autouse trocar o atributo


@pytest.fixture(autouse=True)
def sem_auto_linker(monkeypatch):
    """Testes de gravação não dependem de Ollama/banco; o auto-linker tem teste próprio abaixo."""
    async def identidade(title, content, rel_path):
        return content, 0
    monkeypatch.setattr(mcp_server, "_with_auto_links", identidade)


def test_brain_store_writes_inside_vault(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    inicio = datetime.now(timezone.utc)
    msg = asyncio.run(mcp_server.brain_store("Nota/Teste", "conteúdo", folder="00_Inbox"))
    nota = frontmatter.load(tmp_path / "00_Inbox" / "Nota-Teste.md")
    assert nota.content == "conteúdo"
    assert nota["generated"]["by"] == f"cortex-mcp/{mcp_server.__version__}"
    instante = datetime.fromisoformat(nota["generated"]["at"])
    assert instante.utcoffset() == timedelta(0) and inicio <= instante <= datetime.now(timezone.utc)
    assert "sucesso" in msg


def test_autoria_da_sessao_mcp_em_nota_e_decisao(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    nome = 'editor: "São Paulo"'

    async def gravar():
        cliente = Implementation(name=nome, version="2.1")
        async with create_connected_server_and_client_session(mcp_server.mcp, client_info=cliente) as sessao:
            for ferramenta, argumentos in (
                ("brain_store", {"title": "Nota", "content": "roteiro de leitura"}),
                ("brain_record_decision", {"topic": "Revisão", "decision": "reler", "rejected": "adiar",
                                           "rationale": "prazo curto"}),
            ):
                resposta = await sessao.call_tool(ferramenta, argumentos)
                assert not resposta.isError and "sucesso" in resposta.content[0].text

    asyncio.run(gravar())
    arquivos = list(tmp_path.rglob("*.md"))
    assert len(arquivos) == 2
    for arquivo in arquivos:
        assert frontmatter.load(arquivo)["generated"]["by"] == f"{nome}/2.1"


@pytest.mark.parametrize("quebra", ["\n", "\r\n"])
def test_autoria_preserva_bytes_do_frontmatter_e_do_corpo(tmp_path, monkeypatch, quebra):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    campos = ("# comentário em português\ntags: [um, dois]  # ordem do autor\n"
              "x-editor: &padrao\n  texto: |-\n    generated: literal\ncopia: *padrao\n")
    corpo = "\n  # Título\n\n---\nTexto com [[ligação]] e espaços finais.  \n\n"
    entrada = ("\ufeff---  \n" + campos + "--- \n" + corpo).replace("\n", quebra)
    asyncio.run(mcp_server.brain_store("Nota", entrada))
    arquivo = (tmp_path / "00_Inbox/Nota.md").read_bytes()
    inicio, cabecalho, fim = arquivo.decode().split("---", 2)
    # O guarda_vault exige que o YAML carregue como dicionário.
    dados = yaml.safe_load(cabecalho)
    assert dados["copia"] == {"texto": "generated: literal"}
    assert isinstance(dados["generated"], dict)
    assert inicio == "\ufeff" and cabecalho.startswith(("  \n" + campos).replace("\n", quebra))
    assert fim.encode() == (" \n" + corpo).replace("\n", quebra).encode()
    assert "nada mudou" in asyncio.run(mcp_server.brain_store("Nota", entrada))
    assert arquivo == (tmp_path / "00_Inbox/Nota.md").read_bytes()


@pytest.mark.parametrize("cabecalho", [
    "verified:\n  - by: human:x\n    at: '2026-01-01T00:00:00Z'\ntags: [equipe]",
    "{tags: [equipe], verified: [{by: 'human:x', at: '2026-01-01T00:00:00Z'}]}",
    "{verified: [{by: 'human:x', at: '2026-01-01T00:00:00Z'}], tags: [equipe]}",
    "<<: {verified: [{by: 'human:x', at: '2026-01-01T00:00:00Z'}], tags: [equipe]}",
])
def test_brain_store_descarta_verified_do_texto(tmp_path, monkeypatch, cabecalho):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    entrada = f"---\n{cabecalho}\n---\nTexto da equipe."
    for resultado in ("sucesso", "nada mudou"):
        msg = asyncio.run(mcp_server.brain_store("Nota", entrada))
        assert resultado in msg and "brain_revisar" in msg and "revisão humana" in msg
        nota = frontmatter.load(tmp_path / "00_Inbox/Nota.md")
        assert set(nota.metadata) == {"tags", "generated"}
        assert nota["tags"] == ["equipe"] and nota.content == "Texto da equipe."


@pytest.mark.parametrize("metadados", ["", "---\r\ntags: [nova]\r\nverified: []\r\n---\r\n"])
def test_reescrita_preserva_revisao_e_extensoes_do_disco(tmp_path, monkeypatch, metadados):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    pasta = tmp_path / "00_Inbox"
    pasta.mkdir()
    arquivo = pasta / "Nota.md"
    revisao = "verified:\r\n  - by: 'human:ana'\r\n    at: '2025-08-02T12:00:00Z'\r\n"
    extensao = "x-equipe: [sul, norte]   # manter ordem e comentário\r\n"
    antes = ("---\r\n" + extensao + "generated:\r\n  by: editor/1\r\n"
             "  at: '2025-08-01T12:00:00Z'\r\n" + revisao + "---\r\nTexto anterior. ").encode()
    arquivo.write_bytes(antes)
    corpo = "Texto novo.  \r\n\r\n"
    msg = asyncio.run(mcp_server.brain_store("Nota", metadados + corpo))
    assert "Versão anterior guardada" in msg
    depois = arquivo.read_bytes()
    dados = frontmatter.loads(depois.decode()).metadata
    assert dados["verified"] == [{"by": "human:ana", "at": "2025-08-02T12:00:00Z"}]
    assert dados["generated"]["by"] == f"cortex-mcp/{mcp_server.__version__}"
    assert datetime.fromisoformat(dados["generated"]["at"]) > datetime.fromisoformat(dados["verified"][0]["at"])
    assert extensao.encode() in depois and revisao.encode() in depois and depois.endswith(corpo.encode())
    if metadados:
        assert dados["tags"] == ["nova"]
    [versao] = (tmp_path / ".cortex_historico/00_Inbox/Nota.md").glob("*.md")
    assert versao.read_bytes() == antes
    assert "nada mudou" in asyncio.run(mcp_server.brain_store("Nota", metadados + corpo))
    assert arquivo.read_bytes() == depois


def test_generated_em_fluxo_e_regravacao_so_de_metadados(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    entrada = ("---\n{tags: [sul], generated: {by: outro/1, at: ontem, x-lote: 7}}  # lote\n"
               "---\nTexto do lote.  ")
    asyncio.run(mcp_server.brain_store("Lote", entrada))
    alvo = tmp_path / "00_Inbox/Lote.md"
    bruto = alvo.read_bytes()
    gerado = frontmatter.loads(bruto.decode())["generated"]
    assert gerado["by"] == f"cortex-mcp/{mcp_server.__version__}" and gerado["x-lote"] == 7
    assert b"{tags: [sul], generated:" in bruto and b"}  # lote\n---\n" in bruto
    asyncio.run(mcp_server.brain_store("Lote", entrada.replace("[sul]", "[norte]")))
    assert alvo.read_bytes() == bruto.replace(b"[sul]", b"[norte]")


@pytest.mark.parametrize("cabecalho", ["[lista]", "tags: [incompleta"])
def test_erro_no_yaml_preserva_arquivo_e_historico(tmp_path, monkeypatch, cabecalho):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    asyncio.run(mcp_server.brain_store("Nota", "Texto da equipe."))
    alvo = tmp_path / "00_Inbox/Nota.md"
    antes = alvo.read_bytes()
    msg = asyncio.run(mcp_server.brain_store("Nota", f"---\n{cabecalho}\n---\nTentativa de alteração"))
    assert msg.startswith("Erro: nada gravado") and alvo.read_bytes() == antes
    assert not (tmp_path / ".cortex_historico").exists()


def test_brain_store_blocks_path_traversal(tmp_path: Path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(vault))
    for bad in ("../fora", "../../etc", str(tmp_path)):
        msg = asyncio.run(mcp_server.brain_store("x", "y", folder=bad))
        assert msg.startswith("Erro"), bad
    assert not list(tmp_path.glob("**/x.md"))


def test_brain_record_decision_grava_adr(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    msg = asyncio.run(mcp_server.brain_record_decision(
        topic="Embeddings: qwen3 vs bge-m3?",
        decision="qwen3-embedding:4b cortado em 1024d",
        rejected="bge-m3: abaixo no MTEB multilíngue",
        rationale="nomic fraco em português",
    ))
    assert "sucesso" in msg
    [adr] = (tmp_path / "00_Agent_Decisions").glob("*.md")
    assert ":" not in adr.name and "?" not in adr.name        # nome válido no Windows/OneDrive
    texto = adr.read_text(encoding="utf-8")
    assert texto.startswith("---\ntipo: adr-agente")
    for secao in ("## Contexto e Problema", "## Decisão Adotada", "## Abordagens Descartadas"):
        assert secao in texto
    assert "bge-m3: abaixo" in texto


def test_brain_store_recusa_titulo_vazio(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    assert asyncio.run(mcp_server.brain_store("  ..  ", "x")).startswith("Erro")


def test_brain_store_recusa_vazio_e_lixo_repetido(tmp_path: Path, monkeypatch):
    """Porta de qualidade (A4 do ai-memory), calibrada nas notas do vault: só barra lixo, nada é gravado."""
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    for lixo in ("", "  \n\t ", "---\nfonte: x\n---\n", "=" * 80, "erro erro erro " * 40, "ok " * 25):
        msg = asyncio.run(mcp_server.brain_store("Lixo", lixo))
        assert msg.startswith("Erro: nada gravado"), (lixo[:20], msg)
    assert not (tmp_path / "00_Inbox").exists()
    for bom in ("C2: 4 doses", "linha velha", "| a | b |\n|---|---|\n| sim | não |",
                "A equipe comercial (código 1234560) atende o interior; o contrato 0000123456 cobre 4 regiões.",
                # notas só de dados (revisão de 2026-10-07): tabela 0/1, calendário, matriz Sim/Não, CPF mascarado
                "| a | b | c |\n|---|---|---|\n" + "| 0 | 1 | 0 |\n" * 40,
                "| mês | dose |\n|---|---|\n" + "| jan | ✔ |\n| fev | — |\n" * 30,
                "| Loja | Sim | Não |\n|---|---|---|\n" + "| Central | Sim | Não |\n" * 7,
                "```sql\nSELECT 1;\n```\n" + "```\n" + "a" * 500 + "\n```",
                "\n".join(f"- 0{i}6.***.***-7{i}" for i in range(10))):
        assert mcp_server.texto_ruim(bom) is None, bom


class _FakeConn:
    def __init__(self, rows, calls):
        self.rows, self.calls = rows, calls
    async def __aenter__(self):
        return self
    async def __aexit__(self, *a):
        return False
    async def execute(self, sql, params):
        self.calls.append(params)
        rows = self.rows
        class Cur:
            async def fetchall(self_inner):
                return rows
        return Cur()


def test_auto_linker_filtra_limiar_links_existentes_e_refaz_secao(monkeypatch):
    real = _REAL_AUTO_LINKS
    calls = []
    rows = [("Nota_Ja_Linkada", 0.95), ("Nota_A", 0.91), ("Nota_B", 0.80), ("Nota_C", 0.74), ("Nota_Fraca", 0.69)]

    class FakeDB:
        class pool:
            @staticmethod
            def connection():
                return _FakeConn(rows, calls)

    class FakeEmbed:
        async def get_document_embeddings(self, texts):
            assert texts[0].startswith("Titulo\n")
            return [[0.0] * 1024]

    monkeypatch.setattr(mcp_server, "db", FakeDB)
    monkeypatch.setattr(mcp_server, "embed_client", FakeEmbed())
    monkeypatch.setattr(mcp_server.settings, "auto_link_threshold", 0.70)
    monkeypatch.setattr(mcp_server.settings, "auto_link_max", 3)

    antigo = ("Texto com [[pasta/Nota_Ja_Linkada#Seção|apelido]].\n\n---\n"
              "## Conexões Sugeridas (Auto-Linker)\n- [[Velha]] (Similaridade: 99%)\n")
    novo, n = asyncio.run(real("Titulo", antigo, "00_Inbox/Titulo.md"))

    assert n == 3
    assert "[[Velha]]" not in novo                                   # seção antiga refeita, não duplicada
    assert novo.count("## Conexões Sugeridas (Auto-Linker)") == 1
    assert "- [[Nota_A]] (Similaridade: 91%)" in novo
    assert "[[Nota_C]]" in novo and "Nota_Fraca" not in novo         # limiar 0,70
    assert novo.count("Nota_Ja_Linkada") == 1                        # não repete link que o texto já tem
    assert calls[0][1] == "00_Inbox/Titulo.md"                       # exclui a própria nota

    original = "Texto sem normalizar espaços.  \r\n\r\n"
    com_conexoes, n = asyncio.run(real("Titulo", original, "Titulo.md"))
    assert n == 3 and com_conexoes.startswith(original)
    assert asyncio.run(real("Titulo", com_conexoes, "Titulo.md")) == (com_conexoes, n)
    rows.clear()
    assert asyncio.run(real("Titulo", com_conexoes, "Titulo.md")) == (original, 0)


def test_auto_linker_falhando_nao_impede_gravacao(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    async def quebra(*a):
        raise RuntimeError("ollama fora do ar")
    monkeypatch.setattr(mcp_server, "_with_auto_links", quebra)
    msg = asyncio.run(mcp_server.brain_store("Nota", "conteúdo"))
    assert "sucesso" in msg
    assert frontmatter.load(tmp_path / "00_Inbox" / "Nota.md").content == "conteúdo"


def test_sobrescrever_guarda_versao_anterior_e_historico_mostra_o_diff(tmp_path: Path, monkeypatch):
    """Ideia do AgentMemoryRepo/OpenMemory: memória com histórico. A versão velha vai para .cortex_historico/ (pasta
    com ponto: o indexador ignora); gravar o mesmo conteúdo não cria versão."""
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    asyncio.run(mcp_server.brain_store("Nota", "linha velha\n", folder="05_Pasta"))
    original = (tmp_path / "05_Pasta" / "Nota.md").read_bytes()
    assert "nada mudou" in asyncio.run(mcp_server.brain_store("Nota", "linha velha\n", folder="05_Pasta"))
    msg = asyncio.run(mcp_server.brain_store("Nota", "linha nova\n", folder="05_Pasta"))
    [versao] = (tmp_path / ".cortex_historico" / "05_Pasta" / "Nota.md").glob("*.md")
    assert versao.read_bytes() == original
    assert "Versão anterior guardada" in msg and ".cortex_historico/05_Pasta/Nota.md/" in msg

    monkeypatch.setattr(mcp_server, "db", _DBSoCursor)
    monkeypatch.setattr(mcp_server, "_find_notes", lambda cur, key: _lista([(1, "05_Pasta/Nota.md", "Nota")]))
    lista = asyncio.run(mcp_server.brain_historico("Nota"))
    assert versao.stem in lista and "1 versões anteriores" in lista
    diff = asyncio.run(mcp_server.brain_historico("Nota", versao=versao.stem))
    assert "-linha velha" in diff and "+linha nova" in diff


async def _lista(rows):
    return rows


class _DBSoCursor:
    """db.pool.connection() → conn.cursor(): só para chegar ao _find_notes (trocado no teste)."""
    class pool:
        @staticmethod
        def connection():
            class Conn:
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *a):
                    return False
                def cursor(self):
                    return self
            return Conn()


@pytest.fixture
def nota_para_revisar(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(mcp_server, "db", _DBSoCursor)
    caminho = "00_Inbox/Nota.md"
    monkeypatch.setattr(mcp_server, "_find_notes", lambda cur, titulo: _lista([(1, caminho, "Nota")]))
    alvo = tmp_path / caminho
    alvo.parent.mkdir()
    return alvo


@pytest.mark.parametrize("verified, anteriores", [
    ("", []),
    ("verified: legado\r\n", ["legado"]),
    ("verified: {by: 'process:cadastro', at: '2026-01-01'}\r\n", [{"by": "process:cadastro", "at": "2026-01-01"}]),
    ("verified:\r\n- by: 'human:bia'\r\n  at: '2026-01-02'\r\n", [{"by": "human:bia", "at": "2026-01-02"}]),
])
def test_revisar_acrescenta_evento_e_preserva_nota_e_historico(nota_para_revisar, tmp_path, verified, anteriores):
    cabecalho = "---\r\ngenerated: {by: editor/1, at: '2025-01-01T00:00:00Z'}  # autoria\r\n"
    extensao = "x-equipe: [sul, norte]  # ordem original\r\n"
    corpo = "\r\nTexto com acentuação.  \r\n\r\n"
    antes = (cabecalho + verified + extensao + "---\r\n" + corpo).encode()
    nota_para_revisar.write_bytes(antes)

    inicio = datetime.now(timezone.utc)
    msg = asyncio.run(mcp_server.brain_revisar("Nota", "  ana  "))
    fim = datetime.now(timezone.utc)
    assert "Revisão humana registrada" in msg
    depois = nota_para_revisar.read_bytes()
    assert depois.startswith(cabecalho.encode())
    assert extensao.encode() in depois
    assert depois.split(b"---\r\n", 2)[2] == corpo.encode()
    eventos = frontmatter.loads(depois.decode())["verified"]
    assert eventos[:-1] == anteriores
    assert eventos[-1]["by"] == "human:ana"
    instante = datetime.fromisoformat(eventos[-1]["at"])
    assert instante.utcoffset() == timedelta(0) and inicio <= instante <= fim
    [versao] = (tmp_path / ".cortex_historico/00_Inbox/Nota.md").glob("*.md")
    assert versao.read_bytes() == antes
    nota = VaultParser.parse_file(nota_para_revisar, tmp_path)
    assert nota.nivel_confianca == "human-reviewed" and nota.revisao_humana_em == instante


@pytest.mark.parametrize("revisor", ["", " \t ", "human:ana", " human:ana "])
def test_revisar_recusa_identificador_invalido(nota_para_revisar, tmp_path, revisor):
    nota_para_revisar.write_bytes(b"Texto original.")
    assert asyncio.run(mcp_server.brain_revisar("Nota", revisor)).startswith("Erro:")
    assert nota_para_revisar.read_bytes() == b"Texto original."
    assert not (tmp_path / ".cortex_historico").exists()


def test_revisar_nota_sem_frontmatter_preserva_corpo_e_nao_atribui_autoria(nota_para_revisar):
    corpo = b"\nTexto da equipe.  \n"
    nota_para_revisar.write_bytes(corpo)
    for pessoa in ("ana", "bia"):
        assert "Revisão humana registrada" in asyncio.run(mcp_server.brain_revisar("Nota", pessoa))
    inicio, cabecalho, depois = nota_para_revisar.read_bytes().split(b"---\n", 2)
    assert inicio == b"" and depois == corpo
    dados = yaml.safe_load(cabecalho)
    assert dados.keys() == {"verified"}
    assert [evento["by"] for evento in dados["verified"]] == ["human:ana", "human:bia"]


@pytest.mark.parametrize("candidatas", [[], [(1, "A/Nota.md", "Nota A"), (2, "B/Nota.md", "Nota B")]])
def test_revisar_localizacao_igual_ao_recall(tmp_path, monkeypatch, candidatas):
    async def procurar(cur, titulo):
        assert titulo == "Nota"
        return candidatas

    monkeypatch.setattr(mcp_server, "db", _DBSoCursor)
    monkeypatch.setattr(mcp_server, "_find_notes", procurar)
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    assert asyncio.run(mcp_server.brain_revisar("Nota", "ana")) == asyncio.run(mcp_server.brain_recall("Nota"))
    assert not list(tmp_path.iterdir())


def test_brain_store_posterior_torna_revisao_historica(nota_para_revisar, tmp_path, monkeypatch):
    relogio = Mock(wraps=datetime)
    relogio.now.side_effect = [datetime(2026, 1, dia, tzinfo=timezone.utc) for dia in (1, 2, 3)]
    monkeypatch.setattr(mcp_server, "datetime", relogio)
    asyncio.run(mcp_server.brain_store("Nota", "Texto inicial."))
    asyncio.run(mcp_server.brain_revisar("00_Inbox/Nota.md", "ana"))
    revisada = VaultParser.parse_file(nota_para_revisar, tmp_path)
    assert revisada.nivel_confianca == "human-reviewed"
    assert "sucesso" in asyncio.run(mcp_server.brain_store("Nota", "Texto da segunda versão."))
    atual = VaultParser.parse_file(nota_para_revisar, tmp_path)
    [evento] = frontmatter.load(nota_para_revisar)["verified"]
    assert datetime.fromisoformat(evento["at"]) == revisada.revisao_humana_em < atual.gerado_em
    assert atual.nivel_confianca == "unverified" and atual.revisao_humana_em is None
    assert atual.chunks[0].metadata["okf_revisao_humana_anterior"] is True


def test_fonte_vai_para_o_frontmatter_sem_repetir(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    fonte = 'Portaria "3.493/2024" em C:\\Users\\x\\portaria.pdf'               # aspas e barra invertida
    asyncio.run(mcp_server.brain_store("A", "texto", fonte=fonte))
    nota = frontmatter.loads((tmp_path / "00_Inbox" / "A.md").read_text(encoding="utf-8"))
    assert nota.metadata["fonte"] == fonte and nota.content == "texto"     # YAML válido, valor intacto
    asyncio.run(mcp_server.brain_store("B", "---\ntags: [x]\nfonte: \"velha\"\n---\ncorpo", fonte="nova"))
    com_fm = (tmp_path / "00_Inbox/B.md").read_text(encoding="utf-8")
    meta = frontmatter.loads(com_fm)
    assert meta.metadata["tags"] == ["x"] and meta.metadata["fonte"] == "nova" and meta.content == "corpo"
    assert com_fm.count("fonte:") == 1
    for fm in ("---\n---\ncorpo", "---\r\ntags: [y]\r\n---\r\ncorpo"):      # vazio e CRLF: um bloco só
        asyncio.run(mcp_server.brain_store("C", fm, fonte="z"))
        saida = (tmp_path / "00_Inbox/C.md").read_text(encoding="utf-8")
        assert saida.count("---") == 2 and frontmatter.loads(saida).metadata["fonte"] == "z"


def _perfil_com_trava():
    import re

    from src.perfil import Perfil
    return Perfil(dominio="saúde", fora_do_vault={
        "titulo": re.compile(r"\bmikrotik\b", re.I), "termos": re.compile(r"\b(vlan|dns|vpn|firewall)\b", re.I),
        "minimo_termos": 3, "destino": "o cofre TI"})


def test_brain_store_recusa_assunto_de_outra_area(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(mcp_server, "perfil", _perfil_com_trava())
    msg = asyncio.run(mcp_server.brain_store("Config MikroTik da UBS", "texto qualquer"))
    assert msg.startswith("Erro: nada gravado") and "Grave isto no destino: o cofre TI" in msg and "MikroTik" in msg
    msg = asyncio.run(mcp_server.brain_store("Rede da UBS", "VLAN 10, DNS interno, VPN e firewall novo"))
    assert "4 termos" in msg
    assert not list(tmp_path.rglob("*.md"))  # nada foi gravado
    # nota da área que cita um termo solto grava normalmente
    msg = asyncio.run(mcp_server.brain_store("Indicador C5", "a unidade ficou sem VPN um dia; não afetou o envio"))
    assert "sucesso" in msg


def test_record_decision_tambem_passa_pela_trava(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mcp_server.settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(mcp_server, "perfil", _perfil_com_trava())
    msg = asyncio.run(mcp_server.brain_record_decision("MikroTik com MSS clamping", "sim", "nada", "contexto"))
    assert msg.startswith("Erro: nada gravado")
