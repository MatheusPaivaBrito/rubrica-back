# Revisão crítica de QA — Upload e processamento de arquivos

Base local `6d7161b` da release `release/sem-api-empresarial`, em HEAD destacado. O frontend de referência está em `f3f8f6d`. As alterações locais de R2 e PostgreSQL foram preservadas. O contrato está em [EDGE_SECURITY.md](EDGE_SECURITY.md#upload-boundary) e no [plano crítico da release](rubrica-plano-revisao-critica.md).

## Arquitetura e contrato

A interface envia o PDF como corpo binário ao Core. `POST /documents` e `POST /documents/{document_id}/versions` recebem os bytes por ASGI, com limite configurável de 50 MiB, 1.000 páginas por padrão e nomes de até 120 caracteres na API. O gateway e web têm limites de tamanho e tempo de inatividade entre leituras. O Core usa pypdf para rejeitar estrutura inválida e conteúdo ativo conforme o contrato. O frontend renderiza canvas via PDF.js. O backend local usa arquivos privados e chaves opacas. O R2 recebe um PUT cifrado, com spooling de ciphertext e chave condicionada a inexistência. O documento fica acessível depois do commit, que também aplica a franquia quando cabível. Upload e criação da versão são síncronos do ponto de vista do cliente. Os artefatos de assinatura têm operações próprias.

## Triagem antes da execução

P = prioritário, S = secundário, A = adaptar, C = coberto, N = não aplicável, B = bloqueado. Cr = crítico, Al = alto. Custo baixo usa teste unitário ou código, médio acrescenta PostgreSQL, ASGI, transporte ou arquivos descartáveis, alto exige navegador, configuração implantada ou decisão operacional.

| ID | Triagem | Gravidade | Componente, hipótese, impacto e garantia | Cobertura e custo |
|---|---|---|---|---|
| UPL-01 | P | Al | Validador recebe zero bytes. Rejeitar antes de gravar. | Rota e verificação do estado, médio. |
| UPL-02 | A | Al | Upload é corpo binário. POST sem corpo equivale a arquivo ausente, sem versão incompleta. | ASGI e PostgreSQL, médio. |
| UPL-03 | C | Cr | MIME/extensão PDF em arquivo de outro tipo. Conferir marcador e parser. | `test_rejects_disguised_files`, baixo. |
| UPL-04 | A | Cr | A rota não aceita imagem nem HTML. Validar mídia e bytes. | Ensaios ASGI e validador, baixo. |
| UPL-05 | C | Al | PDF com MIME incorreto ou corpo de outro tipo. Negar. | `test_rejects_disguised_files`, baixo. |
| UPL-06 | P | Al | Truncamento ou estrutura inválida. Erro controlado e nenhum registro. | PDF inerte incompleto, médio. |
| UPL-07 | C | Al | Proteção por senha. Rejeitar com código documentado. | `test_rejects_active_or_encrypted_pdfs`, baixo. |
| UPL-08 | C | Cr | Script e ações automáticas no grafo. Devem ser recusados antes da publicação. | Teste existente e fixture de ação inerte, baixo. |
| UPL-09 | P | Cr | Referência a recursos externos no processamento ou na visualização. Verificar leitura local e comportamento de navegação. | Fixture inerte, teste de transporte local quando disponível, alto para browser. |
| UPL-10 | P | Cr | Arquivo PDF legítimo com outro formato anexado fora do trailer. Conferir enquadramento dos bytes. | PDF e conteúdo inertes, baixo. |
| UPL-11 | P | Cr | Anexo do PDF contém bytes inertes de outro formato. Serviços aceitam apenas páginas passivas. | Fixture pypdf, baixo. |
| UPL-12 | A | Cr | Não há antivírus no Compose revisto. Validar isolamento do conteúdo incompatível e antiatividade, registrando o alcance. | Configuração e mesmas fixtures passivas, baixo. |
| UPL-13 | C | Cr | Nome com componentes de caminho não altera destino. | Testes de nome e storage opaco, baixo. |
| UPL-14 | P | Cr | Caminho absoluto Unix, Windows ou equivalente. Negar e preservar destino. | Validador e storage, baixo. |
| UPL-15 | C | Al | Nome longo ultrapassa as constraints da API. Erro 422 em ambas as rotas. | Schema e parâmetros FastAPI, médio. |
| UPL-16 | P | Al | Controles incluem C0, DEL e C1. Preservar logs, nome e cabeçalhos. | Fixture Unicode e validação de header, baixo. |
| UPL-17 | P | Al | Nome com Unicode e emojis deve permanecer igual via API, com chave opaca. | ASGI e PostgreSQL, médio. |
| UPL-18 | P | Cr | Nome com markup é exibido como texto. Revisar binding e, se disponível, trecho da tela em navegador. | View Angular e fixture de metadados, médio. |
| UPL-19 | P | Cr | Nome legado com delimitadores de cabeçalho. Content-Disposition deve escapar e oferecer fallback. | Teste de helper, baixo. |
| UPL-20 | S | Al | Dois nomes equivalentes visualmente não colidem na identidade de objetos. | Teste de nomes normalizados e storage, médio. |
| UPL-21 | P | Al | Corpo igual ao limite é aceito, em fixture reduzida. | ASGI e PostgreSQL, médio. |
| UPL-22 | C | Al | Um byte extra deve dar 413 e não consumir franquia. | Leitor existente mais estado persistido, médio. |
| UPL-23 | P | Al | Tamanho declarado divergente dos bytes recebidos pela ASGI. Limite examina os bytes reais e inconsistência é rejeitada. | ASGI, camada HTTP de borda separada, médio. |
| UPL-24 | C | Al | Sem Content-Length o limite continua efetivo. | `test_streaming_reader_stops_above_the_limit`, baixo. |
| UPL-25 | P | Al | Cliente lento ocupa recepção. Distinguir tempo entre bytes de prazo total. | Configuração e ensaio controlado de proxy se disponível, alto para LIVE. |
| UPL-26 | P | Al | Parsing e I/O não devem travar as demais rotas do worker. Validar responsividade com trabalho sintético retido. | Concorrência ASGI limitada, médio. |
| UPL-27 | N | Cr | ZIP ou upload de arquivo compactado não é formato aceito. Streams comprimidos internos de PDF têm verificações próprias. | MIME e código, baixo. |
| UPL-28 | A | Al | Entrada de imagem avulsa é rejeitada. Imagem incorporada e canvas exigem limites do renderizador. | View PDF.js e ensaio inerte de dimensões disponíveis, alto para browser. |
| UPL-29 | P | Al | Página fora do limite ou de dimensões inválidas. Eliminar antes de aceitar arquivo. | PDFs pequenos com teto reduzido, médio. |
| UPL-30 | P | Al | Dois tenants enviam PDFs enquanto toca outra rota. Diferenciar responsividade de equidade de throughput. | ASGI local e limites estáticos da borda, médio. |
| UPL-31 | C | Cr | Slug de outro workspace. Negar antes de criar arquivo ou consumir franquia. | Integração R2/PG, médio. |
| UPL-32 | P | Cr | Query/body informam proprietário indevido. Persistir somente a identidade autenticada. | ASGI e PostgreSQL, médio. |
| UPL-33 | C | Cr | Membro revogado antes do commit. Nova versão rejeitada e objeto compensado. | Integração PG de revogação, médio. |
| UPL-34 | C | Al | Última unidade em dois commits. Uma gravação consome uma vez. | Integração concorrente com lock PG, médio. |
| UPL-35 | C | Al | Falha transacional após consumo. Rollback de contador e remoção de chave não publicada. | Integração PG/R2, médio. |
| UPL-36 | P | Al | Repetir POST após resposta perdida. Avaliar idempotência de negócio e ausência de dupla franquia. | Caso R2-34 e ensaio persistido, médio. |
| UPL-37 | P | Cr | Cliente insere quantidade, custo ou tamanho em query. Franquia e bytes reais vêm do servidor. | ASGI e PostgreSQL, médio. |
| UPL-38 | P | Al | Período muda enquanto o storage escreve. Observar consumo no ciclo confirmado na transação. | Barreira ou mudança determinística com PG, médio. |
| UPL-39 | P | Cr | Status passa a inadimplente ou expira durante upload. Aplicar regras já definidas de acesso e franquia, sem inventar bloqueio. | Billing e integração com relógio controlado, médio. |
| UPL-40 | P | Al | Mesmos bytes em abas independentes. Conferir se arquivos independentes são permitidos e como a franquia é contada. | Integração concorrente com PG, médio. |
| UPL-41 | P | Al | ASGI entrega disconnect durante o corpo. Liberar buffer e evitar chamada de gravação. | Evento sintético de desconexão, médio. |
| UPL-42 | N | Al | Cliente manda bytes e R2 usa PutObject. Nenhuma parte multipart criada. | Implementação e contrato de API, baixo. |
| UPL-43 | A | Al | Processo termina antes do corpo completo. Verificar ausência de persistência antes de validar; morte durante escrita é caso separado. | ASGI reduzido e inspeção, médio. |
| UPL-44 | N | Al | Upload não usa fila. Operações de assinatura são outro fluxo. | Rota e arquitetura, baixo. |
| UPL-45 | P | Al | Commit termina e resposta se perde. Conferir se retry conhece documento confirmado. | Cenário R2-34 e ensaio local, médio. |
| UPL-46 | P | Cr | Enquanto verificação está retida, outro acesso não vê PDF. | Barreira de processamento, rota e PG, médio. |
| UPL-47 | P | Cr | Parser falha sobre entrada malformada. Rejeição sem traceback com valores do documento, e requisição seguinte funciona. | Exceção sintética e teste de recuperação, médio. |
| UPL-48 | P | Al | Falha de escrita local ou no spool cifrado. Preservar estado, quota e temporários. | ENOSPC simulado sem consumir disco, médio. |
| UPL-49 | P | Cr | Gravadores concorrentes de workspaces distintos não misturam buffers e chaves. | Contrato de storage e teste PG, médio. |
| UPL-50 | P | Cr | Conferir os temporários privados, nomes de log, payloads, trace e visibilidade dos erros. | Testes com marcadores inertes, E e evidência de implantação quando necessária, alto. |

## Resultados por cenário

**Níveis de evidência.** U = unidade com PDFs e fixtures inertes. PG = API ou serviço com PostgreSQL 16 real descartável e storage local. E = código ou configuração versionada. X = processo descartável em loopback. R2 = SDK simulado com criptografia real da aplicação, sem contato com buckets. Os cenários de isolamento usaram dois administradores de workspaces independentes e um membro.

| ID | Pré-condição, expectativa e evidência observada | Status final |
|---|---|---|
| UPL-01 | PG `test_upload_bad_body_preserves_storage_and_quota` recebeu PDF com zero bytes, deu 400 e deixou documento, storage e franquia intocados. | APROVADO POR EVIDÊNCIA |
| UPL-02 | O contrato recebe arquivo como corpo da requisição. PG o POST sem bytes recebeu 400 e não criou registro em `test_upload_bad_body_preserves_storage_and_quota`. | APROVADO POR EVIDÊNCIA |
| UPL-03 | U `test_rejects_disguised_files` rejeitou texto com marcador de script, apesar de extensão e MIME PDF. `test_upload_bad_body_preserves_storage_and_quota` confirmou rejeições antes da persistência. | COBERTO E REVALIDADO |
| UPL-04 | PG `test_upload_bad_body_preserves_storage_and_quota` resultou em 415 para HTML inerte declarado como imagem, sem alterar storage e franquia. | APROVADO POR EVIDÊNCIA |
| UPL-05 | U `test_rejects_disguised_files` rejeitou PDF com MIME HTML e corpos que não são PDF mesmo sob MIME PDF. | COBERTO E REVALIDADO |
| UPL-06 | PG `test_upload_bad_body_preserves_storage_and_quota` rejeitou PDF truncado sem EOF com 415 e sem efeito persistido. U revalidou tratamento de erro do parser. | APROVADO POR EVIDÊNCIA |
| UPL-07 | U `test_rejects_active_or_encrypted_pdfs` reexecutou PDF com senha e verificou código de rejeição. A configuração permite apenas PDF sem criptografia na entrada. | COBERTO E REVALIDADO |
| UPL-08 | U revalidou o bloqueio de script e ação automática. `test_pdf_rejects_active_annotation_and_remote_file_action` reproduziu a aceitação de anotações ativas descritas como valores e agora as recusa com `pdf_requires_flattening`. | CORRIGIDO E REVALIDADO |
| UPL-09 | U `test_pdf_validation_does_not_follow_passive_links_or_accept_embedded_files` validou link passivo com o conector local monitorado e nenhuma conexão. `test_pdf_rejects_active_annotation_and_remote_file_action` confirmou que referência a arquivo remoto antes aceita é bloqueada. O efeito no navegador, inclusive em downloads legados, ainda exige ensaio. | CORRIGIDO E REVALIDADO |
| UPL-10 | U `test_pdf_requires_eof_at_end_and_accepts_pdf_whitespace` reproduziu aceitação de conteúdo inerte concatenado após o EOF. Agora retorna 415 e continua aceitando whitespace válido. A evidência cobre concatenação ao final, sem afirmar detecção universal de poliglotas. | CORRIGIDO E REVALIDADO |
| UPL-11 | U aceitou só o exemplo passivo, recusou anexo com bytes inertes e bloqueou também subtipo de anexo isolado em `test_pdf_rejects_active_annotation_and_remote_file_action`. | CORRIGIDO E REVALIDADO |
| UPL-12 | E no Compose e no fluxo não encontrou antivírus nesse checkout. Adaptado ao contrato de PDF passivo. U e PG recusaram formato disfarçado, conteúdo ativo e anexos antes do armazenamento. Cobertura por assinaturas de malware não existe nesse caminho. | APROVADO POR EVIDÊNCIA |
| UPL-13 | U `test_rejects_disguised_files` e `test_pdf_rejects_paths_and_control_characters_in_names` rejeitaram caminhos relativos. `test_storage_uses_an_opaque_non_executable_file` revalidou que o nome nunca define o caminho de armazenamento. | COBERTO E REVALIDADO |
| UPL-14 | U `test_pdf_rejects_paths_and_control_characters_in_names` recusou caminhos absolutos Unix e Windows e separadores de caminho. Storage continua gerando chave opaca. | APROVADO POR EVIDÊNCIA |
| UPL-15 | U `test_rejects_document_filenames_longer_than_120_characters` aprovou a restrição do DTO. PG confirmou 422 para nome de 121 caracteres tanto na criação quanto na versão. | COBERTO E REVALIDADO |
| UPL-16 | U `test_pdf_rejects_paths_and_control_characters_in_names` reproduziu aceitação de DEL e C1. A validação agora recusa a categoria Unicode Cc, preservando nome Unicode e emoji legítimos em PG. | CORRIGIDO E REVALIDADO |
| UPL-17 | PG `test_upload_uses_real_size_owner_and_filename_at_the_configured_limit` preservou acentos, emoji e texto literal, com nome codificado no download e chave de storage opaca. | APROVADO POR EVIDÊNCIA |
| UPL-18 | E em `dashboard-page.component.ts:521` mostra interpolação de texto e binding de title. PG preservou nome com markup literal. Navegador para validar o DOM e o comportamento de todos os pontos de renderização indisponível. | BLOQUEADO |
| UPL-19 | U `test_legacy_filenames_cannot_change_content_disposition_headers` confirmou fallback ASCII e escape de aspas, CR e LF no nome legado usado pelo helper. | APROVADO POR EVIDÊNCIA |
| UPL-20 | PG `test_upload_concurrent_workspaces_keep_distinct_bytes_and_names` usou formas NFC e NFD. Confirmou chaves e IDs distintos inclusive para os dois nomes no mesmo workspace. | APROVADO POR EVIDÊNCIA |
| UPL-21 | PG `test_upload_uses_real_size_owner_and_filename_at_the_configured_limit` aceitou um PDF exatamente no teto reduzido. X Nginx aceitou 1.024 bytes no teto equivalente. | APROVADO POR EVIDÊNCIA |
| UPL-22 | U `test_streaming_reader_stops_above_the_limit` revalidou o 413. PG e X usaram exatamente um byte acima. Depois da rejeição, só o upload válido consumiu uma unidade e chegou ao upstream. | COBERTO E REVALIDADO |
| UPL-23 | U `test_upload_checks_declared_and_observed_length` injetou metadado ASGI divergente. Agora valor inválido ou negativo e comprimento discrepante dão 400, e corpo acima do teto mantém 413 antes de copiar o chunk. O ensaio do Nginx usou apenas framing HTTP válido. | CORRIGIDO E REVALIDADO |
| UPL-24 | U `test_streaming_reader_stops_above_the_limit` omitiu Content-Length. O leitor rejeitou os bytes reais acima do teto com 413. | COBERTO E REVALIDADO |
| UPL-25 | X aplicou a diretiva de timeout com 1 segundo. O cliente estagnado foi encerrado, o log registrou 408 e o upstream não recebeu o corpo. A diretiva controla o intervalo entre leituras. Duração total e configuração efetiva da borda seguem abertas. | APROVADO POR EVIDÊNCIA |
| UPL-26 | PG `test_upload_validation_keeps_core_responsive_and_hides_pending_document` reproduziu bloqueio da listagem enquanto o validador aguardava. O parsing e a gravação síncronos agora usam threadpool. A listagem responde durante o teste, e X confirma limite de conexões com 429. | CORRIGIDO E REVALIDADO |
| UPL-27 | E só admite MIME e framing PDF. Não há upload ZIP, extração de arquivos ou suporte a archive. Streams comprimidos internos do PDF são tratados pelo parser, com risco de renderização discutido em UPL-28/29. | NÃO APLICÁVEL |
| UPL-28 | E confirmou que imagem avulsa é rejeitada e que o componente limita a área de cada canvas. O teto da decodificação de imagens incorporadas e o comportamento em navegador não foram demonstrados. A validação de dimensão não finita foi exercitada em UPL-29. | BLOQUEADO |
| UPL-29 | U `test_pdf_page_count_checks_multiple_real_pages_with_a_reduced_limit` testou limite reduzido e páginas reais. A versão anterior materializava páginas antes do limite. Agora a API percorre a árvore primeiro e rejeita página fora do limite, nó inválido e dimensões não finitas. | CORRIGIDO E REVALIDADO |
| UPL-30 | PG provou progresso de outra rota durante validação e separação de bytes de dois tenants. X controla concorrência por IP em perfil reduzido. Equidade e memória agregada com vários clientes não têm orçamento homologado. | DEPENDENTE DE VALIDAÇÃO HUMANA |
| UPL-31 | PG `test_storage_routes_preserve_workspace_and_role_boundaries` enviou PDF válido ao slug alheio. Recebeu 403 e preservou um único objeto do dono. | COBERTO E REVALIDADO |
| UPL-32 | PG `test_upload_uses_real_size_owner_and_filename_at_the_configured_limit` enviou `created_by` alheio junto do PDF. O proprietário gravado foi a identidade autenticada. | APROVADO POR EVIDÊNCIA |
| UPL-33 | PG `test_pg_in_flight_upload_revalidates_permission_and_record[revoke_member]` revogou o membro entre PUT e persistência. Dá 403, mantém a versão anterior e remove a chave nova. | COBERTO E REVALIDADO |
| UPL-34 | PG `test_pg_last_document_unit_is_consumed_once` sincronizou dois uploads para a última unidade. Um recebeu 201, o outro 402, com um registro confirmado e uma unidade consumida. | COBERTO E REVALIDADO |
| UPL-35 | PG `test_storage_upload_failures_preserve_documents_and_quota[persist]` reverteu o contador e apagou a única chave compensável após falha de persistência. | COBERTO E REVALIDADO |
| UPL-36 | PG `test_upload_repeated_request_is_a_distinct_chargeable_document[lost_response]` descartou a resposta ASGI após o 201, confirmou a escrita no banco e repetiu a requisição. O segundo POST criou outra chave e consumiu outra unidade. A API não recebe identidade da operação. | BUG ENCONTRADO |
| UPL-37 | PG enviou tamanho e custo declarados falsos em parâmetros ao lado de PDF legítimo. O tamanho persistido veio dos bytes recebidos e o contador cresceu uma unidade. | APROVADO POR EVIDÊNCIA |
| UPL-38 | PG `test_upload_charges_entitlement_current_at_persistence[renewed]` publicou o novo ciclo entre escrita e persistência. O contador zerou por renovação e o upload entrou no ciclo novo com uma unidade. | APROVADO POR EVIDÊNCIA |
| UPL-39 | PG `test_upload_charges_entitlement_current_at_persistence` manteve a franquia paga durante a carência e respondeu 402 quando cheia. Após a carência, respondeu 409 se a equipe excedia o limite do plano efetivo. Com um único membro, aplicou o comportamento gratuito existente e não incrementou o contador pago. | APROVADO POR EVIDÊNCIA |
| UPL-40 | PG `test_upload_repeated_request_is_a_distinct_chargeable_document[concurrent]` enviou simultaneamente dois POSTs com os mesmos bytes. Com franquia disponível, ambos receberam 201, com IDs e chaves distintos e duas unidades. A repetição involuntária após perda de resposta é UPL-36. | APROVADO POR EVIDÊNCIA |
| UPL-41 | U `test_interrupted_body_stops_before_pdf_validation` abortou antes do PDF completo. O desconectado não gera mais exceção ASGI bruta no leitor e a gravação não é alcançada. X confirmou remoção do spool de corpo e a próxima requisição íntegra. | CORRIGIDO E REVALIDADO |
| UPL-42 | E confirmou corpo binário único e `PutObject` no SDK. Não existem partes multipart dessa operação para retomar ou reconciliar. | NÃO APLICÁVEL |
| UPL-43 | X interrompeu um processo Uvicorn descartável depois da recepção real do primeiro fragmento. O adaptador de escrita sintético não foi chamado. Após reiniciar, um PDF válido chegou ao ponto de escrita. O estado quando a interrupção acontece depois do commit está em UPL-45. | APROVADO POR EVIDÊNCIA |
| UPL-44 | E confirmou que não existe fila de criação de documentos nem tarefa por upload entregue a worker separado. Operações de assinatura têm estágio próprio. | NÃO APLICÁVEL |
| UPL-45 | PG descartou a resposta HTTP após persistência e reproduziu duplicação da operação por novo POST. Mesmo defeito de UPL-36, R2-34 e PG-28. | BUG ENCONTRADO |
| UPL-46 | PG `test_upload_validation_keeps_core_responsive_and_hides_pending_document` reteve validação, observou lista vazia e liberou o processamento. O PDF ficou disponível somente após o 201, e os bytes baixados foram iguais. | APROVADO POR EVIDÊNCIA |
| UPL-47 | U simulou `LimitReachedError` e overflow do parser e reproduziu erro escapando. Agora são rejeitados com diagnóstico sanitizado. Teste com nó inválido usa PDF estrutural inerte. O PDF passivo seguinte continuou válido. | CORRIGIDO E REVALIDADO |
| UPL-48 | U e PG simularam ENOSPC em escrita parcial. A correção remove somente o arquivo desta tentativa, preserva objetos anteriores e retorna 503 genérico, sem consumo de franquia nem registro. R2 simulou perda no PUT com spool cifrado e conferiu fechamento. | CORRIGIDO E REVALIDADO |
| UPL-49 | PG `test_upload_concurrent_workspaces_keep_distinct_bytes_and_names` sincronizou gravadores de dois workspaces, leu os bytes corretos de cada um e recebeu 403 nas leituras cruzadas. Arquivos locais terminaram em modo 0400. | APROVADO POR EVIDÊNCIA |
| UPL-50 | U reproduziu pypdf registrando valor da árvore e aceitando o PDF. Agora rejeita antes dessa etapa e o marcador não é logado. PG sanitizou diagnóstico de storage. R2 confirmou spool cifrado e fechado. Retenção de logs, metadados de erro do proxy e traces da implantação ainda exigem homologação. | CORRIGIDO E REVALIDADO |

## Casos adicionais

- **UPL-51 · Alta · Corrigido e revalidado.** U `test_pdf_rejects_invalid_page_tree_entry_without_logging_its_value` usou um nó de texto inerte em lugar de nó de página. Antes, o parser descartava o nó, incluía o texto em warning e aceitava o arquivo. A inspeção antecipada bloqueou esse caminho.
- **UPL-52 · Alta · Aprovado por evidência.** R2 `test_upload_r2_spool_rollover_remains_ciphertext_and_closes_on_backend_error` impôs transbordamento do spool a um byte e falha do transporte. O arquivo continha somente o envelope cifrado, o descritor fechou e o diretório de teste permaneceu vazio.
- **UPL-53 · Alta · Dependente de validação humana.** Downloads já autorizados continuam sendo uma questão de janela de revogação estabelecida no R2. Validar também no navegador e no gateway que uma transferência abortada não aparece como completa.

## Limites da evidência e homologação

1. **UPL-36/45.** Definir idempotência e reconciliação de tentativas com confirmação perdida em conjunto com R2-34 e PG-28. Dois documentos com conteúdo igual podem ser enviados de propósito, logo um hash de conteúdo sozinho não identifica a intenção de reenvio.
2. **UPL-18/28.** Executar o E2E de prévia e o ensaio de nomes como texto em navegador real, mais renderização de imagens usando limites reduzidos e fixtures inertes. Sem navegador, não houve validação de canvas, memória total de múltiplas páginas nem decodificação de imagens incorporadas.
3. **UPL-25/30.** Confirmar regras efetivas de tempo, corpo e conexões no caminho do gateway. Comparar dois tenants com quantidade e tamanho controlados, medir memória total e espera e acordar orçamento de concorrência. O timeout de leitura do Nginx mede inatividade entre leituras. [Nginx client_body_timeout](https://nginx.org/en/docs/http/ngx_http_core_module.html#client_body_timeout)
4. **UPL-50.** Conferir temporários, diagnósticos de erro e exportação de traces de staging com amostra sintética e marcadores sem dados sensíveis. Revisar se nome e título presentes na query podem chegar aos logs de erro do proxy ou a spans. A proteção testada cobre os caminhos reproduzidos da API e do spool.
5. Homologar upload, original, revisão por outra conta e artefato assinado em staging com o R2 de teste. Comparar o contrato de 50 MiB no navegador, proxy e Core antes do merge. Nenhum servidor, volume ou bucket remoto foi utilizado nesta rodada.

## Totais, regressões e comandos

- **Triagem dos 50 originais.** 29 prioritários, 1 secundário, 5 adaptados, 12 cobertos e 3 não aplicáveis. A disponibilidade do navegador foi confirmada durante a execução.
- **Status dos 50 originais.** 19 aprovados por evidência, 11 cobertos e revalidados, 12 corrigidos e revalidados, 3 não aplicáveis, 2 bloqueados, 2 com bug aberto e 1 dependente de validação humana. UPL-51 a UPL-53 ficam fora da soma.
- **Linha de base.** 184 passaram na bateria de upload, storage, equipe, workflow e PDF assinado. A primeira rodada unitária nova reproduziu 15 falhas. O ensaio posterior reproduziu separadamente o diagnóstico de biblioteca com texto do documento e a exceção de storage no HTTP. A preparação de carência assumia uma equipe elegível ao plano gratuito quando ela excedia o limite. Foram verificadas separadamente as duas situações com o oráculo do plano efetivo.
- **Backend.** A suíte completa passou com **683 testes** e os três avisos já conhecidos. A última rodada, que refinou o ensaio de reenvio e concorrência, passou com **13 casos de integração de upload**. As alterações acrescentam 38 casos de pytest contando parametrizações. Ruff e `git diff --check` passaram.
- **Frontend.** `npm test -- --watch=false` passou com **91 testes**. Playwright listou os 40 cenários configurados. Nenhum dos binários Chromium, Firefox ou WebKit estava disponível no executor. Nenhum E2E de navegador foi marcado como executado.
- **Correções.** `apps/core_api/src/core_api/modules/document/pdf_validation.py` verifica final do PDF, estrutura da árvore de páginas, dimensões e nomes, bloqueia anotações ativas e trata falhas do parser. `document_router.py` revalida o tamanho observado, encerra corpos incompletos, envia parsing e gravação para threads e sanitiza falhas de armazenamento. `storage.py` limpa seu arquivo local parcial. Os testes novos estão em `tests/test_upload_security.py`, `tests/test_database_workflow.py` e `tests/test_r2_document_storage.py`.

### Comandos executados

- Linha de base. `python3.14 -m pytest -q tests/test_upload_security.py tests/test_r2_document_storage.py tests/test_database_workflow.py tests/test_team_management.py tests/test_signed_pdf_localization.py --tb=short`, com PostgreSQL 16 e Redis descartáveis.
- Ensaios unitários. `python3.14 -m pytest -q tests/test_upload_security.py --tb=short`.
- Regressão completa. `python3.14 -m pytest -q --junitxml=/tmp/rubrica-stripe-tests.xml tests --tb=short` no executor temporário.
- Regressão de reenvio. `python3.14 -m pytest -q tests/test_database_workflow.py -k 'test_upload_' --tb=short`, com `RUBRICA_DATABASE_TESTS=1`.
- Proxy local. `python3.14 /tmp/rubrica-upload-nginx-qa.py`. O perfil temporário usou teto de 1 KiB, timeout de inatividade de 1 segundo, uma conexão por origem e upstream de teste. O primeiro ensaio esperava status 408 no socket; o Nginx fechou o cliente e registrou 408 no log. A coleta final verificou o status no próprio proxy e a ausência de chamada ao upstream.
- Reinício local. `python3.14 /tmp/rubrica-upload-restart-qa.py`, com o caminho de imports do Core local. O executor parou só o processo criado para a prova e usou um adaptador sintético para registrar se a gravação chegou a ser chamada.

As correções e relatórios estão locais. O roteiro do R2 e do PostgreSQL reúne as demais pendências compartilhadas, e a aprovação da release segue humana.
