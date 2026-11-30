# Revisão crítica de QA — PostgreSQL

Base `6d7161b` da release `release/sem-api-empresarial`, em HEAD destacado. As alterações do R2 e os relatórios anteriores permanecem na árvore. O [plano de revisão crítica](rubrica-plano-revisao-critica.md) define o oráculo de isolamento, integridade e recuperação.

## Arquitetura

Auth, Core, Eventing, Notification e Observability usam motores SQLAlchemy com psycopg e pool com `pool_pre_ping`. Alembic aplica migrações separadas por banco. O Compose de produção e staging declara PostgreSQL na rede interna sem publicar porta. A identidade padrão de runtime e a de migrations recebem o mesmo usuário do bootstrap do PostgreSQL. O isolamento de workspaces é aplicado por consultas e permissões no Core, com chaves estrangeiras, unicidade e gatilhos de imutabilidade no banco. O backup usa dump customizado por banco, manifesto e um arquivo separado de roles.

## Triagem antes da execução

P = aplicável prioritário, S = aplicável secundário, A = adaptar, C = coberto, N = não aplicável, B = bloqueado. Cr = crítica, Al = alta. Custo baixo usa leitura de código ou consulta simples, médio usa PostgreSQL descartável e alto exige operador, rede ou decisão.

| ID | Triagem | Gravidade | Mecanismo, hipótese, impacto e expectativa | Cobertura e custo |
|---|---|---|---|---|
| PG-01 | C | Cr | Core, detalhe e download por UUID. Negar leitura de outro workspace. | Integração R2 no Core, médio. |
| PG-02 | C | Cr | Nova versão e operações de equipe por ID. Impedir alteração de registro alheio. | Integração R2 e Auth, médio. |
| PG-03 | P | Cr | Exclusão lógica. Negar ao administrador de outro tenant e preservar o registro. | Ampliar integração existente, médio. |
| PG-04 | C | Cr | Listagem sem parâmetro de workspace usa associação ativa. Impedir retorno alheio. | Integração R2 e visibilidade da equipe, médio. |
| PG-05 | A | Cr | A aplicação usa listagens autorizadas e filtros locais no cliente. Procurar busca no backend e validar a origem dos dados filtrados. | Listagem mais código do frontend, médio. |
| PG-06 | P | Cr | Histórico e saldo de cobrança por tenant. Associação errada pode expor fatos financeiros. | Contas de cobrança e endpoint de pagamentos, médio. |
| PG-07 | A | Cr | Exportação existente opera por descarga de arquivo de workspace ativo ou encerrado. Negar exportação a outra empresa. | Equipe e fluxo documental, médio. |
| PG-08 | N | Cr | Documentos e histórico retornam listas ou limites. Confirmar se há cursor público aceito para recursos de tenant. | Inventário de rotas e parâmetros, baixo. |
| PG-09 | P | Cr | Atualização em lote de papéis e acessos da equipe mistura membro próprio e alheio. Rejeitar sem mudança parcial. | Teste de equipe com dois tenants, médio. |
| PG-10 | P | Cr | Join entre autorização, filiais, solicitação e assinaturas não pode misturar tenants. | Integração de organização e validação das relações, médio. |
| PG-11 | P | Cr | Filhos de solicitações têm FKs independentes para signatário e solicitação. Conferir pertencimento do signatário e da rodada ao mesmo pai. | Constraints e inserção sintética, médio. |
| PG-12 | P | Cr | Administração de organização, revisão manual e scripts operacionais. Conferir autorização explícita e auditoria. | Equipe, fechamento e revisão estática, médio. |
| PG-13 | P | Cr | Texto com pontuação SQL em título, slug ou identidade. Verificar valor literal em SQL parametrizado. | PostgreSQL e ORM, médio. |
| PG-14 | N | Cr | Rotas de catálogo ordenam por colunas predefinidas. Procurar construção dinâmica com argumentos HTTP. | Código das rotas, baixo. |
| PG-15 | A | Cr | Consultas filtram por enum e operadores estáticos. Validar entradas de filtros disponíveis e ausências. | Schemas e cláusulas ORM, baixo. |
| PG-16 | A | Cr | Metadados JSON são valores, e não expressões de pesquisa SQL. Verificar round trip de nomes e tipos literais. | ORM e esquema PostgreSQL, médio. |
| PG-17 | P | Cr | Dados previamente persistidos são reutilizados nas buscas por referências e preferências. Conferir compilação parametrizada e leitura posterior. | Teste PG de slug e revisão de SQL manual, médio. |
| PG-18 | P | Cr | Role padrão do Core deve ter apenas operações de runtime. Medir atributos e privilégios da identidade efetivamente usada na réplica local. | Compose e catálogo do PG, médio. |
| PG-19 | P | Cr | Perfil de runtime e migrations compartilham configuração. Medir propriedade e DDL efetivo transacionalmente no descartável. | Compose e conexão do Core, médio. |
| PG-20 | N | Cr | Conferir se existe role SQL somente leitura, distinta das permissões HTTP. | Bootstrap, secrets declarados e leitura do catálogo descartável, baixo. |
| PG-21 | B | Cr | Bancos e projetos separados no Compose. Escopo de credenciais implantadas e política de rede exigem evidência sem conectar a produção. | Revisão estrutural e checklist do operador, alto. |
| PG-22 | B | Cr | Porta sem publicação e rede interna declarada. Firewall, listeners e túnel efetivos exigem revisão autorizada. | Compose e configuração versionada do gateway, alto. |
| PG-23 | P | Cr | Erros do driver/ORM podem aparecer em log quando constraints falham. Preservar SQLSTATE útil e resguardar parâmetros. | Regressão ASGI com falha real, médio. |
| PG-24 | C | Cr | Checkout e atualização de equipe recebem DTOs específicos. Assegurar que campos extras não alterem propriedade nem provedores. | Teste parametrizado do checkout e equipe, médio. |
| PG-25 | C | Al | Versões e cobrança travam registros chave. Validar serialização em duas conexões. | Integração Stripe e concorrência de franquia, médio. |
| PG-26 | C | Al | Chaves únicas de eventos e de contas. Duplicatas simultâneas deixam um só efeito. | Reentrega paralela de Stripe, médio. |
| PG-27 | C | Al | Operação falha após flush. Reverter cobrança, versão e consumo juntos. | Regressões de rollback Stripe e upload, médio. |
| PG-28 | P | Al | ACK perdido após commit. Conferir deduplicação de webhook e o limite do upload sem idempotência. | Stripe e R2 com estado confirmado, médio. |
| PG-29 | P | Al | Locks opostos em duas transações. Eliminar estado parcial no PostgreSQL. | PG real com barreira e dois registros sintéticos, médio. |
| PG-30 | P | Al | Lock acima do limite. Medir configuração padrão e avaliar cancelamento e recuperação em ensaio com timeout local. | Consulte GUCs e PostgreSQL real, médio. |
| PG-31 | C | Cr | Offboarding antes da gravação e sessão ativa. Novas operações devem negar acesso. | Auth e R2, médio. |
| PG-32 | P | Al | Exclusão lógica enquanto versão é enviada. Evitar reativação ou versão gravada após confirmação da remoção. | Serviço documental e captura entre PUT e persistência, médio. |
| PG-33 | P | Al | Último arquivo ou assinatura do plano. Com duas conexões apenas uma gravação pode consumir a unidade. | Lock de billing e fixture de franquia, médio. |
| PG-34 | P | Al | Perda do worker com transação aberta. Estado pendente do worker não persiste. | Encerramento de backend sintético, médio. |
| PG-35 | C | Cr | Documento ou conta aponta para tenant inexistente. FK rejeita. | Constraints e SQLSTATE, médio. |
| PG-36 | P | Al | Tamanho do arquivo e outros contadores não admitem negativo. Verificar se o banco rejeita entrada inválida sem depender do DTO. | Schema e inserção em tabela existente, médio. |
| PG-37 | C | Al | Campo obrigatório nulo. NOT NULL impede gravar. | Teste negativo em tabela migrada, médio. |
| PG-38 | C | Al | Unicidade de slug, vínculo e faturamento. Segundo registro deve errar por unicidade. | Testes de concorrência mais constraint, médio. |
| PG-39 | P | Cr | Exclusão pendente por FK RESTRICT ou CASCADE restrito ao tenant. Preservar filho de outra organização. | PostgreSQL com dois tenants, médio. |
| PG-40 | A | Al | Exclusão lógica de documento e exclusão de cadastro têm política própria. Verificar preservação de ID de documento e criação explícita de outro. | Rotina documental e Auth, médio. |
| PG-41 | P | Al | Data inválida, expiração passada e timestamp muito grande. Nada é persistido quando fora do contrato do fluxo. | DTO, banco, rotas de solicitação, médio. |
| PG-42 | P | Al | Valores de cobrança em unidades mínimas inteiras. Testar leitura exata da menor unidade em cada moeda e quantia além da precisão IEEE de inteiro. | Mapeamento do evento Stripe e PostgreSQL, médio. |
| PG-43 | P | Cr | Mesma conexão serve dois tenants. Nenhum contexto de autorização deve persistir no pool. | Pool limitado a uma conexão e duas identidades, médio. |
| PG-44 | A | Cr | Não há RLS declarada. Avaliar isolamento do Core e exposição da identidade privilegiada sem exigir RLS. | Catálogo e integração de workspace, médio. |
| PG-45 | P | Al | Pool ou servidor esgota conexões. A operação deve terminar sem escrita parcial. | Forçar pool de um uso com timeout curto em teste, médio. |
| PG-46 | P | Al | Reinício do PG com escrita não confirmada. Committed sobrevive e transação pendente reverte. | Ensaio com cluster descartável dedicado, médio. |
| PG-47 | A | Al | SQLSTATE de disco cheio e rollback. Simular condição sem encher o disco do host. | Banco real com erro controlado dentro da transação, médio. |
| PG-48 | P | Cr | Perda durante DDL de migração. Confirmar rollback da versão e recuperação sem dano. | PostgreSQL e revisão do runner Alembic, médio. |
| PG-49 | P | Cr | Dump e restauração com duas identidades e workspaces. Conferir dados, FKs, gatilhos e isolamento após restaurar. | Utilitários PG já instalados no diretório descartável, médio. |
| PG-50 | B | Cr | Snapshot anterior ressuscita usuário ou acesso revogado. Reproduzir com conta sintética e exigir regra de reconciliação confirmada antes de reabrir. | Ensaio de restore e decisão de recuperação, alto. |

## Resultados por cenário

**Níveis de evidência.** App = PostgreSQL 16 descartável com serviço, ORM ou rota ASGI. PG = comandos e conexões reais no cluster operacional descartável. E = revisão estática. Os testes da aplicação usam dois workspaces independentes, administradores e membro. Os testes de recuperação restauraram dados sintéticos de Auth e Core. Staging, produção, Cloudflare e o repositório Restic implantado ficaram fora da execução.

**Referências.** A bateria nova começa em `tests/test_database_workflow.py:1585`. Os casos de Auth, equipe e assinatura já existentes estão em `tests/test_auth_qa_integration.py`, `tests/test_team_management.py` e na mesma suíte de integração. Os ensaios operacionais estão registrados com seus comandos abaixo.

| ID | Pré-condições, oráculo e evidência observada | Status final |
|---|---|---|
| PG-01 | App `test_storage_routes_preserve_workspace_and_role_boundaries` acessou o mesmo documento com dois administradores independentes. O dono recebeu o PDF, o outro recebeu 403. | COBERTO E REVALIDADO |
| PG-02 | App `test_storage_routes_preserve_workspace_and_role_boundaries` tentou gravar versão no documento alheio. A versão permaneceu 1 e os bytes originais foram preservados. | COBERTO E REVALIDADO |
| PG-03 | App `test_pg_delete_is_scoped_and_relational_cleanup_keeps_other_workspace` usou administrador alheio na exclusão e recebeu 403. Owner ainda leu o conteúdo. | APROVADO POR EVIDÊNCIA |
| PG-04 | App `test_storage_routes_preserve_workspace_and_role_boundaries` chamou GET /documents sem filtro. O documento do outro tenant não apareceu. | COBERTO E REVALIDADO |
| PG-05 | E confirma que `rubrica-front/src/app/pages/dashboard-page.component.ts:1623` filtra o conjunto já carregado. App confirmou que o conjunto de entrada omite registros estrangeiros em PG-04. | APROVADO POR EVIDÊNCIA |
| PG-06 | App `test_pg_payments_lookup_is_scoped_and_minor_units_are_exact` criou cobranças diferentes em dois tenants. Cada administrador viu um único pagamento próprio e recebeu 403 no outro histórico. | APROVADO POR EVIDÊNCIA |
| PG-07 | Exportação existente é por workspace e documento. App `test_workspace_export_access_ends_at_the_exact_deadline` verificou a janela de exportação do admin. A rota de download rejeitou identidade alheia em PG-01. | APROVADO POR EVIDÊNCIA |
| PG-08 | E nas rotas de documentos, solicitações e histórico de pagamento encontrou listagens sem cursor de tenant aceito do cliente. | NÃO APLICÁVEL |
| PG-09 | App `test_pg_mixed_workspace_batch_rolls_back_entire_team_update` misturou IDs de dois tenants. Recebeu 422 e as três associações continuaram ativas. | APROVADO POR EVIDÊNCIA |
| PG-10 | App `test_organization_admin_branch_access_is_scoped_and_revocable` revalidou os joins de organização, filial e associação após revogação. Os filhos de solicitações também passam pelas constraints de PG-11. | APROVADO POR EVIDÊNCIA |
| PG-11 | App `test_pg_rejects_inconsistent_signature_relationships` gravava assinatura ou operação com signatário de outra solicitação e rodada filha de outro documento. A migração `0042_signature_scope` criou FKs compostas. O teste agora recebe 23503 nas três variantes. Assinatura e reabertura legítimas passaram. | CORRIGIDO E REVALIDADO |
| PG-12 | App `test_admin_can_change_member_role_and_change_is_audited` confirmou mudança legítima e evento de auditoria. `test_same_session_loses_admin_permission_after_role_change` negou o administrador rebaixado. Operações fora da API continuam dependentes dos controles do host. | APROVADO POR EVIDÊNCIA |
| PG-13 | App `test_pg_query_keeps_stored_punctuation_and_json_literal` gravou e consultou um título com apóstrofos e pontuação. O valor voltou literalmente e o outro tenant continuou sem acesso. | APROVADO POR EVIDÊNCIA |
| PG-14 | E nas rotas revisadas mostra ordenação fixa por colunas ORM. O catálogo não recebe coluna nem direção de usuário para construir ORDER BY. | NÃO APLICÁVEL |
| PG-15 | E mostra filtros ORM fixos sobre IDs e status. App PG-09 forneceu IDs misturados ao filtro de associação e verificou rejeição sem alteração de dados. | APROVADO POR EVIDÊNCIA |
| PG-16 | E não identificou filtro de expressões JSON entregue ao SQL. App `test_pg_query_keeps_stored_punctuation_and_json_literal` passou JSON por parâmetro de valor ao PostgreSQL, que preservou o texto literal. | APROVADO POR EVIDÊNCIA |
| PG-17 | App gravou o título e o reutilizou na consulta ORM parametrizada em `test_pg_query_keeps_stored_punctuation_and_json_literal`. As consultas estáticas do Core e do Auth não interpolam esse dado em SQL executável. | APROVADO POR EVIDÊNCIA |
| PG-18 | PG consultou `current_user` e `pg_roles` pelos motores reais dos cinco serviços na configuração padrão replicada. Todos usaram a role de bootstrap com SUPERUSER, CREATEROLE, CREATEDB e BYPASSRLS. O Core tinha CONNECT no banco Auth. A role efetiva implantada não foi consultada. | VULNERABILIDADE ENCONTRADA |
| PG-19 | PG usou a identidade padrão do Core e executou DDL em tabela sintética. O Compose fornece a mesma configuração de usuário para PostgreSQL, serviços e migrations. A separação de identidades exige provisionamento autorizado. | VULNERABILIDADE ENCONTRADA |
| PG-20 | E no bootstrap e overlays não encontrou role SQL exclusiva de leitura. O papel de auditor do aplicativo é verificado pelo Core. A role de conexão limitada criada no ensaio foi exclusivamente uma fixture. | NÃO APLICÁVEL |
| PG-21 | E confirma projetos, volumes e secret paths separados. Permissões efetivas, autenticação de rede e uso de credenciais nos destinos reais dependem de evidência do operador. | BLOQUEADO |
| PG-22 | E em `compose/services/postgres.yml` e `compose/resources/production.yml` confirma rede interna e ausência de publicação da porta do perfil de produção. Staging herda esse perfil. Listener, firewall e túnel do host seguem sem evidência. | BLOQUEADO |
| PG-23 | App `test_pg_errors_do_not_log_database_values` provocou violação real de unicidade. Antes, o traceback incluía parâmetros ORM e o detalhe da chave. As APIs agora devolvem erro genérico com o mesmo status 500 e logam apenas SQLSTATE e ID da requisição na falha SQL. Os motores escondem parâmetros. Logs do servidor PostgreSQL e ferramentas operacionais têm configuração própria. | CORRIGIDO E REVALIDADO |
| PG-24 | App `test_checkout_rejects_client_supplied_provider_fields` rejeitou Price ID, quantidade e Customer ID com 422 e sem invocar o provedor. No fluxo de equipe, membro alheio não é atualizado. | COBERTO E REVALIDADO |
| PG-25 | App `test_concurrent_checkout_reuses_the_same_customer_and_session` verificou uma decisão sob lock em duas conexões. PG-33 aplicou a mesma garantia à franquia real. | COBERTO E REVALIDADO |
| PG-26 | App `test_parallel_workers_apply_a_paid_invoice_once` usou o mesmo evento e eventos diferentes para a mesma fatura. Cada variante gravou um pagamento e uma notificação. | COBERTO E REVALIDADO |
| PG-27 | App `test_postgres_rollback_after_paid_invoice_flush_can_be_retried` confirmou ausência de efeito parcial após flush e consistência após reentrega. `test_storage_upload_failures_preserve_documents_and_quota` confirmou rollback da franquia e do documento. | COBERTO E REVALIDADO |
| PG-28 | App revalidou deduplicação de fatura e a sobrevivência de referência do arquivo após ACK de commit perdido. Um novo POST de upload ainda cria nova identidade e pode duplicar a operação. Mesma lacuna de idempotência e reconciliação registrada em R2-34. | BUG ENCONTRADO |
| PG-29 | PG sincronizou duas transações que travaram registros em ordem oposta. Uma recebeu 40P01, a outra confirmou, e ambas as linhas refletiram apenas a vencedora. O ensaio não transforma deadlock em sucesso automático para a aplicação. | APROVADO POR EVIDÊNCIA |
| PG-30 | PG mediu `lock_timeout=0` e `statement_timeout=0` no perfil padrão. Em transação de teste, 100 ms de lock timeout geraram 55P03 e a conexão recuperou após rollback. Falta definir o orçamento efetivo dos serviços. | BUG ENCONTRADO |
| PG-31 | App `test_same_session_loses_workspace_access_after_offboarding` revalidou uso da mesma sessão. `test_pg_in_flight_upload_revalidates_permission_and_record` revogou o acesso entre escrita no storage e persistência, recebeu 403 e deixou uma versão. Downloads já abertos continuam no contrato pendente do R2. | COBERTO E REVALIDADO |
| PG-32 | App `test_pg_in_flight_upload_revalidates_permission_and_record[delete_document]` excluiu o documento antes de persistir a nova versão. Recebeu 404, descartou o objeto de trabalho e preservou uma única versão histórica. | APROVADO POR EVIDÊNCIA |
| PG-33 | App `test_pg_last_document_unit_is_consumed_once` sincronizou dois uploads com uma unidade restante. Recebeu 201 e 402, persistiu um documento e consumiu uma unidade. | APROVADO POR EVIDÊNCIA |
| PG-34 | PG encerrou o backend da conexão de um worker depois do INSERT e antes do commit. Uma conexão independente confirmou a ausência do registro pendente. | APROVADO POR EVIDÊNCIA |
| PG-35 | App `test_pg_rejects_invalid_memberships[missing_workspace-23503]` gravou associação com tenant inexistente. O PostgreSQL retornou 23503 e os vínculos originais permaneceram. | COBERTO E REVALIDADO |
| PG-36 | App `test_pg_rejects_negative_pdf_size` reproduziu tamanho negativo em versão já aceita pelo banco. A migração exige tamanho positivo e a mesma inserção recebe 23514. Os contadores de franquia foram exercitados em PG-33. | CORRIGIDO E REVALIDADO |
| PG-37 | App `test_pg_rejects_invalid_memberships[null_subject-23502]` verificou NOT NULL do identificador do membro, com 23502 e sem linha nova. | COBERTO E REVALIDADO |
| PG-38 | App `test_pg_rejects_invalid_memberships[duplicate_member-23505]` confirmou índice único com 23505. A integração concorrente de eventos também impediu pagamento duplicado em PG-26. | COBERTO E REVALIDADO |
| PG-39 | App `test_pg_delete_is_scoped_and_relational_cleanup_keeps_other_workspace` excluiu um tenant sintético sem documento por SQL. O membro do tenant excluído saiu pela FK, e o documento e vínculo do outro tenant ficaram intactos. A operação normal da aplicação faz exclusão lógica. | APROVADO POR EVIDÊNCIA |
| PG-40 | App no mesmo teste criou um documento com os mesmos atributos após exclusão lógica. O novo ID difere, e o registro antigo e sua versão continuam no histórico. Cadastro mantém sua regra própria em Auth. | APROVADO POR EVIDÊNCIA |
| PG-41 | App `test_pg_rejects_expired_request_and_unrepresentable_database_timestamp` recusou solicitação expirada sem linha nova e recebeu 22008 para timestamp fora do intervalo do banco. | APROVADO POR EVIDÊNCIA |
| PG-42 | App `test_pg_billing_rejects_non_integer_minor_units` mostrou que a conversão anterior truncava decimais e aceitava booleano em uma fatura. Agora responde 422, sem `BillingPayment` gravado. `test_pg_payments_lookup_is_scoped_and_minor_units_are_exact` confirmou leitura exata para BRL e JPY no intervalo do tipo existente. | CORRIGIDO E REVALIDADO |
| PG-43 | App `test_pg_session_reuse_preserves_workspace_boundaries_and_pool_recovers` usou um pool com uma conexão, confirmou o mesmo PID e recebeu autorização correta para o dono e 403 para o outro tenant. A conexão foi devolvida. | APROVADO POR EVIDÊNCIA |
| PG-44 | PG confirmou zero políticas em `pg_policies` no schema público e App revalidou o isolamento do Core em PG-01 a PG-10. A mesma identidade com acesso direto ao banco tem os privilégios de PG-18. | APROVADO POR EVIDÊNCIA |
| PG-45 | App esgotou um pool de uma conexão e recuperou depois de devolvê-la. PG usou role temporária com CONNECTION LIMIT 1. A segunda conexão falhou no servidor e uma nova abriu assim que a primeira saiu. | APROVADO POR EVIDÊNCIA |
| PG-46 | PG reiniciou somente o cluster descartável com uma escrita pendente. As duas linhas confirmadas sobreviveram e a linha pendente não apareceu. | APROVADO POR EVIDÊNCIA |
| PG-47 | PG injetou SQLSTATE 53100 no meio de uma transação real e confirmou rollback do INSERT. A simulação exercita o erro de banco e dispensa consumir o disco. | APROVADO POR EVIDÊNCIA |
| PG-48 | PG executou o DDL real da revisão 0042, encerrou o backend antes do commit e confirmou que a constraint e o marcador regressaram ao estado 0041. A nova execução do Alembic chegou à 0042 com FK validada. | APROVADO POR EVIDÊNCIA |
| PG-49 | PG gerou dumps customizados de Auth e Core e restaurou em dois bancos descartáveis. A leitura autorizada, a negação cruzada, os documentos e o gatilho de imutabilidade permaneceram. Restic, ACLs externas, R2 e os demais braços do backup implantado ainda requerem ensaio. | APROVADO POR EVIDÊNCIA |
| PG-50 | PG tirou o snapshot antes de desativar uma conta e desligar seu vínculo. No banco restaurado, os dois indicadores estavam ativos. A reconciliação pós-restore precisa de fonte e procedimento definidos pelo operador antes de reabrir o acesso. | DEPENDENTE DE VALIDAÇÃO HUMANA |

## Casos adicionais

- **PG-51 · Crítica · Dependente de validação humana.** O dump por banco usa `--no-owner --no-acl` e as roles são exportadas separadamente. A recuperação sintética deste ensaio validou o schema e os dados. Quando as roles de runtime forem separadas, será preciso validar os grants efetivos na restauração.
- **PG-52 · Alta · Dependente de validação humana.** O backup de roles implementado por `toolbox/operations/backup.sh` inclui a saída de `pg_dumpall --roles-only` e pode conter verificadores de senha. Revisar proteção dos arquivos temporários, dos snapshots e do destino da restauração sem exibir seu conteúdo.
- **PG-53 · Alta · Dependente de validação humana.** O código aplica a revisão 0042 sem normalizar dados existentes. O operador precisa medir em cópia isolada o volume de linhas, o tempo de validação e os três tipos de vínculo inconsistente, além de tamanhos inválidos. Qualquer violação precisa de reconciliação antes da migração.

## Homologação e decisões abertas

1. **PG-18/19 · Menor privilégio.** Confirmar, por sessão autorizada, `current_user`, atributos em `pg_roles`, propriedade das tabelas e `has_database_privilege` de cada API e do runner de Alembic. Separar runtime por serviço de um executor de migrations e do papel de backup exige autorização para provisionamento. A configuração padrão foi reproduzida localmente e a configuração efetiva de cada implantação segue sem verificação. [Privilégios no PostgreSQL 16](https://www.postgresql.org/docs/16/ddl-priv.html)
2. **PG-21/22 · Fronteira externa.** Conferir projeto e volumes separados, regras efetivas de rede e firewall, listeners e origens do túnel. Reunir a evidência sem trocar credenciais de ambiente.
3. **PG-23/30 · Logs e limites.** Conferir a configuração separada de logs do próprio PostgreSQL e das ferramentas de operação. Definir limites por serviço para espera de locks e duração de comandos e validar as respostas após timeout, preservando migrações e backups legítimos. [Locks e deadlocks no PostgreSQL 16](https://www.postgresql.org/docs/16/explicit-locking.html)
4. **PG-28 · Idempotência.** A resolução depende da mesma decisão de R2-34. Registrar a identidade da operação e reconciliar escritas com retorno incerto.
5. **PG-49/50 · Recuperação.** Fazer o ensaio isolado com o backup do ambiente e seus direitos de acesso. Definir como reconciliar desativações, alterações de papel, mudanças de senha e convites após o ponto no tempo do dump. Um snapshot preserva o estado no instante do backup. [Consistência de dumps no PostgreSQL 16](https://www.postgresql.org/docs/16/backup-dump.html)

## Totais, regressões e comandos

- **Triagem dos 50 originais.** 26 prioritários, 7 adaptados, 11 cobertos, 3 não aplicáveis e 3 bloqueados na triagem. PG-50 foi desbloqueado para o ensaio parcial de restauração, com decisão operacional ainda pendente.
- **Status dos 50 originais.** 25 aprovados por evidência, 11 cobertos e revalidados, 4 corrigidos e revalidados, 3 não aplicáveis, 2 vulnerabilidades, 2 bugs abertos, 2 bloqueados e 1 dependente de validação humana. PG-51 a PG-53 ficam fora da soma.
- **Linha de base.** 154 testes passaram antes das correções nesta rodada. No primeiro ensaio das 12 instâncias novas, 7 falharam pelos defeitos de dados e logs e 5 passaram. Após os ajustes, 14 passaram na bateria dirigida, incluindo a reabertura legítima de rodada e o round-trip de assinatura.
- **Regressão final.** 646 testes passaram, com três avisos já observados na rodada anterior. Os 19 novos casos de pytest estão em `tests/test_database_workflow.py` e entram no alvo de integração existente. A suíte completa detectou que o primeiro normalizador devolvia 503 onde Auth e Stripe já documentavam 500. O normalizador final mantém 500 e resguarda os valores SQL. Ruff e `git diff --check` passaram.
- **Correções.** Revisão Alembic `apps/core_api/alembic/versions/0042_signature_scope.py` e modelos de assinatura e documentos para integridade referencial e tamanho positivo. `apps/core_api/src/core_api/modules/billing/billing_service.py` rejeita valores não inteiros em faturas. `packages/shared_kernel/src/shared_kernel/http/__init__.py` e os cinco motores de banco limitam o que sai no diagnóstico da aplicação.
- **Recuperação.** A primeira execução do ensaio independente errou o caminho do repositório da Notification API e parou nos imports. Após corrigir o import, o ensaio concluiu todas as verificações descritas, operando com o cluster descartável em loopback.

### Comandos executados

- Linha de base em PostgreSQL e Redis descartáveis com `RUBRICA_DATABASE_TESTS=1`. `python3.14 -m pytest -q tests/test_database_workflow.py tests/test_auth_qa_integration.py tests/test_team_management.py tests/test_verify_backup.py --tb=short`.
- Regressão dirigida. `python3.14 -m pytest -q tests/test_database_workflow.py -k 'test_pg_ or test_expired_request_reopens or test_database_workflow_round_trip' --tb=short`.
- Regressão completa. `python3.14 -m pytest -q --junitxml=/tmp/rubrica-stripe-tests.xml tests --tb=short`.
- Roles, transações e recuperação local. `bash /tmp/rubrica-pg-qa-probe.sh`, com a instância 16 temporária em `127.0.0.1:25433`, isolada da suíte. O executor rodou `python3.14 -m toolbox.database.migrate all`, consultou catálogo, testou DDL e conflitos controlados, reiniciou só essa instância para revalidar WAL, executou `python3.14 -m toolbox.database.migrate core` após a interrupção da 0042 e restaurou Auth e Core com `pg_dump --format=custom --no-owner --no-acl` e `pg_restore --exit-on-error --no-owner --no-acl`. A instância foi encerrada e removida ao final.

### Pré-validação da revisão 0042

Em cópia de homologação autorizada, estas contagens ajudam a identificar históricos incompatíveis antes de agendar a janela de migração. O resultado esperado é zero em cada linha.

```sql
SELECT 'signature_scope' AS check_name, count(*) AS violations
FROM signatures AS child
JOIN signers AS parent ON parent.id = child.signer_id
WHERE child.signature_request_id <> parent.signature_request_id
UNION ALL
SELECT 'operation_scope', count(*)
FROM signature_operations AS child
JOIN signers AS parent ON parent.id = child.signer_id
WHERE child.signature_request_id <> parent.signature_request_id
UNION ALL
SELECT 'round_document', count(*)
FROM signature_requests AS child
JOIN signature_requests AS parent ON parent.id = child.parent_request_id
WHERE child.document_id <> parent.document_id
UNION ALL
SELECT 'non_positive_document_size', count(*)
FROM document_versions
WHERE size_bytes <= 0;
```

A revisão está local, sem commit ou deploy. A aprovação da topologia de produção e do procedimento de recuperação exige a evidência operacional listada acima.
