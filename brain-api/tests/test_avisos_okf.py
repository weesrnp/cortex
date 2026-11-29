"""Confiança e frescor nas saídas da busca e da leitura integral."""
import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src import api, mcp_server
from src.config import settings
from src.parser import VENCIMENTO_ILEGIVEL, VaultParser
from src.search import HybridSearchEngine, confianca_da_nota


GERACAO = datetime(2026, 11, 28, tzinfo=timezone.utc)
ANTERIOR = GERACAO - timedelta(days=1)
SEM_REVISAO = "⚠ SEM REVISÃO HUMANA (escrita por editor/1 em 2026-11-28)"
HISTORICA = "⚠ REVISADA ANTES DA ÚLTIMA MUDANÇA (revisão em 2026-11-27, mudança em 2026-11-28)"
ILEGIVEL = "⚠ VENCIDA (validade ilegível no frontmatter): conferir"


@pytest.mark.parametrize(("autor", "geracao", "revisao", "nivel", "validade", "esperado"), [
    (None, None, None, "unverified", None, []),
    ("human:ana", GERACAO, None, "unverified", None, []),
    ("editor/1", GERACAO, None, "machine-confirmed", None, [SEM_REVISAO]),
    ("editor/1", GERACAO, ANTERIOR, "machine-confirmed", VENCIMENTO_ILEGIVEL, [HISTORICA, ILEGIVEL]),
    ("editor/1", GERACAO, GERACAO, "human-reviewed", None, []),
    ("editor/1", GERACAO, GERACAO + timedelta(hours=1), "human-reviewed", None, []),
    ("editor/1", None, None, "unverified", None, ["⚠ SEM REVISÃO HUMANA (escrita por editor/1)"]),
    (None, None, None, "unverified", GERACAO, ["⚠ VENCIDA desde 2026-11-28: conferir"]),
    ("human:ana", GERACAO, None, "unverified", GERACAO + timedelta(microseconds=1), []),
    ("editor/1", GERACAO, None, "unverified", GERACAO, [SEM_REVISAO, "⚠ VENCIDA desde 2026-11-28: conferir"]),
])
def test_texto_dos_avisos(autor, geracao, revisao, nivel, validade, esperado):
    campos = confianca_da_nota(autor, geracao, revisao, nivel, validade, agora=GERACAO)
    assert campos["avisos_confianca"] == esperado


def test_revisao_historica_usa_a_ultima_data_real_do_frontmatter(tmp_path):
    path = tmp_path / "Nota.md"
    path.write_text("---\ngenerated: {by: editor/1, at: 2026-11-28}\n"
                    "verified:\n  - {by: 'human:ana', at: 2026-11-27}\n"
                    "  - {by: 'human:beto', at: 2026-11-25}\n---\nTexto.", encoding="utf-8")
    nota = VaultParser.parse_file(path, tmp_path)
    campos = confianca_da_nota(nota.gerado_por, nota.gerado_em, nota.revisao_humana_em, nota.nivel_confianca,
                               nota.vencida_em, meta=nota.chunks[0].metadata)
    assert nota.revisao_humana_em is None and campos["avisos_confianca"] == [HISTORICA]


def test_indice_v8_indica_revisao_anterior_sem_inventar_a_data():
    campos = confianca_da_nota("editor/1", GERACAO, None, "unverified", None,
                               meta={"okf_revisao_humana_anterior": True})
    assert campos["avisos_confianca"] == [
        "⚠ REVISADA ANTES DA ÚLTIMA MUDANÇA (data da revisão indisponível, mudança em 2026-11-28)"]


def test_mostra_data_em_utc_e_mascara_documento_no_ator():
    gerado = datetime.fromisoformat("2026-11-27T23:00:00-03:00")
    campos = confianca_da_nota("editor/12345678901", gerado, None, "unverified", None)
    assert campos["gerado_por"] == "editor/123.***.***-01"
    assert campos["avisos_confianca"] == ["⚠ SEM REVISÃO HUMANA (escrita por editor/123.***.***-01 em 2026-11-28)"]


@pytest.fixture
def banco():
    cursor = AsyncMock()
    conn = MagicMock()
    conn.cursor.return_value = nullcontext(cursor)
    pool = MagicMock()
    pool.connection.return_value = nullcontext(conn)
    return pool, cursor


def test_busca_mantem_ordem_e_escores_e_entrega_avisos_no_rest_e_mcp(banco, monkeypatch):
    pool, cur = banco
    monkeypatch.setattr(settings, "decisao_ativa", False)
    rows = [(i, i, f"{i}.md", f"Nota {i}", "", f"texto {i}", {}, i, None, score, None)
            for i, score in [(2, 0.08), (1, 0.08), (3, 0.06)]]
    cur.fetchall.side_effect = [
        rows,
        [(1, None, None, None, None, None, None, "unverified", None),
         (2, None, None, None, "editor/1", GERACAO, ANTERIOR, "unverified", VENCIMENTO_ILEGIVEL),
         (3, None, None, None, "editor/1", GERACAO, None, "machine-confirmed", None)],
        [(r[0], 0.9) for r in rows],
    ]
    resultados = asyncio.run(HybridSearchEngine(pool, None).search("consulta", expand_graph=False, query_vector=[1.0]))
    assert [(r.note_id, r.rrf_score, r.content) for r in resultados] == [(r[1], r[9], r[5]) for r in rows]
    monkeypatch.setattr(api.search_engine, "search", AsyncMock(return_value=resultados))
    monkeypatch.setattr(api, "log_search", AsyncMock(return_value=None))
    app = FastAPI()
    app.include_router(api.router)
    resposta = TestClient(app).get("/search", params={"q": "consulta"})
    assert resposta.status_code == 200
    rest = resposta.json()
    assert [r["avisos_confianca"] for r in rest] == [[HISTORICA, ILEGIVEL], [], [SEM_REVISAO]]
    assert rest[0]["gerado_por"] == "editor/1" and rest[0]["nivel_confianca"] == "unverified"
    assert [datetime.fromisoformat(rest[0][campo]) for campo in ("gerado_em", "revisao_humana_em", "vencida_em")] == [
        GERACAO, ANTERIOR, VENCIMENTO_ILEGIVEL]
    monkeypatch.setattr(mcp_server.search_engine, "search", AsyncMock(return_value=resultados))
    monkeypatch.setattr(mcp_server, "log_search", AsyncMock(return_value=None))
    texto = asyncio.run(mcp_server.brain_search("consulta"))
    assert f"Nota 2\n{HISTORICA}\n{ILEGIVEL}\nSeção:" in texto
    assert "Nota 1\nSeção:" in texto and f"Nota 3\n{SEM_REVISAO}\nSeção:" in texto


def test_recall_rest_e_mcp_mostram_avisos_junto_da_revogacao(banco, monkeypatch):
    pool, cur = banco
    monkeypatch.setattr(api.db, "pool", pool)
    selo = ("editor/1", GERACAO, None, "unverified", VENCIMENTO_ILEGIVEL)
    vigencia = (None, ANTERIOR.date(), "Nova")
    cur.fetchone.return_value = (1, "Nota.md", "Nota", GERACAO, *vigencia, *selo)
    cur.fetchall.side_effect = [[(0, "", "corpo", {})], [], [], []]
    nota = asyncio.run(api.recall_endpoint("Nota"))
    assert nota["vigencia"] == "revogada" and nota["avisos_confianca"] == [SEM_REVISAO, ILEGIVEL]
    cur.fetchone.return_value = (1, *vigencia, *selo)
    cur.fetchall.side_effect = [[(1, "Nota.md", "Nota")], [("corpo", {})], [], []]
    texto = asyncio.run(mcp_server.brain_recall("Nota"))
    assert "⚠ REVOGADA" in texto and f"{SEM_REVISAO}\n{ILEGIVEL}\n" in texto and "corpo" in texto
