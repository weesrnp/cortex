"""Vigência pelo frontmatter: parser (_vigencia), perfil (chaves trocadas), estado da nota, rebaixamento no RRF
(aplicar_vigencia), aviso do MCP, busca da nota substituta e as colunas no Postgres (integração com ROLLBACK, só no container)."""
import asyncio
import os
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg
import pytest

import src.search as busca
from src.config import perfil, settings
from src.mcp_server import _aviso_vigencia
from src.parser import VaultParser
from src.perfil import VIGENCIA_PADRAO, carregar_perfil
from src.search import (SQL_SUBSTITUTAS, SQL_VIGENCIA, HybridSearchEngine, SearchResult,
                        aplicar_vigencia, cap_per_note, estado_vigencia, note_stem)

HOJE = date(2026, 10, 18)


@pytest.fixture(autouse=True)
def chaves_padrao(monkeypatch):
    """O resultado não depende das chaves que o perfil ativo usar."""
    monkeypatch.setattr(perfil, "vigencia", {k: list(v) for k, v in VIGENCIA_PADRAO.items()})


def _nota(tmp_path: Path, frontmatter: str):
    nota = tmp_path / "nota.md"
    nota.write_text(f"---\n{frontmatter}\n---\n# Regra\nTexto da regra.\n", encoding="utf-8")
    return VaultParser.parse_file(nota, tmp_path)


def test_parser_le_datas_yaml_texto_e_link(tmp_path):
    v = _nota(tmp_path, 'vigente_desde: 2024-12-01\nrevogada_em: "2026-03-15"\n'
                        'substituida_por: "[[Portaria Nova|a nova]]"').vigencia
    assert v == {"vigente_desde": date(2024, 12, 1), "revogada_em": date(2026, 3, 15),
                 "substituida_por": "Portaria Nova"}


VAZIA = {"vigente_desde": None, "revogada_em": None, "substituida_por": None}


def test_parser_sem_campos_fica_none(tmp_path):
    assert _nota(tmp_path, "tags: [x]").vigencia == VAZIA


def test_data_invalida_anula_a_vigencia_para_nao_revogar_hoje(tmp_path, caplog):
    """Sem isso, data ilegível + substituida_por caía na regra "substituída sem data" e revogava a nota hoje."""
    assert _nota(tmp_path, 'revogada_em: "31/13/2026"\nsubstituida_por: "[[B]]"').vigencia == VAZIA
    assert "não é data" in caplog.text


def test_parser_aceita_data_br_hora_e_links_variados(tmp_path):
    v = _nota(tmp_path, 'revogada_em: "15/03/2026"\nvigente_desde: "2024-12-01T08:00:00-03:00"\n'
                        'substituida_por: [[Normas/Portaria 2#Art. 3|nova]]').vigencia  # sem aspas: lista de lista
    assert v == {"vigente_desde": date(2024, 12, 1), "revogada_em": date(2026, 3, 15),
                 "substituida_por": "Portaria 2"}
    assert _nota(tmp_path, 'superseded_by: ["[[B]]", "[[C]]"]').vigencia["substituida_por"] == "B"  # 1ª da lista


def test_parser_usa_as_chaves_do_perfil(tmp_path, monkeypatch, chaves_padrao):
    monkeypatch.setitem(perfil.vigencia, "revogada_em", ["revogado"])
    v = _nota(tmp_path, "revogado: 2025-01-02\nrevogada_em: 2020-01-01").vigencia
    assert v["revogada_em"] == date(2025, 1, 2)


def test_perfil_troca_chaves_e_recusa_campo_desconhecido(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "perfil.yaml").write_text("vigencia:\n  revogada_em: revogado\n", encoding="utf-8")
    p = carregar_perfil("x", str(tmp_path))
    assert p.vigencia["revogada_em"] == ["revogado"]
    assert p.vigencia["substituida_por"] == list(VIGENCIA_PADRAO["substituida_por"])
    (tmp_path / "x" / "perfil.yaml").write_text("vigencia:\n  expira: x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expira"):
        carregar_perfil("x", str(tmp_path))


@pytest.mark.parametrize("ini, fim, nova, esperado", [
    (None, None, None, None),
    (None, date(2026, 10, 18), None, "revogada"),   # revogada hoje já não vale
    (None, date(2027, 1, 1), "B", None),             # revogação marcada para depois: ainda vale
    (None, None, "B", "revogada"),                   # substituída sem data
    (date(2027, 1, 1), None, None, "futura"),
    (date(2026, 1, 1), None, None, None),
])
def test_estado_vigencia(ini, fim, nova, esperado):
    assert estado_vigencia(ini, fim, nova, HOJE) == esperado


def _row(chunk, nota, rrf):
    return (chunk, nota, f"{nota}.md", str(nota), "", "", {}, None, None, rrf, None)


def test_revogada_cai_e_libera_a_vaga_antes_do_corte_por_nota():
    rows = [_row("a1", 1, 0.030), _row("a2", 1, 0.029), _row("b1", 2, 0.020), _row("c1", 3, 0.016)]
    vig = {1: (None, date(2025, 1, 1), "Nova"), 2: (None, None, None)}
    saida = cap_per_note(aplicar_vigencia(rows, vig, 0.5, HOJE), 3)
    assert [r[0] for r in saida] == ["b1", "c1", "a1"]       # 0,030 × 0,5 = 0,015 < 0,016
    assert saida[2][9] == pytest.approx(0.015)


def test_peso_1_e_sem_vigencia_nao_mexem_na_ordem():
    rows = [_row("a1", 1, 0.030), _row("b1", 2, 0.020)]
    vig = {1: (None, date(2025, 1, 1), None)}
    assert aplicar_vigencia(rows, vig, 1.0, HOJE) == rows
    assert aplicar_vigencia(rows, {}, 0.5, HOJE) == rows
    assert aplicar_vigencia(rows, {1: (None, None, None)}, 0.5, HOJE) == rows


def test_aviso_do_mcp():
    assert _aviso_vigencia(None, None, None, None) == ""
    rev = _aviso_vigencia("revogada", None, date(2025, 1, 2), "Nova")
    assert "REVOGADA em 2025-01-02" in rev and "[[Nova]]" in rev and rev.endswith("\n")
    assert "a partir de 2027-01-01" in _aviso_vigencia("futura", date(2027, 1, 1), None, None)


def test_aviso_revogada_sem_data():
    assert _aviso_vigencia("revogada", None, date.min, None) == "⚠ REVOGADA: não use como regra atual.\n"


def test_hoje_usa_o_fuso_configurado(monkeypatch):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    import src.search as busca
    monkeypatch.setattr(busca.settings, "fuso", "America/Sao_Paulo")
    assert busca.hoje() == datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    monkeypatch.setattr(busca.settings, "fuso", "")
    assert busca.hoje() == date.today()


def test_peso_fora_de_0_a_1_e_recusado():
    from pydantic import ValidationError
    from src.config import Settings
    with pytest.raises(ValidationError):
        Settings(revogada_peso=1.5)
    with pytest.raises(ValidationError):
        Settings(fuso="America/Sao Paulo")  # erro na subida, não em cada busca


def test_limiar_do_perfil_tambem_e_validado():
    from pydantic import ValidationError
    from src.config import Settings
    from src.perfil import Perfil, aplicar_limiares
    s = Settings()
    with pytest.raises(ValidationError):
        aplicar_limiares(Perfil(nome="x", limiares={"revogada_peso": 2.0}), s)
    aplicar_limiares(Perfil(nome="x", limiares={"revogada_peso": 0.25}), s)
    assert s.revogada_peso == 0.25


DB = os.environ.get("DATABASE_URL")


@pytest.mark.skipif(not DB, reason="DATABASE_URL ausente (rode no container)")
def test_colunas_de_vigencia_no_postgres():
    with psycopg.connect(DB) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO notes (file_path, title, file_hash, revogada_em, substituida_por) "
                            "VALUES ('__pytest__/velha.md', 'velha', %s, %s, 'nova') RETURNING id",
                            ("0" * 32, date(2025, 1, 2)))
                nid = cur.fetchone()[0]
                cur.execute(SQL_VIGENCIA, ([nid],))
                linha = cur.fetchone()
        finally:
            conn.rollback()
    assert linha == (nid, None, date(2025, 1, 2), "nova", None, None, None, "unverified", None)


def _resultado_busca(i: int, *, stem: str = None, title: str = None, vigencia: str = None,
                     substituida_por: str = None) -> SearchResult:
    nome = stem or f"nota_{i}"
    return SearchResult(
        chunk_id=i, note_id=i, file_path=f"pasta/{nome}.md", title=title or f"Título {i}",
        heading_hierarchy="Seção", content="conteúdo", metadata={},
        vector_rank=i, text_rank=None, rrf_score=0.1, outlinks=[], backlinks=[],
        similarity=0.8, vigencia=vigencia, substituida_por=substituida_por,
    )


class _PoolFalso:
    def __init__(self, rows):
        self.rows = rows
        self.consultas = []

    @asynccontextmanager
    async def connection(self):
        pool = self

        class _Cur:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def execute(self, sql, params=None):
                pool.consultas.append((sql, params))

            async def fetchall(self):
                return pool.rows

        class _Conn:
            def cursor(self):
                return _Cur()

        yield _Conn()


def _configurar_reranque(monkeypatch, candidatos, ordem):
    monkeypatch.setattr(settings, "decisao_ativa", True)
    monkeypatch.setattr(settings, "decisao_n", max(len(candidatos), 5))
    monkeypatch.setattr(settings, "decisao_chave_env", "CHAVE_TESTE_VIGENCIA")
    monkeypatch.setenv("CHAVE_TESTE_VIGENCIA", "segredo")

    async def atual(self, query, limit, *args):
        return candidatos

    async def escolher(query, trechos, **kwargs):
        return [trechos[i] for i in ordem], "ok"

    monkeypatch.setattr(HybridSearchEngine, "_search_atual", atual)
    monkeypatch.setattr(busca, "reranquear", escolher)


def test_substituta_ausente_entra_logo_depois_da_revogada(monkeypatch):
    # Revogada no 5º lugar após reranque (caso real): substituta entra logo depois dela sem passar de 5
    candidatos = [_resultado_busca(i) for i in range(1, 5)] + [
        _resultado_busca(5, stem="Portaria_Velha", vigencia="revogada", substituida_por="Portaria_Nova")
    ]
    _configurar_reranque(monkeypatch, candidatos, [4, 0, 1, 2, 3])
    pool = _PoolFalso([
        (99, 99, "02_Normas/Portaria_Nova.md", "Título Diferente do Stem",
         "Cap 1 · CPF 529.982.247-25", "Texto com 529.982.247-25", {},
         None, None, None, "Portaria_Nova", "editor/1", datetime(2026, 10, 17, tzinfo=timezone.utc),
         None, "machine-confirmed", None),
    ])
    saida = asyncio.run(HybridSearchEngine(pool, None).search("q", limit=5))
    assert len(saida) == 5
    assert [note_stem(r.file_path) for r in saida] == [
        "nota_1", "nota_2", "nota_3", "Portaria_Velha", "Portaria_Nova"
    ]
    assert "529.***.***-25" in saida[4].content and "529.982.247-25" not in saida[4].content
    assert "529.***.***-25" in saida[4].heading_hierarchy
    assert saida[4].nivel_confianca == "machine-confirmed"
    assert saida[4].avisos_confianca == ["⚠ SEM REVISÃO HUMANA (escrita por editor/1 em 2026-10-17)"]
    assert len(pool.consultas) == 1
    sql, params = pool.consultas[0]
    assert "n.stem = ANY(%s)" in sql and "notes.title" not in sql
    assert params == (["Portaria_Nova"],)


def test_substituta_ausente_no_meio_sem_reranque_mantem_limite(monkeypatch):
    monkeypatch.setattr(settings, "decisao_ativa", False)
    candidatos = [
        _resultado_busca(1),
        _resultado_busca(2, stem="Antiga", vigencia="revogada", substituida_por="Nova"),
        _resultado_busca(3),
        _resultado_busca(4),
        _resultado_busca(5),
    ]

    async def atual(self, query, limit, *args):
        return candidatos

    monkeypatch.setattr(HybridSearchEngine, "_search_atual", atual)
    pool = _PoolFalso([
        (50, 50, "normas/Nova.md", "Nova", "", "vale esta", {}, None, None, None, "Nova",
         None, None, None, "unverified", None),
    ])
    saida = asyncio.run(HybridSearchEngine(pool, None).search("q", limit=5))
    assert len(saida) == 5
    assert [note_stem(r.file_path) for r in saida] == ["nota_1", "Antiga", "Nova", "nota_3", "nota_4"]


def test_substituta_ja_presente_nao_duplica(monkeypatch):
    candidatos = [
        _resultado_busca(1),
        _resultado_busca(2, stem="Portaria_Nova", title="Outro Título"),
        _resultado_busca(3),
        _resultado_busca(4),
        _resultado_busca(5, stem="Portaria_Velha", vigencia="revogada", substituida_por="Portaria_Nova"),
    ]
    _configurar_reranque(monkeypatch, candidatos, [4, 0, 1, 2, 3])
    pool = _PoolFalso([])
    saida = asyncio.run(HybridSearchEngine(pool, None).search("q", limit=5))
    assert [note_stem(r.file_path) for r in saida] == [
        "nota_1", "Portaria_Nova", "nota_3", "nota_4", "Portaria_Velha"
    ]
    assert pool.consultas == []  # já estava na lista pelo stem: nem consulta o banco


def test_comparacao_de_presenca_usa_stem_e_nao_title(monkeypatch):
    # Nota 2 tem title == "Portaria_Nova", mas stem diferente ("Outro_Arquivo"): não conta como substituta presente
    candidatos = [
        _resultado_busca(1),
        _resultado_busca(2, stem="Outro_Arquivo", title="Portaria_Nova"),
        _resultado_busca(3),
        _resultado_busca(4),
        _resultado_busca(5, stem="Portaria_Velha", vigencia="revogada", substituida_por="Portaria_Nova"),
    ]
    _configurar_reranque(monkeypatch, candidatos, [4, 0, 1, 2, 3])
    pool = _PoolFalso([
        (88, 88, "normas/Portaria_Nova.md", "Portaria 2026", "", "conteúdo novo", {},
         None, None, None, "Portaria_Nova", None, None, None, "unverified", None),
    ])
    saida = asyncio.run(HybridSearchEngine(pool, None).search("q", limit=5))
    assert [note_stem(r.file_path) for r in saida] == [
        "nota_1", "Outro_Arquivo", "nota_3", "Portaria_Velha", "Portaria_Nova"
    ]
    assert len(pool.consultas) == 1


def test_substituida_por_quebrado_nao_altera_resultados(monkeypatch):
    candidatos = [
        _resultado_busca(1),
        _resultado_busca(2),
        _resultado_busca(3, stem="Portaria_Velha", vigencia="revogada", substituida_por="Link_Quebrado"),
    ]
    _configurar_reranque(monkeypatch, candidatos, [2, 0, 1])
    pool = _PoolFalso([])
    saida = asyncio.run(HybridSearchEngine(pool, None).search("q", limit=5))
    assert [note_stem(r.file_path) for r in saida] == ["nota_1", "nota_2", "Portaria_Velha"]
    assert pool.consultas[0][1] == (["Link_Quebrado"],)


@pytest.mark.skipif(not DB, reason="DATABASE_URL ausente (rode no container)")
def test_busca_substituta_no_postgres_por_stem():
    async def rodar():
        v = str([0.0] * settings.embedding_dim)
        async with await psycopg.AsyncConnection.connect(DB) as conn:
            try:
                async with conn.cursor() as cur:
                    # Nota armadilha com title igual ao stem buscado, mas stem diferente: não pode casar
                    await cur.execute(
                        "INSERT INTO notes (file_path, title, file_hash) VALUES (%s, %s, %s) RETURNING id",
                        ("__pytest__/armadilha.md", "zqx_substituta_stem", "0" * 32),
                    )
                    armadilha_id = (await cur.fetchone())[0]
                    await cur.execute(
                        "INSERT INTO chunks (note_id, chunk_index, content, embedding) VALUES (%s, 0, 'errada', %s)",
                        (armadilha_id, v),
                    )
                    await cur.execute(
                        "INSERT INTO notes (file_path, title, file_hash) VALUES (%s, %s, %s) RETURNING id",
                        ("__pytest__/zqx_substituta_stem.md", "Título Diferente", "0" * 32),
                    )
                    sub_id = (await cur.fetchone())[0]
                    await cur.execute(
                        "INSERT INTO chunks (note_id, chunk_index, heading_hierarchy, content, embedding) "
                        "VALUES (%s, 0, 'Início', 'primeiro trecho 529.982.247-25', %s), "
                        "(%s, 1, 'Fim', 'segundo trecho', %s)",
                        (sub_id, v, sub_id, v),
                    )

                @asynccontextmanager
                async def connection():
                    yield conn

                pool = type("Pool", (), {"connection": staticmethod(connection)})()
                return await HybridSearchEngine(pool, None)._buscar_substitutas(["zqx_substituta_stem"])
            finally:
                await conn.rollback()

    achadas = asyncio.run(rodar())
    assert set(achadas) == {"zqx_substituta_stem"}
    sub = achadas["zqx_substituta_stem"]
    assert sub.file_path == "__pytest__/zqx_substituta_stem.md"
    assert sub.title == "Título Diferente"
    assert "primeiro trecho 529.***.***-25" == sub.content
    assert "n.stem = ANY" in SQL_SUBSTITUTAS
