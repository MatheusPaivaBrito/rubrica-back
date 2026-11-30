# Revisão crítica de QA — R2 e armazenamento

Base local `6d7161b`, revisão da release `release/sem-api-empresarial` em HEAD destacado. O contrato está em [Cloudflare R2 no Rúbrica](CLOUDFLARE_R2.md) e no [plano de revisão crítica](rubrica-plano-revisao-critica.md). Os números deste catálogo são independentes da numeração desse plano.

## Arquitetura e oráculo

O Core gera chaves opacas, com tenant, conta e documento para novos objetos. Lê e escreve R2 com SDK S3 no servidor. Os downloads são respostas do Core sob autorização da aplicação. Links de assinatura são do aplicativo e passam pela autorização própria do fluxo. Banco e storage são sistemas separados. A exclusão normal do documento é lógica. A remoção física no caminho de escrita serve à compensação de objetos ainda sem referência. O migrador e a auditoria percorrem referências do banco. PDFs novos usam AES-256-GCM em chunks e SHA-256 canônico no banco. Backups de bancos usam outro bucket e Restic. As políticas efetivas dos buckets dependem da implantação.

## Triagem antes da execução

P = prioritário, S = secundário, A = adaptar, C = coberto, N = não aplicável, B = bloqueado. Gravidade Cr = crítica, Al = alta. Custo baixo usa revisão ou teste unitário, médio usa o PostgreSQL isolado ou ensaio local com falha simulada, alto requer evidência de implantação ou decisão de política.

| ID | Triagem | Gravidade | Componente, hipótese, exposição e garantia exigida | Cobertura inicial e custo |
|---|---|---|---|---|
| R2-01 | C | Cr | Core, leitura de documento por usuário de outro workspace. Negar conteúdo. | Round-trip com PostgreSQL. Médio. |
| R2-02 | A | Cr | Core, tentativa de usar chave conhecida como identificador. Sem acesso ao conteúdo pela chave. | Rotas UUID e revisão dos modelos. Baixo. |
| R2-03 | P | Cr | Upload por slug informado por membro de outro tenant. Negar antes de gravar. | Ampliar round-trip com dois tenants. Médio. |
| R2-04 | P | Cr | Exclusão pelo papel de membro. Preservar registro e objeto. | Ampliar round-trip. Médio. |
| R2-05 | P | Cr | Nova versão por membro de outro workspace. Preservar versão e bytes. | Ampliar round-trip. Médio. |
| R2-06 | A | Cr | Listagem do Core. Filtrar por associação, sem API de listagem de bucket. | Revisar rotas e testar listagem. Médio. |
| R2-07 | B | Cr | API S3 anônima. Bucket privado deve negar leitura de objeto sintético. | Evidência efetiva do provedor. Alto. |
| R2-08 | B | Cr | Domínio público, r2.dev e CORS. Operador deve confirmar configuração privada. | Contrato documentado. Alto. |
| R2-09 | A | Cr | Reabrir download pela rota Core após desligamento. Negar mesmo com URL salva. | Estender integração de visibilidade. Médio. |
| R2-10 | P | Cr | Metadados e listagem. Usuário alheio não deve ver nome, hash ou tamanho. | Ampliar round-trip. Médio. |
| R2-11 | N | Cr | Expiração de URL pré-assinada S3. Core entrega conteúdo diretamente. | Revisão do adaptador e rotas. Baixo. |
| R2-12 | N | Cr | Alteração de chave numa assinatura de URL S3. Nenhuma URL desse tipo é emitida. | Revisão do adaptador. Baixo. |
| R2-13 | N | Cr | Alteração da expiração da URL S3. Nenhum TTL de URL S3 é exposto. | Revisão do adaptador. Baixo. |
| R2-14 | N | Cr | Troca de método numa URL S3 de leitura. Upload e download passam pelo Core. | Revisão das rotas. Baixo. |
| R2-15 | N | Cr | Reuso de URL de upload para ler no R2. Upload recebe bytes no Core. | Revisão das rotas. Baixo. |
| R2-16 | N | Al | Pedido de validade de URL S3. Nenhum parâmetro de emissão. | Revisão das rotas. Baixo. |
| R2-17 | A | Cr | Revogação após abrir stream Core. Nova conexão deve negar. Continuação de stream em andamento exige oráculo. | Ensaio com stream e revisão do contrato. Médio. |
| R2-18 | A | Cr | Compartilhar endereço de download do Core. Destinatário usa identidade própria e precisa de autorização. | Testar GET com identidades independentes. Médio. |
| R2-19 | N | Al | Relógio de URL S3 emitida ao usuário. A assinatura S3 ocorre entre serviços. | Revisão do adaptador. Baixo. |
| R2-20 | N | Cr | Vazamento de URL S3 de cliente em logs. Não existe emissão. Diagnósticos do SDK têm caso próprio. | Revisão estática e R2-43. Baixo. |
| R2-21 | P | Cr | Nome igual entre workspaces. Chaves separadas e conteúdo íntegro. | Testar dois escopos. Baixo. |
| R2-22 | S | Al | Nome repetido no mesmo workspace. Preservar os dois objetos. | Testar dois uploads no mesmo escopo. Baixo. |
| R2-23 | C | Cr | Travessia ou separadores na chave. Rejeitar antes do SDK. | Teste de chave opaca. Baixo. |
| R2-24 | A | Al | Unicode e escape. Nome de exibição não participa da identidade do objeto. | Teste de nome não ASCII e chave inválida. Baixo. |
| R2-25 | C | Cr | Chave reutilizada no upload ou alterada após leitura de migração. Preservar objeto existente. | Condição de criação já coberta. Concorrência na migração requer regressão. Baixo. |
| R2-26 | C | Al | Divergência SHA-256 ou chunk adulterado. Auditar e bloquear aceitação do objeto. | Migração, truncamento, adulteração e round-trip. Baixo. |
| R2-27 | P | Al | Tamanho canônico do banco contra tamanho do plaintext. Identificar inconsistência sem assumir igualdade de tamanho cifrado e plaintext. | Falta comparação explícita. Médio. |
| R2-28 | C | Cr | Metadados S3 adulterados e conteúdo copiado para outro escopo. Criptografia usa chave/contexto, sem confiar em metadados. | Teste de troca de contexto. Baixo. |
| R2-29 | P | Cr | Referência inconsistente no banco aponta para outro escopo. Bloquear antes da entrega de bytes. | Revisão de todas as leituras e teste PostgreSQL. Médio. |
| R2-30 | P | Cr | Range para usuário de outro tenant. Não abrir objeto nem retornar fragmento. | Teste de rota autenticada com PostgreSQL. Médio. |
| R2-31 | P | Al | PUT indisponível. Nenhuma versão ou consumo confirmados. | Falha simulada com PostgreSQL. Médio. |
| R2-32 | P | Al | PUT confirmado e transação aborta. Compensar chave exata e preservar terceiros. | Falha simulada com PostgreSQL. Médio. |
| R2-33 | A | Al | Core valida o banco antes do PUT e registra a versão depois. Falha no PUT deve preservar versões e franquia. | Mesmo oráculo de persistência de R2-31. Médio. |
| R2-34 | P | Al | ACK perdido. Criação condicional impede sobrescrita, reconciliação de órfãos e repetição da operação exigem avaliação. | Simulação limitada. Médio. |
| R2-35 | P | Al | Limites do provedor. SDK deve encerrar as tentativas, sem loop de serviço. | Contrato local do cliente e SDK. Baixo. |
| R2-36 | P | Al | Falha temporária de GET ou leitura do corpo. Resposta controlada e diagnósticos sanitizados. | Revisar início da resposta e corpo do SDK. Médio. |
| R2-37 | A | Al | Exclusão de documento é lógica. DELETE S3 ocorre na compensação anterior a registro bem-sucedido. | Exclusão e rollback. Médio. |
| R2-38 | P | Al | Objeto ausente com referência válida. Não retornar bytes de outro objeto. | Teste de ausente no adaptador e análise HTTP. Médio. |
| R2-39 | P | Al | Dupla exclusão de chave não publicada. Operação idempotente no storage. | Simulação S3 e contrato do provedor. Baixo. |
| R2-40 | P | Al | Download já aberto concorrente com exclusão lógica. Nova leitura deve ser negada, janela do stream explícita. | Integração com exclusão entre leituras. Médio. |
| R2-41 | B | Cr | Credencial staging sem acesso à produção. Stores e buckets separados por contrato. | Escopo efetivo exige configuração do provedor. Alto. |
| R2-42 | P | Cr | Bundle do frontend. Configuração privada restrita ao Core. | Revisão de código, build e artefato existente se disponível. Médio. |
| R2-43 | P | Cr | Logs de storage e tratamento de falhas. Credenciais, objetos e payloads fora de logs de rotina. | Revisão estática e falha sintética. Médio. |
| R2-44 | S | Al | Rotação de credencial S3. Novo cliente deve usar novo valor, sem alterar chave de conteúdo. | Simulação em memória. Médio. |
| R2-45 | B | Cr | Permissões da credencial operacional. Escopo efetivo por bucket e operação. | Revisão de política pelo operador. Alto. |
| R2-46 | P | Cr | Download privado no Core, gateway e edge. Resposta deve proibir cache compartilhado. | Teste de headers e revisão da configuração local. Médio. |
| R2-47 | P | Cr | Compensação e migração por referência. Evitar remoção alheia e detectar manifesto contraditório. | Teste de orfandade e inventário. Médio. |
| R2-48 | P | Cr | Fechamento concorrente com upload. Revalidar escrita, aplicar modo de exportação e respeitar regra de retenção. | Integração e contrato de encerramento. Médio. |
| R2-49 | B | Al | Lifecycle do provedor não deve apagar documentos referenciados. Objeto ausente deve aparecer na auditoria. | Falta política efetiva do bucket. Alto. |
| R2-50 | C | Cr | Criptografia de originais e PDFs assinados mais backup independente dos bancos. Cópia R2 isolada ilegível, restauração com chave autorizada. | V2, verificador de backup, configuração Restic. Restauração e política efetiva têm custo alto. |

## Evidência por cenário

**Níveis.** PG usa PostgreSQL real descartável, rotas ASGI quando indicado e storage local. U usa SDK S3 simulado em memória, exceto a retentativa que executa o Botocore real com transporte simulado. E indica revisão estática ou do bundle. Nenhuma chamada consultou buckets remotos. As duas identidades administram workspaces independentes e uma terceira exerce o papel de membro. Todos os dados de teste são sintéticos.

**Referências no backend.** PG corresponde a `tests/test_database_workflow.py:1324` em diante, além do round-trip em `tests/test_database_workflow.py:1030`. U corresponde a `tests/test_r2_document_storage.py`. O verificador é exercitado em `tests/test_verify_backup.py:10`. Os arquivos de implementação do Core ficam em `apps/core_api/src/core_api`. migração em `modules/document/storage.py:515`, conferência do escopo e compensação em `modules/signature_request/database_workflow_service.py:49` e streaming em `modules/signature_request/database_workflow_service.py:67`.

| ID | Pré-condição e resultado observado | Status final |
|---|---|---|
| R2-01 | Dois tenants, um original. PG `test_database_workflow_round_trip` dá 403 na leitura pelo administrador alheio. `test_storage_routes_preserve_workspace_and_role_boundaries` também exerce a rota e uma leitura legítima. | COBERTO E REVALIDADO |
| R2-02 | Identidade alheia com chave completa ou sufixo conhecido. PG `test_storage_routes_preserve_workspace_and_role_boundaries` recebeu 404 nos dois formatos. | APROVADO POR EVIDÊNCIA |
| R2-03 | Administrador alheio informa slug do outro tenant em POST. PG `test_storage_routes_preserve_workspace_and_role_boundaries` recebeu 403 e manteve um único objeto. | APROVADO POR EVIDÊNCIA |
| R2-04 | Papel de membro com permissão genérica de escrita. PG `test_storage_routes_preserve_workspace_and_role_boundaries` recebeu 403 na exclusão e o dono continuou baixando os bytes originais. | APROVADO POR EVIDÊNCIA |
| R2-05 | Tenant alheio envia PDF válido à rota de versões. PG `test_storage_routes_preserve_workspace_and_role_boundaries` recebeu 403, com versão 1 e objeto intactos. | APROVADO POR EVIDÊNCIA |
| R2-06 | PG `test_storage_routes_preserve_workspace_and_role_boundaries` não listou o documento alheio. E confirma que a API lista documentos do banco e a rota não expõe listagem de objetos S3. | APROVADO POR EVIDÊNCIA |
| R2-07 | Acesso anônimo direto com objeto sintético conhecido exige o bucket descartável de staging. A sessão não tem autorização para consultar o provedor. | BLOQUEADO |
| R2-08 | Domínios próprios, r2.dev e CORS são configurações da Cloudflare. Apenas o contrato local exige que estejam desabilitados. | BLOQUEADO |
| R2-09 | Membro autorizado baixa; vínculo muda para inativo. PG `test_storage_routes_preserve_workspace_and_role_boundaries` recebeu 403 para a mesma rota, com leitura legítima pelo dono. | APROVADO POR EVIDÊNCIA |
| R2-10 | Administrador de outro tenant, metadados e lista. PG `test_storage_routes_preserve_workspace_and_role_boundaries` recebeu 403 no detalhe e a lista omitiu o registro. | APROVADO POR EVIDÊNCIA |
| R2-11 | E no adaptador e rotas mostrou GET S3 entre servidores e resposta do Core. Nenhuma URL S3 é emitida para expirar. | NÃO APLICÁVEL |
| R2-12 | E no adaptador e rotas não encontrou assinatura de URL S3 emitida pelo Core para adulteração da chave. | NÃO APLICÁVEL |
| R2-13 | E no adaptador e rotas não encontrou expiração de URL S3 emitida pelo Core. | NÃO APLICÁVEL |
| R2-14 | E confirma PUT no Core via SDK e download via streaming. Não há credencial URL de leitura emitida para usar em PUT. | NÃO APLICÁVEL |
| R2-15 | E confirma upload de bytes ao Core, sem credencial de upload emitida para o navegador. | NÃO APLICÁVEL |
| R2-16 | E no contrato das rotas não encontrou parâmetro de validade nem ponto de emissão de URL S3. | NÃO APLICÁVEL |
| R2-17 | PG `test_storage_open_stream_does_not_grant_a_new_download[revoke_member]` recebeu 403 na nova leitura após desligamento. O stream original terminou. Falta decisão sobre interrompê-lo e ensaio desse comportamento no navegador. | DEPENDENTE DE VALIDAÇÃO HUMANA |
| R2-18 | Duas identidades usam a mesma rota Core. PG `test_storage_routes_preserve_workspace_and_role_boundaries` negou a identidade alheia e entregou os bytes à identidade autorizada. | APROVADO POR EVIDÊNCIA |
| R2-19 | E não encontrou URL S3 entregue ao cliente nem janela de validade desse recurso. | NÃO APLICÁVEL |
| R2-20 | E não encontrou URLs pré-assinadas S3 emitidas. Links do aplicativo e diagnósticos ficam no caso R2-43. | NÃO APLICÁVEL |
| R2-21 | U `test_r2_repeated_filenames_do_not_alias_other_objects` enviou o mesmo nome a dois escopos e conferiu as chaves distintas e todos os conteúdos. | APROVADO POR EVIDÊNCIA |
| R2-22 | U `test_r2_repeated_filenames_do_not_alias_other_objects` enviou duas vezes no mesmo escopo e leu separadamente cada conteúdo. | APROVADO POR EVIDÊNCIA |
| R2-23 | U `test_r2_storage_rejects_non_opaque_key` rejeitou componentes inválidos com validação de chave no adaptador. | COBERTO E REVALIDADO |
| R2-24 | U `test_r2_repeated_filenames_do_not_alias_other_objects` usa Unicode e percentual no nome. Chaves ganharam sufixos opacos e permaneceram distintas. | APROVADO POR EVIDÊNCIA |
| R2-25 | U `test_r2_storage_never_overwrites_an_existing_key` confirma a escrita condicional inicial. `test_migration_rejects_concurrent_object_change` falhava para remoção e substituição concorrentes. Agora a migração lê conteúdo e ETag juntos e exige If-Match no PUT. | CORRIGIDO E REVALIDADO |
| R2-26 | U `test_migration_rejects_checksum_mismatch_and_preserves_object` recusa divergência, com e sem aplicação, para legado e cifrado. `test_r2_storage_rejects_tampered_ciphertext` e `test_r2_storage_rejects_truncated_object_at_chunk_boundary` revalidam GCM. O Core valida o digest antes do último bloco. | COBERTO E REVALIDADO |
| R2-27 | PG `test_storage_download_reports_failure_before_pdf_response[wrong_size]` reproduziu um PDF pequeno com hash válido mas tamanho errado no banco. A resposta agora é 409 antes dos bytes. Para arquivos grandes, o último bloco aguarda a conferência final. | CORRIGIDO E REVALIDADO |
| R2-28 | U `test_r2_metadata_cannot_override_authenticated_content` mostra que alterar metadados S3 não altera a autenticação. `test_r2_storage_binds_ciphertext_to_tenant_and_document_path` bloqueia cópia do ciphertext para outra chave. | COBERTO E REVALIDADO |
| R2-29 | PG `test_storage_download_checks_reference_scope_before_opening` reproduziu 200 com referência válida no banco apontando a outro documento, no mesmo tenant e em outro. Agora a rota responde 409, sem abrir storage, e o Core registra o evento sem chaves. A checagem vale para caminhos de versões e artefatos. Chaves históricas fora da hierarquia mantêm a compatibilidade e usam o SHA-256 registrado. | CORRIGIDO E REVALIDADO |
| R2-30 | PG `test_storage_routes_preserve_workspace_and_role_boundaries` envia Range com identidade alheia. Recebe 403 JSON, sem Content-Range e sem fragmento do PDF. | APROVADO POR EVIDÊNCIA |
| R2-31 | PG `test_storage_upload_failures_preserve_documents_and_quota[upload]` injeta falha antes da confirmação do PUT. Banco fica sem documento e com franquia preservada. | APROVADO POR EVIDÊNCIA |
| R2-32 | PG `test_storage_upload_failures_preserve_documents_and_quota[persist]` confirma rollback e remove a chave exata. `test_storage_keeps_object_if_commit_acknowledgement_is_lost` reproduziu um objeto removido apesar de commit confirmado no PostgreSQL. Agora o Core conserva o objeto quando o resultado do commit é incerto. | CORRIGIDO E REVALIDADO |
| R2-33 | PG `test_storage_upload_failures_preserve_documents_and_quota[upload]` abre o banco para validar o workspace, falha o PUT e mantém os registros e a franquia sem alterações. O fluxo não cria um registro pendente antes do PUT. | APROVADO POR EVIDÊNCIA |
| R2-34 | U `test_r2_retry_after_lost_put_response_preserves_the_committed_object` perde a resposta após persistir. O retry na mesma chave preserva os bytes, mas a API de criação não tem chave de idempotência e uma nova tentativa tem outra chave. Um objeto do primeiro PUT pode ficar órfão se a confirmação se perder. | BUG ENCONTRADO |
| R2-35 | U `test_r2_throttled_requests_stop_at_sdk_retry_budget` executa o SDK, recebe três 503 SlowDown sintéticos e encerra no orçamento configurado para o teste. E confirma que o serviço não cria loop adicional. O orçamento efetivo da implantação não foi inspecionado. | APROVADO POR EVIDÊNCIA |
| R2-36 | PG `test_storage_download_reports_failure_before_pdf_response[unavailable]` reproduziu início como 200. Agora a rota retorna 503 JSON sanitizado antes dos bytes. Se a falha ocorre após o início do PDF, a transferência é interrompida. | CORRIGIDO E REVALIDADO |
| R2-37 | A exclusão de negócio é lógica. PG `test_storage_failed_cleanup_preserves_original_failure` confirmou que o erro de DELETE compensatório ocultava a falha inicial; agora a falha original é preservada com aviso sanitizado. O caso de objeto retido confirma que o arquivo órfão continua sem referência. | CORRIGIDO E REVALIDADO |
| R2-38 | Referência válida e objeto ausente. PG `test_storage_download_reports_failure_before_pdf_response[missing]` agora recebe 404 JSON em vez de iniciar PDF com 200. U `test_r2_storage_round_trip_and_discard_uncommitted` revalida o mapeamento do SDK. | CORRIGIDO E REVALIDADO |
| R2-39 | U `test_r2_repeated_cleanup_preserves_other_workspaces` sincroniza dois executores para excluir o mesmo órfão em memória, com objeto do outro escopo presente. A operação é idempotente na simulação. | APROVADO POR EVIDÊNCIA |
| R2-40 | PG `test_storage_open_stream_does_not_grant_a_new_download[delete]` inicia leitura, converte o documento para exclusão lógica, recebe 404 para nova leitura e termina o stream original. O arquivo retido ainda existe. | APROVADO POR EVIDÊNCIA |
| R2-41 | E confirma secrets separados no Compose e nomes distintos na documentação. O copiador recusa destinos iguais. A política efetiva das duas credenciais exige revisão do painel. | BLOQUEADO |
| R2-42 | E no frontend `f3f8f6d`, configuração Angular e JavaScript local em `dist/rubrica-web/browser`. A busca pelas quatro variáveis R2 e pelo domínio do endpoint retornou zero ocorrências em 23 bundles locais. O overlay injeta os arquivos só no Core. O bundle servido em staging ainda depende de confirmação do deploy. | APROVADO POR EVIDÊNCIA |
| R2-43 | PG valida GET indisponível e falha na compensação sem diagnóstico privado no corpo ou nos logs testados. O teste de link confirmou que o Core registrava o token no caminho. O access log agora usa o mesmo marcador fixo do gateway e web. A telemetria e os logs efetivos dos demais provedores seguem para homologação. | CORRIGIDO E REVALIDADO |
| R2-44 | U `test_r2_new_client_accepts_rotated_storage_credentials_without_changing_content_key` reconstrói o cliente com credencial sintética nova, preserva a chave de conteúdo e lê os mesmos bytes. Falta validação de rotação real e revogação no provedor. | APROVADO POR EVIDÊNCIA |
| R2-45 | E confirma que a aplicação usa operações de objeto. Sem evidência do escopo real e da ausência de permissão administrativa no token implantado. | BLOQUEADO |
| R2-46 | PG `test_storage_routes_preserve_workspace_and_role_boundaries` confirmou `private, no-store` e negou outro tenant no mesmo caminho. E revisou as rotas internas e do web. Faltam regras efetivas de cache da borda. | APROVADO POR EVIDÊNCIA |
| R2-47 | U `test_reorganize_rejects_source_cleanup_in_destination_namespace` reproduziu entrada que permitia atingir o destino da migração com exclusão. Agora rejeita prefixo vazio e a hierarquia canônica antes de criar o cliente. Testes de rollback e dois executores preservam objetos vizinhos. O produto não possui varredura geral de órfãos. | CORRIGIDO E REVALIDADO |
| R2-48 | PG `test_storage_rechecks_workspace_closed_while_uploading` fecha o workspace após a escrita e antes da persistência. O Core responde 410, reverte consumo e descarta a chave não referenciada. O encerramento atual abre modo de exportação com prazo. A política de expurgo definitivo do provedor não foi comprovada. | APROVADO POR EVIDÊNCIA |
| R2-49 | A ausência provocada de objeto foi validada no caso R2-38; o migrador também contabiliza ausentes. Nenhuma política lifecycle efetiva foi disponibilizada para confrontar com referências e retenção. | BLOQUEADO |
| R2-50 | U revalidou AES-256-GCM em chunks, rejeição de chave errada e legados. PG revalidou original e PDF assinado no fluxo. Verificador de backup rejeitou objeto diferente do manifesto. E confirma Restic separado para backup dos bancos. Restic e TLS efetivos e a restauração em staging são pendências. | COBERTO E REVALIDADO |

## Casos adicionais

- **R2-51 · Alta · Corrigido e revalidado.** U `test_r2_closes_body_when_encryption_header_is_invalid` provou que uma falha de cabeçalho deixava o corpo S3 aberto. O leitor agora fecha a origem em erro.
- **R2-52 · Alta · Dependente de validação humana.** O download só pode retornar um novo status antes do primeiro bloco. Após o início, uma falha aborta o stream e a verificação retém o bloco final. Validar no navegador que download interrompido não é apresentado como completo, com gateway e R2 descartáveis.
- **R2-53 · Alta · Dependente de validação humana.** O OpenTelemetry opcional pode observar URLs de rotas com token. O log do aplicativo foi sanitizado, porém a exportação real de spans e o filtro do coletor desse ambiente exigem validação separada.

## Pendências para decisão e homologação

1. **Erro com confirmação perdida.** R2-34 precisa de estratégia de idempotência da API e reconciliação de objetos quando não se sabe se o PUT ou o commit foi concluído. Uma limpeza ampla seria insegura sem cruzar referências de versões, documentos assinados, solicitações e operações em andamento. Manter a confirmação de posse antes de automatizar remoções.
2. **Transferência em andamento.** Decidir se a perda de permissão deve interromper downloads abertos no ato. Hoje a autorização acontece no início, logo uma segunda conexão é negada e a primeira pode terminar. O teste também demonstra a diferença para exclusão lógica.
3. **Configuração efetiva.** Revisar em painel as permissões por bucket, r2.dev, domínios, CORS, lifecycle e regras de cache. Para R2-07, comparar GET autorizado e anônimo sobre um único objeto sintético em staging. Verificar só o resultado e o status, sem registrar URL ou chaves. Credenciais de staging nunca devem ser apresentadas ao destino de produção. [Permissões de tokens](https://developers.cloudflare.com/r2/api/tokens/) · [Acesso público a buckets](https://developers.cloudflare.com/r2/buckets/public-buckets/)
4. **Ensaio com storage remoto.** Em staging autorizado e isolado, enviar PDF fictício, obter original e assinado pelo aplicativo, comparar SHA-256, verificar conteúdo ilegível no R2 e repetir a prévia com outra identidade. Exercitar a migração em objetos de teste e conferir a atualização condicional e a reexecução idempotente. O ETag só serve de condição de gravação; o SHA-256 continua sendo a verificação de integridade do plaintext. [Compatibilidade S3 do Cloudflare R2](https://developers.cloudflare.com/r2/api/s3/api/)
5. **Backups e alcance da criptografia.** Restaurar snapshot de teste em destino descartável com credencial do repositório e separar o ensaio de recuperação do acervo no R2. O backup diário Restic guarda os bancos. O arquivo manual de PDFs exporta conteúdo legível para restauração e exige armazenamento protegido. O Core descriptografa o conteúdo no servidor, e o HTTPS do endpoint e seu certificado precisam ser confirmados na implantação. Essa arquitetura é criptografia da aplicação em repouso e TLS em trânsito, sem criptografia ponta a ponta.

## Totais, regressões e comandos

- **Triagem dos 50 originais.** 21 prioritários, 2 secundários, 8 adaptados, 6 cobertos, 8 não aplicáveis e 5 bloqueados.
- **Status dos 50 originais.** 21 aprovados por evidência, 9 corrigidos e revalidados, 5 cobertos e revalidados, 8 não aplicáveis, 5 bloqueados, 1 dependente de validação humana e 1 bug aberto. Os três casos adicionais ficam fora dos totais.
- **Linha de base.** 22 passaram e 42 ficaram fora do filtro inicial. Nenhuma falha preexistente foi detectada nessa bateria. A primeira execução dos casos PG novos encontrou dois erros na preparação das fixtures, corrigidos sem reduzir os oráculos. Outra execução revelou que o sufixo hexadecimal passa na leitura como UUID e retorna 404 por não existir, resolvendo a expectativa inicial de 422.
- **Regressões.** 28 casos adicionais de pytest, contando parametrizações. Os novos testes estão em `tests/test_r2_document_storage.py` e `tests/test_database_workflow.py`. Os alvos de QA existentes já incluem esses módulos.
- **Implementação.** `modules/document/storage.py`, `modules/document/document_router.py`, `modules/signature_request/database_workflow_service.py`, `modules/signature_request/signature_request_router.py` e `infrastructure/pdf_response.py` no Core. A sanitização de caminho fica no HTTP do shared kernel. A validação do destino de limpeza fica em `toolbox/operations/reorganize_r2_documents.py`.
- **Execução local.** `python3.14 -m pytest -q --junitxml=/tmp/rubrica-stripe-tests.xml tests --tb=short` no executor local `/tmp/rubrica-stripe-validation.sh`, com `RUBRICA_DATABASE_TESTS=1`, PostgreSQL 16 e Redis descartáveis em loopback. Resultado **627 aprovados**, três avisos de dependências ou do relatório JUnit. A preparação aplicou as migrações dos cinco bancos temporários. Não houve R2 remoto nem Docker.
- **Qualidade.** Ruff nos arquivos Python alterados e `git diff --check` passaram. O exame dos 23 bundles locais do frontend retornou zero correspondências para a configuração privada R2. Foram preservadas as alterações anteriores do relatório de login.
- **Publicação.** Alterações locais, sem commit, push ou deploy. A homologação da recuperação e das políticas de acesso e retenção é do operador.
