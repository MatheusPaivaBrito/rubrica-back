# Documentos da conta e do workspace empresarial

A conta pertence a uma pessoa. O país da conta e o país que emitiu o documento são independentes. Um cliente pode morar no Japão, manter o CPF brasileiro e adicionar um documento japonês quando tiver um. O workspace pessoal reutiliza o documento da conta. Se precisar completar o perfil antes de criar esse workspace, a pessoa informa somente o que estiver faltando.

O workspace empresarial tem razão social, país e registro próprios. O administrador continua usando sua conta pessoal para entrar. O registro da empresa só aparece na representação empresarial. As permissões de assinatura e de acesso a documentos continuam sendo definidas pelo workspace.

## Catálogo de novos cadastros

| País emissor ou de registro | Documento pessoal aceito | Registro empresarial | Moeda empresarial |
| --- | --- | --- | --- |
| Brasil | CPF ou passaporte | CNPJ numérico ou alfanumérico | BRL |
| Estados Unidos | Passaporte | EIN | USD |
| Portugal | NIF ou passaporte | NIPC | EUR |
| Espanha | DNI, NIE ou passaporte | NIF de pessoa jurídica ou entidade | EUR |
| Japão | Passaporte ou cartão de residência | Número corporativo, 法人番号 | JPY |

O passaporte também dá uma opção a pessoas sem um número fiscal local. O formulário limita a entrada a letras e dígitos. O sistema verifica formato e dígitos de controle onde aplicável. EIN, passaporte e cartão de residência têm verificação de formato. Confirmar a titularidade, a validade oficial ou a autorização de representação exige evidência separada.

O catálogo público evita documentos genéricos sem tipo definido e identificadores sensíveis como SSN e ITIN. Carteiras estaduais americanas ficam fora do catálogo enquanto a jurisdição estadual fizer falta na chave de identificação. O My Number fica fora dos formulários públicos e desabilitado na configuração padrão. A validação do CPF exigida pelas modalidades brasileiras permanece no momento de escolher e usar essas modalidades.

## Matriz e filiais

- No Brasil, cadastre o CNPJ próprio de cada filial. Raiz e filial podem pertencer à mesma empresa, com números completos diferentes.
- Nos demais países suportados, uma filial da mesma pessoa jurídica pode usar o registro da matriz quando a documentação oficial confirmar essa situação. A filial pode ter nome de exibição próprio. Quando possuir identidade jurídica própria no mesmo país, cadastre o registro correspondente.
- Neste fluxo a filial permanece no país e na moeda da matriz. Uma empresa registrada em outro país pode ter seu próprio workspace empresarial. Vincular à matriz uma filial com cobrança transfronteiriça precisa de uma política de cobrança específica.
- O responsável solicita a análise antes de contratar o workspace empresarial. A cobrança empresarial usa o país de registro após a aprovação. O plano do workspace pessoal continua na moeda desse workspace.

Para homologar uma solicitação, compare a razão social e o registro com a fonte oficial ou o comprovante apresentado pela empresa. Para EIN, solicite o comprovante do IRS ao representante da empresa. O operador pode comparar o número do comprovante com a solicitação digitando-o no console interativo com `python -m toolbox.operations.review_business_upgrade match-registration ID_DA_SOLICITACAO`. O comando devolve a correspondência e mantém o número fora da saída e dos argumentos do processo. Registre a decisão com o fluxo de revisão do ambiente.

## Proteção no banco

- **Auth** registra o documento com tipo, país emissor, valor canônico criptografado, HMAC de consulta, versão da chave e versão mascarada. O banco diferencia documentos pelo conjunto de tipo, país e HMAC.
- **Core** registra país, tipo, razão social, valor criptografado, HMAC, máscara e origem do registro empresarial. O HMAC brasileiro segue o formato já usado pelas versões anteriores. Para os demais países, o HMAC incorpora país e tipo. Em filiais que compartilham a identidade da matriz, o workspace e a análise mantêm a referência e a máscara da matriz. O número protegido permanece na matriz.
- O valor completo fica nos serviços autorizados. As respostas da API, o carimbo e o relatório de evidências usam a máscara. A criptografia do número no banco usa Fernet com as chaves já configuradas em Auth e Core. O HMAC usa uma chave de consulta separada. Preserve essas chaves conforme o procedimento de backup e restauração.
- As migrações preservam os valores criptografados existentes. O Auth sinaliza os registros em que o país emissor já contradiz um tipo específico e exclui esses documentos das novas assinaturas e do provisionamento pessoal. O usuário pode adicionar o documento com o país correto em Segurança. Máscaras antigas de oito caracteres são encurtadas para evitar expor todo o número em documentos curtos. PDFs e evidências já emitidos são registros históricos.
- Uma inspeção somente de leitura pode conferir o formato atual e a proteção dos números históricos criptografados. Execute `python -m toolbox.operations.audit_personal_identifiers` no ambiente do Auth correspondente. A saída contém somente contagens. Documentos fora do catálogo atual podem incluir tipos antigos legítimos. Concilie a categoria antes de decidir como tratar esses registros.

## Homologação em staging

1. Criar conta com país da conta Japão e CPF emitido no Brasil. Adicionar um cartão de residência japonês em Segurança e confirmar as duas máscaras.
2. Convidar um membro espanhol para uma empresa brasileira. Informar o NIE no convite, completar o país da conta na ativação e confirmar que o perfil pessoal mantém o emissor espanhol.
3. Ativar como signatário uma pessoa sem conta com um documento internacional. Confirmar que a modalidade brasileira ainda pede CPF ou CNPJ elegível.
4. Solicitar um workspace empresarial dos EUA partindo de um workspace pessoal brasileiro. Confirmar EIN e USD em Planos. Conferir que o workspace pessoal mantém seus arquivos, plano e moeda.
5. Aprovar uma empresa japonesa, abrir a contratação no Stripe de teste e criar uma filial que reutiliza o registro da matriz. Conferir o registro, o valor da filial e o carimbo ao assinar.
6. Conferir um CNPJ numérico existente e um CNPJ alfanumérico em staging. Alterar um dígito de controle e confirmar que a solicitação é rejeitada sem gravar um registro inválido.

## Referências oficiais

- Brasil — [Receita Federal, documentação técnica do CNPJ alfanumérico](https://www.gov.br/receitafederal/pt-br/centrais-de-conteudo/publicacoes/documentos-tecnicos/cnpj)
- Estados Unidos — [IRS, EIN e formulário SS-4](https://www.irs.gov/forms-pubs/about-form-ss-4)
- Portugal — [Autoridade Tributária, NIF](https://info.portaldasfinancas.gov.pt/pt/apoio_ao_contribuinte/Cidadaos/Dados_pessoais_familia/Dados_pessoais/NIF/Paginas/default.aspx) e [Justiça, cartão de empresa e de pessoa coletiva](https://registo.justica.gov.pt/Empresas/Consultar-Cartao-de-Empresa-ou-Pessoa-Coletiva/iniciar)
- Espanha — [Ministerio del Interior, dígito de controle de DNI e NIE](https://www.interior.gob.es/opencms/eu/servicios-al-ciudadano/tramites-y-gestiones/dni/calculo-del-digito-de-control-del-nif-nie/) e [BOE, composição do NIF das entidades](https://www.boe.es/buscar/act.php?id=BOE-A-2008-3580)
- Japão — [Immigration Services Agency, número do cartão de residência](https://www.moj.go.jp/isa/content/001473430.pdf#page=28), [National Tax Agency, Corporate Number e filiais](https://www.houjin-bangou.nta.go.jp/en/setsumei/) e [cálculo do dígito de controle](https://www.houjin-bangou.nta.go.jp/documents/checkdigit.pdf#page=1)
