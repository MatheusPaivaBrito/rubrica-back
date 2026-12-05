# Comandos de staging

Execute na raiz do backend. Use `make staging-help` para consultar esta referência no terminal.

## Configuração e aplicação

- `make staging-secrets-init` — cria os Docker Secrets isolados de staging.
- `make staging-ensure` — valida a configuração, os secrets e o isolamento do Compose.
- `make staging-bootstrap` — aplica migrações, roda o seed, sobe a aplicação e executa o smoke.
- `make staging-up` — sobe ou atualiza a aplicação e o túnel sem rodar migrações ou seed.
- `make staging-down` — encerra a aplicação e preserva os volumes.

## Estado e diagnóstico

- `make staging-status` — lista todos os containers de staging.
- `make staging-logs` — acompanha os logs de staging.
- `make staging-smoke` — verifica o gateway, o MkDocs, o túnel e os serviços.
- `make staging-public-url` — mostra a URL pública configurada.
- `make staging-docs-url` — mostra a URL do MkDocs.

## Banco e contas de teste

- `make staging-migrate` — aplica as migrações nos bancos de staging.
- `make staging-seed` — aplica as migrações e cria ou atualiza as contas de teste. Com `BILLING_PROVIDER=stripe`, vincula os workspaces pagos do seed a assinaturas mensais do Stripe em modo de teste.
- `make staging-repair-seed workspace=SLUG old_price=price_ANTIGO` — retoma um reset pendente quando uma assinatura de teste do seed ainda usa o Price base antigo. Atualiza o preço base e remove adicionais sem prorrata. Use o slug e o Price observado no erro.
- `make staging-check-users` — lista todas as contas do Auth, incluindo inativas, e o total em uma consulta somente leitura.
- `make staging-reset-db` — para a aplicação e apaga somente o volume PostgreSQL de staging.
- `make staging-reset-db-seed` — valida staging, guarda os UUIDs das fixtures Stripe, apaga o PostgreSQL e executa o bootstrap completo. Com `BILLING_PROVIDER=stripe`, o seed usa esses UUIDs para reencontrar os clientes e as assinaturas de teste e restaura a franquia base removendo assentos e documentos extras sem gerar prorrata. Se o bootstrap falhar após o reset, corrija a causa e rode `make staging-bootstrap` para retomar com os UUIDs guardados.
- `make staging-reset-db-seed STAGING_RESET_ALL_VOLUMES=1` — recria também os volumes locais de Redis e documentos do staging. Os objetos no R2 permanecem no bucket.

Os resets apagam as contas e dados existentes no PostgreSQL de staging. Redis, R2 e os demais volumes são preservados.

## Testes de assentos e planos

- `make staging-apply-next-cycle` — selecione um workspace com lista pendente e aplique os assentos já. A data de cobrança permanece igual.
- `make staging-set-test-plan` — selecione o workspace e o plano para testar permissões. Workspaces vinculados ao Stripe ou vitalícios são recusados. Use um workspace separado para testar checkout e webhook.

## Ensaio de migração de documentos

- `make staging-clone-core-from-production confirm=CLONE_PRODUCTION_CORE_TO_STAGING` — substitui o Core de staging por uma cópia de produção e deixa a aplicação parada.
- `make staging-clone-r2-documents` — simula a cópia dos objetos referenciados para o R2 de staging. Acrescente `apply=1` para copiar.
- `make staging-encrypt-r2-documents` — audita presença, integridade e cifra dos objetos de staging. Acrescente `apply=1` para cifrar os objetos legados.

Mantenha a aplicação e o túnel parados enquanto o banco de staging contiver a cópia de produção.

## Observabilidade de staging local

Estes comandos operam apenas sobre a instância local de Observability na porta 8104 e seu PostgreSQL.

- `make observability-staging-up` — sobe a API e seu PostgreSQL preservando volumes.
- `make observability-staging-install-secret source=/caminho/protegido` — instala o token existente a partir de um arquivo protegido.
- `make observability-staging-connect` — habilita a publicação na Platform Infra.
- `make observability-staging-disconnect` — desabilita a publicação e mantém a API ativa.
- `make observability-staging-status` — mostra o estado dos serviços.
- `make observability-staging-logs` — acompanha os logs.
- `make observability-staging-ensure` — valida ingestão e consulta em modo somente leitura.
- `make observability-staging-test` — testa a integração e confirma a rejeição de credenciais e escopos inválidos.
- `make observability-staging-evidence` — grava evidência sanitizada em `.runtime`.

## Testes automatizados

- `make staging-test` — executa as suítes completas do backend e do frontend a partir dos commits atuais. Usa Docker com PostgreSQL e Redis descartáveis. Ao passar, mostra os totais aprovados do backend, do frontend e da bateria. O frontend deve estar em `../rubrica-front`. Use `FRONTEND_DIR=/caminho/rubrica-front` para outro checkout.

### Compra de adicionais com cartão recusado

O seed com `BILLING_PROVIDER=stripe` cria uma assinatura mensal ativa para
`staging.cenario.extras-cartao-recusado@example.local` e vincula o cartão de teste
final 0341 depois da primeira fatura paga. Esse cartão recusa a cobrança seguinte.

1. Entre com a conta de teste e cote um assento extra em **Plano e cobrança**.
2. Confirme a cobrança e verifique que o pagamento fica pendente e a quantidade contratada continua igual.
3. Clique em **Atualizar cartão** e cadastre o Visa de teste 4242 4242 4242 4242, com validade futura e CVC de três dígitos.
4. De volta ao Rúbrica, clique em **Tentar pagar a fatura** e confira que o assento entra uma única vez, no workspace que fez a compra.
