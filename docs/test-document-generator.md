# Gerador de CPF e CNPJ

Gere números com dígitos verificadores válidos para preencher formulários de teste. Os valores são gerados no navegador e servem apenas para testes. Use um novo valor para testar cadastro e reutilize o mesmo valor para testar duplicidade.

<div class="test-document-generator" data-test-document="cpf">
  <label for="test-cpf">CPF</label>
  <input id="test-cpf" type="text" readonly placeholder="000.000.000-00">
  <button class="md-button md-button--primary" type="button" data-generate>Gerar CPF</button>
  <button class="md-button" type="button" data-copy disabled>Copiar</button>
  <span role="status"></span>
</div>

<div class="test-document-generator" data-test-document="cnpj">
  <label for="test-cnpj">CNPJ</label>
  <input id="test-cnpj" type="text" readonly placeholder="00.000.000/0000-00">
  <button class="md-button md-button--primary" type="button" data-generate>Gerar CNPJ</button>
  <button class="md-button" type="button" data-copy disabled>Copiar</button>
  <span role="status"></span>
</div>
