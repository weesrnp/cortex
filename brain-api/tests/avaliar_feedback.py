"""Avaliação com perguntas reais: cada feedback "útil" (brain_feedback) vira um par pergunta → nota certa.
Roda a busca de hoje em cada pergunta do search_log que tem nota marcada útil e mostra a posição dessa nota no top-5
(hit@1, hit@5, MRR) e as que caíram fora. Complementa o avaliar_busca.py (perguntas escritas à mão) com o que os
agentes perguntam de fato. Só lê (nada é gravado; esta busca não entra no search_log).
    docker compose exec brain-api python tests/avaliar_feedback.py [dias, padrão 90]
A nota é comparada pelo nome do arquivo (stem), não pelo caminho: nota que mudou de pasta depois do feedback continua
valendo. Par cuja nota saiu do índice ou foi revogada não entra na conta (aparece listado à parte), porque ali a busca
não tem como acertar ou não deve.
Não é teste do pytest."""
import asyncio
import sys

try:
    from avaliar_busca import erro_padrao, rr  # rodando como script (python tests/avaliar_feedback.py)
except ImportError:
    from tests.avaliar_busca import erro_padrao, rr  # importado pelo pytest
from src.config import settings
from src.database import db
from src.embeddings import OllamaEmbeddingClient
from src.search import HybridSearchEngine, mask_pii, note_stem

SQL = """
SELECT DISTINCT ON (l.query, f.file_path) l.query, f.file_path, l.filtros
FROM search_feedback f JOIN search_log l ON l.id = f.search_id
WHERE f.util AND f.file_path IS NOT NULL AND f.created_at > now() - make_interval(days => %s)
ORDER BY l.query, f.file_path, f.created_at DESC;
"""

# stem → revogada? (nome repetido em duas pastas conta como revogada só se todas forem)
SQL_NOTAS = "SELECT stem, bool_and(revogada_em IS NOT NULL) FROM notes WHERE stem = ANY(%s) GROUP BY stem;"


def separar(pares: list, notas: dict) -> tuple:
    """Divide os pares em (medir, fora_do_indice, revogadas), sem repetir pergunta → mesma nota."""
    medir, sumiu, revogada, vistos = [], [], [], set()
    for query, caminho, filtros in pares:
        stem = note_stem(caminho)
        if (query, stem) in vistos:
            continue
        vistos.add((query, stem))
        if stem not in notas:
            sumiu.append((query, caminho))
        elif notas[stem]:
            revogada.append((query, caminho))
        else:
            medir.append((query, stem, filtros))
    return medir, sumiu, revogada


async def main(dias: int) -> None:
    await db.open()
    async with db.pool.connection() as conn:
        cur = await conn.execute(SQL, (dias,))
        pares = await cur.fetchall()
        cur = await conn.execute(SQL_NOTAS, ([note_stem(c) for _, c, _ in pares],))
        notas = dict(await cur.fetchall())
    medir, sumiu, revogada = separar(pares, notas)
    if not medir:
        print(f"Nenhum feedback útil com nota vigente nos últimos {dias} dias.")
        await db.close()
        return
    client = OllamaEmbeddingClient(settings.ollama_base_url, settings.embedding_model)
    engine = HybridSearchEngine(db.pool, client)
    posicoes = []
    for query, alvo, filtros in medir:
        res = await engine.search(query, limit=5, expand_graph=False,
                                  include_folders=(filtros or {}).get("include"),
                                  exclude_folders=(filtros or {}).get("exclude"))
        stems = [note_stem(r.file_path) for r in res]
        posicoes.append(stems.index(alvo) + 1 if alvo in stems else None)
    n = len(medir)
    print(f"{n} pares pergunta real → nota útil vigente (últimos {dias} dias)")
    print(f"hit@1 {sum(p == 1 for p in posicoes)}/{n}  hit@5 {sum(p is not None for p in posicoes)}/{n}  "
          f"MRR {sum(map(rr, posicoes)) / n:.3f} ± {erro_padrao(posicoes):.3f}")
    fora = [(q, a) for (q, a, _), p in zip(medir, posicoes) if p is None]
    for titulo, lista in (("nota útil fora do top-5 (candidatas a pergunta nova no avaliar_busca.py)", fora),
                          ("fora da conta: a nota saiu do índice", sumiu),
                          ("fora da conta: a nota foi revogada", revogada)):
        if lista:
            print(f"\n{titulo}:")
            for q, a in lista:
                print(f"  \"{mask_pii(q)}\" → {a}")
    await db.close()
    await client.close()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if sys.argv[1:] else 90))
