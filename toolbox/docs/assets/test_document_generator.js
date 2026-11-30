(() => {
  const digit = (digits, weights) => {
    const remainder = digits.reduce((sum, value, index) => sum + value * weights[index], 0) % 11;
    return remainder < 2 ? 0 : 11 - remainder;
  };

  function generate(kind) {
    const bytes = crypto.getRandomValues(new Uint8Array(kind === 'cpf' ? 9 : 8));
    const digits = Array.from(bytes, byte => byte % 10);
    if (kind === 'cpf') {
      if (digits.every(value => value === digits[0])) digits[8] = (digits[8] + 1) % 10;
      digits.push(digit(digits, [10, 9, 8, 7, 6, 5, 4, 3, 2]));
      digits.push(digit(digits, [11, 10, 9, 8, 7, 6, 5, 4, 3, 2]));
      return digits.join('').replace(/^(\d{3})(\d{3})(\d{3})(\d{2})$/, '$1.$2.$3-$4');
    }

    digits.push(0, 0, 0, 1);
    digits.push(digit(digits, [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]));
    digits.push(digit(digits, [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]));
    return digits.join('').replace(/^(\d{2})(\d{3})(\d{3})(\d{4})(\d{2})$/, '$1.$2.$3/$4-$5');
  }

  for (const form of document.querySelectorAll('[data-test-document]')) {
    const input = form.querySelector('input');
    const copy = form.querySelector('[data-copy]');
    const status = form.querySelector('[role="status"]');
    form.querySelector('[data-generate]').addEventListener('click', () => {
      input.value = generate(form.dataset.testDocument);
      copy.disabled = false;
      status.textContent = '';
    });
    copy.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(input.value);
        status.textContent = 'Copiado.';
      } catch {
        input.select();
        status.textContent = 'Pressione Ctrl+C para copiar.';
      }
    });
  }
})();
