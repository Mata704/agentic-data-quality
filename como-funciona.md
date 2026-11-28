# Como vai funcionar o projeto

Este guia explica a ideia de forma simples. A maior parte do fluxo descrito
abaixo **ainda será desenvolvida**. Para acompanhar o estado real do projeto,
consulta o [registo de progresso](progresso.md).

## 1. Qual é a ideia?

Imagina uma empresa que recebe diariamente uma lista de encomendas. Antes de
usar esses dados em relatórios, é importante verificar se estão corretos:

- Todas as encomendas têm cliente?
- Há encomendas repetidas?
- Os valores estão dentro dos limites esperados?
- Os dados chegaram a tempo?

O projeto simula uma **pipeline de ingestão**, com dados fictícios: recebe um
lote JSON, transforma os registos, verifica a qualidade e carrega os dados
aprovados em SQLite. Quando surgir um problema, os futuros agentes vão
intervir **a meio da pipeline**, antes do carregamento, para investigar e
solicitar ações. A pipeline não avança só porque um agente diz que está tudo bem.

## 2. Esquema geral

O seguinte esquema mostra o **funcionamento pretendido**, não o que já está
todo implementado:

```mermaid
flowchart TD
    A[Utilizador escolhe uma situação] --> B{Como começa?}
    B -- Executar cenário --> T[Ingestão do lote JSON]
    B -- Comunicar incidente --> F[Registar incidente e evidências]
    T --> U{Ingestão concluída?}
    U -- Não --> F
    U -- Sim --> W[Transformar e normalizar os registos]
    W --> C[Bloco de Data Quality determinístico]
    C --> D{Há problema?}
    D -- Não --> LOAD[Carregar dados aprovados no destino SQLite]
    LOAD --> V{Carregamento confirmado?}
    V -- Sim --> E[Apresentar resultado confirmado]
    V -- Não --> S[Manter problema por resolver e apresentar motivo]
    D -- Sim: bloquear carregamento --> F
    F --> G

    subgraph AG[Intervenção dos agentes]
        G((Orquestrador))
        G <-->|tarefa / evidência| QA[Sub-agent<br/>Investigation: qualidade e diagnóstico]
        G <-->|tarefa / pedido de ação| RM[Sub-agent<br/>Remediação]
    end

    subgraph TL[Camada de tools - controlada por hooks em código]
        HB{Hook antes da tool:<br/>tool permitida a este agente<br/>e política satisfeita?}
        TP[Tools locais - base SQLite local:<br/>execuções, logs, regras, registos, incidentes, runbooks]
        MCP[Servidor MCP - plataforma da origem, só leitura:<br/>contrato, alterações de esquema, estado da origem, clientes]
        HA[Hook depois da tool:<br/>auditoria e guardrails]
    end

    QA -->|chamada de tool| HB
    RM -->|pedido de ação| HB
    HB -- Consulta permitida --> TP
    HB -- Consulta permitida --> MCP
    TP --> HA
    MCP --> HA
    HA -->|resultado verificado| AG
    HB -- Recusada --> K[Recusar e devolver motivo ao agente]
    K --> AG

    HB -- Ação permitida --> L{Precisa de aprovação humana?}
    L -- Sim --> M{Pessoa aprova?}
    M -- Não --> N[Não executar, registar decisão e informar o orquestrador]
    N --> G
    M -- Sim --> O[Executar ação simulada através de uma tool local]
    L -- Não --> O
    O --> HA
    O --> P[Repetir as etapas afetadas e o bloco de Data Quality]
    P -->|nova evidência| G
    G --> HF{Hook no fim da execução:<br/>a conclusão tem evidência?}
    HF -- Não --> G
    HF -- Sim --> Q{Qualidade e entrega confirmadas por código?}
    Q -- Sim --> E
    Q -- Não, sem mais opções --> S
```

Os agentes **nunca acedem diretamente** aos dados, às bases SQLite ou ao
simulador: tudo passa por tools. E todas as chamadas de tools passam por
**hooks**, que são verificações em código executadas sempre, seja qual for a
decisão do modelo.

Há **três bases de dados com papéis diferentes**:

| | Destino | Base de controlo | Plataforma da origem (via MCP) |
|---|---|---|---|
| O que é | O "data warehouse" que recebe os dados | O que a nossa pipeline regista sobre si própria | Um sistema da equipa que envia as encomendas |
| Controlo | Só a etapa de carregamento escreve, e só dados aprovados | Nosso: lemos e escrevemos | Não é nosso: já tem dados e só a consultamos |
| Exemplos | Encomendas aprovadas | Execuções, logs, regras falhadas, incidentes, auditoria | Contrato do dataset, alterações de esquema anunciadas, estado da origem, incidentes da origem, cadastro de clientes |

O orquestrador **não segue uma ordem fixa**. Funciona como um coordenador:
recebe o incidente, decide que sub-agents chamar, recebe os resultados e decide
o passo seguinte. Começa por Investigation e consulta Remediation; pode pedir
uma investigação focada quando falta evidência ou após novos findings.

```mermaid
flowchart LR
    I[Incidente] --> O((Orquestrador))
    O --> QA[Investigation]
    QA -- achados e causas --> O
    O --> RM[Remediation]
    RM -- ação ou evidência em falta --> O
    O -- pergunta focada --> QA
    O --> R[Verificação final determinística]
```

Os números indicam um percurso típico, não uma sequência obrigatória. Os
sub-agents **só falam com o orquestrador**: não se chamam uns aos outros.

### O que acontece numa chamada de tool

```mermaid
sequenceDiagram
    participant SA as Sub-agent
    participant HB as Hook antes da tool
    participant T as Tool local ou tool MCP
    participant HA as Hook depois da tool
    participant DB as Auditoria (base local)

    SA->>HB: Quero usar a tool X com estes argumentos
    alt Tool não permitida ou argumentos inválidos
        HB->>DB: Registar recusa e motivo
        HB-->>SA: Recusado, com motivo
    else Permitida
        HB->>T: Executar com a identidade do utilizador
        T-->>HA: Resultado
        HA->>DB: Registar chamada, argumentos e resultado
        HA-->>SA: Resultado filtrado pelos guardrails
    end
```

| Hook | Quando corre | O que verifica |
|---|---|---|
| Antes da tool | Antes de cada chamada | A tool está na allowlist deste agente? Se for MCP, a descrição foi revista? O orçamento e os argumentos são válidos? A política da ação permite executá-la? |
| Depois da tool | Depois de cada chamada | Regista a chamada e passa resultado e erros pelos guardrails: redação de e-mail, telefone e NIF reconhecidos, limite de tamanho e marca de conteúdo não confiável. |
| Fim da execução | Antes da resposta final | A conclusão tem evidência de tools? Uma recuperação só é aceite se a revalidação a confirmar. |

Cada sub-agent só tem acesso às tools de que precisa, locais e MCP, definidas
na lista `TOOLS` do seu ficheiro em `harness/`. **As tools de consulta e as duas
ações automáticas já existem.** Nenhuma tool devolve os registos do lote aos
agentes: só regras, contagens, posições de linhas, perfis e logs.

| Sub-agent | Tools locais (o que aconteceu na pipeline) | Tools MCP (o que diz a origem) | Estado |
|---|---|---|---|
| Investigation | Regras, findings, perfil, resumo, logs, histórico, comparação com sucesso, incidente, runbook e memória. | Contrato, alterações de esquema, estado da origem e incidentes da origem. | Disponível |
| Remediação | Incidente e runbook; `retry_ingestion` agenda uma nova leitura e `quarantine_failed_records` retém poucos registos inválidos. | Estado da origem e incidentes da origem. | Disponível; a política das ações é verificada em código |
| Orquestrador | Nenhuma tool de dados; recebe um resumo curto do incidente e delega. | — | Disponível |

Uma falha na pipeline ou numa ferramenta também deve ser apresentada como tal.
Se o sistema não conseguir confirmar o resultado, não deve dizer que o problema
ficou resolvido.

## 3. O que vai acontecer, passo a passo?

### Passo 1 — Escolher uma situação

A pessoa pode fornecer um ficheiro JSON local e escolher um cenário, ou usar
os dados fictícios já incluídos. Exemplos de cenários:

- execução normal;
- encomendas duplicadas;
- dados em falta;
- serviço de origem indisponível.

Também está previsto iniciar a investigação a partir de um incidente já
detetado, sem executar uma nova pipeline.

### Passo 2 — Executar e verificar os dados

O simulador lê os dados, faz uma transformação simples (normalizar o texto
de `status`) e entrega o lote a um bloco separado de regras determinísticas.
Esse bloco não usa IA: verifica os dados com critérios explícitos.

Se todas as regras passarem, os dados são carregados em SQLite e relidos para
confirmar o carregamento. Se houver problemas, os dados **não chegam ao destino**:
a pipeline fica bloqueada no ponto onde os agentes irão intervir.

Se a origem estiver indisponível, a execução falha e as verificações de
qualidade ficam marcadas como não executadas, em vez de aparecerem como
aprovadas.

### Passo 3 — Guardar e investigar o incidente

Cada execução fica guardada em SQLite: etapas, logs, lote recebido e
transformado, resultado de cada regra e o incidente. É este contexto que os
agentes vão consultar através das tools, mesmo noutro processo. O
**orquestrador** — o agente que
coordena o trabalho — vai gerir uma equipa de **sub-agents** especialistas:

| Sub-agent | O que deverá fazer |
|---|---|
| Investigation | Combinar a análise de qualidade com logs, histórico e contexto da origem; explicar causas e incertezas. |
| Remediação | Solicitar uma ação simulada permitida, quando houver informação suficiente. |

Como o orquestrador gere estes sub-agents:

1. **Pede a investigação inicial.** Investigation analisa a tentativa atual.
2. **Delega tarefas concretas.** Cada sub-agent recebe apenas a tarefa, a
   evidência necessária e as ferramentas que pode usar.
3. **Consulta Remediation.** Este indica uma ação, correção humana ou evidência
   em falta, com uma pergunta concreta para Investigation.
4. **Junta e avalia os resultados.** Se faltar evidência ou houver conclusões
   contraditórias, volta a delegar com perguntas mais precisas.
5. **Controla o progresso.** Após uma ação falhada, investiga os novos findings.
   O código bloqueia tarefas repetidas e novas delegações após duas sem progresso.
   A recuperação é confirmada em código, sem um agente revisor.

O orquestrador não executa ações nem altera dados diretamente. Os sub-agents de
investigação só consultam informação. Mesmo quando o orquestrador decide
avançar, as permissões, as aprovações e o bloco de Data Quality continuam a ser
verificados em código.

### Passo 4 — Usar tools, MCP e hooks

Os sub-agents usam **tools** para obter informação, como consultar resultados
da pipeline ou ler um runbook. Um **runbook** é um procedimento documentado que
sugere como investigar ou tratar um problema.

- **Tools locais:** funções do projeto que só leem a base local e devolvem
  pouca informação de cada vez (regras, posições das linhas afetadas, métricas,
  logs, estado das etapas), com referências para a evidência usada.
- **Runbooks:** ficheiros versionados com sinais, investigação, causas e
  remediações possíveis, associados a cada tipo de regra.
- **Servidor MCP:** representa a plataforma da equipa que envia os dados, um
  sistema que não controlamos e que já tem dados próprios num SQLite só de
  leitura. Responde a perguntas como "qual é o contrato deste dataset?",
  "houve alguma alteração de esquema anunciada?", "a origem está com
  problemas?" ou "este cliente existe?".
- **Hooks:** verificações em código que correm antes e depois de cada tool e
  no fim de cada execução (ver a tabela na secção 2). As tools só fazem o seu
  trabalho; os controlos estão todos nos hooks, tal como na sessão 05 do curso.

O servidor MCP não conhece os nossos agentes; somos nós que decidimos quem usa
cada tool. Como a descrição de uma tool MCP pode mudar sem aviso, cada uma é
revista e fixada por hash (sessão 03 do curso); se mudar, fica bloqueada. Uma
tool MCP passa pelos mesmos hooks que uma tool local, e todas as chamadas,
incluindo as bloqueadas, ficam registadas na base local. **Já existem** as
tools de consulta, os runbooks, o servidor MCP e os hooks antes e depois da
tool. Os agentes já validam os outputs e recusam referências não observadas
nas tools; uma resolução exige qualidade e entrega verificadas.

### Passo 5 — Decidir se é possível agir

O agente de remediação pode pedir retry ou quarentena automáticos. O serviço
verifica em código o tipo/status da execução, orçamento de retry, estado da
origem ou limite e regras da pipeline. As duas ações são agendadas em segundo
plano e a sessão lógica fica em espera. A aprovação humana não é usada para
contornar estas políticas.

Libertar ou descartar uma linha falhada segue outro fluxo: uma pessoa cria um
pedido na interface e uma pessoa diferente decide. Ao aprovar, o serviço volta
a verificar que a linha continua `held` e só altera a disposição na tabela
`failed_records`; não carrega a linha no warehouse. A interface local não tem
autenticação: nomes e checkbox de confirmação são apenas declarações, não
provas de identidade.

A mesma interface permite pedir alteração limitada dos thresholds gerais:
`minimum_count` entre 1 e 1000 ou `maximum_delay_minutes` entre 0 e 1440.
Outro decisor aprova; a política volta a validar regra, intervalo e valor
anterior. A alteração cria uma nova versão para execuções futuras e não
reescreve as regras de tentativas já guardadas. Não é permitido alterar regras
ao nível das linhas nem desligar regras.

### Passo 6 — Confirmar o resultado

Depois do retry ou da quarentena, a pipeline determinística volta a correr e o
mesmo bloco de Data Quality tem de passar novamente antes de carregar os dados.
A recuperação exige sucesso, qualidade aprovada, ausência de findings e dados
relidos do destino iguais aos aprovados. Não depende do parecer de um modelo.
À saída do orquestrador, antes de persistir o resultado final e o mostrar na UI,
o serviço volta a ler essa evidência e confirma a resposta. O passo `verification`
guarda o estado proposto e o confirmado. Uma proposta `resolved` sem recuperação
é recusada e a investigação fica com erro explícito, nunca como resolvida.

Se a ação falhar, se os dados continuarem incorretos ou se não for possível
confirmar o efeito, o problema permanecerá por resolver.

Quando o resultado chega, o serviço retoma a mesma sessão lógica com o
histórico e as ações guardadas. Se o Data Quality falhar de novo, Investigation
analisa os novos findings antes de Remediation decidir o próximo passo. Para
evitar ciclos, a sessão permite no máximo três ações automáticas; se não houver
recuperação, termina por resolver e pede revisão humana. A quarentena acumulada
nessa sessão também não pode exceder a fração permitida para o lote inicial.

### Passo 7 — Mostrar e guardar o histórico

A interface Streamlit serve para iniciar o processo, escolher o cenário e ver
logs e métricas. Mostra a execução como um fluxo de etapas: as etapas em fila,
a etapa em curso a amarelo e as concluídas, falhadas ou ignoradas, cada uma
com os seus logs. **Esta parte já existe.**

O histórico de execuções já é lido de SQLite. A intervenção apresenta também
os passos dos agentes e as tools usadas. As investigações e as tentativas de
correção do mesmo incidente ficam guardadas na base de controlo.

A UI está organizada em Execuções, Avaliação e Observabilidade. Permite
carregar/colar um lote próprio, corrigir incidentes, gerir os pedidos de
aprovação previstos e consultar memória. Logs podem ser pesquisados e
exportados por tentativa; avaliações têm histórico e logs por
caso. Os pedidos aos modelos guardam tokens de entrada/saída, modelo utilizado
e latência, sem custos monetários. Consumo desconhecido ou anterior à medição
é assinalado, nunca inventado.

Retry e quarentena criados pelos agentes aparecem como continuação do mesmo
grafo, depois do bloco dos agentes, sem outra entrada no histórico. Logs,
tokens e dados secundários podem ser abertos e fechados em secções próprias.
Os IDs distintos continuam guardados para auditoria/idempotência; correções
manuais mantêm as suas próprias entradas. Investigações partilhadas mantêm
os seus passos e relatório na tentativa onde começaram.

Na UI, a base de controlo é sempre `runs\pipelines.sqlite3`, relativa à pasta
de execução, sem campo para escolher outra base.

O histórico não tem filtros adicionais e os cartões são compactos. O botão
**Clean** pede confirmação e limpa o controlo, o warehouse e os dados das
avaliações da pasta, repondo também a sessão visual. Preserva os esquemas e
os dados de origem/exemplos; deve ser usado sem execuções em curso.

Se uma execução for interrompida, o sistema deverá conseguir retomá-la:
recuperar o estado, verificar novamente as permissões e confirmar se uma ação
já foi executada antes de tentar repeti-la.

## 4. Um exemplo completo

**Cenário futuro:** algumas encomendas aparecem duplicadas.

1. A pessoa fornece ou seleciona um lote e inicia a pipeline simulada.
2. Uma regra identifica que existem identificadores de encomenda repetidos.
3. A pipeline bloqueia o carregamento e emite um incidente com a regra e os
   registos afetados.
4. O orquestrador delega a análise de qualidade e causas ao Investigation.
5. Este consulta evidências e runbooks e devolve os resultados ao orquestrador.
   Remediation pode pedir evidência adicional; o orquestrador encaminha a pergunta
   focada e devolve a resposta antes de nova decisão.
6. Se houver, o orquestrador delega ao sub-agent de remediação a preparação de
   um pedido de ação. Retry e quarentena são executados apenas quando a
   política permitir; disposição de linhas e alterações de thresholds exigem
   pedidos e decisão humana separados.
7. O sistema verifica a permissão em código. Aprovação humana não substitui
   essa autorização.
8. Se a ação for autorizada, executa-a e volta a processar e verificar o lote.
9. O código verifica a qualidade e os dados relidos do destino. Se
   os dados passarem as regras e o carregamento for confirmado, o incidente
   fica resolvido; caso contrário, o orquestrador pode tentar outra abordagem
   ou manter o carregamento bloqueado e explicar o que continua por resolver.

A investigação e a submissão manual de um lote corrigido já existem. Cada
correção cria outra tentativa do mesmo incidente e repete o gate com as
regras originais, sem repetir as falhas sintéticas.

## 5. Como será desenvolvido?

| Fase | O que vamos construir | Estado |
|---|---|---|
| 1. Fundação e simulador | Projeto UV, ingestão JSON, transformação, bloco de qualidade e carregamento SQLite. | **Implementação inicial disponível**, com ponto de intervenção pendente. |
| 2. Persistência e avaliação | Guardar execuções, incidentes e contexto bloqueado; criar casos de avaliação reproduzíveis. | **Persistência e casos versionados disponíveis**, com verificação dos resultados determinísticos e das trajetórias dos agentes. |
| 3. Ferramentas e runbooks | Disponibilizar consultas, procedimentos e ações simuladas verificáveis. | **Consultas, runbooks e duas ações automáticas disponíveis.** |
| 4. Agentes | Criar o orquestrador e os sub-agents especialistas com PydanticAI. | **Disponíveis**, com o harness em `harness/` (um ficheiro por agente), tools filtradas, outputs tipados e verificação de evidências. |
| 5. Segurança e retoma | Aplicar permissões, aprovações, registo de decisões e recuperação após interrupções. | **Allowlist, políticas, aprovações de disposições/thresholds e retoma idempotente disponíveis**; autenticação real por fazer. |
| 6. MCP e memória | Integrar ferramentas MCP locais e memória com origem e validade. | **Servidor MCP e memória por pipeline com proveniência/expiração disponíveis.** |
| 7. Interface e avaliação completa | Interface Streamlit para iniciar, escolher cenários e ver logs e métricas; testar o fluxo de ponta a ponta. | **Interface e avaliação estruturada disponíveis**, com comparação de até três modelos, casos de desenvolvimento e regressão reservada; avaliação da qualidade do texto livre por fazer. |

As fases serão validadas com testes à medida que forem construídas. A descrição
mais técnica está na [proposta de arquitetura](proposta-arquitetura.md).

## 6. O que já posso experimentar?

Hoje é possível executar a pipeline pela linha de comandos ou pela interface
Streamlit, receber um JSON local (no CLI ou na UI) e acompanhar as etapas e os logs. Os
lotes aprovados são efetivamente guardados em SQLite. Os lotes com problemas
ficam bloqueados, e todo o seu contexto fica na base local. As tools locais e
o servidor MCP da plataforma da origem já deixam consultar esse contexto e os
dados externos.

As instruções de instalação, execução e teste estão no [README](README.md).
Já existem os agentes, a investigação de incidentes e a submissão de
correções no frontend, com ficheiro ou texto JSON. O agente de remediação já
pode agendar uma nova ingestão quando a origem está disponível ou uma
quarentena de poucos registos inválidos (até 5 %). A sessão lógica fica em
espera sem manter os agentes ativos e é retomada quando chega o resultado.
A nova tentativa volta a passar pelo gate. A interface
também permite retomar ações ou investigações interrompidas e criar pedidos de
aprovação de disposição de linhas ou alteração dos thresholds permitidos.
Durante a investigação, os especialistas consultam memória ativa da pipeline e
Investigation pode guardar notas com evidência/validade. Uma pessoa pode
invalidar uma nota pela interface; Investigation também pode invalidar uma
nota ativa que considere contrariada por evidência da tentativa atual.
O histórico mantém o motivo e a origem da decisão. O código verifica a
referência à tool, não a correção semântica da conclusão do agente.

O serviço reconstrói o contexto a partir dos passos e ações guardados, mas não
restaura as mensagens internas nem o estado volátil dos agentes (como tarefas,
orçamento de delegações ou perguntas pendentes). Após uma paragem do processo,
a recuperação é manual; uma investigação sem ação associada é reiniciada numa
sessão nova. Os nomes e
a checkbox das aprovações são autorrelatados e não autenticam utilizadores.

O projeto usa dados fictícios. Os agentes usam a configuração OpenAI do curso
e estão desligados por omissão: ativá-los implica enviar ao fornecedor
remoto o contexto e as consultas selecionadas pelas tools.
