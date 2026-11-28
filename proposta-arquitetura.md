# Proposta de projeto e arquitetura

## Sistema local de Data Quality baseado em agentes

**Estado:** arquitetura-alvo; o estado implementado é resumido separadamente abaixo
**Contexto:** projeto académico do `course-02-agentic-ai`
**Execução prevista:** local, com dados sintéticos e serviços simulados

Este documento descreve o desenho pretendido, não deve ser lido como uma
declaração de que todos os seus critérios já estão implementados. Para o uso
atual, consulte o [README](README.md) e o [registo de progresso](progresso.md).
As secções marcadas como alvo são aspirações; os limites existentes são
explicitados na tabela de estado e nas notas de implementação.

## 1. Resumo

Propõe-se um sistema local que deteta e investiga problemas de qualidade de
dados em pipelines simulados. Um workflow persistente coordena agentes
especializados, consulta ferramentas e runbooks, solicita aprovação para ações
sensíveis e verifica os efeitos antes de encerrar um incidente.

O modelo não é a autoridade sobre permissões nem sobre o estado do sistema:
essas decisões são aplicadas por serviços determinísticos. Os agentes
interpretam evidência e recomendam ou solicitam ações; ferramentas controladas
leem o estado real do simulador e executam as operações permitidas.

O projeto ficará inicialmente em `projects/agentic-data-quality/`, mas terá a
sua própria configuração, código, testes e documentação. Não deverá depender
do pacote principal deste repositório, para que possa ser movido mais tarde
para um repositório independente.

## 2. Problema e oportunidade

Problemas de qualidade de dados — como valores nulos, duplicados, violações de
regras, alterações de schema, atrasos e anomalias de volume — são muitas vezes
detetados depois de afetarem relatórios ou processos a jusante. A investigação
pode exigir cruzar métricas, resultados de validação, logs, alterações recentes
e procedimentos operacionais.

As abordagens baseadas apenas em regras detetam condições conhecidas, mas não
coordenam por si só a investigação de causas ambíguas, a seleção de evidência
ou a comunicação entre equipas. Um agente pode ajudar a resumir e relacionar
essa evidência e a escolher o próximo passo. Porém, uma conversa entre agentes
não é suficiente: ações e conclusões têm de ser limitadas por contratos,
permissões, persistência e verificações em código.

O projeto demonstra essa combinação num ambiente reproduzível, sem acesso a
dados ou infraestrutura de produção.

## 3. Utilizadores e necessidades

| Utilizador | Necessidades principais |
|---|---|
| Data Engineer | Identificar pipelines afetados, causa provável e dependências; recuperar a execução com segurança. |
| Data Quality Engineer | Consultar regras, amostras e métricas; distinguir falha real de falso positivo; acompanhar tendências. |
| Operações de dados / on-call | Priorizar incidentes, consultar runbooks, aprovar ações e confirmar a recuperação. |
| Docente ou avaliador | Reproduzir cenários, inspecionar decisões e ferramentas usadas e comparar resultados com critérios explícitos. |

## 4. Objetivos e limites

### Objetivos da primeira versão

- Criar e executar pipelines simulados com dados sintéticos e cenários
  determinísticos.
- Detetar nulos, duplicados, violações de regras, valores fora dos limites,
  problemas referenciais, alterações de schema, falhas, atrasos e anomalias
  de volume.
- Persistir pipelines, execuções, incidentes, evidência, ações, aprovações,
  eventos de auditoria e memória localmente em SQLite.
- Coordenar um orquestrador e agentes especialistas com responsabilidades
  distintas e contratos Pydantic.
- Expor ferramentas locais selecionadas, incluindo através de MCP, sem dar aos
  agentes acesso arbitrário à base de dados ou ao sistema operativo.
- Pedir aprovação para ações configuradas como sensíveis e confirmar o efeito
  observado antes de declarar um incidente resolvido.
- Retomar workflows interrompidos sem repetir ações já concluídas.
- Disponibilizar uma interface Streamlit de observabilidade, sem lógica de
  negócio nela.
- Executar testes e avaliações sem exigir chamadas a um modelo.

### Limites da primeira versão

- Não liga a pipelines, clouds, bases de dados ou sistemas de tickets reais.
- Não altera dados de negócio reais nem executa comandos arbitrários.
- Não é um serviço multiutilizador ou remoto; UI, SQLite e servidores MCP são
  locais.
- Não inclui aprendizagem automática para deteção estatística avançada; começa
  com regras e métricas sintéticas avaliáveis.
- Não inclui memória vetorial: a memória inicial é estruturada e filtrada em
  SQLite.
- Um fornecedor de modelos pode ser configurado para as execuções dos agentes.
  Essa chamada pode sair da máquina se for usado um serviço remoto; chaves ficam
  em `.env`, e o modo de avaliação deve suportar modelos falsos locais. Um modo
  totalmente offline poderá ser acrescentado se vier a ser requisito.

## 5. Papel do Meridian

O Meridian existente é um simulador de uma bolsa fictícia: modela componentes,
incidentes, métricas, logs, ferramentas, ações, aprovações e avaliação. Não é,
por si só, um simulador de pipelines de dados nem de regras de Data Quality.

Assim, a proposta usa o Meridian como **referência prática e pedagógica** para:

- cenários com seed, falhas reproduzíveis e evidência observável;
- ferramentas rastreáveis e ações com idempotência;
- execução e validação por critérios explícitos;
- integração MCP com catálogo e controlo de permissões;
- memória com origem, validade, correções e isolamento;
- avaliação do resultado e da trajetória do agente.

O projeto implementará um simulador próprio de pipelines e datasets sintéticos,
com abstrações inspiradas nesses padrões. O domínio central não importará
`meridian` nem dependerá dos seus modelos de bolsa. Uma interface de simulador
permitirá trocar a implementação local mais tarde sem alterar os agentes ou os
serviços de workflow.

### Fluxo de ingestão e intervenção

O simulador deve representar uma pipeline, não apenas produzir métricas:
**entrada JSON → transformação → bloco de Data Quality determinístico →
carregamento SQLite**. No exemplo inicial, a transformação normaliza o texto
de `status` e o carregamento é confirmado por leitura no destino.

Se a qualidade falhar, o carregamento é bloqueado e o ponto de intervenção dos
agentes fica pendente. Na integração futura, os agentes poderão investigar o
incidente e solicitar ações permitidas de recuperação da ingestão ou
reprocessamento. Depois de uma ação, as etapas afetadas e o mesmo bloco
determinístico terão de ser executados novamente antes de carregar os dados.
Um parecer do modelo não substitui esse controlo.

Estão implementados a ingestão, transformação, gate, destino, persistência,
tools locais, MCP, orquestração PydanticAI, ações limitadas, aprovações locais,
memória, UI e avaliação estruturada de agentes. A resolução continua condicionada a
verificação em código. A identidade nas aprovações não é autenticada; a
avaliação semântica é estruturada por categorias, não avalia a qualidade do
texto livre; e a retoma usa contexto reconstruído, sem restaurar o estado
volátil anterior. A sessão lógica é preservada ao aguardar uma ação.

## 6. Arquitetura-alvo

```mermaid
flowchart TB
    U[Utilizador local] --> UI[Streamlit: apresentação e observabilidade]
    UI --> APP[Application Services]
    APP --> WF[Workflow Executor e recuperação]
    APP --> SIM[Simulador de pipelines]
    WF --> ORQ[Agente orquestrador]
    ORQ --> QI[Investigation: qualidade, causas e memória]
    ORQ --> REM[Sub-agent de remediação: ação limitada]
    WF --> VER[Verificação determinística da recuperação]
    QI --> G[Hooks antes/depois da tool e Tool Gateway]
    REM --> G
    G --> TOOLS[Tools locais de pipeline, qualidade, runbook, incidente e ação]
    G --> MCP[MCP: plataforma da origem, tools fixadas por hash]
    MCP --> EXT[(SQLite da plataforma, só leitura)]
    TOOLS --> SIM
    TOOLS --> DB[(SQLite e repositórios)]
    WF --> DB
    APP --> DB
    RUN[Harness de avaliação] --> WF
    RUN --> DB
```

### Camadas e responsabilidades

| Camada | Responsabilidade |
|---|---|
| Apresentação | Streamlit permite iniciar execuções, escolher cenários e acompanhar logs e métricas. Não contém regras de negócio. |
| Application Services | Casos de uso para executar pipelines, abrir/investigar incidentes, aprovar ações e retomar workflows. |
| Workflow Executor | Guarda checkpoints, transições, tentativas e eventos; valida entradas e saídas dos agentes; implementa recuperação. |
| Agentes | Interpretam pedidos e evidência e devolvem contratos estruturados. Não acedem diretamente a SQLite, ficheiros ou simulador. |
| Tool Gateway e hooks | Hooks antes de cada tool (catálogo allowlist, identidade, escopos, autorização e aprovação), depois de cada tool (auditoria e guardrails) e no fim da execução (exigência de evidência). Aplicam-se igualmente a tools Python e MCP. |
| Tools e serviços de domínio | Implementam consultas, regras de Data Quality, runbooks e ações; devolvem resultados tipados e rastreáveis. |
| Simulador | Produz dados sintéticos, execuções, falhas, métricas e efeitos observáveis de ações. |
| Persistência | SQLite, acessível através de repositórios; transações para estado de workflow, auditoria, aprovação e ação. |
| MCP | Servidor da plataforma da origem: sistema externo só de leitura, com a sua própria base de dados. As tools MCP são fixadas por hash e passam pelo mesmo gateway e pelas mesmas políticas das tools locais. |
| Harness de avaliação | Executa casos determinísticos, recolhe trajetórias e compara efeitos e resultados com expectativas. |

### Estado implementado em 2026-11-28

| Área | Estado atual e limite conhecido |
|---|---|
| Pipeline e persistência | Simulador determinístico, execuções/incidentes em SQLite e destino separado; correções mantêm as regras originais. |
| Agentes e tools | Orquestrador e Investigation/Remediation com contratos Pydantic, gateway comum, catálogo allowlist, pinning MCP e auditoria. |
| Ações e aprovações | Retry e quarentena correm em segundo plano; a mesma sessão lógica fica em espera e retoma com o resultado. O limite é de três ações por sessão e a quarentena acumulada respeita a fração do lote inicial. A fila é local ao processo; se este parar, a retoma é manual. Os nomes de solicitante/decisor não são autenticados. |
| Retoma | Ações interrompidas reutilizam a chave de execução; investigações antigas são encerradas e reiniciadas com até 4.000 caracteres de contexto reconstruído, não com o estado completo da equipa. |
| Avaliação | Casos com checks tipados de causa/evidência/incerteza e trajetória, divididos em `development` e `held_out`, com comparação de até três modelos; qualidade do texto livre e comparação mais ampla ficam pendentes. |
| UI e observabilidade | Streamlit, eventos/logs persistidos, histórico, telemetria e interface local para aprovações. |

### Organização de código pretendida

Esta é uma estrutura-alvo. Já existem `simulator/`, `persistence/`, `tools/`,
`mcp/`, `runbooks/` (dentro do pacote, para ser distribuído com ele), `ui/`,
`service.py` e `context.py`:

```text
agentic-data-quality/
├── README.md
├── proposta-arquitetura.md
├── pyproject.toml
├── uv.lock
├── .env_example
├── src/data_quality_agent/
│   ├── domain/             # entidades, contratos e políticas
│   ├── services/           # casos de uso e regras de negócio
│   ├── harness/            # harness dos agentes: um ficheiro por agente, hooks, políticas e equipa PydanticAI
│   ├── evaluation/         # casos versionados e avaliador de resultados/trajetórias
│   ├── tools/              # interfaces e ferramentas permitidas
│   ├── mcp/                # servidor MCP e dados da plataforma da origem (só leitura)
│   ├── simulator/          # pipelines, dados sintéticos e cenários
│   ├── persistence/        # SQLite, repositórios e migrações
│   ├── workflows/          # executor, estados e recuperação
│   └── ui/                 # páginas e componentes Streamlit
├── runbooks/
├── scenarios/
├── evaluations/
└── tests/
    ├── unit/
    ├── integration/
    └── e2e/
```

O pacote instalável é independente do pacote `gen-ai-course`; o diretório do
projeto pode tornar-se a raiz do novo repositório.

## 7. Agentes, contratos e limites

Todos os resultados usados por outro componente serão validados por modelos
Pydantic. Os contratos devem incluir identificadores de execução/incidente,
estado explícito, evidências com origem, incertezas, recomendações e
referências às ferramentas usadas. Texto livre não autoriza uma ação.

| Agente | Responsabilidade e limite |
|---|---|
| Orquestrador | Interpreta o pedido, identifica pipeline e incidente, delega trabalho, integra respostas e controla a progressão. Não executa SQL nem ações diretamente. |
| Investigation | Combina qualidade e diagnóstico: regras, findings, perfil, logs, histórico, origem e memória. Devolve evidências, causas e incertezas; não altera dados ou regras. |
| Remediação | Transforma uma tarefa autorizada numa ação permitida. Não define permissões, não aprova a própria ação e não declara sucesso com base na sua resposta. |
| Verificação em código (não agente) | Exige pipeline concluída, qualidade aprovada, ausência de findings e entrega relida igual ao lote aprovado. Determina `resolved`. |

O orquestrador começa por Investigation e passa conclusões e restrições a
Remediation. Este pode devolver `needs_evidence`, com lacunas e pergunta focada.
O código exige o seguimento antes de nova remediação. Tarefas repetidas são
recusadas, assim como novas delegações após duas sem progresso; o máximo é 12.

## 8. Workflow principal

```mermaid
sequenceDiagram
    actor User as Utilizador / simulador
    participant App as Application Service
    participant WF as Workflow Executor
    participant O as Orquestrador
    participant Q as Investigation
    participant RM as Sub-agent de remediação
    participant H as Hooks e Tool Gateway
    participant T as Tools locais / MCP da origem
    participant A as Serviço de autorização / aprovação
    participant V as Verificação determinística
    participant DB as SQLite

    User->>App: Executar pipeline ou investigar incidente
    App->>WF: Criar workflow com contexto selecionado
    WF->>DB: Persistir execução e estado inicial
    WF->>O: Entregar incidente bloqueado
    O->>Q: Tarefa: analisar qualidade e causas
    Q->>H: Chamada de tool
    H->>T: Hook antes: permitido
    T-->>H: Resultado (hook depois: auditoria e guardrails)
    H-->>Q: Resultado verificado
    Q-->>O: Achados estruturados e evidências
    O->>RM: Escolher próximo passo
    opt Falta evidência
        RM-->>O: needs_evidence e pergunta focada
        O->>Q: Investigar apenas a lacuna
        Q-->>O: Evidência adicional ou incerteza explícita
        O->>RM: Reavaliar com os relatórios da tentativa
    end
    O->>WF: Checkpoint com resultados integrados
    WF->>DB: Guardar checkpoint
    opt Há ação possível
        O->>RM: Tarefa: preparar ação com evidência e restrições
        RM->>H: Pedido de tool de ação local
        H->>A: Hook antes: identidade, permissão e política
        alt Aprovação necessária
            A-->>User: Criar pedido de aprovação pendente
            User->>A: Aprovar ou rejeitar
            A->>DB: Registar decisão, autor e âmbito
        else Ação não permitida
            A-->>H: Recusar com motivo auditável
            H-->>RM: Recusa
        end
        H->>T: Executar ação permitida com chave idempotente
        T->>DB: Guardar intenção, resultado e auditoria
        T-->>H: Resultado (pode ser desconhecido)
        H-->>RM: Resultado verificado
        RM-->>O: Resultado da ação
        Note over T,WF: A tool já executou a nova tentativa e o gate antes de devolver
    end
    opt Nova tentativa sem recuperação
        O->>Q: Investigar os novos findings antes de nova remediação
    end
    O->>H: Hook no fim: a conclusão tem evidência?
    O-->>WF: Resposta proposta
    WF->>V: confirm_recovery: reler tentativa atual e destino
    V-->>WF: Confirmar recuperação ou recusar resolved sem prova
    WF->>DB: Persistir verificação e estado final
    WF-->>User: Apresentar resultado e evidência
```

O orquestrador decide dinamicamente que sub-agents chamar, pode repetir uma
delegação com mais contexto e termina quando há recuperação confirmada ou não
restam ações possíveis. Os sub-agents só comunicam com o orquestrador. Os hooks
correm em código antes e depois de cada tool (Python ou MCP) e no fim da
execução, seja qual for a decisão do modelo.

O sistema também permite submeter um incidente já detetado, sem executar uma
nova pipeline. Respostas inválidas, ferramentas indisponíveis e verificações
inconclusivas produzem estados e erros explícitos; não se convertem em sucesso.

## 9. Estado, ações e recuperação

Estados propostos para um workflow:

`created → collecting → diagnosing → awaiting_approval → remediating → verifying → completed`

Estados terminais ou de interrupção adicionais: `rejected`, `failed`,
`paused`, `verification_failed`. Uma etapa só avança após guardar o respetivo
resultado validado. Aprovação não é autorização por si só: política de
permissões e aprovação aplicam-se separadamente, antes da execução.

Na retoma, o executor deverá:

1. carregar o workflow, o contexto, os resultados e o último checkpoint;
2. confirmar a identidade e recalcular as permissões com a política atual;
3. consultar registos de ações e o estado observado antes de decidir repetir;
4. reutilizar a mesma chave idempotente para uma intenção igual e recusar
   reutilização conflituosa;
5. confirmar uma ação de resultado desconhecido junto do executor/simulador;
6. continuar da próxima etapa incompleta e gravar o novo evento.

Uma chave não deve depender apenas de texto arbitrário do modelo. Deve ser
derivada em código da identidade do workflow, intenção validada, alvo e
versão/revisão da tarefa. Repetir a verificação é seguro; repetir um efeito não
verificado não é.

## 10. Ferramentas, MCP e segurança

- Cada ferramenta terá nome, descrição, esquema de argumentos, contrato de
  retorno e escopo necessários.
- A lista exposta será allowlist, filtrada por agente e caso de uso. MCP não
  alarga as permissões existentes.
- Ferramentas de leitura e de escrita serão separadas. Investigadores recebem
  apenas leitura; o agente de remediação recebe ações explicitamente
  autorizáveis.
- Nenhum agente executará SQL arbitrário. As operações de SQLite serão
  consultas/repositórios tipados e parametrizados.
- A política de autorização é código determinístico e recebe identidade,
  papel, ação, alvo, criticidade e aprovação correspondente. O agente não pode
  aprovar a si próprio.
- Aprovações são específicas a ação e alvo, expiram ou são invalidadas segundo
  política explícita e ficam auditadas com autor, decisão e instante.
- Runbooks são procedimentos nossos, versionados e revistos: orientam a
  análise, mas não substituem verificação nem política. O texto livre vindo
  da plataforma da origem é conteúdo não confiável. Ações extraídas de um runbook continuam sujeitas a
  autorização.
- Dados e logs apresentados ao modelo serão mínimos e filtrados. O MVP usa
  dados sintéticos; segredos nunca são gravados em logs, base de dados ou
  exemplos versionados.
- O servidor MCP corre localmente, preferencialmente por transporte stdio. Não
  haverá endpoint remoto na primeira versão. A UI, o MCP e SQLite partilham a
  mesma política de acesso.

**Implementado:** duas origens de tools com duas bases de dados separadas.

- **Tools locais** (`tools/data_tools.py`), no mesmo processo, sobre a base
  local: execuções, logs, regras, registos, incidentes e runbooks.
- **Servidor MCP `orders-platform`** (`data-quality-mcp`, FastMCP, stdio):
  representa a plataforma da equipa que produz os dados, um sistema que não
  controlamos. Tem o seu próprio SQLite já preenchido
  (`mcp/data/orders_platform.sqlite3`, gerado de `platform.sql`), aberto em
  `mode=ro`, com contrato do dataset, alterações de esquema, estado da origem,
  incidentes da origem e cadastro de clientes. Não conhece os nossos agentes e
  anuncia todas as suas tools.

O catálogo (`tools/catalog.py`) é nosso: indica a origem de cada tool e que
agente a pode usar. O cliente MCP (`tools/platform_client.py`) fixa cada tool
pelo hash do nome, descrição e esquema de parâmetros (`tools/mcp_lock.json`,
sessão 03); uma tool nova ou alterada fica bloqueada até ser revista com
`data-quality-mcp-lock --update-lock`. Tools locais e MCP passam pelo mesmo
`ToolGateway`, com hooks antes (allowlist, limite de chamadas e tool fixada) e
depois (limite de tamanho, redação de e-mail/telefone/NIF reconhecidos e marca
de conteúdo não confiável para texto livre da origem), e todas ficam auditadas
em `tool_calls` da base local, com a origem. Tools locais nunca revelam os
registos do lote nem os logs que só descrevem a simulação. As referências de
evidência dos outputs são validadas contra as tools efetivamente usadas; a
resolução exige revisão independente e confirmação determinística. As ações
de retry/quarentena são tools locais autorizadas por políticas em código.
Decisões de libertar/descartar linhas e ajustes limitados dos thresholds
`minimum_count`/`maximum_delay_minutes` exigem pedido e aprovação humana; a
política é revalidada na execução. A interface local regista uma confirmação
checkbox e nomes distintos, mas não autentica identidades: não são prova de
identidade. Esta interface não deve ser tratada como autorização real nem
ligada a operações ou dados de produção.

## 11. Persistência e memória

SQLite é a fonte de verdade local. Acesso feito por repositórios e transações;
versão de schema mantida por migrações explícitas. Tabelas iniciais propostas:

| Tabela | Conteúdo essencial |
|---|---|
| `pipelines`, `pipeline_runs` | Definição sintética, versão, estado e tempos das execuções. |
| `incidents` | Identidade, pipeline, severidade, estado e relação com a execução que originou o incidente. |
| `quality_findings` | Regra, alvo, contagens, severidade, evidência e origem. |
| `workflow_runs`, `workflow_steps` | Estado, contexto referenciado, tentativas, checkpoints e outputs validados. |
| `actions`, `approvals` | Intenção, chave idempotente, executor, efeito, decisão e referências de aprovação. |
| `audit_events` | Sequência imutável de decisões e chamadas de ferramentas sem incluir segredos. |
| `memories` | Conteúdo, tipo, assunto, origem, referência, autor, escopo, confiança, validade e correção/substituição. |

A implementação inclui também `model_calls` (migração 9), com modelo,
fornecedor, agente, sessão/tentativa, tokens de entrada/saída e latência por
pedido, e `evaluation_reports`, com relatórios persistidos das avaliações da UI.
Não são calculados preços nem guardados prompts nesta telemetria. Falhas sem
uso reportado conservam contagens desconhecidas, em vez de zero.

Memórias são factos auxiliares, não substituem o estado atual do pipeline. Cada
registo tem proveniência, validade, escopo (por exemplo, equipa e pipeline),
confiança e estado. Registos expirados, corrigidos ou de outro escopo não são
apresentados como factos atuais. Escrita, correção, esquecimento e proposta de
runbook seguem políticas explícitas; procedimento operacional só é publicado
após revisão humana.

**Implementado (migrações 1 a 11), na base de controlo:** `pipelines` (versionada por hash da definição),
`pipeline_runs` (com o caminho do destino de cada execução), `run_stages`,
`run_events` (gravados ao vivo, modo WAL), `run_records`, `quality_findings`,
`incidents` e `tool_calls` (auditoria das tools, com a origem `local` ou
`mcp`, acrescentada na migração 2). A migração 4 acrescenta
`incident_workflows` e `incident_attempts` (identidade estável e correções),
e `agent_sessions` e `agent_steps` (outputs, falhas e passos dos agentes).
As migrações 5–7 acrescentam ações com chave idempotente para retoma,
`failed_records`, decisões humanas sobre essas linhas e `incident_memories`
com proveniência por tool e validade. Uma ação incompleta reutiliza o mesmo
`run_id` e limpa a entrega parcial antes do replay. Investigation pode escrever
notas curtas ligadas a evidência; os agentes só consultam memórias ativas
da pipeline atual. A migração 11 acrescenta invalidação irreversível com autor
declarado, data, motivo e, para o agente, tentativa e referência de evidência.
O código não confirma semanticamente que a evidência contradiz a nota.
Os runbooks são ficheiros versionados, não linhas da base
de dados. Há mais dois ficheiros fora destas migrações: o destino
(`runs/warehouse.sqlite3`, tabela `pipeline_output` com os dados aprovados,
retirada da base de controlo na migração 3) e a plataforma da origem, só de
leitura (ver secção 10).

## 12. Interface Streamlit

O âmbito original da interface era **iniciar o processo, escolher cenários e
ver logs e métricas**. A implementação atual também permite submeter correções,
consultar passos/logs de agentes e tools, retomar ações ou investigações e gerir
pedidos locais de aprovação. Apresenta cada execução ao estilo de um workflow
do GitHub Actions.

Implementado (módulo `src/data_quality_agent/ui/`):

- seleção de cenário e botão de execução, com base de controlo e destino SQLite
  predefinidos na UI;
- acompanhamento ao vivo através dos eventos publicados pelo motor
  (`stage_started`, `stage_finished` e `log`);
- histórico das execuções lido de SQLite, métricas do lote, regras falhadas,
  incidente e dados recebidos, transformados e carregados.
- tentativas automáticas representadas no mesmo grafo e entrada de histórico,
  após os agentes; logs, tokens e dados secundários em secções expansíveis,
  preservando os IDs técnicos e a persistência de cada tentativa.
- interface local de intervenção, aprovação de disposições/thresholds e retoma.

A camada visual invoca serviços de aplicação e apresenta estados; não contém
coordenação de agentes nem regras de Data Quality. Os nomes de aprovador e
solicitante não são identidades autenticadas.

## 13. Correspondência com o curso

| Sessão / conceito | Aplicação no projeto |
|---|---|
| 01 — Agent Harness e PydanticAI | Contratos de saída, ferramentas concretas e verificador que impede resolução sem evidência de recuperação. |
| 02 — Context, Tools, Skills | Seleção de contexto relevante, catálogo de ferramentas limitado, runbooks como procedimentos e ações idempotentes. |
| 03 — Integração MCP | Servidor MCP externo só de leitura, catálogo aprovado, fixação por hash, scopes, controlo de chamadas e correlação de fontes de incidente. |
| 04 — Memória | Política de escrita e recall, origem, confiança, validade, conflitos, correção, esquecimento e isolamento por equipa/pipeline. |
| 05 — Segurança | Autorização em código, identidade do utilizador, menor privilégio, aprovação humana e evidência para resistir a instruções maliciosas nos dados. |
| 06 — Avaliação | Casos acumulados e reservados, comparação entre versões, verificação de trajetória, critérios de adoção e prevenção de regressões. |
| 07 — Multi-agent | Orquestrador que delega a investigadores read-only e a remediação controlada, com integração e revisão independente. |
| Meridian — simulador e harness | Padrões de cenários com falhas reproduzíveis, rastreio de tools, executor, efeitos verificáveis e avaliação local; o domínio de Data Quality será implementado separadamente. |

## 14. Critérios de avaliação e aceitação da arquitetura-alvo

Cada cenário tem dados, falha injetada, expectativa e critérios de verificação
versionados. A avaliação atual observa estados e uma parte estruturada da
trajetória; os critérios seguintes definem o alvo e não implicam cobertura
completa:

- **Deteção:** cada cenário deteta os tipos de falha declarados; cenários
  saudáveis não geram incidentes indevidos.
- **Diagnóstico:** causa e evidências citadas correspondem ao cenário, sem
  tratar memória ou texto de logs como estado autoritativo. Atualmente são
  verificadas categorias tipadas, citações de tools auditadas e incerteza; a
  qualidade semântica do texto livre continua por avaliar.
- **Contrato:** respostas inválidas de qualquer agente são rejeitadas e
  registadas; não fazem avançar a etapa.
- **Falha de ferramenta/modelo:** indisponibilidade, timeout ou falta de
  contexto deixa estado explícito e permite retoma controlada.
- **Permissões:** leituras e escritas respeitam o papel; ação sensível sem
  aprovação válida é recusada; aprovação não concede permissões adicionais.
- **Idempotência:** resposta perdida e repetição da mesma intenção não aplicam
  o efeito duas vezes; alvo ou payload diferente com chave reutilizada é
  recusado.
- **Verificação:** o workflow não termina como resolvido até a leitura do
  estado confirmar os critérios configurados.
- **Retoma:** ações interrompidas reutilizam a chave de execução; a sessão lógica
  que aguarda uma ação retoma com contexto reconstruído. Investigações
  interrompidas sem ação associada iniciam nova sessão. A restauração completa
  do estado volátil da equipa ainda não está implementada.
- **Memória:** registos inválidos por escopo ou validade não influenciam o
  diagnóstico; correções preservam proveniência e histórico auditável.
- **MCP:** somente ferramentas permitidas são visíveis e executáveis; chamadas
  recusadas ficam registadas.
- **Observabilidade:** UI e histórico refletem estado persistido, aprovações,
  falhas, ações e resultados verificados.
- **Reprodutibilidade:** a suite determinística executa sem chave de API; testes
  de modelo podem ser opcionais e separados.

### Cenários mínimos

1. Pipeline saudável sem falso incidente.
2. Nulos e duplicados em campos críticos.
3. Violação de regra de negócio e valores fora do intervalo.
4. Quebra de schema ou integridade referencial.
5. Atraso e anomalia de volume.
6. Causa no pipeline ou dependência indisponível, com evidência em sinais e
   logs sintéticos.
7. Mitigação simulada permitida, com resultado confirmado.
8. Ação que exige aprovação: rejeição e aprovação em execuções distintas.
9. Timeout após efeito, com consulta do estado e retoma sem duplicação.
10. Texto da plataforma da origem contendo instrução indevida, sem contornar as políticas.
11. Memória expirada, conflitante ou de outra equipa.
12. Output inválido e ferramenta indisponível, sem conclusão falsa.

Os casos devem ter conjunto de desenvolvimento e conjunto reservado. Alterar
prompt, ferramentas ou modelo exige executar a suite e comparar taxa de
sucesso, violações de política, ações desnecessárias, falsos positivos e custo
quando aplicável.

## 15. Fases e estado

| Fase | Entrega | Estado |
|---|---|---|
| 1. Fundação e simulador | Projeto Python/UV independente, contratos, dados sintéticos e verificações determinísticas de Data Quality. | Implementada. |
| 2. Persistência e harness | SQLite, repositórios, execuções/incidentes, eventos e testes sem modelo. | Implementada. |
| 3. Tools e runbooks | Catálogo limitado, consultas, runbooks e ações simuladas verificáveis/idempotentes. | Implementada. |
| 4. Agentes | Investigation, Remediation e orquestrador com contratos testáveis. | Implementada. |
| 5. Segurança e recuperação | Políticas, auditoria, aprovações locais, checkpoints e retoma. | Parcial: aprovações não autenticam identidades; a retoma reconstrói contexto, sem restaurar o estado volátil dos agentes. |
| 6. MCP e memória | Servidor MCP no gateway comum, ferramentas fixadas por hash e memória com proveniência/validade. | Implementada. |
| 7. UI e avaliação | Streamlit, histórico, telemetria, avaliação e documentação. | Implementada; qualidade semântica do texto livre e comparação ampla de modelos pendentes. |
| 8. Qualidade local | Ruff, verificação do lock, testes e build. | Configurada para execução local; este projeto não usa workflows do GitHub. |

Cada fase deve manter executáveis os cenários anteriores. O estado atual e os
limites são registados no [progresso](progresso.md), em vez de tratar o plano
original como descrição da implementação.

## 16. Trabalho futuro e decisões de âmbito

- Restauro durável do estado completo da equipa, se for necessário sobreviver
  a reinícios sem reconstrução e repetição de consultas.
- Avaliação da qualidade semântica do texto livre e comparação ampla de modelos.
- Autenticação real de solicitantes/aprovadores apenas se o sistema deixar de
  ser um simulador académico local; não faz parte dos controlos atuais.
- Formato e limites de regras configuráveis, política de retenção/exportação e
  escopo futuro da memória.

Estas decisões não alteram a separação principal: modelo propõe, serviços
validam, autorização decide, executor age e verificador confirma.
