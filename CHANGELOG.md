# Mudanças

O formato segue [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/) e as versões seguem
[SemVer](https://semver.org/lang/pt-BR/). Versão com mudança de schema avisa aqui: rode a seção "Atualizar" do README.

## [Não lançado]

## [0.2.0] - 2026-11-30

Muda o schema: rode a seção "Atualizar" do README (oito colunas novas em `notes`). Por causa do `PARSER_VERSION` 8, a
primeira subida relê todas as notas e reaproveita os vetores.

### Novo

- Selo de confiança e validade do [OKF v0.3](https://github.com/open-knowledge-format/open-knowledge-format) no
  frontmatter: `generated`, `verified`, `stale_after` e `status: deprecated`. O parser aceita entrada malformada
  (`verified` escalar vira lista, evento sem `by` ou `at` é ignorado, data ilegível conta como vencida). Colunas novas
  em `notes`: `gerado_por`, `gerado_em`, `revisao_humana_em`, `nivel_confianca` e `vencida_em`.
- `brain_store` e `brain_record_decision` gravam `generated: {by, at}` com o nome do cliente MCP, mesclam o
  frontmatter em vez de sobrescrever e descartam um `verified` mandado pelo agente.
- Ferramenta `brain_revisar(titulo, revisor)`, que registra em `verified` que uma pessoa conferiu a nota, sem mudar o
  texto.
- Avisos no resultado da busca, do recall, da API e do explorer: "SEM REVISÃO HUMANA", "REVISADA ANTES DA ÚLTIMA
  MUDANÇA" e "VENCIDA". Eles não mudam a ordem. A API devolve também `nivel_confianca` e `avisos_confianca`.
- `brain_consolidar` ganhou as seções `sem_revisao` e `vencidas`, ordenadas pelo uso nas buscas.
- Vigência das notas pelo frontmatter: `vigente_desde`, `revogada_em` e `substituida_por` (ou `valid_from`,
  `revoked_at`, `superseded_by`; o perfil troca as chaves em `vigencia:`). Nota revogada fica no índice, com o RRF
  multiplicado por `REVOGADA_PESO` (0,5), e o MCP, a API e o explorer avisam qual nota vale. `FUSO` define o "hoje".
- A nota do `substituida_por` aparece logo depois da revogada nos resultados, sem passar do limite da busca (5 por padrão).
- Reranque opcional dos trechos por um modelo de decisão (`DECISAO_ATIVA`, desligado por padrão). Sem chave, ou se o
  serviço falhar, a busca fica na ordem de sempre.
- Trava por assunto no perfil (`fora_do_vault`): `brain_store` e `brain_record_decision` recusam a nota quando o
  título, ou um número mínimo de termos no texto, indica outra área, e dizem onde gravar.
- `brain_store` e `brain_record_decision` mascaram CPF e CNS com dígito verificador válido no título e no texto antes
  de gravar, e dizem quantos mascararam. Telefone, protocolo e código com o mesmo número de dígitos ficam como estão.
- `MCP_ALLOWED_HOSTS` libera hosts extras no MCP HTTP e mantém a proteção contra DNS rebinding.

### Corrigido

- Com o reranque ligado, a nota revogada que ele põe no topo aparece depois das vigentes do topo.
- `avaliar_feedback.py` compara a nota pelo nome do arquivo e tira da conta a nota revogada ou fora do índice.

## [0.1.0] - 2026-10-12

Primeira versão pública.

- Indexação de notas `.md` e PDFs de um cofre do Obsidian em PostgreSQL + pgvector, com embeddings do Ollama local
  (`qwen3-embedding:4b`, 1024 dimensões) e reindexação incremental.
- Busca híbrida: vetor dos trechos, FTS em português e ficha da nota, fundidos por RRF e expandidos por `[[links]]`,
  com aviso de baixa confiança.
- API REST, servidor MCP com 9 ferramentas e explorer web sem CDN.
- Perfis por área (`perfis/<nome>/`), com perfil e cofre de exemplo.
- Scripts de avaliação da busca a partir das perguntas do perfil.
