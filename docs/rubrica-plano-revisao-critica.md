# Rúbrica · Plano de revisão crítica da release

Esta revisão cobre Stripe, login, R2, upload e segurança do PostgreSQL com seus backups. Uma falha nesses fluxos pode causar cobrança indevida, perda de acesso, exposição de dados ou perda de documentos. Use junto do roteiro geral `rubrica-roteiro-testes-staging.md` da pasta compartilhada e da [referência de comandos de staging](staging-commands.md).

## Resultado da bateria complementar

A suíte passou com **1.000 testes**. São **873 no backend e 127 no frontend**. A rodada acrescentou 136 casos, dos quais 48 reproduziram falhas corrigidas e revalidadas. A revisão acumula 436 cenários com evidência local. Dos 475 catalogados, 17 não se aplicam e 22 dos aplicáveis mantêm pendência de homologação, correção ou decisão. [Relatório dos 1.000 testes](qa-1000.md) · [Rodada anterior](qa-300.md)

## Preparação

- Confirme os commits que estão efetivamente rodando em staging. A revisão parte de `268ba08` no backend e `5f93e50` no frontend ou de commits posteriores que incluam essas correções. Registre os hashes e execute `make staging-smoke`.
- Separe duas sessões de navegador, em perfis diferentes. Use um administrador de teste e outra conta autenticada sem acesso ao mesmo workspace. Separe um terceiro perfil ou conta caso precise testar desligamento de membro.
- Confirme o modo de teste do Stripe, os preços de teste e o destino de webhook de staging. Confirme o bucket e o prefixo exclusivos de staging. Use contas, documentos e compras fictícios na bateria funcional.
- Prepare um PDF simples, um PDF com duas páginas e nomes diferentes, um PDF válido próximo do limite e amostras inofensivas para as rejeições. Registre o SHA-256 dos arquivos válidos antes do envio.
- Execute os testes de falha controlada em ambiente descartável ou por injeção local, com o provedor simulado. Faça os testes de integração real em staging. Reserve a cópia de produção para o ensaio isolado descrito nas seções 11 e 12 do roteiro geral.

## Pendências para a homologação acompanhada

Use esta lista para retomar cada área com o responsável pelo Rúbrica. As seções e os relatórios vinculados guardam os casos, as evidências locais e os resultados esperados. Registre a evidência de staging e as decisões tomadas durante a revisão.

| Área | O que falta fechar |
| --- | --- |
| [ ] Stripe e cobrança | Validar o catálogo e o Checkout hospedado nas quatro moedas, compra, 3D Secure, recusa, abandono, reentrega válida, renovação, prorrata, mudanças de plano e cancelamento. Conferir estornos e contestações e decidir o efeito sobre acesso e histórico financeiro. Ensaiar conciliação de eventos posteriores a um backup. O alerta no Grafana continua opcional. [Casos ST-01 a ST-18](#1-stripe-e-cobranca) |
| [ ] Login, cadastro e sessão | Registrar o bloqueio da borda em login e recuperação e conferir a proteção por destinatário, os proxies e as origens confiáveis. Validar e-mail real, MFA, recuperação, cookies HTTPS e a separação do Redis. Repetir renovação e troca de workspace com duas abas. Se houver migração de senhas antigas, revisar a política antes de executá-la. Completar a evidência de sanitização nos destinos efetivos de logs. [Pendências de Auth](auth-qa-critical.md#ameacas-residuais-e-aprovacao-humana) |
| [ ] R2, criptografia e recuperação | Conferir acesso anônimo, escopo das credenciais por bucket, domínios, CORS, cache, lifecycle e TLS. Usar PDFs sintéticos para homologar upload, download, criptografia do original e do assinado, migração e recuperação do acervo. Decidir se a revogação interrompe um download já aberto e testar a interrupção no navegador. Conferir spans de rotas com links de assinatura. [Pendências do R2](r2-qa-critical.md#pendencias-para-decisao-e-homologacao) |
| [ ] Upload e processamento de PDFs | Em navegador real, conferir nomes apresentados como texto, imagens incorporadas e memória da prévia. Validar o limite de 50 MiB no caminho implantado, timeout, concorrência, descarte de temporários e sanitização de logs e traces. Conferir os fluxos de upload, prévia e leitura por outra conta em staging. [Pendências de upload](upload-qa-critical.md#limites-da-evidencia-e-homologacao) |
| [ ] PostgreSQL e backups | Conferir as roles efetivas de runtime, migrations e backup, a separação dos ambientes, o firewall, os listeners e o túnel. Validar logs, limites de lock e de execução e a revisão 0042 em cópia isolada. Restaurar um backup de prova e verificar grants, privacidade, retenção e proteção dos arquivos temporários e das roles exportadas. [Pendências do PostgreSQL](postgres-qa-critical.md#homologacao-e-decisoes-abertas) |
| [ ] Reenvio com confirmação perdida | Tratar como uma única pendência de upload, R2 e PostgreSQL. Determinar como identificar uma repetição involuntária, impedir nova cobrança de franquia e reconciliar objetos sem referência sem remover documentos válidos. [UPL-36 e UPL-45](upload-qa-critical.md#resultados-por-cenario) · [R2-34](r2-qa-critical.md#evidencia-por-cenario) · [PG-28](postgres-qa-critical.md#resultados-por-cenario) |
| [ ] Estado após a restauração | Definir e testar a reconciliação de contas, papéis e vínculos revogados depois do backup e de compras ou cancelamentos posteriores ao snapshot. Conferir o estado antes de reabrir o acesso. [PG-50](postgres-qa-critical.md#homologacao-e-decisoes-abertas) · [ST-09](#1-stripe-e-cobranca) |

## 1. Stripe e cobrança

A aprovação exige uma compra concluída no Stripe Test e a conferência do estado no Rúbrica. Use **Stripe → Ambiente de teste → Workbench → Logs** para observar a criação da sessão. Em **Webhooks**, abra o destino de staging e confira as entregas do evento correspondente.

| Caso | Ação e resultado esperado | Evidência |
| --- | --- | --- |
| [ ] ST-01 · Preço, moeda e periodicidade | Compare a tela de planos com a sessão aberta para BRL, USD, EUR e JPY. Confira mensal e anual. O país do workspace determina a moeda da compra. O emissor do documento de identidade permanece independente. Workspace legado sem país deve solicitar correção antes do checkout. Price ausente deve produzir erro acionável. | Moeda, plano, intervalo e valor exibidos no Rúbrica e no checkout. Para cada rejeição, confirme que nenhuma sessão foi criada. |
| [ ] ST-02 · Jornada paga | Abra checkout BRL e confirme que a conta e a franquia permanecem como estavam enquanto o pagamento estiver pendente. Pague com o cartão de teste. Confira a entrega do webhook, a ativação, a franquia e uma única assinatura criada. Atualize a página de retorno para confirmar que o estado persiste. | Estado antes e depois no Rúbrica e status da sessão, fatura e entrega em Stripe Test. |
| [ ] ST-03 · Sessões repetidas e moeda incorreta | No mesmo workspace, repita o clique, abra o checkout em duas abas e tente novamente após sair sem pagar. Reproduza o incidente com três sessões abertas e abandonadas em USD. Ao abrir em BRL, as sessões antigas elegíveis devem expirar. Preserve a sessão de controle de outro workspace e qualquer sessão com pagamento, fatura ou assinatura em andamento. | Inventário antes e depois por workspace e moeda. Uma única sessão utilizável para a tentativa em BRL. |
| [ ] ST-04 · Timeout e respostas do provedor | Na suíte local, simule uma resposta perdida após a criação e confirme que a repetição reaproveita a sessão ou a chave de idempotência. Em staging, teste uma recusa normal e um abandono. A conta e a franquia devem permanecer inalteradas nesses dois fluxos. | Resultado do teste de retry e estado da conta após cada cenário. |
| [ ] ST-05 · Webhooks repetidos, concorrentes ou atrasados | Reenvie o mesmo evento pelo Stripe Test. Confira que o estado de cobrança e a franquia são aplicados uma vez. Na suíte local, confira também entrega concorrente, falha atrasada para fatura já paga, sucesso repetido com outro ID de evento, checkout após o evento da assinatura e cancelamento referente à assinatura anterior. | Histórico da entrega e estado final. Em caso de corrida, o evento processado permanece processado e não reaplica efeitos. |
| [ ] ST-06 · Upgrade, downgrade e cancelamento | Confira a alteração de plano com e sem pagamento concluído. Teste downgrade agendado, franquia e assentos após a aplicação e preservação dos documentos. No portal, confira o cliente e o workspace, cancele uma assinatura de teste e confirme o acesso antes e depois do fim do período. | Plano, ciclo, limite e uso antes e depois. Estado do portal e do webhook correspondente. |
| [ ] ST-07 · Falha técnica e notificação | No teste controlado, valide que falha técnica no checkout ou no processamento de um webhook válido aparece no contador de pagamento. Recusa normal, cancelamento e abandono ficam fora. Se o envio de e-mail falhar após a aplicação do evento, a assinatura paga permanece ativa. | Resultado da regressão do contador e status persistido do evento. O alerta no Grafana pode ser validado à parte. |
| [ ] ST-08 · Pagamento sem retorno, duplicatas, cancelamento e reinício | Pague no Stripe Test e interrompa a conexão do navegador antes de retornar ao Rúbrica. Confirme a ativação por webhook. Reenvie o mesmo evento duas vezes, peça cancelamento no fim do ciclo pelo portal e reinicie o Core de staging. Confira o estado após a retomada e após a entrega do cancelamento definitivo. Reenvie um evento anterior. | Uma só fatura inicial registrada. A assinatura permanece ativa com cancelamento agendado até o fim do ciclo. Depois fica cancelada, sem benefícios pagos. Um evento tardio da mesma assinatura mantém esse estado. Uma nova assinatura pode ativar o plano novamente. |
| [ ] ST-09 · Restauração com webhooks posteriores ao backup | Em ambiente isolado, restaure um snapshot anterior a uma compra ou cancelamento de teste. Compare com a linha do tempo no Stripe Test e valide a reconciliação ou reentrega dos eventos posteriores. Inclua uma fatura entregue antes da associação de uma nova assinatura. | Estado final, última fatura e franquia coerentes com o provedor. Confira duplicatas, divergências recuperáveis e o procedimento para o operador. |

**Bloqueia a release:** cobrança duplicada, moeda incorreta, sessão de outro workspace alterada, plano liberado sem confirmação, evento atrasado que muda a assinatura vigente ou divergência persistente entre provedor e Rúbrica.

**Cobertura existente:** `test_billing.py`, `test_stripe_provider.py`, `test_payment_technical_metrics.py` e `test_database_workflow.py`. A jornada local com webhook simulado e o reenvio passaram. A compra e a entrega reais no Stripe Test seguem pendentes de evidência.

### Resultado da revisão técnica do Stripe · 28/11/2026

| Caso e cenário | Teste executado e resultado | Bug encontrado | Evidência pendente |
| --- | --- | --- | --- |
| ST-01 · Catálogo e moeda | Local. A seleção do Price passou nas 24 combinações de plano, moeda e periodicidade. Price ausente foi rejeitado. | **Nenhum reproduzido** nessa matriz de código. | Conferir valores e Price IDs implantados no Stripe Test. |
| ST-02 · Ativação e assinatura do webhook | PostgreSQL local. Webhook assinado pelo SDK Stripe com segredo fictício ativou a conta. Corpo adulterado retornou 400 e não gerou evento no banco. | **Nenhum reproduzido** nesse teste. | Completar a compra no checkout hospedado e confirmar a entrega válida real. |
| ST-03 · Concorrência e moeda errada | PostgreSQL local e provedor simulado. Duas requisições concorrentes reutilizaram o mesmo cliente e a mesma sessão. A reconciliação expira sessões abandonadas elegíveis e preserva as que têm pagamento em andamento. | **Incidente conhecido, com regressão local**. O histórico de sessões USD abandonadas bloqueava a tentativa em BRL. | Confirmar a reconciliação, o duplo clique e duas abas com Stripe Test. |
| ST-04 · Timeout e recusa | Local. Retry após timeout reaproveitou a chave de idempotência. A classificação local excluiu as recusas normais do contador técnico. | **Nenhum reproduzido** nas regressões executadas. | Recusa real de cartão de teste e abandono na página hospedada. |
| ST-05 · Duplicatas, concorrência e faturas alheias | PostgreSQL local. A mesma entrega é aplicada uma vez. O retry concorrente vence uma tentativa revertida. A rota pública de staging rejeitou assinatura inválida com HTTP 400 e `x-environment: staging`. | **Encontrado e corrigido localmente**. Fatura avulsa ou referente a outra assinatura podia mudar os benefícios. A associação é conferida com a conta bloqueada na transação. | Reenviar uma entrega válida pelo Stripe Test. O 400 comprova somente o roteamento e a rejeição da assinatura inválida. |
| ST-06 · Portal, periodicidade e mudança de plano | Local. Cancelamento agendado preservado. Retorno retém o workspace. Falha de prorrata preserva o plano atual. Fatura anulada desfaz só a mudança vinculada. O downgrade preserva documentos e uso do ciclo. | **Encontrados e corrigidos localmente**. Abertura do portal removia o cancelamento, comparação pelo produto bloqueava troca de periodicidade e retorno perdia o workspace. Falha de prorrata afetava o plano ativo. | Exercitar portal, cobrança da prorrata e fim do ciclo. Conferir `invoice.voided` no destino. O portal Stripe limita a troca de plano para assinaturas com vários itens. |
| ST-07 · Métrica e falha de e-mail | Local. O contador nasce em zero e distingue erro técnico. Mesmo com falha de e-mail, a transação paga ficou aplicada e o replay foi reconhecido. | **Nenhum reproduzido** nesses cenários protegidos pelas regressões. | Grafana e recebimento do alerta opcionais. |
| ST-08 · Retorno perdido, duplicatas e reinício | PostgreSQL local. Sem redirecionamento, a ativação e a fatura foram persistidas. Recriamos o serviço e as conexões. O cancelamento agendado permaneceu ativo até a entrega do cancelamento definitivo. Com a correção, a fatura tardia fica no histórico, o acesso pago permanece encerrado e uma nova assinatura pode ativar a conta. | **Reproduzidos e corrigidos localmente**. Atualização `subscription.updated` no mesmo segundo e o primeiro recebimento de faturas tardias de sucesso ou de falha podiam reativar a assinatura ou colocá-la em carência. Há uma quarta regressão para checkout tardio da assinatura encerrada. | Repetir com checkout hospedado, entrega real, cancelamento no portal e reinício do processo do Core em staging. |
| ST-09 · Banco restaurado e Stripe mais recente | **Pendente**. Cenário registrado para o ensaio pós-backup. | **A avaliar**. | Restauração, conciliação e registros de reentrega. |

O Stripe não garante a ordem de entrega. Para a expiração de adicionais, o teste deve verificar a anulação da fatura que tinha sido associada ao upgrade. Os clientes com cancelamento agendado retomam a assinatura explicitamente no portal antes de solicitar uma troca de plano. [Webhooks](https://docs.stripe.com/webhooks#event-ordering) · [Atualizações pendentes](https://docs.stripe.com/billing/subscriptions/pending-updates) · [Limitações do portal](https://docs.stripe.com/customer-management#limitations)

A suíte completa de backend passou com **498 testes** usando PostgreSQL e Redis isolados. Antes da correção de ST-08, três variações falharam no estado final. Após a correção, as quatro variações de ST-08 passaram na suíte. As alterações desta rodada estão no checkout local de QA.

### Segunda rodada do Stripe

| Caso e risco | Teste executado e resultado | Bug encontrado | Evidência pendente |
| --- | --- | --- | --- |
| ST-10 · Conversão de moeda no Checkout | Teste de criação com o SDK simulado. O pedido desativa Adaptive Pricing e preserva o Price escolhido. Na reutilização, uma sessão antiga com conversão ativa é expirada se estiver aberta e sem pagamento. | **Corrigido localmente.** O Checkout herdava a configuração da conta e podia reutilizar uma sessão com conversão ativa mesmo com o Price certo. | Confirmar moeda, valor e intervalo no Checkout hospedado nas quatro moedas. Usar o catálogo aprovado, inclusive valores em ienes sem duas casas decimais. Conferir Price ativo, vínculo com o produto esperado e modo de teste. |
| ST-11 · Pagamento termina em outra aba | Testamos oito estados de uma assinatura associada a um checkout concluído. Só `canceled` e `incomplete_expired` liberam um novo checkout. Se a outra aba conclui o pagamento enquanto a sessão está sendo expirada, nenhuma segunda sessão é criada. | **Nenhum reproduzido** nas nove variações. | Fazer a corrida no Checkout hospedado e conferir uma única assinatura e fatura no Stripe Test. |
| ST-12 · Primeira fatura chega antes do checkout | Testamos as seis ordens de `checkout.session.completed`, `customer.subscription.created` e `invoice.payment_succeeded`, todos gerados no mesmo segundo. Cada ordem foi seguida de reentrega e de outro ID de evento para a mesma fatura. Houve uma assinatura ativa e um lançamento de ¥3.900 em todos os casos. | **Nenhum reproduzido** nessa sequência de primeira compra. | Reentrega válida no Stripe Test com o formato real do destino de webhook. O caso de nova assinatura vinculada após restauração continua em ST-09. |
| ST-13 · Fatura de ciclo anterior e prorrata concorrentes | Seis variações em PostgreSQL. Duas com fatura paga ou recusada de ciclo anterior. Quatro com prorrata paga ou recusada, vinculada ou avulsa. As faturas ficam no histórico. A renovação atual mantém sua carência, estado e uso. Uma prorrata paga só aplica a mudança de capacidade correspondente. | **Corrigidos localmente.** Um pagamento antigo podia quitar o ciclo errado, uma recusa antiga podia pôr uma conta paga em carência e uma prorrata podia alterar a situação da renovação. | Em Stripe Test, simular renovação paga e recusada e reenviar eventos fora de ordem. Conferir os dois ciclos e o histórico de faturas. |
| ST-14 · Retry de upgrade de assentos | Nove variações. Simulamos resposta perdida antes de a Stripe receber o pedido, com prorrata pendente e com prorrata paga. Bloqueamos cinco estados incompatíveis. No PostgreSQL, o webhook pago chegou antes do retry e o Rúbrica recuperou o upgrade a partir da fatura registrada. | **Corrigidos localmente.** O retry emitia outra atualização de cobrança no provedor simulado e podia deixar o upgrade pago pendente no Rúbrica. O fluxo também aceitava mudar o intervalo no pedido de assentos, cobrar durante cancelamento agendado ou substituir outra alteração pendente. | Confirmar no provedor que existe uma única fatura de prorrata, conferir os assentos antes e depois do pagamento e testar expiração da tentativa. |
| ST-15 · 3D Secure, recusa e recuperação | **Pendente no Stripe Test.** Exercitar desafio aprovado, fechado e recusado. Repetir com cartão válido, em duas abas, sem criar nova assinatura enquanto houver pagamento pendente. Na renovação, confirmar carência, recuperação após atualização do cartão e ausência de reset duplo da franquia. | **A avaliar.** | Resultado de cada autorização, confirmação do ciclo e contagem de pagamentos e assinaturas. |
| ST-16 · Valor real, periodicidade e cancelamento | **Pendente no Stripe Test.** Comparar o catálogo aprovado, o Checkout e a fatura nas quatro moedas. Testar plano anual já ativo, upgrade de assentos no mesmo intervalo, tentativa com intervalo diferente e cancelamento até o final do ciclo. Conferir renovação e prorrata em faturas distintas. | **A avaliar** na configuração externa. | Valor inicial, eventual prorrata e valor da próxima renovação. Conferir se há cobrança futura após o cancelamento efetivo. |
| ST-17 · Estorno e contestação | **Pendente no Stripe Test.** Testar estorno parcial e integral, contestação e cancelamento com cobrança já capturada. Conferir que a operação financeira ocorreu no workspace certo e registrar o efeito observado sobre o plano. | **A avaliar.** A política de benefícios após estorno ou contestação precisa ser conferida com o comportamento testado. | Recibo, fatura, valor líquido e status de assinatura antes e depois. Conferir a diferença entre data do cancelamento e data de um eventual estorno. |
| ST-18 · Fatura com itens de períodos diferentes | Quatro variações locais no formato legado e no atual. Um item avulso ou uma prorrata antes do item recorrente na fatura não altera o período de renovação escolhido pelo Rúbrica. | **Corrigido localmente.** O primeiro item da fatura podia fazer o sistema aplicar o período errado ao uso e à franquia. | Conferir uma fatura real com ajuste e renovação no mesmo documento. |

Esta rodada acrescentou **35 casos automatizados** ao backend. A suíte passou com **533 testes**, usando o SDK sem transações externas e PostgreSQL e Redis isolados. A release ainda depende da validação no Checkout hospedado, das entregas válidas e da verificação do catálogo implantado. [Ordem e repetição de webhooks](https://docs.stripe.com/webhooks#event-ordering) · [Idempotência](https://docs.stripe.com/api/idempotent_requests) · [Alterações pendentes e prorrata](https://docs.stripe.com/billing/subscriptions/pending-updates) · [Valores em unidades menores](https://docs.stripe.com/currencies#minor-units-in-api-amounts)

### Terceira rodada do Stripe · casos 36 a 50

| Nº | Cenário | Resultado local | Bug ou pendência |
| ---: | --- | --- | --- |
| 36 | Dois workers recebem o mesmo ID de webhook ao mesmo tempo. | Duas instâncias do serviço em paralelo registram um pagamento e disparam uma notificação. A segunda entrega é reconhecida como duplicata. | Nenhum reproduzido. |
| 37 | Dois workers recebem IDs de evento distintos para a mesma fatura paga. | O PostgreSQL mantém uma fatura e uma notificação. Os eventos ficam registrados com um único efeito. | Nenhum reproduzido. |
| 38 | A Stripe já confirmou a cobrança, mas a conexão do Rúbrica com o PostgreSQL falha. | A rota devolve 500 durante a falha simulada. Após a recuperação, a reentrega grava o pagamento uma vez, e o replay é reconhecido. | Nenhum reproduzido. Falta conferir a reentrega do provedor. |
| 39 | O PostgreSQL falha dentro da transação, depois que as alterações foram enviadas ao banco. | O PostgreSQL reverte o pagamento e o estado da conta. O evento fica marcado como falho. A reentrega grava o pagamento uma vez e ativa a conta. | Nenhum reproduzido. |
| 40 | A rota recebe um evento de reembolso parcial. | O recebimento e a deduplicação ficam registrados. O plano, a franquia e o lançamento original permanecem como estavam. | Sem reflexo financeiro do reembolso no histórico do Rúbrica. Confirmar operação e valores no Stripe Test. |
| 41 | A rota recebe um evento de reembolso integral. | O recebimento fica registrado e a assinatura permanece ativa. | Confirmar no Stripe Test e definir quando o estorno integral deve ser acompanhado de cancelamento. |
| 42 | A rota recebe uma contestação recém-aberta. | O evento fica registrado sem alterar plano, franquia ou valor original. | O caso financeiro é acompanhado na Stripe. A validação no sandbox segue pendente. |
| 43 | A rota recebe o encerramento de uma contestação perdida. | A reentrega é deduplicada. A assinatura e o lançamento original permanecem como estavam. | A decisão sobre acesso e conciliação do valor líquido continua pendente em ST-17. |
| 44 | Webhook com assinatura válida traz metadata de um workspace e Customer vinculado a outro. | HTTP 200. O evento registra um conflito de escopo sem alterar nenhuma conta nem atribuir a entrega ao workspace errado. | Corrigido localmente. Antes retornava 500 por conflito no banco. |
| 45 | Webhook com assinatura válida aponta para uma assinatura já vinculada a outro workspace. | HTTP 200. O evento registra um conflito de escopo. A assinatura permanece no workspace original, inclusive após reentrega. | Corrigido localmente. Antes retornava 500 por conflito no banco. |
| 46 | Fatura paga chega sem metadata nem Customer e informa uma assinatura conhecida. | O pagamento é registrado no workspace vinculado à assinatura. | Corrigido localmente. Antes a entrega era reconhecida sem registrar o pagamento. |
| 47 | O cliente inclui `price_id` no corpo do checkout. | A API devolve 422 antes de chamar o serviço de cobrança. | O campo era ignorado. Agora é rejeitado explicitamente. |
| 48 | O cliente inclui `quantity` no corpo do checkout. | A API devolve 422 antes de chamar o serviço de cobrança. | O campo era ignorado. Agora é rejeitado explicitamente. |
| 49 | O cliente inclui `customer_id` no corpo do checkout. | A API devolve 422 antes de chamar o serviço de cobrança. | O campo era ignorado. Agora é rejeitado explicitamente. |
| 50 | O administrador de um workspace tenta iniciar checkout para outro workspace. | A API devolve 403. Nenhuma conta de cobrança é criada para o segundo workspace, e a Stripe não recebe chamada. | Nenhum reproduzido. |

Nos casos 40 a 43, os testes entregam eventos fictícios à aplicação. A auditoria do webhook confirma o recebimento. A Stripe continua sendo a fonte para o estorno ou a contestação em si e para o saldo líquido. [Reembolsos e eventos](https://docs.stripe.com/refunds) · [Fluxo de contestação](https://docs.stripe.com/disputes/how-disputes-work)

A bateria detalhada chegou a **50 casos automatizados de Stripe**. A suíte completa passou com **548 testes**, zero falhas e zero pulados. A validação foi local com PostgreSQL e Redis isolados. As entregas e operações reais no sandbox seguem registradas como pendências da release.

## 2. Login, cadastro e sessão

A [revisão de Auth com os 50 cenários](auth-qa-critical.md) registra a evidência local, as correções e as pendências de homologação.

**LOG-50 corrigido e revalidado em staging.** A coleta após a atualização retornou HTTP 200 nas duas rotas e `query=0 referer=0 trace=2` no gateway e no web. A evidência da regra efetiva da borda segue pendente. [Resultado do coletor](auth-qa-critical.md#resultado-do-coletor-no-servidor-de-staging)

**LOG-13 e LOG-39.** O operador confirmou a ativação da regra Cloudflare de limite por IP para autenticação. Ainda falta evidência da aplicação do limite. [Dependência do operador](auth-qa-critical.md#o-que-precisa-do-responsavel-pelo-rubrica)

**LOG-14.** A leitura HTTP 200 em staging confirmou o mesmo IP na borda e no web. A revisão de alcance direto aos proxies segue pendente. [Prova do IP](auth-qa-critical.md#ip-no-caminho-da-borda-em-staging)

**Login em staging.** A conta de teste entrou e abriu o painel com a regra Cloudflare ativa. [Evidência](auth-qa-critical.md#ip-no-caminho-da-borda-em-staging)

| Caso | Ação e resultado esperado | Evidência |
| --- | --- | --- |
| [ ] AU-01 · Cadastro e ativação | Tente cadastrar sem país e sem documento. Repita e-mail com outro documento e documento com outro e-mail. A interface deve apresentar a mensagem genérica de duplicidade. Cadastre os dados válidos, tente entrar antes da confirmação, receba e abra o e-mail real de teste, defina a senha e entre. Reabra o mesmo link e confira a rejeição. Deve existir um único usuário e um único workspace pessoal para a conta válida. | Interface e respostas HTTP esperadas. Confirme o recebimento e a ativação sem gravar o link. |
| [ ] AU-02 · Login e MFA | Teste senha inválida, senha válida e uma conta com MFA habilitado. Use um código errado e um correto. Verifique acesso antes e depois do desafio, a restrição durante a configuração quando o MFA for obrigatório e a rejeição da reutilização do código. | Resultado observado de cada etapa e status das rotas protegidas. A jornada local anterior avançou até o painel com MFA obrigatório desligado. |
| [ ] AU-03 · Sessão, logout e recuperação | Autentique, renove a sessão e faça logout. Confirme que uma rota protegida com a sessão anterior volta a exigir login. Teste recuperação de senha com uma caixa acessível e observe a revogação da sessão anterior. Valide no teste automatizado a rotação e a rejeição do refresh antigo. | Status HTTP e comportamento da interface. No navegador HTTPS, confira os atributos `HttpOnly`, `Secure` e `SameSite=Lax` dos cookies de sessão. |
| [ ] AU-04 · Limites e barreiras | Confira o limite de tentativas com uma conta descartável. Verifique o contrato de Turnstile separadamente quando ele estiver habilitado no ambiente de teste. Confira que uma sessão de membro comum não consegue executar ações de administrador diretamente. | Resultado dos testes de limite e permissões. Registre a configuração do ambiente sem expor segredos. |

**Bloqueia a release:** entrar em conta sem ativação, aceitar duplicidade, emitir sessão privilegiada sem o MFA exigido, manter sessão revogada com acesso ou apresentar permissões de outro workspace.

**Cobertura existente:** `test_registration_conflict.py`, `test_database_workflow.py`, `test_auth_session_security.py`, `test_mfa.py` e `test_login_turnstile.py`. O cadastro, a ativação em caixa local e o login passaram no navegador. Entrega externa de e-mail e MFA integrado em staging ainda exigem validação.

**Retomada de Auth.** Ficam registradas a evidência do bloqueio da borda para login e recuperação (LOG-13 e LOG-39), a revisão do acesso direto aos proxies e de suas origens confiáveis (LOG-14), e a prova da renovação concorrente com duas abas em navegador real (LOG-52). [Registro de login](auth-qa-critical.md#retomada-apos-a-revisao-de-armazenamento)

## 3. R2, criptografia e recuperação

### Resultado da revisão local do R2

Dos **50 cenários**, 21 foram aprovados por evidência nova, 5 foram revalidados pela cobertura existente, 9 foram corrigidos e revalidados, 8 não se aplicam, 5 dependem de evidência externa, 1 depende de decisão humana e 1 segue com bug aberto. A rodada adicionou **28 regressões**. A suíte completa do backend passou com **627 testes** e Ruff passou. [Evidências e resultados](r2-qa-critical.md)

A migração passou a usar escrita condicional e a conferir o objeto depois da atualização. O Core passou a conferir o escopo, o tamanho e a integridade das referências de documentos. A compensação preserva o arquivo quando o resultado do commit é incerto. O download trata falhas iniciais antes de enviar o PDF, o log mascara links de assinatura e a limpeza recusa prefixos que podem atingir o destino da migração.

| Pendência | Evidência ainda necessária |
| --- | --- |
| R2-34 · Confirmação do PUT perdida | Definir idempotência do upload e reconciliação de objetos órfãos com as referências do banco. |
| R2-17, R2-52 · Download em andamento | Decidir o efeito da revogação em uma transferência já aberta. Validar o download interrompido no navegador. Novas leituras após revogação foram negadas no teste local. |
| R2-07, 08, 41, 45, 46, 49 · Configuração do provedor | Conferir privacidade, escopo por bucket, acesso público, CORS, cache e lifecycle. |
| R2-50 · Restauração e migração | Homologar com original e PDF assinado sintéticos no R2 de staging e restaurar um backup de prova em destino isolado. |
| R2-53 · Telemetria | Conferir a exportação de spans em rotas com links de assinatura. |

As correções estão locais. Os números acima pertencem ao catálogo técnico de 50 cenários. A tabela abaixo é o roteiro de homologação. [Pendências detalhadas](r2-qa-critical.md#pendencias-para-decisao-e-homologacao)

| Caso | Ação e resultado esperado | Evidência |
| --- | --- | --- |
| [ ] R2-01 · Objeto novo e artefato assinado | Envie o original e conclua uma assinatura em staging. Abra e baixe ambos pelo aplicativo. No R2 de staging, baixe diretamente as cópias fictícias e confirme que os objetos têm tipo `application/octet-stream`, estão identificados como criptografia v2 e não contêm um PDF legível. Compare o hash do original baixado pelo aplicativo com o arquivo enviado. | SHA-256 do original, resultado da auditoria do assinado e metadados dos dois objetos. |
| [ ] R2-02 · Isolamento de acesso | Com outra conta autenticada, tente listar, abrir e baixar o documento pelo ID conhecido. Repita com URL salva depois de retirar o acesso de um membro. A empresa conserva o acervo e a conta desligada perde o acesso. Confira que o objeto privado também não pode ser aberto por uma URL pública de armazenamento. | Respostas esperadas no app e no destino privado. |
| [ ] R2-03 · Integridade e falhas | Em armazenamento descartável, simule objeto ausente, truncado, alterado e chave incorreta. A operação deve falhar sem entregar bytes corrompidos como PDF válido. Confira que uma repetição de escrita não sobrescreve silenciosamente um objeto existente. | Resultado dos testes de integridade e diagnóstico sanitizado. Use somente objetos fictícios para injeção de falha. |
| [ ] R2-04 · Auditoria e migração | Rode `make staging-encrypt-r2-documents` em modo de auditoria. No ensaio de migração, confira os objetos legados identificados, a atualização para v2 e a repetição idempotente. Ao final, exija zero ausentes e inválidos e valide os hashes contra o banco. | Totais de objetos por estado antes e depois. Passos mutantes e isolamento conforme o roteiro geral. |
| [ ] R2-05 · Restauração de prova | Restaure uma amostra de original e artefato assinado a partir do backup offsite para destino isolado. Verifique a leitura com a chave de restauração disponível pelos canais operacionais e compare o conteúdo com o hash do banco restaurado. | Identificação do snapshot, data UTC, origem, destino e hashes conferidos. |
| [ ] R2-06 · Revogação durante o download | Com um PDF fictício grande e transferência limitada, comece o download enquanto o membro está autorizado. Revogue o acesso em outra sessão e tente abrir o mesmo documento de novo. Repita com a política de visibilidade alterada. | Registre quantos bytes ainda chegaram na primeira conexão e o resultado de uma nova tentativa. A leitura do código mostrou que a autorização é verificada antes de abrir o stream. A transferência já aberta pode continuar. Confirme esse comportamento em staging e decida se o stream deve ser interrompido após revogação. Bytes já entregues permanecem no cliente. |

**Bloqueia a release:** PDF novo legível diretamente no bucket, objeto acessível por conta indevida, hash incorreto, documento inacessível pelo aplicativo ou restauração sem prova de leitura dos arquivos.

**Cobertura existente:** `test_r2_document_storage.py` e a jornada com SDK S3 e emulador local, com original e assinado cifrados e migração idempotente. O bucket Cloudflare R2 e a recuperação com o backup real de produção seguem pendentes.

## 4. Upload e ciclo do PDF

| Caso | Ação e resultado esperado | Evidência |
| --- | --- | --- |
| [ ] UP-01 · Upload válido e versão | Pelo navegador, envie um PDF pequeno e outro de várias páginas. Confirme o workspace de destino, os bytes do arquivo, a abertura da última página e o hash do original baixado. Quando o fluxo permitir, envie uma nova versão e confirme que a solicitação já aberta continua vinculada à versão congelada. | Workspace, número de páginas, versões e hashes esperado e observado. |
| [ ] UP-02 · Limite real do caminho HTTP | Envie um PDF válido imediatamente abaixo e outro imediatamente acima do limite efetivo. O padrão da API é 50 MiB. Compare gateway, frontend e API. Para o caso acima, confira rejeição e mensagem com orientação. Repita em integração local com corpo sem `Content-Length` para provar que o limite também é aplicado durante a leitura. | Tamanho em bytes, camada que respondeu, status e mensagem. Confirme a ausência de arquivo novo e franquia preservada após a rejeição. |
| [ ] UP-03 · Conteúdo inválido | Teste arquivo vazio, PDF truncado, formato diferente renomeado, MIME incompatível, PDF protegido por senha e PDF de teste com conteúdo ativo ou incorporado inofensivo. Confira se o motivo exibido ajuda a corrigir o arquivo e se lista, banco e armazenamento não ganham um documento utilizável. | Tipo de amostra, status ou código de erro e confirmação de que o estado ficou consistente. |
| [ ] UP-04 · Interrupção e reenvio | Interrompa o envio no navegador. Em ambiente descartável, simule falha no destino de armazenamento. Confira que não sobra documento parcialmente disponível, objeto órfão ou consumo indevido. Depois repita com a conexão recuperada e confira que a tentativa válida aparece no workspace correto. | Estado da lista, franquia e inventário antes e depois, com resultado do reenvio. |
| [ ] UP-05 · Preview, assinatura e download | Abra, feche e reabra o preview. Compare as requisições de download e confira que o PDF completo é reutilizado nessa navegação. Assine um documento de várias páginas, baixe o resultado e confira o desenho, o logo e as posições configuradas. Repita com mais de um signatário para checar legibilidade dos carimbos anteriores. | Network sem credenciais e inspeção do PDF final em desktop e celular físico. |

**Bloqueia a release:** arquivo inválido aceito, perda de versão, PDF final corrompido, falha de upload com consumo ou gravação parcial indevida, ou limite incompatível entre a interface e o servidor.

**Cobertura existente:** `test_upload_security.py`, `test_database_workflow.py`, `test_signed_pdf_localization.py` e os cenários Playwright de PDF e carimbos. Upload, hash, assinatura e download passaram com serviços locais. Os limites e a apresentação dos erros pelo gateway remoto precisam de evidência de staging.


### Resultado da revisão local de upload

Dos **50 cenários de upload**, 19 tiveram evidência nova, 11 foram cobertos e revalidados, 12 foram corrigidos e revalidados, 3 não se aplicam, 2 estão bloqueados, 2 têm bug aberto e 1 depende de decisão humana. A suíte completa passou com **683 testes de backend**, a última bateria focada passou com **13 integrações de upload** e o frontend passou com **91 testes**. [Relatório de upload](upload-qa-critical.md)

O Core recusa anotações ativas adicionais, conteúdo concatenado após o EOF, árvores de páginas inválidas e metadados de tamanho inconsistentes. A API mantém outras rotas responsivas durante o processamento, aborta corpos incompletos e retorna erro genérico quando o storage falha. O arquivo parcial da tentativa é removido e a franquia fica preservada.

| Pendência | Evidência ainda necessária |
| --- | --- |
| UPL-36/45 · Reenvio involuntário | Perder a resposta depois do commit e reenviar criou dois documentos e consumiu duas unidades. Definir idempotência e reconciliação com R2-34 e PG-28. |
| UPL-18/28 · Navegador | Validar a exibição literal de nomes e o limite para imagens incorporadas e memória total na prévia. |
| UPL-25/30 · Limites implantados | O Nginx local confirmou 413, 408 e 429 com limites reduzidos. Conferir os limites efetivos de tamanho, duração e concorrência por cliente em staging. |
| UPL-50 · Temporários e telemetria | O spool cifrado e a limpeza passaram localmente. Rever logs de erro, traces e temporários efetivos de staging. |

[Passos de homologação](upload-qa-critical.md#limites-da-evidencia-e-homologacao)

## 5. PostgreSQL e backups de dados de clientes

**Estado da revisão.** O Compose de staging e produção define o PostgreSQL sem publicação de porta e ligado à rede interna `rubrica_internal`. As APIs conectam diretamente a `postgres` pela rede Docker. Gateway e Cloudflare Tunnel servem o tráfego da aplicação. A configuração efetiva do host, do túnel e do R2 ainda precisa de validação.

| Caso | Teste a executar | Evidência esperada |
| --- | --- | --- |
| [ ] DB-01 · Porta, rede e túnel | Verifique mapeamentos, redes e listeners no servidor. Confirme o firewall do host e do provedor e as origens configuradas no Cloudflare Tunnel. Valide da rede externa autorizada que `5432` está indisponível em IPv4 e em IPv6, se configurado. | PostgreSQL acessível às APIs na rede esperada. Porta indisponível externamente. Origem HTTP do túnel apontando para o gateway, sem rota para PostgreSQL. |
| [ ] DB-02 · Menor privilégio e isolamento | Faça inventário de papéis, bancos, `pg_hba.conf`, privilégios de conexão e grants. Teste em réplica isolada acesso da conta de uma API ao banco de outra e acesso entre ambientes. Confira se a conta de execução coincide com o papel administrativo provisionado. | Matriz por serviço e ambiente, com permissões mínimas e negativas registradas sem valores de credenciais. |
| [ ] DB-03 · Privacidade do backup no R2 | Inspecione o bucket do repositório Restic e os escopos das chaves. Confira acesso anônimo bloqueado, repositório inacessível às credenciais de documentos e restauração recusada com senha Restic errada. | Configuração privada e separação de credenciais confirmadas. Acesso aos dados restaurados restrito aos operadores autorizados. |
| [ ] DB-04 · Dump local e envio interrompido | Gere backup fictício e simule falha de upload ou de retenção. Confira permissões do dump local, dos temporários e do snapshot anterior. Verifique a limpeza após uma execução bem-sucedida. | O dump local contém dados de clientes e pode incluir verificadores de senhas de papéis do PostgreSQL. Registre permissões, tratamento de sobras e integridade do último snapshot bom sem expor o conteúdo. |
| [ ] DB-05 · Restauração e integridade | Rode o check do repositório e restaure para um PostgreSQL isolado. Confira checksums, migrações, relações entre Auth e Core e leitura de campos cifrados com as chaves de recuperação corretas. Simule snapshot corrompido ou chave ausente com artefatos descartáveis. | Snapshot e data UTC, integridade dos cinco bancos, tempo e ponto de recuperação. Registre as causas das falhas sem expor dados de clientes. |
| [ ] DB-06 · Retenção e dados pessoais | Confira última execução, falhas recentes, retenção e permissões do destino de restauração. Na cópia de ensaio, valide a política para registros apagados no aplicativo que voltem de um snapshot antigo. | Nenhum backup antigo ou dump local exposto. Evidência da retenção real e do tratamento de exclusões após restauração. |

O comando `make backup-r2` envia o backup dos bancos para o repositório Restic no R2. Pelos scripts, `BACKUP_INCLUDE_DOCUMENTS=0`. O dump local é compactado e tem permissões restritas, mas pode ficar no disco após uma falha de upload ou de retenção. A restauração dos PDFs do bucket de documentos exige evidência separada em R2-05.

**Bloqueia a release:** banco exposto externamente, leitura indevida entre ambientes, backup acessível sem autorização, dados restaurados em destino compartilhado ou falta de prova de recuperação dos dados de clientes.


### Resultado da revisão local do PostgreSQL

Dos **50 cenários**, 25 tiveram evidência nova, 11 foram cobertos e revalidados, 4 foram corrigidos e revalidados, 3 não se aplicam, 2 apontaram vulnerabilidades, 2 têm bugs abertos, 2 estão bloqueados por evidência externa e 1 depende de decisão humana. A bateria adicionou **19 regressões** e a suíte completa passou com **646 testes** em PostgreSQL 16 e Redis descartáveis. [Triagem e evidências](postgres-qa-critical.md)

A revisão 0042 vincula a assinatura ou operação ao signatário da própria solicitação, vincula a rodada filha ao mesmo documento e exige tamanho positivo de PDF. As APIs sanitizam erros SQL e o Core rejeita valores de Stripe que não sejam inteiros em unidades monetárias mínimas.

| Pendência | Evidência ainda necessária |
| --- | --- |
| PG-18/19 · Role padrão privilegiada | A réplica confirmou que os cinco serviços usam a role de bootstrap como superusuário na configuração padrão. Conferir a identidade efetivamente implantada e aprovar a separação entre runtime, migrations e backup. |
| PG-21/22 · Isolamento implantado | Confirmar firewall, listeners, redes e origens do túnel. Conferir as políticas efetivas de acesso por ambiente. |
| PG-23/30 · Operação | Conferir logs do próprio banco. O perfil padrão local tinha os timeouts de lock e de comando desativados. Definir e homologar os limites. |
| PG-28 · Confirmação perdida | Mesma pendência de idempotência de upload e reconciliação de órfãos registrada em R2-34. |
| PG-49/50 · Recuperação | O dump sintético de Auth e Core restaurou dados, isolamento e constraints. Um snapshot antigo também restaurou indicadores de conta e vínculo posteriormente revogados. Definir reconciliação das revogações e validar backup, grants e Restic implantados. |
| PG-53 · Migração 0042 | Auditar incompatibilidades e estimar tempo de validação em cópia isolada antes de aplicar. |

A configuração implantada, o acesso a produção e o backup real permanecem para homologação. [Pendências do PostgreSQL](postgres-qa-critical.md#homologacao-e-decisoes-abertas)

## Aprovação e registro de falhas

Para cada caso, registre **aprovado**, **falhou** ou **bloqueado**, com commit, ambiente, horário UTC, papel da conta, resultado esperado e observado. Em erro HTTP, guarde o código e o `x-request-id`. Omita tokens, cookies, links de ativação, dados de clientes e conteúdo de documentos.

Falhas de regra de negócio viram teste unitário. Corridas, transações e recuperação parcial ganham também teste de integração. Falhas da interface ganham teste de navegador. Em cada correção, confirme que a regressão falha antes do ajuste e passa depois. Repita o cenário em staging quando depender de um provedor ou do gateway.

A aprovação exige evidência dos cinco blocos e o ensaio isolado de restauração e migração. Se um caso estiver bloqueado por acesso ou configuração externa, registre o que falta comprovar antes de autorizar o merge. O Grafana continua opcional para esta release.
