import { expect, test } from '@playwright/test';

test('search, repeat, sign and restore the bank status', async ({ page }) => {
  await page.goto('/');
  const chat = page.getByRole('textbox', { name: 'Сообщение' });
  await chat.fill('Найди последнюю операцию с ООО Альфа');
  await chat.press('Enter');
  await expect(page.getByText('Найдено:', { exact: false })).toBeVisible();
  await chat.fill('Повтори последний платёж этому поставщику');
  await chat.press('Enter');
  const payment = page.getByRole('region', { name: 'Карточка платежа' });
  await expect(payment.getByText('Ждёт подтверждения')).toBeVisible();
  await payment.getByRole('button', { name: 'Получить SMS-код' }).click();
  await expect(payment.getByLabel('SMS-код')).toBeFocused();
  await expect(payment.getByText(/Действует \d+:\d{2}\./)).toBeVisible();
  await payment.getByLabel('SMS-код').fill('0000');
  await payment.getByRole('button', { name: 'Подписать и отправить' }).click();
  await expect(payment.getByRole('alert')).toContainText('Код неверный');
  await expect(payment.getByRole('button', { name: 'Получить SMS-код' })).toBeFocused();
  await payment.getByRole('button', { name: 'Получить SMS-код' }).click();
  await payment.getByLabel('SMS-код').fill('4201');
  await payment.getByRole('button', { name: 'Подписать и отправить' }).click();
  await expect(payment.getByText('Принят банком')).toBeVisible();
  await page.reload();
  await expect(payment.getByText('Принят банком')).toBeVisible();
  await expect(payment.getByText(/^Подписан /)).toBeVisible();
  await payment.getByText('Объяснить платёж').click();
  await expect(payment.getByText(/^Подтверждение отправил подписант/)).toBeVisible();
});

test('starts a new dialog and keeps earlier requests available at mobile width', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  const quickAction = page.getByRole('button', { name: 'Найти операцию' });
  await expect(quickAction).toHaveCount(1);
  await quickAction.click();
  const chat = page.getByRole('region', { name: 'Переписка' });
  await expect(chat.getByText('Найдено:', { exact: false })).toBeVisible();
  await page.getByRole('button', { name: 'Новый диалог' }).click();
  const message = page.getByRole('textbox', { name: 'Сообщение' });
  await expect(message).toBeFocused();
  await expect(chat.getByRole('article')).toHaveCount(0);
  await page.reload();
  await page.getByRole('button', { name: 'Показать историю' }).click();
  await expect(chat.getByText('Найдено:', { exact: false })).toBeVisible();
  await page.getByRole('button', { name: 'Скрыть историю' }).click();
  const sent = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith('/chat'));
  await message.fill('Сколько денег на расчётном счёте?');
  await message.press('Enter');
  expect((await sent).postDataJSON()).not.toHaveProperty('continuation_id');
  await expect(chat.getByText('Доступно', { exact: false })).toBeVisible();
});

test('editing invalidates the challenge and cancellation stops the draft', async ({ page }) => {
  await page.goto('/');
  await page.getByRole('button', { name: 'Повторить платёж' }).first().click();
  const payment = page.getByRole('region', { name: 'Карточка платежа' });
  await payment.getByRole('button', { name: 'Изменить' }).click();
  await payment.getByLabel('Назначение платежа').fill('Новая поставка');
  await payment.getByRole('button', { name: 'Сохранить' }).click();
  await expect(payment.getByText('Новая поставка')).toBeVisible();
  await payment.getByRole('button', { name: 'Отменить платёж' }).click();
  await payment.getByRole('button', { name: 'Оставить' }).click();
  await expect(payment.getByText('Ждёт подтверждения')).toBeVisible();
  await payment.getByRole('button', { name: 'Отменить платёж' }).click();
  await payment.getByRole('button', { name: 'Да, отменить' }).click();
  await expect(payment.getByText('Отменён', { exact: true })).toBeVisible();
});


test('reconnects SSE and restores an update made in another tab', async ({ browser, page }) => {
  await page.goto('/');
  await page.getByRole('button', { name: 'Повторить платёж' }).first().click();
  const payment = page.getByRole('region', { name: 'Карточка платежа' });
  await expect(payment.getByText('Ждёт подтверждения')).toBeVisible();

  const other = await browser.newContext({ storageState: await page.context().storageState() });
  try {
    await page.context().setOffline(true);
    const tab = await other.newPage();
    await tab.goto('http://127.0.0.1:5173');
    await tab.getByRole('button', { name: 'Отменить платёж' }).click();
    await tab.getByRole('button', { name: 'Да, отменить' }).click();
    await expect(tab.getByText('Отменён', { exact: true })).toBeVisible();
    await page.context().setOffline(false);
    await page.bringToFront();
    await expect(payment.getByText('Отменён', { exact: true })).toBeVisible({ timeout: 10000 });
  } finally {
    await other.close();
  }
});

test('renders structured RunUpdated clarify choices, sources, forecast, trace, and MX receipts', async ({ page }) => {
  const session = { csrf: 'test-csrf', demo: false, can_sign: true, balance: null };
  const run = {
    run_id: 'run-structured-1',
    version: 3,
    trace_id: 'trace-mx-001',
    message: 'Проверь Агро и прогноз',
    status: 'waiting_confirmation',
    answer: 'Выберите контрагента или подтвердите черновик.',
    bank_status: 'Принят банком',
    document_date: '01.12.2026',
    bank_accepted_at: '01.12.2026 12:00:00',
    choices: [{ id: 'cp-42', label: 'ООО АгроПром', message: 'Выбираю ООО АгроПром' }],
    sources: [{ id: 'doc-77', type: 'document', label: 'Платёж #77', date: '01.12.2026', step_id: 'step-1', operation: 'documents.search' }],
    forecast: {
      currency: 'BYN',
      balance: '1000.00',
      incoming: '200.00',
      outgoing: '700.00',
      expected: '500.00',
      horizon: 'до пятницы',
      balance_date: '03.12.2026',
      target_date: '04.12.2026',
      assumptions: ['Учтена аренда 700 BYN'],
      gaps: [],
      sources: ['tx-rent-1'],
    },
    payment: {
      id: 'pay-77',
      version: 1,
      recipient: 'ООО АгроПром',
      account: 'BY00UNBS30120000000000000000',
      purpose: 'Аванс',
      amount: '500.00',
      fee: '0.00',
      total: '500.00',
      currency: 'BYN',
      min_balance: '500.00',
      recipient_account: 'BY02BPSB30121962750139330000',
      created_at: '2026-12-01T11:58:00Z',
      recipient_account_check: {
        status: 'CHANGED',
        previous_account: 'BY45BPSB30121962750139330099',
        source_document_id: '20095253',
      },
    },
    bank_result: {
      stage: 'SETTLED',
      reconciliation: 'MATCHED',
      receipts: [{ message_type: 'pacs.002.001.10', status: 'ACSC', receipt_id: 'rcpt-9', at: '2026-12-01T12:01:00Z' }],
      reconciliation_history: [{ status: 'MATCHED', at: '2026-12-01T12:02:00Z', note: 'Сверка BISS пройдена' }],
    },
    trace: [{ step_id: 'step-1', operation: 'documents.search', status: 'done', outcome: 'Найдено 1', at: '2026-12-01T11:59:00Z' }],
  };

  await page.route('**/session', route => route.fulfill({ json: session }));
  await page.route('**/runs', route => route.fulfill({ json: [run] }));
  await page.route('**/runs/run-structured-1/events*', route => route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ok\n\n' }));

  await page.goto('/');
  await expect(page.getByRole('button', { name: /ООО АгроПром.*cp-42/ })).toBeVisible();
  const forecast = page.getByRole('region', { name: 'Прогноз остатка' });
  await expect(forecast.getByText('Дата банковского снимка: 03.12.2026 · Горизонт до 04.12.2026')).toBeVisible();
  await expect(forecast.getByText('Плановые списания')).toBeVisible();
  await expect(forecast.getByText('700,00 BYN', { exact: true })).toBeVisible();
  await expect(page.getByText('Неснижаемый остаток')).toBeVisible();
  await expect(page.getByText('Счёт получателя отличается от предыдущего.', { exact: false })).toBeVisible();
  await page.getByText('Объяснить платёж').click();
  await expect(page.getByText('Документ для сравнения №20095253')).toBeVisible();
  await expect(page.getByText('Дата документа: 01.12.2026')).toBeVisible();
  await expect(page.getByText('Принят банком: 01.12.2026 12:00:00')).toBeVisible();
  await page.getByText('MX-квитанции и сверка').click();
  await expect(page.getByText('pacs.002.001.10')).toBeVisible();
  await expect(page.getByText('Сверка BISS пройдена')).toBeVisible();
  await page.getByText('Источники (1)').click();
  await expect(page.getByText('Платёж #77 · 01.12.2026')).toBeVisible();
  await page.getByText('Трассировка').click();
  await expect(page.getByText('trace-mx-001')).toBeVisible();
});

test('records voice input and populates composer via /api/voice/transcribe', async ({ page }) => {
  await page.addInitScript(() => {
    const track = { readyState: 'live', stop: () => {} };
    Object.defineProperty(navigator, 'mediaDevices', {
      value: { getUserMedia: async () => ({ getTracks: () => [track], getAudioTracks: () => [track] }) },
    });
    class FakeMediaRecorder {
      mimeType = 'audio/webm';
      ondataavailable: ((e: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      static isTypeSupported() { return true; }
      start() {}
      stop() {
        this.ondataavailable?.({ data: new Blob(['voice-bytes'], { type: 'audio/webm' }) });
        this.onstop?.();
      }
    }
    (window as unknown as { MediaRecorder: unknown }).MediaRecorder = FakeMediaRecorder;
  });

  await page.route('**/api/voice/transcribe', route => {
    expect(route.request().headers().accept).toBe('application/x-ndjson');
    return route.fulfill({
      contentType: 'application/x-ndjson',
      body: [
        { type: 'partial', text: 'Сколько денег' },
        { type: 'final', text: 'Сколько денег на счёте?' },
      ].map(event => JSON.stringify(event)).join('\n') + '\n',
    });
  });

  await page.goto('/');
  await page.getByRole('button', { name: 'Голосовой ввод' }).click();
  await page.getByRole('button', { name: 'Остановить запись' }).click();
  await expect(page.getByRole('textbox', { name: 'Сообщение' })).toHaveValue('Сколько денег на счёте?');
});

test('reviews and edits recognized payment fields before sending anything', async ({ page }) => {
  let sent = 0;
  await page.route('**/api/documents/recognize', route => route.fulfill({ json: {
    method: 'text', text: 'Получатель: ООО Ромашка',
    fields: { recipient: 'ООО Ромашка', amount: '123.00', currency: 'BYN' },
  } }));
  page.on('request', request => { if (new URL(request.url()).pathname === '/chat' && request.method() === 'POST') sent++; });
  await page.goto('/');
  await page.locator('input[type=file]').setInputFiles({
    name: 'invoice.txt', mimeType: 'text/plain', buffer: Buffer.from('Получатель: ООО Ромашка'),
  });
  const review = page.getByRole('region', { name: 'Распознанный документ' });
  await expect(review.getByLabel('Получатель')).toHaveValue('ООО Ромашка');
  await review.getByLabel('Назначение').fill('Услуги по договору');
  await review.getByRole('button', { name: 'Вставить реквизиты в сообщение' }).click();
  await expect(page.getByRole('textbox', { name: 'Сообщение' })).toHaveValue(/Назначение: Услуги по договору/);
  await expect(review.getByRole('status')).toHaveText('Реквизиты в сообщении');
  expect(sent).toBe(0);
});

test('reads an MX status report and rejects a malformed replacement', async ({ page }) => {
  await page.goto('/');
  const upload = page.locator('input[type=file]');
  await upload.setInputFiles('../bank/examples/pacs.002.001.10.xml');
  const review = page.getByRole('region', { name: 'Распознанный документ' });
  await expect(review.getByRole('status')).toHaveText('MX проверен по схеме');
  await expect(review.getByRole('region', { name: 'Отчёт MX' })).toContainText('Расчёт завершён · ACSC');
  await expect(review.getByRole('button', { name: 'Вставить реквизиты в сообщение' })).toHaveCount(0);
  await upload.setInputFiles({ name: 'bad.mx', mimeType: 'application/xml', buffer: Buffer.from('<Document>') });
  await expect(review.getByRole('status')).toHaveText('Файл не прочитан');
  await expect(review.getByRole('alert')).toContainText('Не удалось прочитать XML');
  await expect(review.getByRole('region', { name: 'Отчёт MX' })).toHaveCount(0);
});

test('reveals answer text progressively and shows financial totals immediately', async ({ page }) => {
  await page.goto('/');
  await page.getByRole('textbox', { name: 'Сообщение' }).fill('Сколько денег на счёте?');
  await page.getByRole('textbox', { name: 'Сообщение' }).press('Enter');
  const answer = page.locator('.answer-text');
  await expect(answer).toHaveAttribute('aria-busy', 'true');
  const balance = page.getByRole('region', { name: 'Доступные средства' });
  await expect(balance).toContainText(/3\s000,00\sBYN/);
  await expect(answer).toHaveText('Доступно 3000.00 BYN на расчётном счёте.');
  await expect(answer).toHaveAttribute('aria-busy', 'false');
});
