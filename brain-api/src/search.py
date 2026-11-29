import logging
import os
import re
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from psycopg.types.json import Jsonb
from typing import List, Optional, Dict, Any, Tuple
from dataclasses import dataclass, field
from .config import settings
from .embeddings import OllamaEmbeddingClient
from .decisao import reranquear
from .parser import VENCIMENTO_ILEGIVEL

logger = logging.getLogger("cortex.search")

# LGPD: toda saída (REST e MCP) passa por mask_pii; o que os agentes gravam passa por mascarar_gravacao. Nota escrita
# à mão no Obsidian pode ter o dado bruto: por isso a saída continua mascarando tudo.
_RE_CNS = re.compile(r'(?<!\d)([12789]\d{2}) ?\d{4} ?\d{4} ?(\d{4})(?!\d)')     # 15 dígitos
_RE_CPF_FMT = re.compile(r'(?<!\d)(\d{3})\.\d{3}\.\d{3}-(\d{2})(?!\d)')        # 000.000.000-00
_RE_CPF_RAW = re.compile(r'(?<!\d)(\d{3})\d{6}(\d{2})(?!\d)')                  # 11 dígitos (CPF ou celular)

# Desenhos do Excalidraw viram .md com JSON comprimido: só ruído na busca. Passe [] para incluí-los.
DEFAULT_EXCLUDE_FOLDERS = ["Excalidraw/"]
MAX_CHUNKS_PER_NOTE = 2
RRF_K = 60  # RRF = 1/(k + rank_vetor) + 1/(k + rank_fts) + peso/(k + rank_ficha); o /explorer usa o mesmo k

def cap_per_note(rows, limit: int, per_note_max: int = MAX_CHUNKS_PER_NOTE) -> list:
    """Diversidade: no máximo N trechos por nota (r[1] = note_id), mantendo a ordem do RRF;
    senão uma nota longa ocupa todos os resultados."""
    seen: Dict[int, int] = {}
    out = []
    for r in rows:
        seen[r[1]] = seen.get(r[1], 0) + 1
        if seen[r[1]] <= per_note_max:
            out.append(r)
    return out[:limit]

SQL_VIGENCIA = """
SELECT id, vigente_desde, revogada_em, substituida_por,
       gerado_por, gerado_em, revisao_humana_em, nivel_confianca, vencida_em
FROM notes WHERE id = ANY(%s);
"""

SQL_SUBSTITUTAS = """
SELECT DISTINCT ON (n.stem)
    c.id, n.id, n.file_path, n.title, c.heading_hierarchy, c.content, c.metadata,
    n.vigente_desde, n.revogada_em, n.substituida_por, n.stem,
    n.gerado_por, n.gerado_em, n.revisao_humana_em, n.nivel_confianca, n.vencida_em
FROM notes n
JOIN chunks c ON c.note_id = n.id
WHERE n.stem = ANY(%s)
  AND n.file_path NOT LIKE 'Excalidraw/%%'
ORDER BY n.stem, length(n.file_path), c.chunk_index ASC;
"""


def hoje() -> date:
    """Data de hoje no fuso de FUSO (o container roda em UTC: às 21h de Brasília já seria amanhã)."""
    return datetime.now(ZoneInfo(settings.fuso)).date() if settings.fuso else date.today()


def estado_vigencia(vigente_desde: Optional[date], revogada_em: Optional[date], substituida_por: Optional[str],
                    hoje: date) -> Optional[str]:
    """"revogada" (revogada_em já passou, ou substituida_por sem data), "futura" (vigente_desde depois de hoje) ou
    None (vale). Revogação marcada para o futuro ainda vale."""
    if (revogada_em is not None and revogada_em <= hoje) or (revogada_em is None and substituida_por):
        return "revogada"
    if vigente_desde is not None and vigente_desde > hoje:
        return "futura"
    return None


def aplicar_vigencia(rows, vigencias: Dict[int, tuple], peso: float, hoje: date) -> list:
    """Multiplica o RRF (r[9]) dos trechos de nota revogada por `peso` e reordena (sort estável: empate mantém a
    ordem do SQL). vigencias = {note_id: (vigente_desde, revogada_em, substituida_por)}. Roda antes do cap_per_note,
    para a vaga da revogada ir para outra nota. peso 1 = só avisa, não mexe na ordem."""
    if peso == 1 or not vigencias:
        return list(rows)
    def score(r):
        v = vigencias.get(r[1])
        return float(r[9]) * (peso if v and estado_vigencia(*v, hoje) == "revogada" else 1)
    return [(*r[:9], s, *r[10:]) for s, r in sorted(((score(r), r) for r in rows), key=lambda x: -x[0])]


def note_stem(file_path: str) -> str:
    """Nome do arquivo sem pasta e sem .md: é o alvo de [[link]] no Obsidian (igual a notes.stem no banco)."""
    name = file_path.rsplit("/", 1)[-1]
    return name[:-3] if name.endswith(".md") else name

def mask_pii(text: str) -> str:
    """CPF → 123.***.***-09 ; CNS → 700 **** **** 1234."""
    if not text:
        return text
    text = _RE_CNS.sub(r'\1 **** **** \2', text)
    text = _RE_CPF_FMT.sub(r'\1.***.***-\2', text)
    return _RE_CPF_RAW.sub(r'\1.***.***-\2', text)


def confianca_da_nota(gerado_por: Optional[str], gerado_em: Optional[datetime], revisao_humana_em: Optional[datetime],
                      nivel_confianca: str, vencida_em: Optional[datetime], *, meta=None, agora=None) -> dict:
    """Campos públicos e avisos da 011, iguais para trechos, substitutas e leitura da nota inteira."""
    def data_utc(instante):
        return instante.astimezone(timezone.utc).date().isoformat()

    gerado_por = mask_pii(gerado_por)
    avisos = []
    if gerado_por and not gerado_por.startswith("human:"):
        historico = revisao_humana_em is None and (meta or {}).get("okf_revisao_humana_anterior") is True
        if gerado_em and (historico or (revisao_humana_em is not None and revisao_humana_em < gerado_em)):
            data_anterior = meta.get("okf_revisao_humana_anterior_em") if historico else data_utc(revisao_humana_em)
            revisao = f"revisão em {data_anterior}" if data_anterior else "data da revisão indisponível"
            avisos.append(f"⚠ REVISADA ANTES DA ÚLTIMA MUDANÇA ({revisao}, mudança em {data_utc(gerado_em)})")
        elif revisao_humana_em is None:
            quando = f" em {data_utc(gerado_em)}" if gerado_em else ""
            avisos.append(f"⚠ SEM REVISÃO HUMANA (escrita por {gerado_por}{quando})")
    if vencida_em == VENCIMENTO_ILEGIVEL:
        avisos.append("⚠ VENCIDA (validade ilegível no frontmatter): conferir")
    elif vencida_em is not None and vencida_em <= (agora or datetime.now(timezone.utc)):
        avisos.append(f"⚠ VENCIDA desde {data_utc(vencida_em)}: conferir")
    return dict(gerado_por=gerado_por, gerado_em=gerado_em, revisao_humana_em=revisao_humana_em,
                nivel_confianca=nivel_confianca, vencida_em=vencida_em, avisos_confianca=avisos)

def _cpf_valido(digitos: str) -> bool:
    """Dígitos verificadores do CPF (módulo 11). 000.000.000-00 e repetidos não contam."""
    if len(digitos) != 11 or len(set(digitos)) == 1:
        return False
    for n in (9, 10):
        resto = sum(int(d) * p for d, p in zip(digitos[:n], range(n + 1, 1, -1))) * 10 % 11
        if resto % 10 != int(digitos[n]):
            return False
    return True


def _cns_valido(digitos: str) -> bool:
    """CNS definitivo (1, 2) ou provisório (7, 8, 9): soma dos dígitos × pesos 15..1 divisível por 11."""
    return (len(digitos) == 15 and digitos[0] in "12789"
            and sum(int(d) * p for d, p in zip(digitos, range(15, 0, -1))) % 11 == 0)


# Gravação aceita qualquer separador entre os blocos (123.456.789/09, 123 456 789 09, CNS com ponto ou hífen).
_SEP = r"[.\s/-]?"
_RE_CNS_GRAVA = re.compile(rf"(?<!\d)([12789]\d{{2}}){_SEP}\d{{4}}{_SEP}\d{{4}}{_SEP}(\d{{4}})(?!\d)")
_RE_CPF_GRAVA = re.compile(rf"(?<!\d)(\d{{3}}){_SEP}\d{{3}}{_SEP}\d{{3}}{_SEP}(\d{{2}})(?!\d)")


def mascarar_gravacao(text: str) -> Tuple[str, int]:
    """Máscara para o que vai PARA o vault (brain_store, brain_record_decision): só CPF e CNS com dígito
    verificador válido, para não estragar telefone, protocolo ou código de 11 e 15 dígitos (o mask_pii, de saída,
    mascara qualquer sequência; ainda assim ~1 em 11 protocolos de 15 dígitos e ~1 em 100 celulares passam no
    dígito e são mascarados). "x" em vez de "*": no Obsidian, "529.***.***-25" vira itálico e aparece "529..-25".
    Devolve o texto e quantos documentos foram mascarados."""
    if not text:
        return text, 0
    n = 0

    def troca(m, valido, mascara):
        nonlocal n
        if not valido(re.sub(r"\D", "", m.group(0))):
            return m.group(0)
        n += 1
        return m.expand(mascara)

    text = _RE_CNS_GRAVA.sub(lambda m: troca(m, _cns_valido, r"\1 xxxx xxxx \2"), text)
    text = _RE_CPF_GRAVA.sub(lambda m: troca(m, _cpf_valido, r"\1.xxx.xxx-\2"), text)
    return text, n


@dataclass
class SearchResult:
    chunk_id: int
    note_id: int
    file_path: str
    title: str
    heading_hierarchy: str
    content: str
    metadata: Dict[str, Any]
    vector_rank: Optional[int]
    text_rank: Optional[int]
    rrf_score: float
    outlinks: List[str]
    backlinks: List[str]
    similarity: Optional[float] = None  # cosseno pergunta x trecho (1 - distância); o rrf_score só ordena
    note_rank: Optional[int] = None     # posição da nota na via de fichas; None = fora das 25
    vigencia: Optional[str] = None      # "revogada" | "futura" | None (vale): estado_vigencia
    revogada_em: Optional[date] = None
    vigente_desde: Optional[date] = None
    substituida_por: Optional[str] = None  # stem da nota que vale no lugar ([[link]])
    gerado_por: Optional[str] = None
    gerado_em: Optional[datetime] = None
    revisao_humana_em: Optional[datetime] = None
    nivel_confianca: str = "unverified"
    vencida_em: Optional[datetime] = None
    avisos_confianca: List[str] = field(default_factory=list)

def max_similarity(results: List[SearchResult]) -> Optional[float]:
    if hasattr(results, "confianca_sim"):
        return results.confianca_sim
    sims = [r.similarity for r in results if r.similarity is not None]
    return max(sims) if sims else None

def is_low_confidence(results: List[SearchResult]) -> bool:
    """Nenhum trecho parecido o bastante com a pergunta: o vault provavelmente não tem a resposta.
    Limite calibrado em tests/calibrar_confianca.py (perguntas do vault x perguntas de fora)."""
    top = max_similarity(results)
    return top is None or top < settings.low_confidence_threshold

async def log_search(db_pool, origem: str, query: str, filtros: Dict[str, Any],
                     results: List[SearchResult], duracao_ms: int) -> Optional[int]:
    """Grava a busca em search_log e devolve o id (para o brain_feedback).
    Falha aqui nunca derruba a busca (devolve None)."""
    if not settings.search_log_enabled:
        return None
    try:
        async with db_pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO search_log (origem, query, filtros, resultados, max_similarity, baixa_confianca, duracao_ms) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (origem, mask_pii(query), Jsonb({**{k: v for k, v in filtros.items() if v},
                                                **({"decisao": results.decisao} if hasattr(results, "decisao") else {})}),
                 Jsonb([{"file_path": r.file_path, "similarity": r.similarity, "rrf_score": r.rrf_score}
                        for r in results]),
                 max_similarity(results), is_low_confidence(results), duracao_ms))
            return (await cur.fetchone())[0]
    except Exception:
        logger.exception("search_log: gravação falhou (busca segue)")
        return None

class ResultadosBusca(list):
    """Metadados por busca, sem adicionar campos à resposta REST nem compartilhar estado entre requisições."""
    def __init__(self, resultados, confianca_sim, decisao):
        super().__init__(resultados)
        self.confianca_sim = confianca_sim
        self.decisao = decisao


def _inserir_substitutas(topo: List["SearchResult"], limit: int,
                         substitutas: Dict[str, "SearchResult"]) -> List["SearchResult"]:
    """Insere a nota substituta logo depois de cada revogada sem duplicar nem passar de `limit` resultados."""
    if limit <= 0:
        return []
    saida = list(topo[:limit])
    presentes = {note_stem(r.file_path) for r in saida}
    inseridas: set[int] = set()
    i = 0
    while i < len(saida):
        r = saida[i]
        alvo = r.substituida_por
        if r.vigencia == "revogada" and alvo and alvo not in presentes and alvo in substitutas:
            sub = substitutas[alvo]
            if i + 1 >= limit:
                # Revogada no último lugar (comum após reranque): abre 1 vaga tirando a última vigente original.
                vaga = next((j for j in range(i - 1, -1, -1)
                             if saida[j].vigencia != "revogada" and id(saida[j]) not in inseridas), None)
                if vaga is None:
                    i += 1
                    continue
                saida.pop(vaga)
                i -= 1
            saida.insert(i + 1, sub)
            inseridas.add(id(sub))
            if len(saida) > limit:
                saida.pop()
            presentes = {note_stem(x.file_path) for x in saida}
            i += 2
            continue
        i += 1
    return saida[:limit]


class HybridSearchEngine:
    def __init__(self, db_pool, embed_client: OllamaEmbeddingClient):
        self.db_pool = db_pool
        self.embed_client = embed_client

    async def _buscar_substitutas(self, stems: List[str]) -> Dict[str, SearchResult]:
        """Busca pelo stem (âncora de [[link]], nunca title) o 1º trecho das notas substitutas no banco."""
        if not stems or self.db_pool is None:
            return {}
        async with self.db_pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(SQL_SUBSTITUTAS, (stems,))
                rows = await cur.fetchall()
        dia = hoje()
        out: Dict[str, SearchResult] = {}
        for cid, nid, path, title, heading, content, meta, ini, fim, nova, stem, *confianca in rows:
            out[stem] = SearchResult(
                chunk_id=cid,
                note_id=nid,
                file_path=path,
                title=title,
                heading_hierarchy=mask_pii(heading or ""),
                content=mask_pii(content),
                metadata=meta or {},
                vector_rank=None,
                text_rank=None,
                rrf_score=0.0,
                outlinks=[],
                backlinks=[],
                similarity=None,
                note_rank=None,
                vigencia=estado_vigencia(ini, fim, nova, dia),
                revogada_em=fim,
                vigente_desde=ini,
                substituida_por=mask_pii(nova),
                **confianca_da_nota(*confianca, meta=meta),
            )
        return out

    async def _com_substitutas(self, resultados: List[SearchResult], limit: int) -> List[SearchResult]:
        topo = resultados[:limit]
        presentes = {note_stem(r.file_path) for r in topo}
        faltam = list(dict.fromkeys(
            r.substituida_por for r in topo
            if r.vigencia == "revogada" and r.substituida_por and r.substituida_por not in presentes
        ))
        if not faltam or self.db_pool is None:
            return resultados if len(resultados) <= limit else topo
        substitutas = await self._buscar_substitutas(faltam)
        if not substitutas:
            return resultados if len(resultados) <= limit else topo
        return _inserir_substitutas(topo, limit, substitutas)

    async def search(
        self,
        query: str,
        limit: int = 5,
        folder_prefix: Optional[str] = None,
        expand_graph: bool = True,
        include_folders: Optional[List[str]] = None,
        exclude_folders: Optional[List[str]] = None,
        query_vector: Optional[List[float]] = None,
        fts_mode: Optional[str] = None,
        note_weight: Optional[float] = None,
    ) -> List[SearchResult]:
        chave = os.environ.get(settings.decisao_chave_env, "") if settings.decisao_ativa else ""
        n = max(limit, settings.decisao_n) if chave else limit
        candidatos = await self._search_atual(query, n, folder_prefix, expand_graph, include_folders,
                                              exclude_folders, query_vector, fts_mode, note_weight)
        if not settings.decisao_ativa:
            return await self._com_substitutas(candidatos, limit)
        confianca = max_similarity(candidatos)
        if not chave:
            return ResultadosBusca(await self._com_substitutas(candidatos, limit), confianca, "reserva:sem_chave")
        # A API de escolha aceita até 255 opções; limites maiores ainda preservam todos os resultados restantes.
        escolhidos, estado = await reranquear(query, candidatos[:settings.decisao_n], url=settings.decisao_url,
                                              modelo=settings.decisao_modelo, chave=chave,
                                              enunciado=settings.decisao_enunciado,
                                              timeout_s=settings.decisao_timeout_s)
        ordenados = escolhidos + candidatos[settings.decisao_n:]
        if estado == "ok":
            # A revogada que o reranque pôs entre as `limit` primeiras fica, depois das vigentes desse topo: o aviso
            # dela diz qual nota vale. As outras revogadas vão para o fim.
            def revogada(r): return r.vigencia == "revogada"
            ordenados = sorted(ordenados[:limit], key=revogada) + sorted(ordenados[limit:], key=revogada)
        return ResultadosBusca(await self._com_substitutas(ordenados[:limit], limit), confianca, estado)

    async def _search_atual(
        self,
        query: str,
        limit: int = 5,
        folder_prefix: Optional[str] = None,
        expand_graph: bool = True,
        include_folders: Optional[List[str]] = None,
        exclude_folders: Optional[List[str]] = None,
        query_vector: Optional[List[float]] = None,
        fts_mode: Optional[str] = None,
        note_weight: Optional[float] = None,
    ) -> List[SearchResult]:
        fts_mode = fts_mode or settings.fts_mode  # and | or | idf: ver cortex_fts_terms em db/init.sql
        note_weight = settings.note_weight if note_weight is None else note_weight  # via de fichas (007)
        if exclude_folders is None and not include_folders:
            exclude_folders = DEFAULT_EXCLUDE_FOLDERS  # include explícito já restringe; não esconder o que foi pedido
        # 1. Gera embedding da query com prefixo contrastivo (o /explorer passa o vetor pronto para reusá-lo)
        if query_vector is None:
            query_vector = await self.embed_client.get_query_embedding(query)

        # 2. Executa a função SQL stored híbrida RRF
        async with self.db_pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("""
                    SELECT
                        chunk_id, note_id, file_path, title,
                        heading_hierarchy, content, metadata,
                        vector_rank, text_rank, rrf_score, note_rank
                    FROM cortex_hybrid_search(%s, %s, %s, %s, %s, %s, %s, %s, %s);
                """, (query, str(query_vector), limit * 3, RRF_K, folder_prefix,
                      include_folders or None, exclude_folders or None, fts_mode, note_weight))
                rows = await cur.fetchall()
                if not rows:
                    return []

                # Vigência (frontmatter): nota revogada cai no placar e deixa a vaga para outra antes do corte por nota
                await cur.execute(SQL_VIGENCIA, (list({r[1] for r in rows}),))
                vigencias = {}
                confiancas = {}
                agora = datetime.now(timezone.utc)
                for nid, ini, fim, nova, *confianca in await cur.fetchall():
                    vigencias[nid] = (ini, fim, nova)
                    confiancas[nid] = confianca
                dia = hoje()
                rows = cap_per_note(aplicar_vigencia(rows, vigencias, settings.revogada_peso, dia), limit)

                results = []
                note_ids = [r[1] for r in rows]

                # Cosseno de cada trecho devolvido: o RRF só diz a posição, não se o trecho parece com a pergunta
                await cur.execute(
                    "SELECT id, 1 - (embedding <=> %s::vector) FROM chunks WHERE id = ANY(%s);",
                    (str(query_vector), [r[0] for r in rows]))
                sims = {cid: float(sim) for cid, sim in await cur.fetchall()}

                # 3. Graph Expansion: busca outlinks e backlinks das notas encontradas
                outlinks_map = {nid: [] for nid in note_ids}
                backlinks_map = {note_stem(r[2]): [] for r in rows}

                if expand_graph and note_ids:
                    # Outlinks
                    await cur.execute("""
                        SELECT source_note_id, target_title
                        FROM note_links
                        WHERE source_note_id = ANY(%s);
                    """, (note_ids,))
                    for src_id, target in await cur.fetchall():
                        outlinks_map[src_id].append(target)

                    # Backlinks: [[links]] do Obsidian apontam para o NOME DO ARQUIVO (stem), não para o título
                    await cur.execute("""
                        SELECT DISTINCT nl.target_stem, n.title
                        FROM note_links nl
                        JOIN notes n ON n.id = nl.source_note_id
                        WHERE nl.target_stem = ANY(%s);
                    """, (list(backlinks_map),))
                    for target, src_title in await cur.fetchall():
                        backlinks_map[target].append(src_title)

                for r in rows:
                    ini, fim, nova = vigencias.get(r[1], (None, None, None))
                    selo = confianca_da_nota(*confiancas[r[1]], meta=r[6], agora=agora) if r[1] in confiancas else {}
                    results.append(SearchResult(
                        chunk_id=r[0],
                        note_id=r[1],
                        file_path=r[2],
                        title=r[3],
                        heading_hierarchy=mask_pii(r[4]),
                        content=mask_pii(r[5]),
                        metadata=r[6] or {},
                        vector_rank=r[7],
                        text_rank=r[8],
                        rrf_score=float(r[9]),
                        outlinks=outlinks_map.get(r[1], []),
                        backlinks=backlinks_map.get(note_stem(r[2]), []),
                        similarity=sims.get(r[0]),
                        note_rank=r[10],
                        vigencia=estado_vigencia(ini, fim, nova, dia),
                        revogada_em=fim, vigente_desde=ini, substituida_por=mask_pii(nova),
                        **selo,
                    ))

                return results
