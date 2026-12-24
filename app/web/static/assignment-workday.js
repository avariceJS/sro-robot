(() => {
  const receive = document.querySelector('#receive-workday-forms');
  if (receive) {
    const choices = [...document.querySelectorAll('input[data-workday-sro-url]')];
    const message = document.querySelector('#workday-receive-status');
    const update = () => { receive.disabled = !choices.some(input => input.checked && !input.disabled); };
    for (const input of choices) input.addEventListener('change', update);
    update();
    receive.addEventListener('click', async () => {
      const selected = choices.filter(input => input.checked && !input.disabled);
      if (!selected.length) return;
      for (const input of choices) input.disabled = true;
      receive.disabled = true;
      message.hidden = false;
      let loaded = 0;
      try {
        for (const [index, input] of selected.entries()) {
          message.textContent = `Получаем документы: ${index + 1} из ${selected.length} дел.`;
          const forms = JSON.parse(input.dataset.forms);
          const response = await fetch(input.dataset.workdaySroUrl, {
            method: 'POST', redirect: 'error', signal: AbortSignal.timeout(300_000),
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ forms, employee: Number(receive.dataset.employee) }),
          });
          const result = await response.json();
          const count = result.loaded?.length || 0;
          loaded += count;
          if (!response.ok || count !== forms.length) {
            throw new Error(result.detail || Object.values(result.errors || {})[0] || 'СРОАрбитр не выдал все документы.');
          }
        }
        message.textContent = `Получено файлов: ${loaded}. Откройте комплекты и подтвердите сверку.`;
      } catch (error) {
        message.textContent = `Получено файлов: ${loaded}. ${error.message} Обновите страницу перед повтором.`;
      }
    });
  }
})();
